"""
core/worker_settings.py — settings the control panel changes at runtime
────────────────────────────────────────────────────────────────────────
A small key/value table (worker_settings) for switches that must survive a
restart: the login mode and the list of disabled sites. Everything about
how this copy of the worker starts (database, ports, headless) lives in
.env instead.
"""

from sqlalchemy import select, update

from core.jobs_db import engine, utcnow, worker_settings
from core.logger import get_logger

logger = get_logger("worker_settings")


def load_settings() -> dict[str, str]:
    """
    {key: value} for every saved setting. An unreachable database or an
    empty table gives an empty dict: every caller applies its own default,
    so a blank result means "use defaults", never a crash.
    """
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(worker_settings.c.key, worker_settings.c.value)).fetchall()
        return {row.key: row.value for row in rows}
    except Exception as exc:
        logger.error(f"Could not load worker settings: {exc}")
        return {}


def update_settings(**fields) -> None:
    """Insert or update one or more settings, e.g. update_settings(LOGIN_MODE="manual")."""
    if not fields:
        return
    t = worker_settings
    with engine.begin() as conn:
        for key, value in fields.items():
            changed = conn.execute(update(t).where(t.c.key == key).values(value=value, updated_at=utcnow()))
            if changed.rowcount == 0:
                conn.execute(t.insert().values(key=key, value=value))
    logger.info(f"Saved worker settings: {', '.join(fields.keys())}")
