"""
core/live_view.py — CDP screencast management for the live-view feature
─────────────────────────────────────────────────────────────────────────
Lets a viewer (the control panel, via core/ws_server.py) watch
a specific site's live browser tab. Uses Chrome DevTools Protocol (CDP)
screencast — NOT a virtual desktop / VNC — so it stays scoped to exactly
one tab's rendered content, with no extra infrastructure on the server.

THREADING RULE (same one core/browser.py already documents): Playwright's
sync API is not thread-safe — every actual Playwright/CDP call must
happen on the main thread. This module is split accordingly:

  - subscribe()/unsubscribe() touch Playwright/CDP directly. They must
    only ever be called from the main thread.
  - request_subscribe()/request_unsubscribe() are the thread-safe way
    for ANY other thread (namely core/ws_server.py's WebSocket thread)
    to ask for that work to happen — they hand a request to a queue and
    block (via a Future) until the main thread has actually done it.
  - process_requests() and drain_pending_frames() must be called
    frequently from the main thread's own loop (main.py) — that's what
    actually performs the subscribe/unsubscribe work and keeps frames
    flowing.

The CDP screencast frame handler itself runs on Playwright's internal
dispatcher thread (not guaranteed to be the main thread) — so it does
the absolute minimum: push raw frame data onto a queue and return.
Acknowledging frames (required by CDP to keep the stream flowing) always
happens later, back on the main thread, inside drain_pending_frames().
"""

import base64
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field

from core.logger import get_logger

logger = get_logger("live_view")


@dataclass
class _WatchState:
    cdp_session: object                          # playwright.sync_api.CDPSession
    page: object = None                          # playwright.sync_api.Page — for reading .url (main thread only)
    screencasting: bool = False
    subscribers: list = field(default_factory=list)                # list[queue.Queue[dict]] — one per viewer
    pending_frames: "queue.Queue" = field(default_factory=queue.Queue)  # raw CDP event params awaiting ack
    last_frame: "bytes | None" = None             # most recent raw jpeg bytes sent, for instant replay to new viewers
    last_frame_url: "str | None" = None           # page.url as of last_frame, for an address-bar-style display


_lock = threading.Lock()
_watches: dict[str, _WatchState] = {}
_requests: "queue.Queue" = queue.Queue()   # (kind, site_key, arg, Future)


# ── Main-thread-only: actual Playwright/CDP calls ───────────────────────────

def subscribe(site_key: str, page) -> "queue.Queue":
    """
    Register a new viewer for site_key. MAIN THREAD ONLY. Creates the CDP
    session and starts the screencast on the first viewer; later viewers
    just get their own output queue added to the fan-out list.
    """
    with _lock:
        state = _watches.get(site_key)
        if state is not None and state.page is not page:
            # The site's tab was replaced (Cancel reopens it; some portals log in
            # on a fresh tab): the old screencast belongs to a closed tab,
            # so start over on the new one. Viewers of the old tab stop
            # getting frames and pick up the new tab when they reconnect.
            try:
                state.cdp_session.detach()
            except Exception:
                pass
            _watches.pop(site_key, None)
            state = None
            logger.info(f"[{site_key}] Tab was replaced — new screencast for the new tab")
        if state is None:
            cdp = page.context.new_cdp_session(page)
            state = _WatchState(cdp_session=cdp, page=page)
            _watches[site_key] = state

            def _on_frame(params, _site_key=site_key):
                # Runs on Playwright's internal dispatcher thread.
                # Enqueue only — no Playwright/CDP calls here.
                _watches[_site_key].pending_frames.put(params)

            cdp.on("Page.screencastFrame", _on_frame)
            cdp.send("Page.enable", {})  # required — CDP domains don't dispatch events until enabled
        else:
            state.page = page  # same Page every time in practice; keep it fresh defensively

        out_queue: "queue.Queue" = queue.Queue(maxsize=5)  # small: live view, drop stale frames rather than buffer them
        if state.last_frame is None:
            # Nothing streamed yet: an idle page sends no screencast frames
            # until something repaints, so start the viewer off with a
            # snapshot instead of a blank screen.
            try:
                state.last_frame = page.screenshot(type="jpeg", quality=70)
                state.last_frame_url = page.url
            except Exception as exc:
                logger.debug(f"[{site_key}] No initial snapshot: {exc}")
        if state.last_frame is not None:
            # Seed the new viewer with the most recent frame (and URL)
            # immediately — otherwise they see nothing until the tab's next
            # repaint, which on an idle page can be an arbitrarily long wait.
            out_queue.put_nowait({"data": state.last_frame, "url": state.last_frame_url})
        state.subscribers.append(out_queue)

        if not state.screencasting:
            state.cdp_session.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": 70,
                "maxWidth": 1280,
                "maxHeight": 800,
                "everyNthFrame": 1,
            })
            state.screencasting = True
            logger.info(f"[{site_key}] Screencast started")

        logger.info(f"[{site_key}] Viewer subscribed ({len(state.subscribers)} total)")
        return out_queue


