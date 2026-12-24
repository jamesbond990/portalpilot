"""
repl.py — interactive dev console
────────────────────────────────────────
For building and testing site modules by hand: type a command, watch it
run in the browser, and see the exact result (status plus the portal's own
text, or the error) the queue worker would have written to the jobs table.

Calls the SAME core/browser.py execute() the DB-polling worker (main.py)
uses, so anything that works here works there too — this is not a
separate code path, just a different way of feeding it jobs.

This blocks on terminal input between commands (unlike main.py), so it's
for active testing sessions only, not for unattended/production use.
Use main.py for that.

Usage:
    python repl.py
    > demo_portal credit alice_m 50
    > demo_portal debit alice_m 25
    > demo_portal reset alice_m NewPass123
    > demo_portal create new_customer Welcome123
    > demo_portal balance
    > status
    > quit

A verification challenge still goes to a person, so start the worker's
control panel too (python main.py) or answer it there while testing.
"""

import signal
import sys
from pathlib import Path

# Force UTF-8 stdout/stderr — see main.py for why.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

import os

from config.sites import load_sites
from core.browser import PersistentBrowser, set_headless
from core.jobs_db import init_db
from core.logger import get_logger

logger = get_logger("repl")

ACTIONS_WITH_AMOUNT   = {"credit", "debit"}
ACTIONS_WITH_PASSWORD = {"create", "reset"}
ALL_ACTIONS           = ACTIONS_WITH_AMOUNT | ACTIONS_WITH_PASSWORD

HELP_TEXT = """
Commands:
  <site> credit   <username> <amount>    — add credit to an account
  <site> debit    <username> <amount>    — deduct credit from an account
  <site> reset    <username> <password>  — reset an account's password
  <site> create   <username> <password>  — create an account
  <site> balance                         — read the operator's own balance
  status                                 — show open tabs + idle time
  quit                                   — shut down
"""


def parse_task(line: str) -> dict | None:
    parts = line.strip().split()
    if not parts:
        return None

    cmd = parts[0].lower()

    if cmd == "status":
        return {"_cmd": "status"}
    if cmd in ("quit", "exit", "q"):
        return {"_cmd": "quit"}
    if cmd == "help":
        print(HELP_TEXT)
        return None

    # "balance" needs neither a username nor an amount or password.
    if len(parts) == 2 and parts[1].lower() == "balance":
        return {"site": parts[0], "action": "balance"}

    if len(parts) < 4:
        print("  ✗ Need: <site> <action> <username> <amount|password>  — type 'help'")
        return None

    site, action, username, value = parts[0], parts[1].lower(), parts[2], parts[3]

    if action not in ALL_ACTIONS:
        print(f"  ✗ Unknown action '{action}'. Valid: {', '.join(sorted(ALL_ACTIONS))}")
        return None

    task = {"site": site, "action": action, "username": username}

    if action in ACTIONS_WITH_AMOUNT:
        try:
            float(value)
        except ValueError:
            print(f"  ✗ Amount must be a number, got: '{value}'")
            return None
        task["amount"] = value
    else:
        task["password"] = value

    return task


def main():
    init_db()

    set_headless(os.environ.get("HEADLESS", "false").strip().lower() in ("1", "true", "yes", "on"))

    sites = load_sites()
    if not sites:
        logger.error("No active portals in site_credentials. Run `python setup_demo.py` for the demo, or add a row.")
        sys.exit(1)

    browser = PersistentBrowser()

    def _shutdown(sig=None, frame=None):
        import os, threading, time
        print("\nShutting down...")
        def _force():
            time.sleep(5)
            print("Force exit.")
            os._exit(1)
        threading.Thread(target=_force, daemon=True).start()
        browser.shutdown()

    signal.signal(signal.SIGINT, _shutdown)

    browser.start(sites)

    print("\n" + "─" * 44)
    print("  Dev console — direct commands, no job queue")
    print(f"  Sites: {', '.join(sites.keys())}")
    print("  Type 'help' for commands, 'quit' to exit")
    print("─" * 44 + "\n")

    while True:
        try:
            line = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            _shutdown()

        if not line:
            continue

        task = parse_task(line)
        if task is None:
            continue

        cmd = task.get("_cmd")
        if cmd == "status":
            browser.status()
            continue
        if cmd == "quit":
            _shutdown()

        outcome = browser.execute(task)
        if outcome["status"] == "done":
            print(f"  ✓ done — {outcome.get('result_text', '')}\n")
        else:
            print(f"  ⚑ needs_review — {outcome.get('error_text', '')}\n")


if __name__ == "__main__":
    main()
