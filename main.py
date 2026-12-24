"""
main.py — the PortalPilot worker
──────────────────────────────────
Starts once, opens one browser tab per configured portal, and keeps them
logged in. Polls the database for pending work, runs it in the portal,
and writes the result back:

  'done'          with the portal's own confirmation text (and, for credits
                  and debits, the balance before and after, verified)
  'needs_review'  with what went wrong, so a person picks up anything
                  ambiguous; the queue keeps moving either way

Alongside the worker it runs the control panel (core/control_panel.py) and
the live-view WebSocket server (core/ws_server.py). Those run in their own
threads and never touch Playwright: the main loop below drains their
queued work on a fast tick, interleaved with job polling.

`python main.py` actually starts a small supervisor that runs the worker as
a child process and restarts it after "Save & restart" in the control
panel, or after a crash.
"""

import os
import secrets
import signal
import sys
import time
from pathlib import Path

# Force UTF-8 output: under a process manager, or with output redirected to
# a file, Python otherwise falls back to the OS's legacy code page on
# Windows and crashes on the first non-ASCII character it prints.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

RESTART_EXIT_CODE   = 3     # the worker exits with this when the control panel asks for a restart
CRASH_RESTART_DELAY = 10    # seconds before the supervisor restarts a worker that died on its own


def _supervise(cmd: list[str] | None = None) -> int:
    """
    Run the worker as a child process and keep it running: start it again
    right away when the control panel asks (Save & restart), or
    CRASH_RESTART_DELAY seconds after it dies on its own. Ctrl+C stops both.
    Never reads .env itself, so each new child reads it fresh. Generates
    one control-panel access token for all its children, so an open panel
    page keeps working across restarts (PANEL_TOKEN in .env overrides it).
    """
    import subprocess

    cmd = cmd or [sys.executable, str(Path(__file__).resolve())]
    env = {**os.environ, "PORTALPILOT_WORKER": "1", "PORTALPILOT_SESSION_TOKEN": secrets.token_urlsafe(24)}
    run = 0
    while True:
        run += 1
        child = subprocess.Popen(cmd, env={**env, "PORTALPILOT_RUN": str(run)})
        try:
            while child.poll() is None:
                time.sleep(0.5)
        except KeyboardInterrupt:
            # Ctrl+C reaches the child too: let it save sessions and close its browser.
            try:
                child.wait(timeout=15)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                child.kill()
            return 0

        if child.returncode == RESTART_EXIT_CODE:
            print("\n↻ Restarting with the saved settings...\n", flush=True)
            continue
        if child.returncode == 0:
            return 0
        print(f"\n✗ Worker stopped unexpectedly (exit code {child.returncode}) — "
              f"restarting in {CRASH_RESTART_DELAY}s. Ctrl+C to stop.\n", flush=True)
        try:
            time.sleep(CRASH_RESTART_DELAY)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__" and os.environ.get("PORTALPILOT_WORKER") != "1":
    sys.exit(_supervise())

from dotenv import load_dotenv
# override=True: this folder's .env is the source of truth (the control
# panel writes it), even if the shell happens to have these set too.
load_dotenv(Path(__file__).parent / ".env", override=True)

import core.live_view as live_view
from config.sites import load_sites
from core.browser import PersistentBrowser, set_headless
from core.control_panel import db_host, listen_host, panel_token, pick_free_port, restart_requested
from core.control_panel import start_server as start_control_panel
from core.jobs_db import (
    LOOKUP_KEEP_MINUTES,
    claim_next_balance_lookup,
    claim_next_job,
    delete_old_balance_lookups,
    init_db,
    mark_done,
    mark_lookup_done,
    mark_lookup_needs_review,
    mark_needs_review,
    reap_stale_jobs,
    record_balance,
)
from core.logger import get_logger
from core.ws_server import start_server as start_live_view

logger = get_logger("main")


def _env_flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


POLL_INTERVAL      = float(os.environ.get("POLL_INTERVAL", 3.0))   # seconds between queue polls
FRAME_TICK         = 0.05   # seconds between live-view queue drains; needs to be fast for a smooth live view
STALE_JOB_TIMEOUT  = int(os.environ.get("STALE_JOB_TIMEOUT", 120))  # seconds in_progress before the watchdog flags a job
STALE_JOB_INTERVAL = 30     # seconds between watchdog checks
# Portals whose normal jobs can take longer than STALE_JOB_TIMEOUT. Every
# step still has its own timeout, so their jobs still always end by themselves.
STALE_JOB_SKIP_SITES = tuple(s.strip() for s in os.environ.get("STALE_JOB_SKIP_SITES", "").split(",") if s.strip())

# Saved per folder in .env (editable from the control panel), so a second
# copy of the worker (own folder, own .env, own database) can run alongside
# this one. If a saved port is taken at startup, the next free one is used.
WS_PORT            = int(os.environ.get("WS_PORT", 8765))
CONTROL_PANEL_PORT = int(os.environ.get("CONTROL_PANEL_PORT", 8766))


def _start_stale_job_watchdog():
    """Database-only background thread (never touches Playwright); see reap_stale_jobs()."""
    import threading

    def _loop():
        while True:
            try:
                n = reap_stale_jobs(STALE_JOB_TIMEOUT, skip_sites=STALE_JOB_SKIP_SITES)
                if n:
                    logger.warning(f"[watchdog] Flagged {n} job(s) stuck in progress > {STALE_JOB_TIMEOUT}s")
            except Exception as exc:
                logger.warning(f"[watchdog] reap_stale_jobs failed (non-fatal): {exc}")
            try:
                n = delete_old_balance_lookups()
                if n:
                    logger.debug(f"[watchdog] Removed {n} finished balance lookup(s) older than {LOOKUP_KEEP_MINUTES} min")
            except Exception as exc:
                logger.warning(f"[watchdog] delete_old_balance_lookups failed (non-fatal): {exc}")
            time.sleep(STALE_JOB_INTERVAL)

    threading.Thread(target=_loop, daemon=True, name="stale_job_watchdog").start()