def unsubscribe(site_key: str, out_queue: "queue.Queue") -> None:
    """Remove one viewer. MAIN THREAD ONLY. Stops the screencast once nobody's left."""
    with _lock:
        state = _watches.get(site_key)
        if state is None:
            return
        if out_queue in state.subscribers:
            state.subscribers.remove(out_queue)

        if not state.subscribers and state.screencasting:
            try:
                state.cdp_session.send("Page.stopScreencast", {})
            except Exception as exc:
                logger.warning(f"[{site_key}] Could not stop screencast cleanly: {exc}")
            state.screencasting = False
            logger.info(f"[{site_key}] Screencast stopped (no viewers left)")


_VALID_BUTTONS = {"left", "right", "middle"}

_SIZE_CACHE_TTL = 2.0  # seconds — window size essentially never changes mid-session
_size_cache: dict[int, tuple[float, dict]] = {}  # id(page) -> (cached_at, {"width":.., "height":..})


def _get_page_size(page) -> dict:
    """
    Cached window size lookup. Every mouse input event used to pay for a
    fresh page.evaluate() round-trip (a real JS call into the browser) —
    fine for one click, but deadly for a stream of mousemove events during
    a hover, where each one serialized behind the last. The size can't
    reasonably change within a couple of seconds, so cache it.
    """
    key = id(page)
    cached = _size_cache.get(key)
    now = time.time()
    if cached is not None and (now - cached[0]) < _SIZE_CACHE_TTL:
        return cached[1]
    size = page.evaluate("() => ({width: window.innerWidth, height: window.innerHeight})")
    _size_cache[key] = (now, size)
    return size


def apply_input(page, event: dict) -> None:
    """
    Dispatch one remote-control input event. MAIN THREAD ONLY.

    Mouse events carry x_frac/y_frac (0.0-1.0, fraction of the viewer's
    displayed frame) instead of raw pixels — the viewer doesn't know
    the worker's real window size (a screen-dependent size,
    not a fixed viewport), so it never guesses raw coordinates itself.
    Resolved here against the tab's actual current size.
    """
    kind = event.get("type")

    if kind in ("mousemove", "mousedown", "mouseup", "click", "dblclick", "wheel"):
        size = _get_page_size(page)
        x = float(event.get("x_frac", 0)) * size["width"]
        y = float(event.get("y_frac", 0)) * size["height"]
        button = event.get("button", "left")
        if button not in _VALID_BUTTONS:
            button = "left"

        if kind == "mousemove":
            page.mouse.move(x, y)
        elif kind == "mousedown":
            page.mouse.move(x, y)
            page.mouse.down(button=button)
        elif kind == "mouseup":
            page.mouse.up(button=button)
        elif kind == "click":
            page.mouse.click(x, y, button=button)
        elif kind == "dblclick":
            page.mouse.dblclick(x, y, button=button)
        elif kind == "wheel":
            page.mouse.move(x, y)
            page.mouse.wheel(float(event.get("delta_x", 0)), float(event.get("delta_y", 0)))

    elif kind == "type" and event.get("text"):
        page.keyboard.type(event["text"])
    elif kind == "press" and event.get("key"):
        page.keyboard.press(event["key"])
    elif kind == "keydown" and event.get("key"):
        page.keyboard.down(event["key"])
    elif kind == "keyup" and event.get("key"):
        page.keyboard.up(event["key"])
    elif kind == "back":
        page.go_back()
    elif kind == "forward":
        page.go_forward()
    elif kind == "reload":
        page.reload()
    else:
        logger.warning(f"Ignored malformed input event: {event}")


