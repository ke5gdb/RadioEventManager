"""User management (no FastAPI imports)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.models import User
from rem_shared.enums import Role

MIN_PASSWORD_LEN = 8


class UserError(ValueError):
    pass


def normalize_callsign(callsign: str) -> str:
    cs = callsign.strip().upper()
    if not cs or len(cs) > 20 or not all(c.isalnum() or c in "-/" for c in cs):
        raise UserError("invalid callsign")
    return cs


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise UserError(f"password must be at least {MIN_PASSWORD_LEN} characters")


def get_by_callsign(session: Session, callsign: str) -> User | None:
    return session.scalar(select(User).where(User.callsign == callsign.strip().upper()))


def create_user(
    session: Session,
    callsign: str,
    password: str,
    role: Role = Role.OPERATOR,
    display_name: str | None = None,
) -> User:
    from rem.auth import hash_password

    cs = normalize_callsign(callsign)
    check_password(password)
    if get_by_callsign(session, cs):
        raise UserError(f"user {cs} already exists")
    user = User(
        callsign=cs, display_name=display_name, password_hash=hash_password(password), role=role
    )
    session.add(user)
    session.flush()
    return user
