"""
demo_portal/app.py — a stand-in back-office portal for PortalPilot to automate
────────────────────────────────────────────────────────────────────────────────
A small partner portal of the kind many vendors give their resellers: no
API, just web pages. Operators sign in, look up customer accounts, add or
deduct prepaid credit from a shared credit pool, create accounts and reset
passwords.

It deliberately has the things that make real portals awkward to automate:

  • a verification challenge at sign-in (a picture code a person must type),
    with "trust this browser" so later sign-ins don't need one
  • the work area inside an <iframe>
  • slow, uneven responses (DEMO_LATENCY_MS)
  • confirmation dialogs before anything changes, and result dialogs after
  • sessions that expire when idle (DEMO_SESSION_MINUTES)
  • business-rule errors (insufficient credit, duplicate usernames)

Everything is in memory and resets when the portal restarts.

Run:  python -m demo_portal.app        (http://127.0.0.1:5050)
"""

import os
import random
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, abort, g, make_response, redirect, render_template, request, session, url_for

HERE = Path(__file__).parent
load_dotenv(HERE.parent / ".env")

OPERATOR_USERNAME = os.environ.get("DEMO_OPERATOR_USERNAME", "operator")
OPERATOR_PASSWORD = os.environ.get("DEMO_OPERATOR_PASSWORD", "demo-operator-pass")
SESSION_MINUTES   = float(os.environ.get("DEMO_SESSION_MINUTES", "5"))
LATENCY_MS        = os.environ.get("DEMO_LATENCY_MS", "150-700")   # "min-max", or "0" to turn off
TRUST_DAYS        = 30
CHALLENGE_CHARS   = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
CHALLENGE_LENGTH  = 5

app = Flask(__name__, template_folder=str(HERE / "templates"), static_folder=str(HERE / "static"))
app.secret_key = os.environ.get("DEMO_SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")


# ── In-memory data ───────────────────────────────────────────────────────────

def money(value) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Account:
    id: int
    username: str
    name: str
    password: str
    balance: Decimal
    created: datetime
    status: str = "Active"


@dataclass
class Store:
    lock: threading.Lock = field(default_factory=threading.Lock)
    accounts: dict = field(default_factory=dict)        # id -> Account
    credit_pool: Decimal = money("25000")
    activity: list = field(default_factory=list)        # newest first
    challenges: dict = field(default_factory=dict)      # challenge id -> expected code
    trusted_devices: set = field(default_factory=set)   # "trust this browser" tokens
    next_id: int = 10001

    def add_account(self, username: str, name: str, password: str, balance="0") -> Account:
        account = Account(self.next_id, username, name, password, money(balance),
                          datetime.now() - timedelta(days=random.randint(0, 400)))
        self.accounts[account.id] = account
        self.next_id += 1
        return account

    def find(self, username: str) -> Account | None:
        return next((a for a in self.accounts.values() if a.username.lower() == username.lower()), None)

    def log(self, action: str, account: str, detail: str) -> None:
        self.activity.insert(0, {"at": datetime.now(), "action": action, "account": account, "detail": detail})
        del self.activity[200:]


store = Store()
_SEED = [
    ("alice_m", "Alice Moreno", "250.00"), ("bharris", "Ben Harris", "75.50"), ("chen_li", "Chen Li", "1200.00"),
    ("dkowalski", "Dana Kowalski", "0.00"), ("emma_r", "Emma Ruiz", "48.25"), ("fokafor", "Femi Okafor", "310.00"),
    ("grace_h", "Grace Hall", "15.00"), ("hnguyen", "Hoa Nguyen", "920.40"), ("ivan_p", "Ivan Petrov", "5.00"),
    ("jsilva", "Joana Silva", "640.00"), ("kwalker", "Kim Walker", "133.10"), ("lmensah", "Lena Mensah", "0.00"),
]
for _username, _name, _balance in _SEED:
    store.add_account(_username, _name, secrets.token_urlsafe(8), _balance)


# ── Behaviour helpers ────────────────────────────────────────────────────────

