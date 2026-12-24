"""
core/browser.py — persistent multi-tab browser engine
───────────────────────────────────────────────────────
One browser process, one tab per portal, kept open for the worker's whole
life so sessions stay warm and jobs start instantly.

Playwright's sync API is not thread-safe, so every Playwright call happens
on the main thread. Other threads (the control panel, the live view) ask
the main thread to do things through core.live_view's request queue.
"""

import importlib
import json
import time
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

import core.verification as verification
from config.sites import get_active_site
from core.jobs_db import set_login_status, touch_in_progress
from core.logger import get_logger

logger = get_logger("browser")

SESSIONS_DIR   = Path("sessions")
HEADLESS       = False   # set by set_headless() from .env at startup
KEEPALIVE_SECS = 120     # reload a tab that has been idle this long, to keep its session alive
RECHECK_SECS   = 10      # before a task, reload a tab idle this long: its session may have ended meanwhile

ACTIONS = ("create", "credit", "debit", "reset", "balance")

# Set by PersistentBrowser.__init__, so code that can't import the class
# without a circular import (site modules are loaded by this module) can
# still reach the running browser.
_active_browser: "PersistentBrowser | None" = None


def is_manual_mode(site_key: str | None = None) -> bool:
    """
    For site modules: True while a person has asked to do logins by hand.
    A site's own recovery code must check this before forcing a login, so
    it never fights a person for the same login form.
    """
    return _active_browser is not None and _active_browser.is_manual_mode()


def _record_login_status(site_key: str, status: str, detail: str | None = None, replace_detail: bool = True) -> None:
    """
    Save a site's login state (shown in the control panel). Going from
    logged in to logged out is logged as a warning. Never raises: a
    database blip must not break a job.
    """
    if detail:
        detail = str(detail).strip().splitlines()[0][:200]
    try:
        previous = set_login_status(site_key, status, detail, replace_detail)
    except Exception as exc:
        logger.warning(f"[{site_key}] Could not save login status (non-fatal): {exc}")
        return
    if status == "logged_out" and previous != "logged_out":
        logger.warning(f"[{site_key}] ⚠ LOGGED OUT{f' — {detail}' if detail else ''}")
    elif status == "logged_in" and previous not in ("logged_in", None):
        logger.info(f"[{site_key}] Logged in")


CANCELLED_LOGIN = "Login cancelled from the control panel"


def _cancel_requested(site_key: str) -> bool:
    """True while the control panel's Cancel is stopping what runs on this site (see PersistentBrowser.cancel)."""
    return _active_browser is not None and _active_browser.cancel_requested(site_key)


def _keep_job_alive(site_key: str) -> None:
    """While a person answers a challenge: restart the stale-job watchdog's clock for the job waiting on it."""
    if _active_browser is not None:
        _active_browser.touch_running(site_key)


def set_headless(value: bool):
    """Apply the HEADLESS setting. Call once at startup."""
    global HEADLESS
    HEADLESS = value
    logger.info(f"Headless: {HEADLESS}")


