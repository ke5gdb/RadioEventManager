"""Small key/value state on the VPS (``portal_state`` table)."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from sqlalchemy.orm import Session

from portal.models import PortalState

FEED_ID = "feed_id"
LAST_PI_CONTACT = "last_pi_contact_at"


def get(session: Session, key: str) -> str | None:
    row = session.get(PortalState, key)
    return row.value if row else None


def put(session: Session, key: str, value: str) -> None:
    row = session.get(PortalState, key)
    if row is None:
        session.add(PortalState(key=key, value=value))
    else:
        row.value = value


def feed_id(session: Session) -> str:
    """Random id of this VPS database; created on first use."""
    value = get(session, FEED_ID)
    if value is None:
        value = secrets.token_hex(8)
        put(session, FEED_ID, value)
        session.flush()
    return value


def touch_pi_contact(session: Session, now: datetime) -> None:
    put(session, LAST_PI_CONTACT, now.isoformat())


def last_pi_contact(session: Session) -> datetime | None:
    value = get(session, LAST_PI_CONTACT)
    return datetime.fromisoformat(value) if value else None


def ip_hash(session: Session, ip: str) -> str:
    """Salted hash so the rate-limit table holds no raw IP addresses."""
    return hashlib.sha256(f"{feed_id(session)}:{ip}".encode()).hexdigest()
