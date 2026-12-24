"""
core/jobs_db.py — job queue and worker state, backed by one database
──────────────────────────────────────────────────────────────────────
Anything can hand PortalPilot work: your own app, a cron job, or a person
with a SQL prompt inserts a row into automation_jobs with status='pending'.
The worker (main.py) claims the oldest pending row atomically, does the
work in the portal, then writes back 'done' (with the portal's own
confirmation text) or 'needs_review' (with what went wrong).

DATABASE_URL defaults to a local SQLite file, so the project runs with no
setup. Point it at Postgres (or anything SQLAlchemy supports) with a
one-line .env change: everything below is engine-agnostic SQLAlchemy Core,
and every timestamp is written from Python in UTC, so no SQL dialect
features are needed.
"""

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    Boolean, Column, DateTime, Integer, MetaData, Numeric, String, Table, Text,
    create_engine, delete, select, update,
)

from core.logger import get_logger

logger = get_logger("jobs_db")

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///portalpilot.db")


def utcnow() -> datetime:
    """Naive UTC timestamp: stored the same way on every database engine."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _engine_options(url: str) -> dict:
    if url.startswith("sqlite"):
        # The worker, the control panel and the watchdog each use the engine
        # from their own thread.
        return {"connect_args": {"check_same_thread": False}}
    # Modest, explicit pool bounds: one worker needs one connection at a time,
    # and hosted Postgres plans often cap connections low. pool_pre_ping
    # replaces a dead connection instead of handing it out; pool_recycle stops
    # any connection from being held open for long.
    return {"pool_size": 5, "max_overflow": 0, "pool_pre_ping": True, "pool_recycle": 300}


engine = create_engine(DATABASE_URL, future=True, **_engine_options(DATABASE_URL))
metadata = MetaData()


# ── Tables ───────────────────────────────────────────────────────────────────

jobs = Table(
    "automation_jobs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("site", String(50), nullable=False),
    Column("action", String(20), nullable=False),     # create / credit / debit / reset / balance
    Column("username", String(100)),                   # the portal account the job is about
    Column("amount", Numeric(12, 2)),
    Column("password", String(100)),
    Column("status", String(20), nullable=False, default="pending"),  # pending -> in_progress -> done / needs_review
    Column("result_text", Text),         # the portal's own confirmation message, on success
    Column("error_text", Text),          # what went wrong, when status = needs_review
    Column("balance_before", Numeric(12, 2)),  # account balance read just before a credit/debit
    Column("balance_after", Numeric(12, 2)),   # ...and just after, to verify the change landed
    Column("created_at", DateTime, default=utcnow),
    Column("updated_at", DateTime, default=utcnow, onupdate=utcnow),
)

# Read-only lookups ("what is this account's balance right now?") get their
# own queue so they never wait behind, or get mixed up with, real changes.
balance_lookups = Table(
    "balance_lookups", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("site", String(50), nullable=False),
    Column("username", String(100), nullable=False),
    Column("status", String(20), nullable=False, default="pending"),
    Column("balance", Numeric(12, 2)),
    Column("error_text", Text),
    Column("created_at", DateTime, default=utcnow),
    Column("updated_at", DateTime, default=utcnow, onupdate=utcnow),
)

# History of the operator's own balance on each portal (the "balance" action).
balance_snapshots = Table(
    "balance_snapshots", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("site", String(50), nullable=False),
    Column("balance", Numeric(12, 2), nullable=False),
    Column("checked_at", DateTime, default=utcnow),
)

# One row per portal: URL and the operator login the worker uses. Read fresh
# at every login, so a password changed in the control panel takes effect on
# the next login without a restart. Only active rows get a browser tab.
site_credentials = Table(
    "site_credentials", metadata,
    Column("site", String(50), primary_key=True),      # also the module name: sites/<site>.py
    Column("display_name", String(100)),
    Column("url", String(500), nullable=False),
    Column("admin_username", String(100), nullable=False),
    Column("admin_password", String(200), nullable=False),
    Column("is_active", Boolean, nullable=False, default=True),
)

# Small key/value store for settings the control panel changes while the
# worker runs (login mode, disabled sites), so they survive a restart.
worker_settings = Table(
    "worker_settings", metadata,
    Column("key", String(100), primary_key=True),
    Column("value", Text),
    Column("updated_at", DateTime, default=utcnow, onupdate=utcnow),
)

# Is the worker logged in to each portal right now? Written on every check
# (startup, keep-alive, each job, the control panel's Login button), so the
# control panel, or any dashboard of yours, can show which portals need a person.
site_login_status = Table(
    "site_login_status", metadata,
    Column("site", String(50), primary_key=True),
    Column("status", String(20), nullable=False),   # logged_in / logged_out / logging_in / disabled
    Column("detail", Text),                          # why, when logged out
    Column("changed_at", DateTime),                  # when the status last changed
    Column("checked_at", DateTime),                  # when it was last checked
)

# Verification challenges waiting for a person (see core/verification.py).
# The worker saves the challenge picture; a person types the answer in the
# control panel (or any tool of yours that sets status='answered' and answer
# while status is 'waiting'); the worker types it into the portal.
# status='refresh' asks the worker for a new picture. Rows older than a day
# are removed as new ones are added.
verification_requests = Table(
    "verification_requests", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("site", String(50), nullable=False),
    Column("status", String(20), nullable=False),    # waiting -> answered -> used; or refresh / expired / cancelled
    Column("image_png_base64", Text),                 # the challenge picture, PNG, base64
    Column("hint", String(100)),                      # e.g. "5 characters"
    Column("attempt", Integer),                       # 2+ = the previous answer was not accepted
    Column("answer", String(50)),
    Column("created_at", DateTime, default=utcnow),
    Column("expires_at", DateTime),                   # the worker stops waiting at this time
    Column("answered_at", DateTime),
)

OPEN_VERIFICATION_STATUSES = ("waiting", "refresh")


def init_db():
    metadata.create_all(engine)


def _seconds_since(when: datetime | None) -> int | None:
    if when is None:
        return None
    return max(0, int((utcnow() - when).total_seconds()))


# ── Verification requests ────────────────────────────────────────────────────

def create_verification_request(site: str, image_b64: str, hint: str | None, attempt: int, wait_seconds: int) -> int:
    """A new challenge for a person. Closes this site's leftovers (e.g. from a crash) and clears day-old rows."""
    t = verification_requests
    now = utcnow()
    with engine.begin() as conn:
        conn.execute(delete(t).where(t.c.created_at < now - timedelta(days=1)))
        conn.execute(update(t).where(t.c.site == site, t.c.status.in_(OPEN_VERIFICATION_STATUSES)).values(status="expired"))
        result = conn.execute(t.insert().values(
            site=site, status="waiting", image_png_base64=image_b64, hint=hint, attempt=attempt,
            created_at=now, expires_at=now + timedelta(seconds=wait_seconds),
        ))
        return result.inserted_primary_key[0]


