from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from rem import auth, realtime
from rem.db import get_db
from rem.models import User
from rem.schemas import EventCreate, EventOut, EventUpdate
from rem.services import events as svc
from rem_shared.enums import EventStatus, Role

router = APIRouter(prefix="/api/events", tags=["events"])
Admin = Annotated[User, Depends(auth.require_role(Role.ADMIN))]
AnyUser = Annotated[User, Depends(auth.require_user)]
DB = Annotated[Session, Depends(get_db)]


def _run(fn, db: Session, *args):
    """Run a service call, commit, and translate business errors to HTTP errors."""
    try:
        result = fn(db, *args)
    except svc.EventError as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    db.commit()
    return result


# Reads are open to any signed-in user (operators need the active event); writes are admin-only.


@router.get("", response_model=list[EventOut])
def list_events(_: AnyUser, db: DB):
    return [svc.to_out(e) for e in svc.list_events(db)]


@router.get("/active", response_model=EventOut)
def get_active(_: AnyUser, db: DB):
    event = svc.get_active(db)
    if event is None:
        raise HTTPException(status_code=404, detail="No active event")
    return svc.to_out(event)


@router.get("/{event_id}", response_model=EventOut)
def get_event(event_id: int, _: AnyUser, db: DB):
    return svc.to_out(_run(svc.get_event, db, event_id))


@router.post("", response_model=EventOut, status_code=201)
def create_event(body: EventCreate, _: Admin, db: DB):
    return svc.to_out(_run(svc.create_event, db, body))


@router.patch("/{event_id}", response_model=EventOut)
def update_event(event_id: int, body: EventUpdate, user: Admin, db: DB):
    return svc.to_out(_run(svc.update_event, db, event_id, body, user.id))


@router.delete("/{event_id}", status_code=204)
def delete_event(event_id: int, _: Admin, db: DB):
    _run(svc.delete_event, db, event_id)


@router.post("/{event_id}/activate", response_model=EventOut)
def activate_event(event_id: int, user: Admin, db: DB):
    event = _run(svc.activate_event, db, event_id, user.id)
    realtime.set_active_event(event.id)
    return svc.to_out(event)


@router.post("/{event_id}/archive", response_model=EventOut)
def archive_event(event_id: int, user: Admin, db: DB):
    was_active = svc.get_event(db, event_id).status == EventStatus.ACTIVE
    event = _run(svc.archive_event, db, event_id, user.id)
    if was_active:
        realtime.set_active_event(None)
    return svc.to_out(event)


@router.post("/{event_id}/portal-token/regenerate", response_model=EventOut)
def regenerate_portal_token(event_id: int, _: Admin, db: DB):
    return svc.to_out(_run(svc.regenerate_portal_token, db, event_id))
