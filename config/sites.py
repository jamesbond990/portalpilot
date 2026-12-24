"""
config/sites.py — portal configuration, read from the site_credentials table
──────────────────────────────────────────────────────────────────────────────
Portal URLs and operator logins live in the database, not in .env, so they
can be changed from the control panel (or any admin tool of yours) without
touching the worker's deployment. Only rows with is_active = true get a
browser tab, which is how a portal is taken out of service without deleting
its row.

A row's 'site' key is also its module name: site 'demo_portal' is automated
by sites/demo_portal.py. No separate registry is needed.
"""

import importlib
import importlib.util
import re
from dataclasses import dataclass
from urllib.parse import urlparse

from sqlalchemy import delete, select, update

from core.jobs_db import engine, site_credentials
from core.logger import get_logger

logger = get_logger("config")

_UPDATABLE_FIELDS = {"display_name", "url", "admin_username", "admin_password", "is_active"}


@dataclass
class SiteConfig:
    name: str
    url: str
    admin_username: str
    admin_password: str
    module: str


def _row_to_config(row) -> SiteConfig:
    r = row._mapping
    return SiteConfig(
        name=r["display_name"] or r["site"],
        url=r["url"],
        admin_username=r["admin_username"],
        admin_password=r["admin_password"],
        module=r["site"],
    )


def load_sites() -> dict[str, SiteConfig]:
    """
    Every active portal. Called once at startup to decide which tabs to
    open; adding a new portal needs a restart, but see get_active_site()
    for the part that doesn't.
    """
    t = site_credentials
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(t).where(t.c.is_active.is_(True)).order_by(t.c.site)).fetchall()
    except Exception as exc:
        logger.error(f"Could not load site_credentials: {exc}")
        return {}
    return {row.site: _row_to_config(row) for row in rows}


def get_active_site(site_key: str) -> SiteConfig | None:
    """
    One portal's *current* settings, read at login time (not only at
    startup), so a password changed a moment ago is used on the very next
    login. None if the portal is missing, inactive or the database is down.
    """
    t = site_credentials
    try:
        with engine.connect() as conn:
            row = conn.execute(select(t).where(t.c.site == site_key, t.c.is_active.is_(True))).first()
    except Exception as exc:
        logger.error(f"[{site_key}] Could not fetch current credentials: {exc}")
        return None
    return _row_to_config(row) if row else None


def list_all_sites() -> list[dict]:
    """Every row, active or not, for the control panel's editor. Plain dicts, for display and editing."""
    t = site_credentials
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(t).order_by(t.c.site)).fetchall()
    except Exception as exc:
        logger.error(f"Could not list site_credentials: {exc}")
        return []
    return [dict(row._mapping) for row in rows]


def update_site_credentials(site_key: str, **fields) -> None:
    """
    Update only the given fields for one portal, e.g.
    update_site_credentials("demo_portal", admin_password="new-pass").
    Unknown field names are ignored, so a whole form can be passed through.
    """
    fields = {k: v for k, v in fields.items() if k in _UPDATABLE_FIELDS}
    if "is_active" in fields:
        fields["is_active"] = bool(fields["is_active"])
    if not fields:
        return
    with engine.begin() as conn:
        conn.execute(update(site_credentials).where(site_credentials.c.site == site_key).values(**fields))


# ── Adding and removing portals (control panel) ─────────────────────────────

SITE_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
MODULE_ACTIONS = ("create_account", "credit", "debit", "reset_password", "get_balance", "get_account_balance")


def suggest_site_key(name: str) -> str:
    """'Acme Partner Portal' -> 'acme_partner_portal' (a valid module and table key)."""
    key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    if not key or not key[0].isalpha():
        key = f"portal_{key}".strip("_")
    return key[:40]


def module_info(site_key: str) -> dict:
    """
    Whether sites/<site_key>.py exists, and which actions it automates, so
    the control panel can show a newly added portal as "not automated yet"
    instead of letting its jobs fail.
    """
    if importlib.util.find_spec(f"sites.{site_key}") is None:
        return {"has_module": False, "actions": []}
    try:
        module = importlib.import_module(f"sites.{site_key}")
    except Exception as exc:
        logger.warning(f"[{site_key}] Module failed to import: {exc}")
        return {"has_module": True, "actions": [], "module_error": str(exc).splitlines()[0][:200]}
    return {"has_module": True, "actions": [name for name in MODULE_ACTIONS if callable(getattr(module, name, None))]}


def create_site(site_key: str, display_name: str, url: str, admin_username: str, admin_password: str) -> None:
    """Add a portal. Raises ValueError with a message the control panel can show as-is."""
    site_key = (site_key or "").strip().lower()
    display_name = (display_name or "").strip()
    url = (url or "").strip()
    if not display_name:
        raise ValueError("Give the portal a name")
    if not SITE_KEY_PATTERN.match(site_key):
        raise ValueError("The key must start with a letter and use only lowercase letters, digits and _ (2–40 characters)")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Enter the portal's full address, starting with https://")
    if not admin_username or not admin_password:
        raise ValueError("Enter the operator username and password the worker should sign in with")
    t = site_credentials
    with engine.begin() as conn:
        if conn.execute(select(t.c.site).where(t.c.site == site_key)).first():
            raise ValueError(f"A portal with the key '{site_key}' already exists")
        conn.execute(t.insert().values(
            site=site_key, display_name=display_name, url=url,
            admin_username=admin_username, admin_password=admin_password, is_active=True,
        ))
    logger.info(f"[{site_key}] Portal added: {display_name} ({parsed.netloc})")


def delete_site(site_key: str) -> None:
    with engine.begin() as conn:
        conn.execute(delete(site_credentials).where(site_credentials.c.site == site_key))
    logger.info(f"[{site_key}] Portal removed")
