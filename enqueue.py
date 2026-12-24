"""
enqueue.py — put a job on the queue from the command line
──────────────────────────────────────────────────────────
Any system can queue work by inserting a row into automation_jobs; this
script does exactly that, for testing and demos. The running worker
(main.py) picks it up within a few seconds.

Usage:
    python enqueue.py <site> <action> [username] [amount | password]

Examples (against the bundled demo portal):
    python enqueue.py demo_portal credit alice_m 25
    python enqueue.py demo_portal debit bharris 10.50
    python enqueue.py demo_portal create new_customer Welcome123
    python enqueue.py demo_portal reset chen_li NewPass456
    python enqueue.py demo_portal balance
    python enqueue.py demo_portal lookup alice_m        (a read-only balance lookup)
"""

import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

from core.jobs_db import balance_lookups, engine, init_db, jobs

ACTIONS_WITH_AMOUNT = {"credit", "debit"}
ACTIONS_WITH_PASSWORD = {"create", "reset"}
ALL_ACTIONS = ACTIONS_WITH_AMOUNT | ACTIONS_WITH_PASSWORD | {"balance", "lookup"}


def main():
    if len(sys.argv) < 3 or sys.argv[2].lower() not in ALL_ACTIONS:
        print(__doc__)
        sys.exit(1)

    site, action = sys.argv[1], sys.argv[2].lower()
    username = sys.argv[3] if len(sys.argv) > 3 else None
    value = sys.argv[4] if len(sys.argv) > 4 else None
    if action != "balance" and not username:
        sys.exit(f"'{action}' needs a username")
    if action in ACTIONS_WITH_AMOUNT | ACTIONS_WITH_PASSWORD and value is None:
        sys.exit(f"'{action}' needs {'an amount' if action in ACTIONS_WITH_AMOUNT else 'a password'}")

    init_db()
    with engine.begin() as conn:
        if action == "lookup":
            new_id = conn.execute(balance_lookups.insert().values(site=site, username=username, status="pending")).inserted_primary_key[0]
            print(f"Queued balance lookup #{new_id}: {site} {username}")
            return
        new_id = conn.execute(jobs.insert().values(
            site=site,
            action=action,
            username=username,
            amount=float(value) if action in ACTIONS_WITH_AMOUNT else None,
            password=value if action in ACTIONS_WITH_PASSWORD else None,
            status="pending",
        )).inserted_primary_key[0]
    shown = value if action in ACTIONS_WITH_AMOUNT else ("****" if value else "")
    print(f"Queued job #{new_id}: {site} {action} {username or ''} {shown}".rstrip())


if __name__ == "__main__":
    main()