def get_verification_request(request_id: int) -> dict | None:
    with engine.connect() as conn:
        row = conn.execute(select(verification_requests).where(verification_requests.c.id == request_id)).first()
    return dict(row._mapping) if row else None


def update_verification_request(request_id: int, status: str, image_b64: str | None = None, wait_seconds: int | None = None) -> None:
    values = {"status": status}
    if image_b64 is not None:
        values["image_png_base64"] = image_b64
    if wait_seconds is not None:
        values["expires_at"] = utcnow() + timedelta(seconds=wait_seconds)
    with engine.begin() as conn:
        conn.execute(update(verification_requests).where(verification_requests.c.id == request_id).values(**values))


def open_verification_requests() -> list[dict]:
    """Challenges waiting for a person right now (for the control panel), with seconds left."""
    t = verification_requests
    with engine.connect() as conn:
        rows = conn.execute(select(t).where(t.c.status.in_(OPEN_VERIFICATION_STATUSES)).order_by(t.c.id)).fetchall()
    now = utcnow()
    return [
        {
            "id": r.id, "site": r.site, "status": r.status, "hint": r.hint, "attempt": r.attempt,
            "image_png_base64": r.image_png_base64,
            "seconds_left": max(0, int((r.expires_at - now).total_seconds())) if r.expires_at else None,
        }
        for r in rows
    ]


def answer_verification_request(request_id: int, answer: str) -> bool:
    """A person's answer. False if that challenge isn't waiting any more (answered, expired, cancelled)."""
    t = verification_requests
    with engine.begin() as conn:
        result = conn.execute(
            update(t).where(t.c.id == request_id, t.c.status == "waiting")
            .values(status="answered", answer=answer, answered_at=utcnow())
        )
    return result.rowcount == 1


def request_verification_refresh(request_id: int) -> bool:
    """Ask the worker for a new challenge picture. False if that challenge isn't waiting any more."""
    t = verification_requests
    with engine.begin() as conn:
        result = conn.execute(update(t).where(t.c.id == request_id, t.c.status == "waiting").values(status="refresh"))
    return result.rowcount == 1


def touch_in_progress(job_id: int | None = None, lookup_id: int | None = None) -> None:
    """
    Restart the stale-job watchdog's clock for work that is legitimately
    waiting (a person answering its verification challenge), so it isn't
    flagged as stuck while someone is typing.
    """
    with engine.begin() as conn:
        if job_id is not None:
            conn.execute(update(jobs).where(jobs.c.id == job_id, jobs.c.status == "in_progress").values(updated_at=utcnow()))
        if lookup_id is not None:
            conn.execute(
                update(balance_lookups)
                .where(balance_lookups.c.id == lookup_id, balance_lookups.c.status == "in_progress")
                .values(updated_at=utcnow())
            )


# ── Login status ─────────────────────────────────────────────────────────────

