"""
core/ws_server.py — WebSocket server for the live-view feature
──────────────────────────────────────────────────────────────
Runs in its own background thread with its own asyncio event loop,
separate from the main thread where every Playwright/CDP call happens
(see core/live_view.py). This module does ONLY network I/O —
accept connections, read a "watch <site>" request, stream frames out.
It never touches Playwright directly; it goes through
core/live_view.py's thread-safe request_subscribe()/request_unsubscribe()
instead.

Protocol — one site per connection, for the connection's whole lifetime;
to watch a different site, reconnect. Also doubles as the remote-control
channel (see core/live_view.py's apply_input()):
  Client sends first:  {"action": "watch", "site": "<site_key>"}
  Server then sends, repeatedly, as BINARY WebSocket frames (not JSON+
  base64 text — see _send_frames()'s wire-format comment below for the
  exact byte layout): a JSON metadata blob ({"type": "frame", "site":...,
  "url":...}) followed by the raw JPEG bytes.
  Invalid/unknown site -> {"type": "error", "message": "..."} as plain
  JSON TEXT (unaffected by the above), then closes.
  Client may also send, at any time: {"action": "input", "type": "click"/
  "type"/"back"/etc, ...} — fire-and-forget, no response.
"""

import asyncio
import json
import queue
import socket
import threading
from http import HTTPStatus

import websockets

import core.live_view as live_view
from core.logger import get_logger

logger = get_logger("ws_server")

DEFAULT_PORT = 8765


async def _handle_client(websocket, get_page_fn):
    loop = asyncio.get_event_loop()

    # Disable Nagle's algorithm on this connection. TCP batches small
    # writes by default, waiting up to ~40ms hoping to coalesce them —
    # exactly the wrong behavior for a stream of small, latency-sensitive
    # messages (input events, individual frames). Every message here is
    # already a deliberate, complete unit, so there's nothing to gain by
    # waiting to batch.
    try:
        sock = websocket.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception as exc:
        logger.warning(f"Could not set TCP_NODELAY: {exc}")

    try:
        raw = await websocket.recv()
    except websockets.exceptions.ConnectionClosed:
        return

    try:
        msg = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        await websocket.close(code=1008, reason="Expected a JSON watch request")
        return

    if msg.get("action") != "watch" or not msg.get("site"):
        await websocket.close(code=1008, reason='Expected {"action": "watch", "site": "..."}')
        return

    site_key = msg["site"]
    page = get_page_fn(site_key)
    if page is None:
        await websocket.send(json.dumps({"type": "error", "message": f"Unknown or inactive site: {site_key}"}))
        await websocket.close(code=1008, reason="Unknown site")
        return

    out_queue = await loop.run_in_executor(None, live_view.request_subscribe, site_key, page)
    logger.info(f"Client watching '{site_key}'")

    async def _send_frames():
        while True:
            try:
                # Blocking get with a timeout, run off the event loop
                # thread so it doesn't stall other clients' connections.
                item = await loop.run_in_executor(None, out_queue.get, True, 1.0)
            except queue.Empty:
                continue  # no frame yet — loop again, also lets us notice disconnects promptly

            try:
                # Sent as a binary frame, not JSON+base64 text — base64
                # alone inflates the image ~33%, on top of re-encoding cost
                # on both ends. Wire format: 4-byte big-endian length of a
                # UTF-8 JSON metadata blob, then that JSON, then the raw
                # JPEG bytes. Metadata carries everything but the image
                # itself (site, url) — error messages are unaffected, still
                # plain JSON text.
                meta = json.dumps({"type": "frame", "site": site_key, "url": item["url"]}).encode("utf-8")
                payload = len(meta).to_bytes(4, "big") + meta + item["data"]
                await websocket.send(payload)
            except websockets.exceptions.ConnectionClosed:
                return

    async def _receive_input():
        # Same connection doubles as the remote-control channel: any
        # message after the initial watch handshake that looks like
        # {"action": "input", ...} gets applied to the worker's real tab.
        # request_input() is fire-and-forget (just a queue.put, thread-safe
        # and instant) — called directly, no executor hop, so a burst of
        # messages (e.g. mousemove during a hover) drains immediately
        # instead of each one blocking the next message from being read.
        async for raw_msg in websocket:
            try:
                event = json.loads(raw_msg)
            except (json.JSONDecodeError, TypeError):
                continue
            if event.get("action") != "input":
                continue
            live_view.request_input(site_key, page, event)

    try:
        tasks = [asyncio.ensure_future(_send_frames()), asyncio.ensure_future(_receive_input())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await loop.run_in_executor(None, live_view.request_unsubscribe, site_key, out_queue)
        logger.info(f"Client stopped watching '{site_key}'")


def start_server(get_page_fn, port: int = DEFAULT_PORT) -> threading.Thread:
    """
    Start the WebSocket server in a background thread with its own asyncio
    event loop. Returns immediately; call once at startup.

    get_page_fn: callable(site_key) -> Page | None, see
    core.browser.PersistentBrowser.get_page.
    """
    from core.control_panel import listen_host, token_ok

    host = listen_host()

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _handler(websocket):
            await _handle_client(websocket, get_page_fn)

        async def _process_request(connection, request):
            # The live view shows portal screens and accepts clicks and keys,
            # so it needs the control panel's access token: the panel's
            # cookie (browsers send it with the handshake) or ?token=.
            query = request.path.partition("?")[2]
            if not token_ok(request.headers.get("Cookie"), query, request.headers.get("X-PortalPilot-Token")):
                logger.warning("Live view: refused a connection without a valid access token")
                return connection.respond(HTTPStatus.UNAUTHORIZED, "Missing or wrong access token\n")
            return None

        async def _main():
            async with websockets.serve(_handler, host, port, process_request=_process_request):
                logger.info(f"Live-view WebSocket server listening on ws://{host}:{port}")
                await asyncio.Future()  # run forever

        try:
            loop.run_until_complete(_main())
        except OSError as exc:
            logger.error(f"Live view could NOT start on port {port} ({exc}) — another copy probably owns it; set WS_PORT in this folder's .env")

    thread = threading.Thread(target=_run, daemon=True, name="ws_server")
    thread.start()
    return thread
