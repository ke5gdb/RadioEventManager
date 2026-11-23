from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.schemas import (
    CardAssignIn,
    CardCreate,
    CardEventOut,
    CardNoteIn,
    CardOut,
    CardResult,
    CardSnoozeIn,
    CardStatusIn,
    CardUpdate,
)
from rem.services import card_snooze as snooze_svc
from rem.services import cards as svc
from rem.services import resources as resource_svc
from rem_shared.enums import CardStatus, CardType, Role

router = APIRouter(tags=["cards"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


def _result(db: Session, change: svc.CardChange) -> CardResult:
    return svc.result_out(db, change)


@router.get("/api/cards", response_model=list[CardOut])
def list_cards(
    _: Staff,
    db: DB,
    event_id: int | None = None,
    status: Annotated[list[CardStatus] | None, Query()] = None,
    type: Annotated[list[CardType] | None, Query()] = None,
    resource_id: int | None = None,
):
    """Cards of the event (default: active), by number. Repeat ``status``/``type`` to filter."""
    eid = run(resource_svc.resolve_event_id, db, event_id)
    cards = svc.list_cards(db, eid, statuses=status, types=type, resource_id=resource_id)
    return svc.list_out(db, cards)


@router.post("/api/cards", response_model=CardResult, status_code=201)
def create_card(body: CardCreate, user: Staff, db: DB):
    return _result(db, run(svc.create_card, db, body, user.id))


@router.get("/api/cards/{card_id}", response_model=CardOut)
def get_card(card_id: int, _: Staff, db: DB):
    return svc.card_out(db, run(svc.get_card, db, card_id))


@router.patch("/api/cards/{card_id}", response_model=CardResult)
def update_card(card_id: int, body: CardUpdate, user: Staff, db: DB):
    """Edit fields; ``location`` replaces the location (may return route ``candidates``)."""
    return _result(db, run(svc.update_card, db, card_id, body, user.id))


@router.post("/api/cards/{card_id}/status", response_model=CardResult)
def move_status(card_id: int, body: CardStatusIn, user: Staff, db: DB):
    """Forward any number of steps or back one. ``complete`` needs a ``resolution``."""
    return _result(db, run(svc.move_status, db, card_id, body.status, body.resolution, user.id))


@router.post("/api/cards/{card_id}/assign", response_model=CardResult)
def assign(card_id: int, body: CardAssignIn, user: Staff, db: DB):
    """Assign/reassign a resource (``null`` unassigns). Over capacity returns ``warnings``."""
    return _result(db, run(svc.assign, db, card_id, body.resource_id, user.id))


@router.post("/api/cards/{card_id}/notes", response_model=CardResult, status_code=201)
def add_note(card_id: int, body: CardNoteIn, user: Staff, db: DB):
    return _result(db, run(svc.add_note, db, card_id, body.text, user.id))


@router.get("/api/cards/{card_id}/timeline", response_model=list[CardEventOut])
def timeline(card_id: int, _: Staff, db: DB):
    return run(svc.timeline, db, card_id)


@router.post("/api/cards/{card_id}/snooze", response_model=CardResult)
def snooze(card_id: int, body: CardSnoozeIn, user: Staff, db: DB):
    """Snooze for ``minutes`` (5/10/15/30 or custom) or ``until`` a time. Status is unchanged; the
    server wakes the card at expiry and publishes ``card.upsert``."""
    return _result(db, run(snooze_svc.snooze, db, card_id, body, user.id))


@router.post("/api/cards/{card_id}/unsnooze", response_model=CardResult)
def unsnooze(card_id: int, user: Staff, db: DB):
    return _result(db, run(snooze_svc.unsnooze, db, card_id, user.id))