class SiteTab:
    """One open browser tab for one portal."""

    def __init__(self, site_key: str, config, module, page: Page):
        self.site_key      = site_key
        self.config        = config
        self.module        = module
        self.page          = page
        self.last_activity = time.time()  # updated after every task or keep-alive

    def login_url(self) -> str:
        return getattr(self.module, "LOGIN_URL", None) or self.module.login_url(self.config.url)

    def dashboard_url(self) -> str:
        return getattr(self.module, "DASHBOARD_URL", None) or self.module.dashboard_url(self.config.url)

    def is_logged_in(self) -> bool:
        """
        True if this tab looks authenticated right now. Checks for the
        ABSENCE of the login page rather than one exact dashboard address: a
        logged-in session can be on any authenticated page, especially after
        an operator has clicked around through the live view, and demanding
        one exact page caused needless, disruptive re-logins.

        A site module can define is_logged_in(page) for portals whose
        address can't be trusted (some show the login form at an
        authenticated-looking address). It returns True/False, or None when
        it can't tell, which falls back to the address check below.
        """
        site_check = getattr(self.module, "is_logged_in", None)
        if site_check is not None:
            verdict = site_check(self.page)
            if verdict is not None:
                logger.debug(f"[{self.site_key}] Page check: {'IN' if verdict else 'OUT'}")
                return verdict

        try:
            current = urlparse(self.page.url)
            login = urlparse(self.login_url())
            # Compare whole paths, not substrings: a login page at the site
            # root ("/") is a substring of every address on the site, and a
            # dashboard at "/admin" is a prefix of a login at "/admin/login".
            # Exact equality also ignores the query string a failed login
            # may add.
            if current.netloc == login.netloc and current.path.rstrip("/") == login.path.rstrip("/"):
                logger.debug(f"[{self.site_key}] Address check: OUT (on the login page, {self.page.url})")
                return False
            same_site = current.netloc == urlparse(self.dashboard_url()).netloc
            logger.debug(f"[{self.site_key}] Address check: {'IN' if same_site else 'OUT'} ({self.page.url})")
            return same_site
        except Exception as exc:
            logger.warning(f"[{self.site_key}] Login check error: {exc}")
            return False

    def ensure_logged_in(self) -> bool:
        """Log in if needed. Returns True on success. The outcome is saved to site_login_status either way."""
        if self.is_logged_in():
            logger.info(f"[{self.site_key}] Session active")
            _record_login_status(self.site_key, "logged_in")
            return True

        logger.info(f"[{self.site_key}] Not logged in — logging in now")

        # Credentials are read fresh, not taken from the startup config, so
        # a password changed in the control panel is used right away.
        current = get_active_site(self.site_key)
        if current is None:
            logger.error(f"[{self.site_key}] No active row in site_credentials — cannot log in")
            _record_login_status(self.site_key, "logged_out", "No active row in site_credentials")
            return False
        self.config = current

        if getattr(self.module, "FRESH_TAB_LOGIN", False):
            self._fresh_page()

        try:
            with verification.login_session(
                self.site_key,
                should_stop=lambda: _cancel_requested(self.site_key),
                while_waiting=lambda: _keep_job_alive(self.site_key),
            ):
                success = self.module.login(self.page, current.url, current.admin_username, current.admin_password)
        except Exception as exc:
            _record_login_status(self.site_key, "logged_out", CANCELLED_LOGIN if _cancel_requested(self.site_key) else f"Login error: {exc}")
            raise
        if success:
            self.after_login()
            self._save_session()
            self.last_activity = time.time()
            _record_login_status(self.site_key, "logged_in")
        elif _cancel_requested(self.site_key):
            _record_login_status(self.site_key, "logged_out", CANCELLED_LOGIN)
        else:
            _record_login_status(self.site_key, "logged_out", "Login failed after retries")
        return success

    def _fresh_page(self) -> None:
        """
        Swap this tab for a brand-new one before logging in, for portals that
        set FRESH_TAB_LOGIN (ones that keep login state in the tab itself, where
        a stuck state survives a reload). If a new tab can't be opened, the old
        one is kept.
        """
        old = self.page
        try:
            self.page = old.context.new_page()
        except Exception as exc:
            logger.warning(f"[{self.site_key}] Could not open a fresh tab for the login (using the old one): {exc}")
            return
        try:
            old.close()
        except Exception:
            pass
        logger.info(f"[{self.site_key}] Logging in on a fresh tab")

    def after_login(self) -> None:
        """
        A portal's own step right after any successful login (automatic, the
        control panel's Login button, or by hand), e.g. closing a welcome
        popup. Defined as after_login(page) in the site module. Never fails
        the login.
        """
        hook = getattr(self.module, "after_login", None)
        if hook is None:
            return
        try:
            hook(self.page)
        except Exception as exc:
            logger.warning(f"[{self.site_key}] After-login step failed (continuing): {exc}")

    def record_login_state(self) -> None:
        """Instant check (no navigation) of whether this tab is logged in, saved to site_login_status. Never raises."""
        try:
            logged_in = self.is_logged_in()
        except Exception as exc:
            logger.warning(f"[{self.site_key}] Login check failed (non-fatal): {exc}")
            return
        if logged_in:
            _record_login_status(self.site_key, "logged_in")
        else:
            _record_login_status(
                self.site_key, "logged_out",
                "Not on an authenticated page — the session expired, or the portal didn't load",
                replace_detail=False,
            )

    def ping(self):
        """Reload the page to keep the session alive. Main thread only, between tasks."""
        try:
            self.page.reload(timeout=15_000)
            logger.debug(f"[{self.site_key}] Keep-alive done")
        except Exception as exc:
            logger.warning(f"[{self.site_key}] Keep-alive failed: {exc}")
        finally:
            # Even on failure: otherwise a slow portal is reloaded on every
            # poll, freezing the whole worker 15 seconds at a time.
            self.last_activity = time.time()
        # The keep-alive doubles as the regular logged-in check.
        self.record_login_state()

    def needs_ping(self) -> bool:
        return (time.time() - self.last_activity) > KEEPALIVE_SECS

    def _save_session(self):
        try:
            path = SESSIONS_DIR / self.site_key / "storage.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            self.page.context.storage_state(path=str(path))
            logger.debug(f"[{self.site_key}] Session saved")
        except Exception as exc:
            logger.warning(f"[{self.site_key}] Could not save session: {exc}")