def set_login_status(site: str, status: str, detail: str | None = None, replace_detail: bool = True) -> str | None:
    """
    Save one site's login state. Returns its previous status (None the
    first time). replace_detail=False (routine checks) keeps the existing
    reason when the status hasn't changed, so e.g. a login error isn't
    overwritten by the generic check that follows it.
    """
    t = site_login_status
    now = utcnow()
    with engine.begin() as conn:
        previous = conn.execute(select(t.c.status).where(t.c.site == site)).scalar()
        values = {"status": status, "checked_at": now}
        if previous != status or replace_detail:
            values["detail"] = detail
        if previous != status:
            values["changed_at"] = now
        if previous is None:
            conn.execute(t.insert().values(site=site, **values))
        else:
            conn.execute(update(t).where(t.c.site == site).values(**values))
    return previous


def get_login_statuses() -> dict[str, dict]:
    """Every site's saved login state, with how many seconds ago it changed and was last checked."""
    with engine.connect() as conn:
        rows = conn.execute(select(site_login_status)).fetchall()
    return {
        r.site: {
            "status": r.status,
            "detail": r.detail,
            "changed_ago": _seconds_since(r.changed_at),
            "checked_ago": _seconds_since(r.checked_at),
        }
        for r in rows
    }


# ── Jobs ─────────────────────────────────────────────────────────────────────

def record_balance(site: str, balance: float) -> None:
    """Save one operator-balance reading. Best-effort: a failed write never fails the job that read it."""
    try:
        with engine.begin() as conn:
            conn.execute(balance_snapshots.insert().values(site=site, balance=balance))
    except Exception as exc:
        logger.warning(f"[{site}] Could not record balance snapshot: {exc}")


def _claim_next(table) -> dict | None:
    """
    Atomically claim the oldest pending row: the UPDATE re-checks the status,
    so a second worker can never pick up the same row twice. None if empty.
    """
    with engine.begin() as conn:
        row = conn.execute(
            select(table).where(table.c.status == "pending").order_by(table.c.id).limit(1)
        ).first()
        if row is None:
            return None
        item = dict(row._mapping)
        claimed = conn.execute(
            update(table)
            .where(table.c.id == item["id"], table.c.status == "pending")
            .values(status="in_progress", updated_at=utcnow())
        )
        if claimed.rowcount == 0:
            return None  # another worker got there first
        return item


def claim_next_job() -> dict | None:
    return _claim_next(jobs)


def claim_next_balance_lookup() -> dict | None:
    return _claim_next(balance_lookups)


def mark_done(job_id: int, result_text: str, balance_before: float | None = None, balance_after: float | None = None):
    with engine.begin() as conn:
        conn.execute(
            update(jobs)
            .where(jobs.c.id == job_id)
            .values(status="done", result_text=result_text, balance_before=balance_before, balance_after=balance_after)
        )


def mark_needs_review(job_id: int, error_text: str, balance_before: float | None = None, balance_after: float | None = None):
    with engine.begin() as conn:
        conn.execute(
            update(jobs)
            .where(jobs.c.id == job_id)
            .values(status="needs_review", error_text=error_text, balance_before=balance_before, balance_after=balance_after)
        )


def mark_lookup_done(lookup_id: int, balance: float):
    with engine.begin() as conn:
        conn.execute(update(balance_lookups).where(balance_lookups.c.id == lookup_id).values(status="done", balance=balance))


def mark_lookup_needs_review(lookup_id: int, error_text: str):
    with engine.begin() as conn:
        conn.execute(
            update(balance_lookups).where(balance_lookups.c.id == lookup_id).values(status="needs_review", error_text=error_text)
        )


STALE_MESSAGE = (
    "Timed out after {secs}s in progress. It may still have finished in the portal: "
    "check there before resubmitting."
)


def reap_stale_jobs(timeout_seconds: int = 120, skip_sites: tuple[str, ...] = ()) -> int:
    """
    Flip any job or lookup stuck 'in_progress' longer than timeout_seconds
    to 'needs_review'. Database-only, safe from any thread. The WHERE
    re-checks the status at write time, so it never overwrites a result the
    worker just wrote. It can't interrupt a hung browser call (the control
    panel's Cancel does that). Sites in skip_sites are never flipped, for
    portals whose normal jobs can legitimately take longer than the timeout.
    """
    cutoff = utcnow() - timedelta(seconds=timeout_seconds)
    message = STALE_MESSAGE.format(secs=timeout_seconds)
    total = 0
    with engine.begin() as conn:
        for table in (jobs, balance_lookups):
            result = conn.execute(
                update(table)
                .where(table.c.status == "in_progress", table.c.updated_at < cutoff, table.c.site.notin_(skip_sites))
                .values(status="needs_review", error_text=message)
            )
            total += result.rowcount
    return total


LOOKUP_KEEP_MINUTES = 15


def delete_old_balance_lookups(minutes: int = LOOKUP_KEEP_MINUTES) -> int:
    """
    Remove FINISHED balance lookups older than `minutes`: a balance is only
    worth showing right after it was read. Pending and in-progress lookups
    are never touched. Returns how many were removed.
    """
    t = balance_lookups
    with engine.begin() as conn:
        result = conn.execute(
            delete(t).where(t.c.status.in_(("done", "needs_review")), t.c.updated_at < utcnow() - timedelta(minutes=minutes))
        )
    return result.rowcount
