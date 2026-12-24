"""
sites/demo_portal.py — automation for the bundled demo partner portal
───────────────────────────────────────────────────────────────────────
A complete example of a site module: everything PortalPilot needs to run
jobs against one portal. To automate another portal, copy this file,
change the selectors and flows, and add a row for it to site_credentials.

The interface core/browser.py expects from a site module:

  login_url(base) / dashboard_url(base)    or LOGIN_URL / DASHBOARD_URL constants
  fill_login_fields(page, username, password)
  login(page, url, username, password) -> bool
  create_account(page, username, password) -> str     the portal's own confirmation text
  credit(page, username, amount) -> str
  debit(page, username, amount) -> str
  reset_password(page, username, password) -> str
  get_balance(page) -> float                           the operator's own balance
  get_account_balance(page, username) -> float         optional: balance lookups + verification

Optional: is_logged_in(page), after_login(page), post_action(page),
VERIFY_BALANCE_CHANGES, SKIP_DASHBOARD_RELOAD, FRESH_TAB_LOGIN.

Every action raises on anything unexpected (a missing element, an error
dialog, no exact match). The engine turns that into needs_review with the
message, so a person looks at it instead of the worker guessing.
"""

import re
from urllib.parse import urljoin

from playwright.sync_api import FrameLocator, Page, TimeoutError as PlaywrightTimeout

from core.logger import get_logger
from core.verification import ask_person

logger = get_logger("demo_portal")

TIMEOUT = 15_000
VERIFY_BALANCE_CHANGES = True   # read the balance before and after every credit/debit

_NUMBER = re.compile(r"-?[\d,]+(?:\.\d+)?")


def login_url(base: str) -> str:
    return urljoin(base.rstrip("/") + "/", "login")


def dashboard_url(base: str) -> str:
    return urljoin(base.rstrip("/") + "/", "console")


def _base(page: Page) -> str:
    """Scheme and host of the portal this tab is on."""
    url = page.url
    return url[: url.index("/", url.index("//") + 2)] if "//" in url else url


def _parse_amount(text: str) -> float:
    match = _NUMBER.search(text or "")
    if not match:
        raise ValueError(f"No amount found in {text!r}")
    return float(match.group().replace(",", ""))


# ── Login ────────────────────────────────────────────────────────────────────

def is_logged_in(page: Page) -> bool | None:
    """
    The session can expire while the console page stays on screen: then only
    the work area (the iframe) has been sent to the sign-in page. Check both.
    None means "can't tell", and the engine falls back to the address check.
    """
    try:
        if page.locator("#login-form").count() > 0:
            return False
        frame = page.frame(name="main")
        if frame is not None and "/login" in frame.url:
            return False
    except Exception:
        return None
    return None


def fill_login_fields(page: Page, admin_username: str, admin_password: str) -> None:
    """Only the username and password: used by login() and by the control panel's Autofill."""
    page.locator("#username").fill(admin_username)
    page.locator("#password").fill(admin_password)


def login(page: Page, site_url: str, admin_username: str, admin_password: str) -> bool:
    """
    Sign in. The verification code goes to a person through the control
    panel (core/verification.py); everything else is automatic. Ticking
    "trust this browser" means later sign-ins, e.g. after the session
    expires overnight, need no one.
    """
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        logger.info(f"Login attempt {attempt}/{max_attempts}")
        page.goto(login_url(site_url), timeout=TIMEOUT)
        page.locator("#login-form").wait_for(state="visible", timeout=TIMEOUT)

        fill_login_fields(page, admin_username, admin_password)
        if page.locator("#challenge-img").count() > 0:
            code = ask_person(page, "#challenge-img", hint="5 letters or digits")
            page.locator("#challenge").fill(code)
        page.locator("#remember").check()
        page.locator("#sign-in").click()

        try:
            page.wait_for_url("**/console", timeout=10_000)
            logger.info("Login successful")
            return True
        except PlaywrightTimeout:
            error = page.locator(".alert-error")
            reason = error.inner_text().strip() if error.count() else "no message"
            logger.warning(f"Login attempt {attempt} was refused: {reason}")
            if "password" in reason.lower():
                return False  # a wrong password won't get better by retrying

    logger.error("All login attempts failed")
    return False


# ── Navigation helpers ───────────────────────────────────────────────────────

def _work_area(page: Page) -> FrameLocator:
    """The console's iframe, where every account page lives."""
    return page.frame_locator("#main-frame")


