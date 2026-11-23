"""Portal link status for the operator header (T22)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from rem import auth
from rem.db import utcnow
from rem.models import User
from rem.schemas import SyncStatusOut
from rem_shared.enums import Role

router = APIRouter(tags=["sync"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]


@router.get("/api/sync/status", response_model=SyncStatusOut)
def sync_status(request: Request, _: Staff) -> SyncStatusOut:
    client = getattr(request.app.state, "portal_sync", None)
    if client is None:
        return SyncStatusOut(enabled=False, state="off", server_time=utcnow())
    return client.status()
