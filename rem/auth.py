"""Password hashing, signed session cookie, and FastAPI auth dependencies."""

from __future__ import annotations

from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from rem.config import get_settings
from rem.db import get_db
from rem.models import User
from rem_shared.enums import Role

COOKIE_NAME = "rem_session"
SESSION_MAX_AGE = 14 * 24 * 3600
_SALT = "rem-session-v1"

_hasher = PasswordHasher()
# Verified against when the callsign is unknown, so login timing doesn't reveal valid callsigns.
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        ok = _hasher.verify(password_hash or _DUMMY_HASH, password)
    except (VerificationError, InvalidHashError):
        return False
    return ok and password_hash is not None


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().SECRET_KEY, salt=_SALT)


def make_session_token(user_id: int) -> str:
    return _serializer().dumps({"uid": user_id})


def read_session_token(token: str | None) -> int | None:
    if not token:
        return None
    try:
        data = _serializer().loads(token, max_age=SESSION_MAX_AGE)
        return int(data["uid"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return None


def set_session_cookie(response: Response, user_id: int) -> None:
    response.set_cookie(
        COOKIE_NAME,
        make_session_token(user_id),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax")


def user_from_token(db: Session, token: str | None) -> User | None:
    """Resolve a session token to an *active* user (also used by the WebSocket in T04)."""
    uid = read_session_token(token)
    if uid is None:
        return None
    user = db.get(User, uid)
    return user if user and user.active else None


def require_user(request: Request, db: Annotated[Session, Depends(get_db)]) -> User:
    user = user_from_token(db, request.cookies.get(COOKIE_NAME))
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def require_role(*roles: Role | str):
    allowed = {Role(r) for r in roles}

    def dep(user: Annotated[User, Depends(require_user)]) -> User:
        if user.role not in allowed:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user

    return dep