def _latency() -> None:
    """Real portals answer slowly and unevenly; automation has to wait for the page, not a fixed time."""
    try:
        low, _, high = LATENCY_MS.partition("-")
        low, high = int(low), int(high or low)
    except ValueError:
        return
    if high > 0:
        time.sleep(random.randint(low, high) / 1000)


def _trusted() -> bool:
    return request.cookies.get("device") in store.trusted_devices


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        last_seen = session.get("last_seen")
        if not session.get("operator") or last_seen is None:
            return redirect(url_for("login"))
        if time.time() - last_seen > SESSION_MINUTES * 60:
            session.clear()
            return redirect(url_for("login", expired=1))
        session["last_seen"] = time.time()
        g.operator = session["operator"]
        return view(*args, **kwargs)
    return wrapper


def notice(message: str, kind: str = "ok", **params):
    """Back to the accounts list, which shows `message` in a dialog the operator must dismiss."""
    return redirect(url_for("accounts", notice=message, kind=kind, **params))


# ── Sign-in ──────────────────────────────────────────────────────────────────

@app.get("/")
def index():
    return redirect(url_for("console"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        _latency()
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        challenge_ok = _trusted()
        if not challenge_ok:
            expected = store.challenges.pop(session.pop("challenge_id", None), None)
            answer = "".join(request.form.get("challenge", "").split()).upper()
            challenge_ok = expected is not None and secrets.compare_digest(answer, expected)
        if not challenge_ok:
            error = "The verification code was not correct. Please try the new one."
        elif not (secrets.compare_digest(username, OPERATOR_USERNAME) and secrets.compare_digest(password, OPERATOR_PASSWORD)):
            error = "Unknown username or wrong password."
        else:
            session.clear()
            session.update(operator=username, last_seen=time.time())
            response = make_response(redirect(url_for("console")))
            if request.form.get("remember") and not _trusted():
                token = secrets.token_urlsafe(24)
                store.trusted_devices.add(token)
                response.set_cookie("device", token, max_age=TRUST_DAYS * 86400, httponly=True, samesite="Lax")
            return response
    return render_template("login.html", error=error, expired=request.args.get("expired"),
                           needs_challenge=not _trusted(), session_minutes=SESSION_MINUTES)


@app.get("/challenge.svg")
def challenge_image():
    """A fresh picture code for this browser session. Clicking the picture on the page asks for a new one."""
    code = "".join(secrets.choice(CHALLENGE_CHARS) for _ in range(CHALLENGE_LENGTH))
    old = session.get("challenge_id")
    if old:
        store.challenges.pop(old, None)
    challenge_id = secrets.token_hex(8)
    store.challenges[challenge_id] = code
    session["challenge_id"] = challenge_id

    rnd = random.Random()
    parts = [f'<rect width="180" height="56" rx="6" fill="#f3f1ea"/>']
    for _ in range(6):  # background strokes
        parts.append(
            f'<line x1="{rnd.randint(0, 180)}" y1="{rnd.randint(0, 56)}" x2="{rnd.randint(0, 180)}" y2="{rnd.randint(0, 56)}" '
            f'stroke="hsl({rnd.randint(0, 360)},35%,62%)" stroke-width="{rnd.uniform(1, 2.2):.1f}"/>'
        )
    for i, ch in enumerate(code):
        x, y = 18 + i * 32 + rnd.randint(-3, 3), 40 + rnd.randint(-5, 5)
        parts.append(
            f'<text x="{x}" y="{y}" transform="rotate({rnd.randint(-22, 22)} {x + 9} {y - 12})" '
            f'font-family="Georgia, serif" font-size="{rnd.randint(28, 34)}" font-weight="bold" '
            f'fill="hsl({rnd.randint(190, 260)},45%,{rnd.randint(22, 38)}%)">{ch}</text>'
        )
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="180" height="56" viewBox="0 0 180 56">{"".join(parts)}</svg>'
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "no-store"})


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ── Console (top frame) ──────────────────────────────────────────────────────

@app.get("/console")
@login_required
def console():
    return render_template("console.html", operator=g.operator, pool=store.credit_pool)


@app.get("/activity")
@login_required
def activity():
    return render_template("activity.html", entries=store.activity)


