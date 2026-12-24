"""
core/control_panel.py — the operator's control panel
──────────────────────────────────────────────────────
A small HTTP server (standard library only) that main.py starts alongside
the live-view WebSocket server. From one page a person can:

  • answer a portal's verification challenge when one is waiting
  • watch any portal's tab live, and click and type into it
  • see each portal's login state, log one in, or cancel what it is doing
  • queue jobs and see their results (including verified balance changes)
  • edit portal logins, switch manual login mode, enable/disable portals
  • change this copy's database and ports (Save & restart)

Security: the panel shows live portal screens and stores portal passwords,
so it listens on 127.0.0.1 by default and every request needs the access
token (PANEL_TOKEN in .env, or a random one per start). Opening the link
printed in the terminal (…/?token=…) sets an HttpOnly, SameSite=Strict
cookie; the live-view WebSocket checks the same cookie.

Threading: anything that touches Playwright is handed to the main thread
through core.live_view.request_call(); this server's own threads only make
database calls and read lock-protected state.
"""

import hashlib
import hmac
import json
import os
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlalchemy import desc, select

import core.live_view as live_view
from config.sites import create_site, delete_site, list_all_sites, module_info, suggest_site_key, update_site_credentials
from core.browser import ACTIONS
from core.jobs_db import (
    answer_verification_request, engine, get_login_statuses, jobs, open_verification_requests,
    request_verification_refresh, set_login_status,
)
from core.logger import get_logger

logger = get_logger("control_panel")

DEFAULT_PORT = 8766
DEFAULT_WS_PORT = 8765
ENV_PATH = Path(__file__).parent.parent / ".env"
PANEL_DIR = Path(__file__).parent / "panel"   # the page itself: index.html, panel.css, panel.js, fonts/
_STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png"}
TOKEN_COOKIE = "portalpilot_token"

# Set by "Save & restart". main.py's loop checks it, shuts the worker down
# cleanly, and exits with a code its supervisor treats as "start me again".
restart_requested = threading.Event()

# Different on every run: lets the page tell a restarted worker apart from
# the old one that is still answering on the same port while it shuts down.
BOOT_ID = f"{os.getpid()}-{int(time.time())}"


# ── Access token ─────────────────────────────────────────────────────────────

def panel_token() -> str:
    """PANEL_TOKEN from .env, else the per-start token main.py's supervisor generated."""
    return os.environ.get("PANEL_TOKEN") or os.environ.get("PORTALPILOT_SESSION_TOKEN", "")


def token_ok(cookie_header: str | None, query: str = "", header_token: str | None = None) -> bool:
    """True if the request carries the access token in the cookie, the X-PortalPilot-Token header or ?token=."""
    expected = panel_token()
    if not expected:
        return False
    candidates = [header_token or ""]
    if cookie_header:
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            pass
        if TOKEN_COOKIE in cookie:
            candidates.append(cookie[TOKEN_COOKIE].value)
    candidates += parse_qs(query).get("token", [])
    return any(c and hmac.compare_digest(c, expected) for c in candidates)


def listen_host() -> str:
    return os.environ.get("PANEL_HOST", "127.0.0.1")


# ── Instance settings (.env in THIS folder) ─────────────────────────────────
# The database URL and ports live in this folder's .env, not the database:
# the URL is needed to reach the database at all, and the ports belong to
# this copy of the worker (a second copy in another folder has its own).

_ENV_KEYS = ("DATABASE_URL", "WS_PORT", "CONTROL_PANEL_PORT")


def _read_env() -> dict:
    """Read straight from disk (what the NEXT start will use), not os.environ."""
    values = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key in _ENV_KEYS:
                values[key] = value
    return values