class PersistentBrowser:
    """
    One long-lived browser with one tab per configured portal.
    Every Playwright call happens on the main thread.
    """

    def __init__(self):
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._tabs: dict[str, SiteTab] = {}
        self._site_configs: dict = {}  # every configured portal, kept while its tab is closed so it can be reopened

        # Both saved in worker_settings so they survive a restart.
        from core.worker_settings import load_settings
        settings = load_settings()

        self._manual_mode: bool = settings.get("LOGIN_MODE", "auto") == "manual"
        self._manual_mode_lock = Lock()

        try:
            self._disabled_sites: set[str] = set(json.loads(settings.get("DISABLED_SITES", "[]")))
        except Exception:
            self._disabled_sites = set()
        self._disabled_sites_lock = Lock()

        # What the main thread is running right now (a job, a balance lookup
        # or a control-panel login), so the control panel can show it and
        # Cancel it. A stack, because a manual-login wait inside a job can
        # run a queued control-panel login. Changed on the main thread only
        # (a new list each time); read from any thread.
        self._runs: list[dict] = []
        self._run_counter = 0
        self._cancel_tasks: set = set()

        global _active_browser
        _active_browser = self

    # ── Manual login mode ────────────────────────────────────────────────────
    # One switch for every portal, saved so it survives a restart. No
    # Playwright involved, so this is safe to call from any thread.

    def set_manual_mode(self, enabled: bool) -> None:
        with self._manual_mode_lock:
            self._manual_mode = enabled
        from core.worker_settings import update_settings
        update_settings(LOGIN_MODE="manual" if enabled else "auto")
        logger.info(f"Manual login mode {'ON' if enabled else 'OFF'} (all portals)")

    def is_manual_mode(self, site_key: str | None = None) -> bool:
        with self._manual_mode_lock:
            return self._manual_mode

    # ── Enable / disable a portal ────────────────────────────────────────────
    # A portal that is down would otherwise be retried forever: each failed
    # keep-alive can block the single main thread for its whole timeout,
    # making the worker feel frozen. Disabling a portal CLOSES its tab (no
    # errors, no keep-alives, no live view); enabling it opens a fresh one.
    # Takes effect immediately and is saved. MAIN THREAD ONLY: callers on
    # another thread go through core.live_view.request_call().

    def set_site_enabled(self, site_key: str, enabled: bool) -> None:
        with self._disabled_sites_lock:
            if enabled:
                self._disabled_sites.discard(site_key)
            else:
                self._disabled_sites.add(site_key)
            persisted = sorted(self._disabled_sites)

        from core.worker_settings import update_settings
        update_settings(DISABLED_SITES=json.dumps(persisted))

        if enabled:
            if site_key in self._tabs:
                logger.info(f"[{site_key}] Already open — nothing to do")
                return
            config = self._site_configs.get(site_key)
            if config is None:
                raise ValueError(f"Unknown site: '{site_key}'")
            self._open_tab(site_key, config)
            logger.info(f"[{site_key}] Portal ENABLED — tab reopened")
        else:
            tab = self._tabs.pop(site_key, None)
            if tab is None:
                logger.info(f"[{site_key}] Already closed — nothing to do")
                return
            try:
                tab.page.close()
            except Exception as exc:
                logger.warning(f"[{site_key}] Error closing tab (continuing anyway): {exc}")
            _record_login_status(site_key, "disabled")
            logger.info(f"[{site_key}] Portal DISABLED — tab closed")

    def add_site(self, site_key: str) -> bool:
        """
        MAIN THREAD ONLY. Start serving a portal that was just added in the
        control panel, without a restart. Opens its tab only when its
        automation module exists; returns whether a tab is open.
        """
        config = get_active_site(site_key)
        if config is None:
            raise ValueError(f"No active portal '{site_key}' in site_credentials")
        self._site_configs[site_key] = config
        if site_key in self._tabs or not self.is_site_enabled(site_key):
            return site_key in self._tabs
        from config.sites import module_info
        if not module_info(site_key)["has_module"]:
            logger.info(f"[{site_key}] Added — no sites/{site_key}.py yet, so no tab until its automation module exists")
            return False
        self._open_tab(site_key, config)
        return site_key in self._tabs

    def remove_site(self, site_key: str) -> None:
        """MAIN THREAD ONLY. Stop serving a portal: close its tab and forget it."""
        tab = self._tabs.pop(site_key, None)
        if tab is not None:
            try:
                tab.page.close()
            except Exception:
                pass
        self._site_configs.pop(site_key, None)
        with self._disabled_sites_lock:
            self._disabled_sites.discard(site_key)

    def is_site_enabled(self, site_key: str) -> bool:
        with self._disabled_sites_lock:
            return site_key not in self._disabled_sites

    def list_disabled_sites(self) -> list[str]:
        with self._disabled_sites_lock:
            return sorted(self._disabled_sites)

    # ── Cancel (control panel) ───────────────────────────────────────────────
    # Everything runs on the one main thread, so a stuck step (a page that
    # never answers) holds up every other job. The only way to stop a
    # Playwright call from outside is to close the page it is working on:
    # the call then fails at once, the job ends as needs_review, the tab is
    # reopened fresh, and the queue moves on. A step in plain Python (a
    # short sleep) finishes first, so stopping can take a moment.

    def _start_run(self, site_key: str, what: str, job_id: int | None = None, lookup_id: int | None = None) -> None:
        """MAIN THREAD."""
        self._run_counter += 1
        run = {
            "run": self._run_counter, "site": site_key, "what": what, "since": time.time(), "cancelled": False,
            "job_id": job_id, "lookup_id": lookup_id,
        }
        self._runs = self._runs + [run]

    def touch_running(self, site_key: str) -> None:
        """Restart the stale-job watchdog's clock for the job or lookup running on site_key."""
        run = next((r for r in reversed(self._runs) if r["site"] == site_key), None)
        if run and (run["job_id"] is not None or run["lookup_id"] is not None):
            touch_in_progress(job_id=run["job_id"], lookup_id=run["lookup_id"])

    def _end_run(self) -> bool:
        """MAIN THREAD. Marks the latest run finished. True if Cancel was pressed for it."""
        if not self._runs:
            return False
        run, self._runs = self._runs[-1], self._runs[:-1]
        return run["cancelled"]

    def running(self) -> dict[str, dict]:
        """What the main thread is busy with right now, per site, for the control panel. Any thread."""
        now = time.time()
        return {
            r["site"]: {"what": r["what"], "seconds": int(now - r["since"]), "cancelling": r["cancelled"]}
            for r in self._runs
        }

    def cancel_requested(self, site_key: str) -> bool:
        return any(r["site"] == site_key and r["cancelled"] for r in self._runs)

    def cancel(self, site_key: str) -> str:
        """
        ANY THREAD (the control panel's). Stops whatever is running on
        site_key by closing its page from Playwright's own event loop: the
        main thread is blocked inside the stuck call, so this can't wait for
        it. Returns what was cancelled; ValueError if nothing runs there.
        """
        run = next((r for r in reversed(self._runs) if r["site"] == site_key), None)
        tab = self._tabs.get(site_key)
        if run is None or tab is None:
            raise ValueError("Nothing is running on this site right now")
        run["cancelled"] = True
        page = tab.page

        async def _close_page():
            try:
                await page._impl_obj.close(reason="Cancelled from the control panel")
            except Exception:
                pass

        def _on_playwright_loop():
            if any(r is run for r in self._runs):  # skip if it already finished by itself
                task = page._loop.create_task(_close_page())
                self._cancel_tasks.add(task)  # asyncio only keeps a weak reference to a task
                task.add_done_callback(self._cancel_tasks.discard)

        # Private Playwright attributes: the sync API runs an asyncio loop on
        # the main thread, and call_soon_threadsafe is the one safe way in.
        page._loop.call_soon_threadsafe(_on_playwright_loop)
        logger.warning(f"[{site_key}] Cancel pressed in the control panel — stopping: {run['what']}")
        return run["what"]

    def _reopen_tab(self, site_key: str) -> None:
        """MAIN THREAD. Replace a site's tab with a fresh one (after a cancel closed it)."""
        tab = self._tabs.pop(site_key, None)
        if tab is not None:
            try:
                tab.page.close()
            except Exception:
                pass
        config = self._site_configs.get(site_key)
        if config is not None and self.is_site_enabled(site_key):
            self._open_tab(site_key, config)
            logger.info(f"[{site_key}] Tab reopened after cancel")

    # ── Startup ──────────────────────────────────────────────────────────────

    def start(self, sites: dict, ignore_https_errors: bool = False):
        logger.info("Starting persistent browser")
        self._playwright = sync_playwright().start()
        args = [
            # Every portal shares one window as separate tabs, so at most one
            # is in front. Without these, Chromium throttles rendering for
            # background tabs, which shows up as blank patches in their live
            # view even with no page activity.
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--disable-features=CalculateNativeWinOcclusion",
        ]
        if not HEADLESS:
            args.append("--start-maximized")  # a hint; _force_maximized() below makes sure
        self._browser = self._playwright.chromium.launch(headless=HEADLESS, args=args)
        self._context = self._browser.new_context(
            viewport=None if not HEADLESS else {"width": 1280, "height": 800},
            # Off by default. Some internal back-office portals use
            # self-signed certificates; set IGNORE_HTTPS_ERRORS=true for those.
            ignore_https_errors=ignore_https_errors,
        )
        self._site_configs = dict(sites)
        for site_key, config in sites.items():
            if site_key in self._disabled_sites:
                logger.info(f"[{site_key}] Not opening a tab — disabled in the control panel")
                continue
            self._open_tab(site_key, config)

        if not HEADLESS and self._tabs:
            self._force_maximized()

        logger.info(f"Browser ready — {len(self._tabs)} tab(s) open")

    def _force_maximized(self):
        """
        Maximize the real window through the DevTools protocol instead of
        trusting --start-maximized, which some Linux window managers ignore.
        Maximized (not full screen) keeps the taskbar reachable. All tabs share
        one window, so this runs once.
        """
        try:
            any_page = next(iter(self._tabs.values())).page
            cdp = self._context.new_cdp_session(any_page)
            window_id = cdp.send("Browser.getWindowForTarget")["windowId"]
            cdp.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "maximized"}})
            logger.info("Browser window maximized")
        except Exception as exc:
            logger.warning(f"Could not maximize the browser window: {exc}")

    def _open_tab(self, site_key: str, config):
        logger.info(f"[{site_key}] Opening tab")

        session_path = SESSIONS_DIR / site_key / "storage.json"
        if session_path.exists():
            try:
                cookies = json.loads(session_path.read_text()).get("cookies", [])
                self._context.add_cookies(cookies)
                logger.debug(f"[{site_key}] Loaded saved cookies")
            except Exception as exc:
                logger.warning(f"[{site_key}] Could not load session: {exc}")

        page = self._context.new_page()

        try:
            module = importlib.import_module(f"sites.{config.module}")
        except ModuleNotFoundError:
            logger.error(f"[{site_key}] Module not found: sites/{config.module}.py")
            page.close()
            return

        tab = SiteTab(site_key, config, module, page)
        self._tabs[site_key] = tab

        # Logging in still waits for the first task (ensure_logged_in), but
        # where the tab lands matters: a saved session can only be detected as
        # still valid by trying the dashboard with it. Landing on the login
        # page every time forced a full login on every restart, even with a
        # perfectly good session. No saved session: just open the portal.
        target_url = tab.dashboard_url() if session_path.exists() else config.url
        try:
            page.goto(target_url, timeout=15_000)
            page.wait_for_load_state("load", timeout=15_000)
            logger.info(f"[{site_key}] Tab open — will log in on the first task")
        except Exception as exc:
            logger.warning(f"[{site_key}] Could not open the portal: {exc}")
        tab.record_login_state()

    # ── Task execution ───────────────────────────────────────────────────────

    def execute(self, job: dict) -> dict:
        """
        Run one job to completion.

        Returns:
          {"status": "done", "result_text": "<the portal's own confirmation>", ...}
          {"status": "needs_review", "error_text": "<what went wrong>", ...}

        Never raises: every failure (unknown site, login failure, a missing
        element, a timeout, anything unexpected) becomes needs_review, so
        the queue always keeps moving.
        """
        site_key = job.get("site")

        if not self.is_site_enabled(site_key):
            msg = f"Site '{site_key}' is disabled in the control panel — not attempting"
            logger.warning(msg)
            return {"status": "needs_review", "error_text": msg}

        if site_key not in self._tabs:
            msg = f"Unknown site: '{site_key}'. Available: {list(self._tabs.keys())}"
            logger.error(msg)
            return {"status": "needs_review", "error_text": msg}

        tab = self._tabs[site_key]

        self._start_run(site_key, f"job {job.get('id')}: {job.get('action')} {job.get('username') or ''}".strip(), job_id=job.get("id"))
        try:
            outcome = self._run_job(tab, job)
        finally:
            cancelled = self._end_run()
        if cancelled:
            self._reopen_tab(site_key)
            if outcome["status"] != "done":  # it can finish by itself just before the cancel lands
                outcome = {
                    "status": "needs_review",
                    "error_text": "Cancelled from the control panel — check the portal to see whether it went through before resubmitting",
                }
        return outcome

    def _login_for_task(self, tab: SiteTab) -> str | None:
        """Make sure the tab is logged in, by hand or automatically. Returns an error message, or None when ready."""
        if time.time() - tab.last_activity > RECHECK_SECS:
            # A page left open still looks logged in after the portal has ended
            # the session; only a fresh load shows the sign-in page. Reload first,
            # so the login happens now and not half-way through the job.
            try:
                tab.page.reload(timeout=15_000)
                tab.page.wait_for_load_state("load", timeout=15_000)
            except Exception as exc:
                logger.warning(f"[{tab.site_key}] Reload before the task failed (continuing): {exc}")
        if self.is_manual_mode():
            if not tab.is_logged_in() and not self._wait_for_manual_login(tab):
                return "Manual login mode is on and no login was completed in time"
        elif not tab.ensure_logged_in():
            return "Login failed after retries"
        return None

    def _run_job(self, tab: SiteTab, job: dict) -> dict:
        """execute()'s actual work. Never raises."""
        site_key = tab.site_key
        action   = (job.get("action") or "").lower()
        username = job.get("username")
        amount   = job.get("amount")
        password = job.get("password")

        if action not in ACTIONS:
            return {"status": "needs_review", "error_text": f"Unknown action: '{action}'. Valid: {', '.join(ACTIONS)}"}
        if action != "balance" and not username:
            return {"status": "needs_review", "error_text": f"'{action}' needs a username"}
        if action in ("credit", "debit"):
            try:
                if float(amount) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return {"status": "needs_review", "error_text": f"'{action}' needs a positive amount, got {amount!r}"}
        if action in ("create", "reset") and not password:
            return {"status": "needs_review", "error_text": f"'{action}' needs a password"}

        balance_value = balance_before = balance_after = None
        try:
            problem = self._login_for_task(tab)
            if problem:
                logger.error(f"[{site_key}] {problem} — cannot run the job")
                return {"status": "needs_review", "error_text": problem}

            logger.info(f"[{site_key}] Running: {action} {username or ''}".rstrip())

            # Verify money movements: read the account's balance just before
            # and just after a credit/debit, and only call the job done if it
            # changed by exactly the amount. A portal that silently ignored the
            # request (or applied it twice) becomes needs_review instead of a
            # false "done". Site modules opt in with VERIFY_BALANCE_CHANGES.
            read_balance = getattr(tab.module, "get_account_balance", None)
            verify = action in ("credit", "debit") and read_balance is not None and getattr(tab.module, "VERIFY_BALANCE_CHANGES", False)
            if verify:
                balance_before = read_balance(tab.page, username)

            if action == "create":
                result_text = tab.module.create_account(tab.page, username, password)
            elif action == "credit":
                result_text = tab.module.credit(tab.page, username, amount)
            elif action == "debit":
                result_text = tab.module.debit(tab.page, username, amount)
            elif action == "reset":
                result_text = tab.module.reset_password(tab.page, username, password)
            else:  # balance
                balance_value = tab.module.get_balance(tab.page)
                result_text = f"Operator balance: {balance_value:,.2f}"

            if verify:
                balance_after = read_balance(tab.page, username)
                expected = float(amount) if action == "credit" else -float(amount)
                change = round(balance_after - balance_before, 2)
                if abs(change - expected) > 0.005:
                    msg = (f"The portal confirmed the {action}, but the balance changed by {change:+.2f} "
                           f"instead of {expected:+.2f} ({balance_before:.2f} → {balance_after:.2f}). Check the account.")
                    logger.error(f"[{site_key}] {msg}")
                    return {"status": "needs_review", "error_text": msg,
                            "balance_before": balance_before, "balance_after": balance_after}

            # Back to the dashboard: session hygiene, not part of the result,
            # so a slow page here never turns a finished action into a failure.
            # Portals that lose state on a hard reload set SKIP_DASHBOARD_RELOAD.
            if not getattr(tab.module, "SKIP_DASHBOARD_RELOAD", False):
                try:
                    tab.page.goto(tab.dashboard_url(), timeout=15_000)
                    tab.page.wait_for_load_state("load", timeout=10_000)
                except Exception as exc:
                    logger.warning(f"[{site_key}] Return to dashboard failed (non-fatal): {exc}")

            if hasattr(tab.module, "post_action"):
                try:
                    tab.module.post_action(tab.page)
                except Exception as exc:
                    logger.warning(f"[{site_key}] post_action cleanup failed (non-fatal): {exc}")

            tab.last_activity = time.time()
            tab._save_session()
            tab.record_login_state()
            logger.info(f"[{site_key}] ✓ {action} completed{f' for {username}' if username else ''}")
            outcome = {"status": "done", "result_text": result_text or "Completed"}
            if balance_value is not None:
                outcome["balance"] = balance_value
            if balance_before is not None:
                outcome["balance_before"] = balance_before
                outcome["balance_after"] = balance_after
            return outcome

        except Exception as exc:
            logger.error(f"[{site_key}] Task failed: {str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)}")
            logger.debug(f"[{site_key}] Task failure details", exc_info=True)  # full traceback in the log file
            tab.record_login_state()
            outcome = {"status": "needs_review", "error_text": str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)}
            if balance_before is not None:
                outcome["balance_before"] = balance_before
            return outcome

    # ── Manual login support ────────────────────────────────────────────────

    def _wait_for_manual_login(self, tab: SiteTab, timeout: float = 60.0, poll_interval: float = 1.0) -> bool:
        """
        MAIN THREAD ONLY. Fills in the username and password, then waits up
        to `timeout` seconds for a person to finish the login in the live
        view. Keeps serving live-view work every tick: this is the thread
        that streams frames and applies the person's clicks and keys.
        """
        import core.live_view as live_view

        if not tab.is_logged_in():  # re-checked so a quick person isn't bounced back to the login page
            try:
                self.autofill_login(tab.site_key)
            except Exception as exc:
                logger.warning(f"[{tab.site_key}] Autofill before the manual wait failed (continuing): {exc}")

        deadline = time.time() + timeout
        while time.time() < deadline:
            if _cancel_requested(tab.site_key):
                _record_login_status(tab.site_key, "logged_out", CANCELLED_LOGIN)
                return False
            live_view.process_requests()
            live_view.drain_pending_frames()
            if tab.is_logged_in():
                tab.after_login()
                tab._save_session()
                tab.last_activity = time.time()
                _record_login_status(tab.site_key, "logged_in")
                return True
            time.sleep(poll_interval)
        _record_login_status(tab.site_key, "logged_out", f"Manual login mode: nobody logged in within {int(timeout)}s")
        return False

    def get_account_balance(self, site_key: str, username: str, lookup_id: int | None = None) -> float:
        """
        MAIN THREAD ONLY. One account's current balance in the portal, for
        the balance_lookups queue. Not the same as the "balance" job, which
        reads the operator's own balance.
        """
        if not self.is_site_enabled(site_key):
            raise RuntimeError(f"Site '{site_key}' is disabled in the control panel — not attempting")
        if site_key not in self._tabs:
            raise ValueError(f"Unknown site: '{site_key}'")

        tab = self._tabs[site_key]
        fn = getattr(tab.module, "get_account_balance", None)
        if fn is None:
            raise NotImplementedError(f"'{site_key}' does not support balance lookups")

        self._start_run(site_key, f"balance lookup: {username}", lookup_id=lookup_id)
        try:
            problem = self._login_for_task(tab)
            if problem:
                raise RuntimeError(f"[{site_key}] {problem}")
            balance = fn(tab.page, username)
            tab.last_activity = time.time()
            return balance
        except Exception:
            if self.cancel_requested(site_key):
                raise RuntimeError("Cancelled from the control panel") from None
            raise
        finally:
            if self._end_run():
                self._reopen_tab(site_key)

    def autofill_login(self, site_key: str) -> None:
        """
        MAIN THREAD ONLY. Opens the login page (if not already there) and
        fills in the stored username and password, nothing else: no
        challenge, no submit. Called through core.live_view.request_call()
        from the control panel, or by _wait_for_manual_login(). Doesn't
        reload when already on the login page, because a reload would swap
        the challenge picture out from under a person answering it.
        """
        if site_key not in self._tabs:
            raise ValueError(f"Unknown site: '{site_key}'")
        tab = self._tabs[site_key]

        current = get_active_site(site_key)
        if current is None:
            raise ValueError(f"No active row in site_credentials for '{site_key}'")

        here = urlparse(tab.page.url)
        there = urlparse(tab.login_url())
        already_on_login = here.netloc == there.netloc and here.path.rstrip("/") == there.path.rstrip("/")

        if not already_on_login:
            tab.page.goto(tab.login_url(), timeout=15_000)
            tab.page.wait_for_load_state("load", timeout=15_000)

        tab.module.fill_login_fields(tab.page, current.admin_username, current.admin_password)
        logger.info(f"[{site_key}] Login fields filled in")

    def login_now(self, site_key: str) -> None:
        """
        MAIN THREAD ONLY. The control panel's Login button: logs the portal
        in the usual way (stored login, a person answers any challenge),
        exactly like a job would, so it's ready before the first job
        arrives. Queued with request_call_nowait() because a login can take
        minutes; the outcome lands in site_login_status.
        """
        tab = self._tabs.get(site_key)
        if tab is None:
            _record_login_status(site_key, "logged_out", "Tab isn't open — enable the site first")
            return
        if tab.is_logged_in():
            logger.info(f"[{site_key}] Login requested from the control panel — already logged in")
            _record_login_status(site_key, "logged_in")
            return
        logger.info(f"[{site_key}] Login requested from the control panel")
        _record_login_status(site_key, "logging_in")
        self._start_run(site_key, "login")
        try:
            tab.ensure_logged_in()
        except Exception as exc:
            if not self.cancel_requested(site_key):
                logger.error(f"[{site_key}] Login from the control panel failed: {exc}")
        finally:
            if self._end_run():
                logger.info(f"[{site_key}] Login cancelled")
                self._reopen_tab(site_key)

    def open_sites(self) -> list[str]:
        """Sites with a tab open right now. A plain dict read: safe from any thread."""
        return list(self._tabs.keys())

    def autofill_login_all(self) -> dict:
        """MAIN THREAD ONLY. autofill_login() for every open tab; one failure doesn't stop the rest."""
        results = {}
        for site_key in list(self._tabs.keys()):
            try:
                self.autofill_login(site_key)
                results[site_key] = {"ok": True}
            except Exception as exc:
                logger.warning(f"[{site_key}] Autofill (all) failed: {exc}")
                results[site_key] = {"ok": False, "error": str(exc)}
        return results

    # ── Live view support ────────────────────────────────────────────────────

    def get_page(self, site_key: str) -> Page | None:
        """The live Page for a site, or None. A plain dict read: safe from the WebSocket thread."""
        tab = self._tabs.get(site_key)
        return tab.page if tab else None

    # ── Keep-alive (main thread only) ────────────────────────────────────────

    def ping_idle_tabs(self):
        """Reload any tab idle for KEEPALIVE_SECS. Main thread only, between tasks."""
        for tab in list(self._tabs.values()):
            if tab.needs_ping():
                logger.debug(f"[{tab.site_key}] Idle — keep-alive")
                tab.ping()

    # ── Shutdown ─────────────────────────────────────────────────────────────

    def shutdown(self, exit_code: int = 0):
        """Saves sessions, closes the browser, and exits the process with exit_code."""
        import os
        logger.info("Shutting down")
        for tab in self._tabs.values():
            tab._save_session()
        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
            if self._playwright:
                self._playwright.stop()
            logger.info("Shutdown complete")
        except Exception as exc:
            logger.warning(f"Clean shutdown failed: {exc} — forcing exit")
        finally:
            os._exit(exit_code)

    # ── Status ───────────────────────────────────────────────────────────────

    def status(self):
        print("\n── Browser status ──────────────────────────────────")
        for key, tab in self._tabs.items():
            idle = int(time.time() - tab.last_activity)
            print(f"  {key:<20} {tab.page.url[:45]}  (idle {idle}s)")
        print("────────────────────────────────────────────────────\n")