# ── Accounts (inside the console's iframe) ───────────────────────────────────

@app.get("/accounts")
@login_required
def accounts():
    _latency()
    q = request.args.get("q", "").strip()
    rows = sorted(store.accounts.values(), key=lambda a: a.id)
    if q:
        rows = [a for a in rows if q.lower() in a.username.lower() or q == str(a.id) or q.lower() in a.name.lower()]
    return render_template("accounts.html", rows=rows, q=q, pool=store.credit_pool,
                           notice=request.args.get("notice"), kind=request.args.get("kind", "ok"))


@app.route("/accounts/new", methods=["GET", "POST"])
@login_required
def new_account():
    if request.method == "GET":
        return render_template("new_account.html")
    _latency()
    username = request.form.get("username", "").strip()
    name = request.form.get("name", "").strip() or username
    password = request.form.get("password", "")
    if not (4 <= len(username) <= 20) or not all(c.isalnum() or c == "_" for c in username):
        return notice("Usernames must be 4–20 letters, digits or underscores.", "error")
    if len(password) < 6:
        return notice("Passwords must be at least 6 characters.", "error")
    with store.lock:
        if store.find(username):
            return notice(f"The username {username} is already taken.", "error", q=username)
        account = store.add_account(username, name, password)
        account.created = datetime.now()
        store.log("Create", username, f"Account #{account.id} created")
    return notice(f"Account {username} created (ID {account.id}).", q=username)


def _get_account(account_id: int) -> Account:
    account = store.accounts.get(account_id)
    if account is None:
        abort(404)
    return account


@app.route("/accounts/<int:account_id>/adjust", methods=["GET", "POST"])
@login_required
def adjust(account_id: int):
    account = _get_account(account_id)
    if request.method == "GET":
        return render_template("adjust.html", account=account, pool=store.credit_pool)
    _latency()
    direction = request.form.get("direction")
    try:
        amount = money(request.form.get("amount", ""))
    except InvalidOperation:
        return notice("Enter an amount such as 25 or 12.50.", "error", q=account.username)
    if amount <= 0 or direction not in ("add", "deduct"):
        return notice("Enter an amount greater than zero.", "error", q=account.username)
    with store.lock:
        if direction == "add":
            if amount > store.credit_pool:
                return notice(f"Not enough credit in the pool ({store.credit_pool:,.2f} left).", "error", q=account.username)
            store.credit_pool -= amount
            account.balance += amount
            message = f"Added {amount:,.2f} credit to {account.username}. New balance: {account.balance:,.2f}."
        else:
            if amount > account.balance:
                return notice(f"{account.username} only has {account.balance:,.2f} available.", "error", q=account.username)
            account.balance -= amount
            store.credit_pool += amount
            message = f"Deducted {amount:,.2f} credit from {account.username}. New balance: {account.balance:,.2f}."
        store.log("Add credit" if direction == "add" else "Deduct credit", account.username, f"{amount:,.2f}")
    return notice(message, q=account.username)


@app.route("/accounts/<int:account_id>/password", methods=["GET", "POST"])
@login_required
def reset_password(account_id: int):
    account = _get_account(account_id)
    if request.method == "GET":
        return render_template("password.html", account=account)
    _latency()
    password = request.form.get("password", "")
    if len(password) < 6:
        return notice("Passwords must be at least 6 characters.", "error", q=account.username)
    if password != request.form.get("confirm", ""):
        return notice("The two passwords don't match.", "error", q=account.username)
    with store.lock:
        account.password = password
        store.log("Reset password", account.username, "Password changed")
    return notice(f"Password for {account.username} was reset.", q=account.username)


@app.template_filter("amount")
def amount_filter(value) -> str:
    return f"{value:,.2f}"


if __name__ == "__main__":
    host = os.environ.get("DEMO_HOST", "127.0.0.1")
    port = int(os.environ.get("DEMO_PORT", "5050"))
    print(f"\n  Demo partner portal: http://{host}:{port}\n  Operator login: {OPERATOR_USERNAME} / {OPERATOR_PASSWORD}\n")
    app.run(host=host, port=port, debug=False, threaded=True)