def _open_accounts(page: Page, query: str = "") -> FrameLocator:
    """
    Open the console fresh (whatever a previous job left on screen) and
    search the accounts list. Waits for the work area to actually load the
    new results: the old table stays on screen while the search runs, so
    waiting for "a table" would read stale rows.
    """
    page.goto(dashboard_url(_base(page)), timeout=TIMEOUT)
    if "/login" in page.url:
        raise RuntimeError("The portal ended the session before the job started; nothing was changed")
    frame = _work_area(page)
    search = frame.locator("#search")
    search.wait_for(state="visible", timeout=TIMEOUT)
    if query:
        search.fill(query)
        with page.frame(name="main").expect_navigation(timeout=TIMEOUT):
            frame.locator("#search-button").click()
    frame.locator("#accounts-table").wait_for(state="visible", timeout=TIMEOUT)
    return frame


def _find_row(frame: FrameLocator, username: str):
    """
    The row whose Username cell is EXACTLY this username (capitals ignored).
    A search is a substring match, so "alice" also lists "alice_m": picking
    the first row, or matching on row text, would act on the wrong account.
    """
    rows = frame.locator("tr.account-row")
    matches = [
        rows.nth(i) for i in range(rows.count())
        if rows.nth(i).locator("td.username").inner_text().strip().lower() == username.strip().lower()
    ]
    if not matches:
        raise ValueError(f"No account named exactly '{username}'")
    if len(matches) > 1:
        raise ValueError(f"{len(matches)} accounts are named '{username}' — not guessing which one")
    return matches[0]


def _read_result(frame: FrameLocator) -> str:
    """
    Read the portal's result dialog and dismiss it. Returns its message on
    success; raises with the portal's own words when it reports an error.
    """
    modal = frame.locator("#notice-modal")
    modal.wait_for(state="visible", timeout=TIMEOUT)
    message = modal.locator(".modal-message").inner_text().strip()
    is_error = "error" in (modal.get_attribute("class") or "")
    frame.locator("#notice-ok").click()
    if is_error:
        raise RuntimeError(f"Portal refused: {message}")
    return message


# ── Actions ──────────────────────────────────────────────────────────────────

def create_account(page: Page, customer_username: str, customer_password: str) -> str:
    frame = _open_accounts(page)
    frame.locator("#new-account").click()
    frame.locator("#new-username").fill(customer_username)
    frame.locator("#new-name").fill(customer_username)
    frame.locator("#new-password").fill(customer_password)
    frame.locator("#create-button").click()
    return _read_result(frame)


def _adjust(page: Page, customer_username: str, amount, direction: str) -> str:
    frame = _open_accounts(page, customer_username)
    _find_row(frame, customer_username).get_by_role("link", name="Adjust credit").click()
    frame.locator("#amount").fill(f"{float(amount):.2f}")
    frame.locator("#add-credit" if direction == "add" else "#deduct-credit").click()

    # The portal asks for confirmation in its own dialog. Check it names the
    # right account and amount before confirming: never confirm blind.
    message = frame.locator("#confirm-message")
    message.wait_for(state="visible", timeout=TIMEOUT)
    text = message.inner_text()
    if customer_username.lower() not in text.lower() or f"{float(amount):.2f}" not in text:
        frame.locator("#confirm-no").click()
        raise RuntimeError(f"Confirmation dialog didn't match the job, cancelled: {text!r}")
    frame.locator("#confirm-yes").click()
    return _read_result(frame)


def credit(page: Page, customer_username: str, amount) -> str:
    return _adjust(page, customer_username, amount, "add")


def debit(page: Page, customer_username: str, amount) -> str:
    return _adjust(page, customer_username, amount, "deduct")


def reset_password(page: Page, customer_username: str, new_password: str) -> str:
    frame = _open_accounts(page, customer_username)
    _find_row(frame, customer_username).get_by_role("link", name="Reset password").click()
    frame.locator("#new-pass").fill(new_password)
    frame.locator("#confirm-pass").fill(new_password)

    # This page asks with the browser's own confirm() box, not an HTML dialog.
    # Playwright dismisses those by default, so accept this one explicitly,
    # and only if it is about the right account.
    seen = {}

    def _on_dialog(dialog):
        seen["text"] = dialog.message
        if customer_username.lower() in dialog.message.lower():
            dialog.accept()
        else:
            dialog.dismiss()

    page.once("dialog", _on_dialog)
    frame.locator("#reset-button").click()
    if "text" in seen and customer_username.lower() not in seen["text"].lower():
        raise RuntimeError(f"Unexpected confirmation, dismissed: {seen['text']!r}")
    return _read_result(frame)


def get_balance(page: Page) -> float:
    """The operator's own credit pool, from the console's header."""
    page.goto(dashboard_url(_base(page)), timeout=TIMEOUT)
    return _parse_amount(page.locator("#operator-balance").inner_text(timeout=TIMEOUT))


def get_account_balance(page: Page, customer_username: str) -> float:
    """One account's balance, read from its row in the accounts list (exact username match)."""
    frame = _open_accounts(page, customer_username)
    return _parse_amount(_find_row(frame, customer_username).locator("td.balance").inner_text())
