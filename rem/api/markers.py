from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.schemas import MarkerCreate, MarkerOut, MarkerUpdate
from rem.services import markers as svc
from rem.services import resources as resource_svc
from rem_shared.enums import Role

router = APIRouter(tags=["markers"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


@router.get("/api/markers", response_model=list[MarkerOut])
def list_markers(_: Staff, db: DB, event_id: int | None = None):
    """Markers of the event (default: active)."""
    eid = run(resource_svc.resolve_event_id, db, event_id)
    return svc.list_markers(db, eid)


@router.post("/api/markers", response_model=MarkerOut, status_code=201)
def create_marker(body: MarkerCreate, user: Staff, db: DB):
    return run(svc.create_marker, db, body, user.id)


@router.get("/api/markers/{marker_id}", response_model=MarkerOut)
def get_marker(marker_id: int, _: Staff, db: DB):
    return run(svc.get_marker, db, marker_id)


@router.patch("/api/markers/{marker_id}", response_model=MarkerOut)
def update_marker(marker_id: int, body: MarkerUpdate, user: Staff, db: DB):
    return run(svc.update_marker, db, marker_id, body, user.id)


@router.delete("/api/markers/{marker_id}", status_code=204)
def delete_marker(marker_id: int, user: Staff, db: DB):
    run(svc.delete_marker, db, marker_id, user.id)
