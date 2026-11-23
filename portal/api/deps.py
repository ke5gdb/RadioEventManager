from __future__ import annotations

import hmac
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from portal.config import Settings
from portal.notify import FeedNotifier


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.sessionmaker() as session:
        yield session


def get_notifier(request: Request) -> FeedNotifier:
    return request.app.state.notifier


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
DbDep = Annotated[Session, Depends(get_db)]
NotifierDep = Annotated[FeedNotifier, Depends(get_notifier)]


def client_ip(request: Request, settings: SettingsDep) -> str:
    if settings.TRUST_PROXY_HEADERS:
        fwd = request.headers.get("x-forwarded-for", "")
        # The proxy appends the address it saw; earlier entries are client-controlled.
        last = fwd.split(",")[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


def require_sync(request: Request, settings: SettingsDep) -> None:
    """Bearer-secret auth for the Pi's /sync/* calls."""
    secret = settings.SYNC_SECRET
    if not secret:
        raise HTTPException(503, "sync is not configured on this server")
    auth = request.headers.get("authorization", "")
    scheme, _, given = auth.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        given.strip().encode(), secret.encode()
    ):
        raise HTTPException(401, "bad sync credentials", headers={"WWW-Authenticate": "Bearer"})