def _poll_once(browser):
    """
    One poll: a pending balance lookup first (whatever asked for it is
    usually waiting on the answer), then one job. Each result is logged
    BEFORE it is written, so if the write fails the log still shows what
    actually happened in the portal.
    """
    lookup = claim_next_balance_lookup()
    if lookup is not None:
        lid = lookup["id"]
        logger.info(f"[lookup {lid}] Claimed: {lookup['site']} / {lookup['username']}")
        try:
            balance = browser.get_account_balance(lookup["site"], lookup["username"], lookup_id=lid)
        except Exception as exc:
            logger.warning(f"[lookup {lid}] ⚑ needs_review — {exc}")
            mark_lookup_needs_review(lid, str(exc))
        else:
            logger.info(f"[lookup {lid}] ✓ done — balance={balance}")
            mark_lookup_done(lid, balance)

    job = claim_next_job()
    if job is not None:
        logger.info(f"[job {job['id']}] Claimed: {job['site']} {job['action']} {job.get('username') or ''}".rstrip())
        outcome = browser.execute(job)
        before, after = outcome.get("balance_before"), outcome.get("balance_after")

        if outcome["status"] == "done":
            logger.info(f"[job {job['id']}] ✓ done — {outcome.get('result_text', '')!r}")
            mark_done(job["id"], outcome.get("result_text", ""), balance_before=before, balance_after=after)
            if job["action"] == "balance" and "balance" in outcome:
                record_balance(job["site"], outcome["balance"])
        else:
            logger.warning(f"[job {job['id']}] ⚑ needs_review — {outcome.get('error_text', '')!r}")
            mark_needs_review(job["id"], outcome.get("error_text", ""), balance_before=before, balance_after=after)


def main():
    init_db()
    set_headless(_env_flag("HEADLESS"))

    sites = load_sites()
    if not sites:
        logger.warning("No portals yet. Add one with + in the control panel, or run `python setup_demo.py` for the demo.")

    if not panel_token():
        os.environ["PORTALPILOT_SESSION_TOKEN"] = secrets.token_urlsafe(24)  # started without the supervisor

    browser = PersistentBrowser()

    def _shutdown(sig=None, frame=None):
        import threading
        print("\nShutting down...")

        def _force():
            time.sleep(5)
            print("Force exit.")
            os._exit(1)
        threading.Thread(target=_force, daemon=True).start()
        browser.shutdown()

    signal.signal(signal.SIGINT, _shutdown)

    browser.start(sites, ignore_https_errors=_env_flag("IGNORE_HTTPS_ERRORS"))

    ws_port = pick_free_port(WS_PORT)
    cp_port = pick_free_port(CONTROL_PANEL_PORT, avoid={ws_port})
    start_live_view(browser.get_page, port=ws_port)
    start_control_panel(browser, port=cp_port, ws_port=ws_port)
    _start_stale_job_watchdog()

    host = listen_host()
    shown_host = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    panel_url = f"http://{shown_host}:{cp_port}/?token={panel_token()}"

    def _taken_note(used: int, saved: int) -> str:
        return f"  ({saved} was taken)" if used != saved else ""

    print("\n" + "─" * 60)
    print("  PortalPilot worker running")
    print(f"  Portals:   {', '.join(sites.keys()) or 'none yet — add one in the control panel'}")
    print(f"  Database:  {db_host(os.environ.get('DATABASE_URL', 'sqlite:///portalpilot.db'))}")
    print(f"  Polling the job queue every {POLL_INTERVAL:.0f}s")
    print(f"  Control panel: {panel_url}{_taken_note(cp_port, CONTROL_PANEL_PORT)}")
    print(f"  Live view:     ws://{host}:{ws_port}{_taken_note(ws_port, WS_PORT)}")
    print("  Ctrl+C to stop")
    print("─" * 60 + "\n")

    # First start only: after "Save & restart" the open page reconnects by itself.
    if os.environ.get("PORTALPILOT_RUN", "1") == "1" and _env_flag("OPEN_PANEL_ON_START", True):
        try:
            import webbrowser
            webbrowser.open(panel_url)
        except Exception as exc:
            logger.warning(f"Could not open the control panel automatically: {exc}")

    last_poll = 0.0
    while True:
        # Checked between polls, so a restart never cuts a job off half-way.
        if restart_requested.is_set():
            logger.info("Restarting with the saved settings")
            browser.shutdown(exit_code=RESTART_EXIT_CODE)

        # Drain live-view work every tick: this keeps the screencast smooth.
        # A cheap no-op when nobody is watching.
        live_view.process_requests()
        live_view.drain_pending_frames()

        now = time.time()
        if now - last_poll >= POLL_INTERVAL:
            last_poll = now
            browser.ping_idle_tabs()
            # A failing database call (a network blip) must not kill the
            # process: log it and try again on the next poll.
            try:
                _poll_once(browser)
            except Exception as exc:
                logger.warning(f"Poll failed, will retry in {POLL_INTERVAL:.0f}s: {exc}")

        time.sleep(FRAME_TICK)


if __name__ == "__main__":
    main()