def _write_env(updates: dict) -> None:
    """Replace or add the given KEY=value lines, leaving every other line untouched."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    remaining = dict(updates)
    for i, line in enumerate(lines):
        key = line.strip().partition("=")[0]
        if key in remaining:
            lines[i] = f"{key}={remaining.pop(key)}"
    lines += [f"{k}={v}" for k, v in remaining.items()]
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def port_is_free(port: int) -> bool:
    """
    True if nothing is listening on `port`. On Linux SO_REUSEADDR is set so a
    port from a just-restarted copy (still in TIME_WAIT) counts as free; on
    Windows it's left off, because there it would succeed over a live listener.
    """
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((listen_host(), port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def pick_free_port(preferred: int, avoid: set[int] = frozenset()) -> int:
    """`preferred` if free, else the next free port above it."""
    for port in range(preferred, preferred + 100):
        if port not in avoid and port_is_free(port):
            return port
    raise RuntimeError(f"No free port found in {preferred}-{preferred + 99}")


def _check_database_url(url: str) -> str | None:
    """
    None if `url` connects and has at least one active portal, else a short
    reason. Checked before saving: a worker that can't reach its database
    stops before its control panel starts, leaving no panel to fix it from.
    """
    from sqlalchemy import create_engine, func
    from core.jobs_db import site_credentials
    connect_args = {"connect_timeout": 8} if url.startswith("postgres") else {}
    try:
        test_engine = create_engine(url, connect_args=connect_args)
    except Exception as exc:
        return f"Not a valid database URL: {str(exc).splitlines()[0]}"
    try:
        with test_engine.connect() as conn:
            active = conn.execute(
                select(func.count()).select_from(site_credentials).where(site_credentials.c.is_active.is_(True))
            ).scalar()
        if not active:
            return "Connected, but this database has no active portals in site_credentials — the worker would stop on startup."
        return None
    except Exception as exc:
        if "site_credentials" in str(exc):
            return "This database has no PortalPilot tables yet. Run `python setup_demo.py` with it, or add your portals first."
        return f"Could not use this database: {str(exc).splitlines()[0]}"
    finally:
        test_engine.dispose()


def db_host(url: str) -> str:
    """
    host:port/database of a database URL for display: never the password,
    and never raises. Parsed with SQLAlchemy's own parser, which handles
    '#', '?' or '/' inside a password correctly.
    """
    from sqlalchemy.engine import make_url
    if not url:
        return "not set"
    try:
        parsed = make_url(url)
        return f"{parsed.host}:{parsed.port}/{parsed.database}" if parsed.host else f"{parsed.drivername}:{parsed.database}"
    except Exception:
        return "(unreadable database URL)"


# ── Jobs ─────────────────────────────────────────────────────────────────────

def _recent_jobs(limit: int = 25) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(select(jobs).order_by(desc(jobs.c.id)).limit(limit)).fetchall()
    out = []
    for r in rows:
        item = dict(r._mapping)
        item.pop("password", None)  # never sent to the page
        for key in ("amount", "balance_before", "balance_after"):
            if item[key] is not None:
                item[key] = float(item[key])
        for key in ("created_at", "updated_at"):
            if item[key] is not None:
                item[key] = item[key].isoformat(timespec="seconds") + "Z"
        out.append(item)
    return out


def _queue_job(body: dict) -> int:
    site = str(body.get("site", "")).strip()
    action = str(body.get("action", "")).strip().lower()
    username = str(body.get("username", "")).strip() or None
    if not site:
        raise ValueError("Pick a portal")
    if action not in ACTIONS:
        raise ValueError(f"Action must be one of: {', '.join(ACTIONS)}")
    values = {"site": site, "action": action, "username": username, "status": "pending"}
    if action in ("credit", "debit"):
        try:
            values["amount"] = round(float(body.get("amount")), 2)
        except (TypeError, ValueError):
            raise ValueError("Enter an amount") from None
    if action in ("create", "reset"):
        values["password"] = str(body.get("password", ""))
        if not values["password"]:
            raise ValueError("Enter a password")
    if action != "balance" and not username:
        raise ValueError("Enter a username")
    with engine.begin() as conn:
        return conn.execute(jobs.insert().values(**values)).inserted_primary_key[0]


# ── HTTP handler ─────────────────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    browser = None              # set by start_server()
    ws_port = DEFAULT_WS_PORT   # ports this copy is actually running on,
    cp_port = DEFAULT_PORT      # set by start_server()

    def log_message(self, fmt, *args):
        logger.debug(f"{self.address_string()} - {fmt % args}")

    # ── Responses ──
    def _send(self, status: int, body: bytes, content_type: str, extra_headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj, cors: bool = False) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json",
                   {"Access-Control-Allow-Origin": "*"} if cors else None)

    def _send_html(self, status: int, body: str, extra_headers: dict | None = None) -> None:
        self._send(status, body.encode("utf-8"), "text/html; charset=utf-8", extra_headers)

    def _send_static(self, rel: str) -> None:
        """Serve a file from core/panel/, refusing anything outside it."""
        target = (PANEL_DIR / rel).resolve()
        kind = _STATIC_TYPES.get(target.suffix)
        if not kind or not target.is_relative_to(PANEL_DIR.resolve()) or not target.is_file():
            self._send_json(404, {"error": "not found"})
            return
        self._send(200, target.read_bytes(), kind)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            return {}

    # ── Auth ──
    def _authorized(self) -> bool:
        url = urlparse(self.path)
        return token_ok(self.headers.get("Cookie"), url.query, self.headers.get("X-PortalPilot-Token"))

    def _deny(self) -> None:
        if urlparse(self.path).path.startswith("/api/"):
            self._send_json(401, {"error": "Missing or wrong access token"})
        else:
            self._send_html(401, _LOCKED_HTML)

    # ── Instance settings ──
    def _instance_settings(self) -> dict:
        saved = _read_env()
        return {
            "database_url": saved.get("DATABASE_URL", ""),
            "ws_port": int(saved.get("WS_PORT", DEFAULT_WS_PORT)),
            "control_panel_port": int(saved.get("CONTROL_PANEL_PORT", DEFAULT_PORT)),
            "running": {
                "database": db_host(os.environ.get("DATABASE_URL", "")),
                "ws_port": self.ws_port,
                "control_panel_port": self.cp_port,
            },
            "boot_id": BOOT_ID,
        }

    def _save_instance_settings(self, body: dict) -> dict:
        """Validate everything first; write .env and ask for a restart only if all of it is OK."""
        database_url = str(body.get("database_url", "")).strip()
        try:
            ws_port = int(body.get("ws_port"))
            cp_port = int(body.get("control_panel_port"))
        except (TypeError, ValueError):
            raise ValueError("Ports must be whole numbers") from None
        if not database_url:
            raise ValueError("Database URL is required")
        for name, port in (("Live view port", ws_port), ("Control panel port", cp_port)):
            if not 1024 <= port <= 65535:
                raise ValueError(f"{name} must be between 1024 and 65535")
        if ws_port == cp_port:
            raise ValueError("Live view port and control panel port must be different")
        own = {self.ws_port, self.cp_port}  # released on restart, so fine to reuse
        for name, port in (("Live view port", ws_port), ("Control panel port", cp_port)):
            if port not in own and not port_is_free(port):
                raise ValueError(f"{name} {port} is already in use (another copy of the worker?)")
        problem = _check_database_url(database_url)
        if problem:
            raise ValueError(problem)

        _write_env({"DATABASE_URL": database_url, "WS_PORT": ws_port, "CONTROL_PANEL_PORT": cp_port})
        logger.info(f"Instance settings saved (database {db_host(database_url)}, live view :{ws_port}, panel :{cp_port}) — restarting")
        restart_requested.set()
        return {"ok": True, "control_panel_port": cp_port}

    # ── GET ──
    def do_GET(self):
        url = urlparse(self.path)
        path = url.path

        if path == "/api/boot-id":
            # Unauthenticated on purpose: only says whether a restarted worker is up.
            self._send_json(200, {"boot_id": BOOT_ID}, cors=True)
            return
        if not self._authorized():
            self._deny()
            return

        if path == "/":
            if "token" in parse_qs(url.query):
                # Swap the token in the address bar for a cookie, so it doesn't
                # linger in history or get shared with a screenshot.
                cookie = f"{TOKEN_COOKIE}={panel_token()}; Path=/; HttpOnly; SameSite=Strict"
                self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
                return
            page = (PANEL_DIR / "index.html").read_text(encoding="utf-8")
            self._send_html(200, page.replace("__WS_PORT__", str(self.ws_port)))
        elif path.startswith("/static/"):
            self._send_static(path[len("/static/"):])
        elif path == "/api/sites":
            sites = list_all_sites()
            for s in sites:
                s["has_password"] = bool(s.pop("admin_password", None))  # passwords never go to the page
                s.update(module_info(s["site"]))
            self._send_json(200, sites)
        elif path == "/api/instance-settings":
            self._send_json(200, self._instance_settings())
        elif path == "/api/disabled-sites":
            self._send_json(200, {"disabled": self.browser.list_disabled_sites()})
        elif path == "/api/manual-mode":
            self._send_json(200, {"enabled": self.browser.is_manual_mode()})
        elif path == "/api/jobs":
            self._send_json(200, {"jobs": _recent_jobs()})
        elif path == "/api/verification":
            try:
                waiting = open_verification_requests()
                for r in waiting:  # lets the page tell a new picture from the one it shows
                    r["image_version"] = hashlib.md5((r["image_png_base64"] or "").encode()).hexdigest()[:10]
                self._send_json(200, {"requests": waiting})
            except Exception as exc:
                self._send_json(500, {"error": f"Could not read verification requests: {exc}"})
        elif path == "/api/login-status":
            try:
                self._send_json(200, {
                    "statuses": get_login_statuses(),
                    "open_sites": self.browser.open_sites(),
                    "running": self.browser.running(),
                })
            except Exception as exc:
                self._send_json(500, {"error": f"Could not read login status: {exc}"})
        else:
            self._send_json(404, {"error": "not found"})

    # ── POST ──
    def do_POST(self):
        if not self._authorized():
            self._deny()
            return
        parts = urlparse(self.path).path.strip("/").split("/")

        try:
            if parts == ["api", "sites"]:
                body = self._read_json_body()
                key = str(body.get("site") or suggest_site_key(str(body.get("display_name", ""))))
                create_site(key, body.get("display_name"), body.get("url"), body.get("admin_username"), body.get("admin_password"))
                tab_open = live_view.request_call(self.browser.add_site, key)
                self._send_json(200, {"ok": True, "site": key, "tab_open": tab_open, **module_info(key)})

            elif parts[:2] == ["api", "sites"] and len(parts) == 4 and parts[3] == "delete":
                live_view.request_call(self.browser.remove_site, parts[2])
                delete_site(parts[2])
                self._send_json(200, {"ok": True})

            elif parts[:2] == ["api", "sites"] and len(parts) == 3:
                body = self._read_json_body()
                if not body.get("admin_password"):
                    body.pop("admin_password", None)  # blank = keep the current password
                update_site_credentials(parts[2], **body)
                self._send_json(200, {"ok": True})

            elif parts == ["api", "jobs"]:
                job_id = _queue_job(self._read_json_body())
                self._send_json(200, {"ok": True, "id": job_id})

            elif parts == ["api", "manual-mode"]:
                enabled = bool(self._read_json_body().get("enabled"))
                self.browser.set_manual_mode(enabled)
                self._send_json(200, {"ok": True, "manual_mode": enabled})

            elif parts[:2] == ["api", "site-enabled"] and len(parts) == 3:
                enabled = bool(self._read_json_body().get("enabled"))
                # Closes or opens a real browser tab: main thread only.
                live_view.request_call(self.browser.set_site_enabled, parts[2], enabled)
                self._send_json(200, {"ok": True, "enabled": enabled})

            elif parts[:2] == ["api", "autofill"] and len(parts) == 3:
                live_view.request_call(self.browser.autofill_login, parts[2])
                self._send_json(200, {"ok": True})

            elif parts[:2] == ["api", "login"] and len(parts) == 3:
                # A login can take minutes (a person may need to answer a
                # challenge), so it's queued for the main thread without
                # waiting; the page follows it through /api/login-status.
                site_key = parts[2]
                if site_key not in self.browser.open_sites():
                    raise ValueError("That portal's tab isn't open — enable it first")
                set_login_status(site_key, "logging_in")
                live_view.request_call_nowait(self.browser.login_now, site_key)
                self._send_json(200, {"ok": True})

            elif parts[:2] == ["api", "verification"] and len(parts) == 4 and parts[3] == "answer":
                answer = "".join(str(self._read_json_body().get("answer", "")).split())
                if not answer:
                    raise ValueError("Type the code first")
                if not answer_verification_request(int(parts[2]), answer):
                    raise ValueError("That challenge isn't waiting any more (already answered, timed out or cancelled)")
                self._send_json(200, {"ok": True})

            elif parts[:2] == ["api", "verification"] and len(parts) == 4 and parts[3] == "refresh":
                if not request_verification_refresh(int(parts[2])):
                    raise ValueError("That challenge isn't waiting any more (already answered, timed out or cancelled)")
                self._send_json(200, {"ok": True})

            elif parts[:2] == ["api", "cancel"] and len(parts) == 3:
                # Called straight from this thread, NOT queued: the main thread
                # is the one that's stuck. See PersistentBrowser.cancel().
                what = self.browser.cancel(parts[2])
                self._send_json(200, {"ok": True, "cancelled": what})

            elif parts == ["api", "autofill-all"]:
                results = live_view.request_call(self.browser.autofill_login_all)
                self._send_json(200, {"ok": True, "results": results})

            elif parts == ["api", "instance-settings"]:
                self._send_json(200, self._save_instance_settings(self._read_json_body()))

            else:
                self._send_json(404, {"error": "not found"})

        except Exception as exc:
            logger.warning(f"Control panel request failed: {urlparse(self.path).path} — {exc}")
            self._send_json(400, {"error": str(exc)})


def start_server(browser, port: int = DEFAULT_PORT, ws_port: int = DEFAULT_WS_PORT) -> threading.Thread:
    """Start the control panel's HTTP server in a background thread. Returns immediately."""
    handler = type("_BoundHandler", (_Handler,), {"browser": browser, "ws_port": ws_port, "cp_port": port})

    # On Windows, SO_REUSEADDR lets a second server silently bind a port
    # that's already in use; Linux needs it to rebind quickly after a restart.
    server_cls = type("_Server", (ThreadingHTTPServer,), {"allow_reuse_address": os.name != "nt"})
    host = listen_host()

    def _run():
        try:
            server = server_cls((host, port), handler)
        except OSError as exc:
            logger.error(f"Control panel could NOT start on port {port} ({exc}) — another copy probably owns it; set CONTROL_PANEL_PORT in this folder's .env")
            return
        logger.info(f"Control panel listening on http://{host}:{port}")
        server.serve_forever()

    thread = threading.Thread(target=_run, daemon=True, name="control_panel")
    thread.start()
    return thread


# ── Pages ────────────────────────────────────────────────────────────────────

_LOCKED_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>PortalPilot</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#F7F8FA;color:#0E1116;font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:440px;margin:24px;padding:28px;background:#fff;border:1px solid #E3E6EB;border-radius:14px;box-shadow:0 1px 2px rgba(14,17,22,.05)}
h1{font-size:19px;margin:0 0 8px}p{margin:0;color:#4A5160}
code{font:13px ui-monospace,Consolas,monospace;background:#F1F3F6;padding:2px 6px;border-radius:5px;color:#0E1116}
</style></head>
<body><main><h1>This panel needs its access token</h1>
<p>Open the link printed in the worker's terminal (it ends in <code>?token=…</code>).
To use a fixed token instead, set <code>PANEL_TOKEN</code> in <code>.env</code> and open
<code>/?token=&lt;your token&gt;</code>.</p></main></body></html>
"""
