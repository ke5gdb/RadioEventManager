from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.services import resources as resource_svc
from rem.services import stats as svc
from rem_shared.enums import Role

router = APIRouter(tags=["stats"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


@router.get("/api/events/{event_id}/stats")
def event_stats(event_id: int, _: Staff, db: DB) -> dict:
    return run(svc.compute_stats, db, event_id)


@router.get("/api/stats")
def active_event_stats(_: Staff, db: DB, event_id: int | None = None) -> dict:
    """Stats for the given event (default: the active one)."""
    eid = run(resource_svc.resolve_event_id, db, event_id)
    return run(svc.compute_stats, db, eid)
