from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.schemas import (
    PositionOut,
    ResourceCreate,
    ResourceOut,
    ResourceUpdate,
    TrackerCreate,
    TrackerOut,
    TrackerUpdate,
)
from rem.services import resources as svc
from rem_shared.enums import Role

router = APIRouter(tags=["resources"])
# Admins and operators (i.e. any signed-in user) manage resources and trackers.
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


def _out(db: Session, resource) -> ResourceOut:
    return svc.resource_out(db, resource)


@router.get("/api/resources", response_model=list[ResourceOut])
def list_resources(_: Staff, db: DB, event_id: int | None = None):
    """Resources of the given event (default: the active event)."""
    eid = run(svc.resolve_event_id, db, event_id)
    return svc.list_out(db, svc.list_resources(db, eid))


@router.post("/api/resources", response_model=ResourceOut, status_code=201)
def create_resource(body: ResourceCreate, user: Staff, db: DB):
    return _out(db, run(svc.create_resource, db, body, user.id))


@router.get("/api/resources/{resource_id}", response_model=ResourceOut)
def get_resource(resource_id: int, _: Staff, db: DB):
    return _out(db, run(svc.get_resource, db, resource_id))


@router.patch("/api/resources/{resource_id}", response_model=ResourceOut)
def update_resource(resource_id: int, body: ResourceUpdate, user: Staff, db: DB):
    return _out(db, run(svc.update_resource, db, resource_id, body, user.id))


@router.delete("/api/resources/{resource_id}", status_code=204)
def delete_resource(resource_id: int, user: Staff, db: DB):
    run(svc.delete_resource, db, resource_id, user.id)


@router.post("/api/resources/{resource_id}/driver-link", response_model=ResourceOut)
def make_driver_link(resource_id: int, user: Staff, db: DB):
    """Generate the driver link token, or regenerate it (revoking the previous link)."""
    return _out(db, run(svc.set_driver_token, db, resource_id, user.id))


@router.delete("/api/resources/{resource_id}/driver-link", response_model=ResourceOut)
def revoke_driver_link(resource_id: int, user: Staff, db: DB):
    return _out(db, run(svc.set_driver_token, db, resource_id, user.id, revoke=True))


@router.get("/api/resources/{resource_id}/positions", response_model=list[PositionOut])
def recent_positions(
    resource_id: int, _: Staff, db: DB, minutes: Annotated[int, Query(ge=1, le=1440)] = 30
):
    """Position reports of the last ``minutes`` (default 30), oldest first: the breadcrumb trail."""
    return run(svc.recent_positions, db, resource_id, minutes)


@router.get("/api/resources/{resource_id}/trackers", response_model=list[TrackerOut])
def list_resource_trackers(resource_id: int, _: Staff, db: DB):
    resource = run(svc.get_resource, db, resource_id)
    return svc.list_trackers(db, resource.event_id, resource_id=resource.id)


@router.post("/api/resources/{resource_id}/trackers", response_model=TrackerOut, status_code=201)
def add_tracker(resource_id: int, body: TrackerCreate, user: Staff, db: DB):
    return run(svc.add_tracker, db, resource_id, body, user.id)


@router.get("/api/trackers", response_model=list[TrackerOut])
def list_trackers(_: Staff, db: DB, unassigned: bool | None = None, event_id: int | None = None):
    """Trackers of the event (default: active). ``unassigned=true`` = heard but not mapped yet."""
    eid = run(svc.resolve_event_id, db, event_id)
    return svc.list_trackers(db, eid, unassigned=unassigned)


@router.patch("/api/trackers/{tracker_id}", response_model=TrackerOut)
def reassign_tracker(tracker_id: int, body: TrackerUpdate, user: Staff, db: DB):
    """Reassign a tracker to another resource, or unassign it with ``{"resource_id": null}``."""
    return run(svc.reassign_tracker, db, tracker_id, body.resource_id, user.id)
