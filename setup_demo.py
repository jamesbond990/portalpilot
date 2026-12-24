"""
setup_demo.py — point PortalPilot at the bundled demo portal
──────────────────────────────────────────────────────────────
Creates the database tables (SQLite by default) and adds the demo portal
to site_credentials with its demo operator login. Safe to run again: it
updates the existing row instead of adding a second one.

    python setup_demo.py
"""

import os
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

from sqlalchemy import select, update

from core.jobs_db import DATABASE_URL, engine, init_db, site_credentials

DEMO_URL = os.environ.get("DEMO_PORTAL_URL", "http://127.0.0.1:5050")
ROW = {
    "site": "demo_portal",
    "display_name": "Demo Partner Portal",
    "url": DEMO_URL,
    "admin_username": os.environ.get("DEMO_OPERATOR_USERNAME", "operator"),
    "admin_password": os.environ.get("DEMO_OPERATOR_PASSWORD", "demo-operator-pass"),
    "is_active": True,
}


def main():
    init_db()
    t = site_credentials
    with engine.begin() as conn:
        exists = conn.execute(select(t.c.site).where(t.c.site == ROW["site"])).first()
        if exists:
            conn.execute(update(t).where(t.c.site == ROW["site"]).values(**ROW))
        else:
            conn.execute(t.insert().values(**ROW))
    print(f"Database ready: {DATABASE_URL}")
    print(f"Portal '{ROW['site']}' -> {DEMO_URL} (operator login: {ROW['admin_username']})")
    print("\nNext:\n  1. python -m demo_portal.app      (the demo portal)\n  2. python main.py                 (the worker; opens the control panel)")


if __name__ == "__main__":
    main()