def drain_pending_frames() -> None:
    """
    Call frequently from the main thread's own loop. Acknowledges every
    CDP frame received since the last call (required to keep frames
    flowing) and fans each one out to all current subscribers for that
    site.
    """
    with _lock:
        items = list(_watches.items())

    for site_key, state in items:
        while True:
            try:
                params = state.pending_frames.get_nowait()
            except queue.Empty:
                break

            try:
                state.cdp_session.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
            except Exception as exc:
                logger.warning(f"[{site_key}] Could not ack screencast frame: {exc}")
                continue

            try:
                current_url = state.page.url
            except Exception:
                current_url = state.last_frame_url  # page briefly unavailable — keep the last known URL

            # CDP hands us the JPEG already base64-encoded (that's the CDP
            # wire format, not our choice) — decode it back to raw bytes
            # once, here, so it can go out as a binary WebSocket frame
            # instead of ~33% bigger text. Decoding once and reusing the
            # same bytes for every subscriber beats every viewer paying
            # for their own decode.
            raw_jpeg = base64.b64decode(params["data"])
            item = {"data": raw_jpeg, "url": current_url}

            with _lock:
                state.last_frame = raw_jpeg
                state.last_frame_url = current_url
                subscribers = list(state.subscribers)
            for q in subscribers:
                try:
                    q.put_nowait(item)
                except queue.Full:
                    # Live view, not a recording — drop the stale frame
                    # rather than block or build up a backlog.
                    try:
                        q.get_nowait()
                        q.put_nowait(item)
                    except queue.Empty:
                        pass


# ── Any-thread-safe: request the main thread do the above ──────────────────

def request_subscribe(site_key: str, page) -> "queue.Queue":
    """Callable from any thread. Blocks until the main thread has actually subscribed."""
    future: "Future" = Future()
    _requests.put(("subscribe", site_key, page, future))
    return future.result(timeout=10)


def request_unsubscribe(site_key: str, out_queue: "queue.Queue") -> None:
    """Callable from any thread. Blocks until the main thread has actually unsubscribed."""
    future: "Future" = Future()
    _requests.put(("unsubscribe", site_key, out_queue, future))
    future.result(timeout=10)


def request_call(fn, *args, **kwargs):
    """
    Callable from any thread. Blocks until the main thread has actually
    run fn(*args, **kwargs), then returns its result (or re-raises
    whatever it raised). Generic escape hatch for "run this one
    Playwright-touching thing on the main thread" — e.g. a local control
    panel's HTTP handler thread triggering PersistentBrowser.autofill_login()
    — without needing a new specific request "kind" added here for every
    future case like this.
    """
    future: "Future" = Future()
    _requests.put(("call", None, (fn, args, kwargs), future))
    return future.result(timeout=30)


def request_call_nowait(fn, *args, **kwargs) -> None:
    """
    Callable from any thread. Queues fn(*args, **kwargs) for the main
    thread and returns at once — for work that can take minutes, like a
    full site login (longer than request_call()'s 30s wait). fn reports
    its own outcome; an exception it raises is only logged.
    """
    _requests.put(("call", None, (fn, args, kwargs), None))


def request_input(site_key: str, page, event: dict) -> None:
    """
    Callable from any thread. Fire-and-forget — unlike subscribe/unsubscribe,
    input events have no result the caller needs, so this does NOT block
    waiting for the main thread. That matters a lot in practice: the
    WebSocket receive loop reads one message at a time, and used to await
    each input's full round-trip (main-thread tick + apply) before reading
    the next — so a burst of mousemove events during a hover would each
    serialize in turn, and a click sent right after would get stuck behind
    all of them. Just queuing and returning immediately lets the receive
    loop drain a whole backlog instantly, so the main thread sees (and
    applies) the actual click almost as soon as it arrives instead of
    however long after a pile of stale mousemoves.
    """
    _requests.put(("input", site_key, (page, event), None))


def process_requests() -> None:
    """Call frequently from the main thread's own loop, alongside drain_pending_frames()."""
    while True:
        try:
            kind, site_key, arg, future = _requests.get_nowait()
        except queue.Empty:
            break

        try:
            if kind == "subscribe":
                future.set_result(subscribe(site_key, arg))
            elif kind == "unsubscribe":
                unsubscribe(site_key, arg)
                future.set_result(None)
            elif kind == "input":
                page, event = arg
                apply_input(page, event)
            elif kind == "call":
                fn, call_args, call_kwargs = arg
                result = fn(*call_args, **call_kwargs)
                if future is not None:
                    future.set_result(result)
        except Exception as exc:
            if future is not None:
                future.set_exception(exc)
            else:
                logger.warning(f"[{site_key}] Fire-and-forget {kind} failed: {exc}")
