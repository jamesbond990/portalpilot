"""
core/verification.py — human-in-the-loop verification challenges
──────────────────────────────────────────────────────────────────
Some portals show a verification challenge (a picture code) at login. That
challenge is there to confirm a person is present, so PortalPilot never
tries to read it automatically. It hands the challenge to a person instead:

  1. The site module calls ask_person() with the challenge's selector.
  2. A screenshot of just that element is saved to the
     verification_requests table and appears at the top of the control
     panel, with a beep and the portal's name in the tab title.
  3. A person types the answer (or asks for a new picture).
  4. The answer comes back here and the site module types it into the
     portal, exactly as a person at the keyboard would.

While it waits, the running job is kept alive for the stale-job watchdog
and the control panel's Cancel still works. Nobody answering within
WAIT_SECONDS stops that login, and the job ends as needs_review.

Everything else around the login (filling the form, ticking "remember this
device", detecting success, retrying) stays automated, so once a portal
trusts the worker's browser, later logins need no one at all.
"""

import base64
import time
from contextlib import contextmanager
from typing import Callable

from playwright.sync_api import Page

from core.jobs_db import create_verification_request, get_verification_request, update_verification_request
from core.logger import get_logger

logger = get_logger("verification")

WAIT_SECONDS       = 120   # how long to wait for a person to answer
POLL_SECONDS       = 0.5   # how often to look for their answer
KEEP_ALIVE_SECONDS = 30    # how often to tell the watchdog the job is only waiting


# ── Screenshot ────────────────────────────────────────────────────────────────

_PICTURE_LOADED_JS = "el => el.tagName !== 'IMG' || (el.complete && el.naturalWidth > 0)"


def screenshot_element(page: Page, selector: str) -> bytes:
    """
    PNG of just one element. An <img> is in the page before its picture has
    arrived, and a screenshot then is an empty box, so wait until it has
    loaded and been painted.
    """
    el = page.locator(selector)
    el.wait_for(state="visible", timeout=10_000)
    deadline = time.time() + 10
    while not el.evaluate(_PICTURE_LOADED_JS):
        if time.time() > deadline:
            raise RuntimeError("The challenge picture never finished loading")
        time.sleep(0.1)
    time.sleep(0.2)
    return el.screenshot()


# ── One login ────────────────────────────────────────────────────────────────

class _Login:
    def __init__(self, site_key: str, should_stop: Callable[[], bool], while_waiting: Callable[[], None]):
        self.site_key        = site_key
        self.should_stop     = should_stop    # True once Cancel is pressed in the control panel
        self.while_waiting   = while_waiting  # keeps the running job from being flagged as stuck
        self.asked           = 0              # challenges handed to a person in this login
        self.nobody_answered = False


_login: _Login | None = None


@contextmanager
def login_session(site_key: str, should_stop: Callable[[], bool] | None = None, while_waiting: Callable[[], None] | None = None):
    """Wrap one portal login (core/browser.py does this) so ask_person() can honour Cancel and keep the job alive."""
    global _login
    previous, _login = _login, _Login(site_key, should_stop or (lambda: False), while_waiting or (lambda: None))
    try:
        yield
    finally:
        _login = previous


def ask_person(page: Page, selector: str, hint: str | None = None, site_key: str | None = None) -> str:
    """
    Show the challenge at `selector` in the control panel and wait for a
    person to answer. Returns their answer with spaces removed. Raises
    RuntimeError if nobody answers in time or the login is cancelled.
    """
    login = _login or _Login(site_key or "unknown", lambda: False, lambda: None)
    site = login.site_key
    if login.nobody_answered:
        raise RuntimeError(f"Nobody answered the verification challenge within {WAIT_SECONDS}s — login stopped")
    if login.should_stop():
        raise RuntimeError("Login cancelled from the control panel")

    image = screenshot_element(page, selector)
    login.asked += 1
    request_id = create_verification_request(site, base64.b64encode(image).decode(), hint, login.asked, WAIT_SECONDS)
    logger.warning(
        f"[{site}] Verification challenge #{request_id} is waiting for a person in the control panel ({WAIT_SECONDS}s)"
        + (" — the previous answer was not accepted" if login.asked > 1 else "")
    )

    deadline = time.time() + WAIT_SECONDS
    next_keep_alive = 0.0
    while True:
        if login.should_stop():
            update_verification_request(request_id, "cancelled")
            raise RuntimeError("Login cancelled from the control panel")
        if time.time() > deadline:
            update_verification_request(request_id, "expired")
            login.nobody_answered = True
            raise RuntimeError(f"Nobody answered the verification challenge within {WAIT_SECONDS}s — login stopped")
        if time.time() >= next_keep_alive:
            next_keep_alive = time.time() + KEEP_ALIVE_SECONDS
            try:
                login.while_waiting()
            except Exception as exc:
                logger.warning(f"[{site}] Could not mark the job as still running (non-fatal): {exc}")

        try:
            row = get_verification_request(request_id)
        except Exception as exc:  # a database blip: keep waiting
            logger.warning(f"[{site}] Could not read challenge #{request_id} (retrying): {exc}")
            row = None

        if row is not None:
            if row["status"] == "answered":
                answer = "".join((row["answer"] or "").split())
                update_verification_request(request_id, "used")
                logger.info(f"[{site}] Challenge #{request_id} answered by a person")
                return answer
            if row["status"] == "refresh":
                try:
                    page.locator(selector).click(timeout=10_000)  # the portal shows a new picture on click
                    time.sleep(1.0)
                    image = screenshot_element(page, selector)
                    logger.info(f"[{site}] Challenge #{request_id}: new picture")
                except Exception as exc:
                    logger.warning(f"[{site}] Could not get a new picture (keeping the old one): {exc}")
                update_verification_request(request_id, "waiting", image_b64=base64.b64encode(image).decode(), wait_seconds=WAIT_SECONDS)
                deadline = time.time() + WAIT_SECONDS
            elif row["status"] not in ("waiting", "refresh"):
                raise RuntimeError(f"Challenge #{request_id} was closed without an answer ({row['status']})")

        time.sleep(POLL_SECONDS)
