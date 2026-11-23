from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.schemas import ActivityLogOut
from rem.services import log_export as svc
from rem.services import resources as resource_svc
from rem_shared.enums import Role

router = APIRouter(tags=["log"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


class LogEntryIn(BaseModel):
    text: str
    card_id: int | None = None
    resource_id: int | None = None
    event_id: int | None = None


@router.get("/api/log", response_model=list[ActivityLogOut])
def list_log(
    _: Staff,
    db: DB,
    event_id: int | None = None,
    card_id: int | None = None,
    resource_id: int | None = None,
    user_id: int | None = None,
):
    """Activity log of the event (default: active), oldest first."""
    eid = run(resource_svc.resolve_event_id, db, event_id)
    return svc.list_log(db, eid, card_id=card_id, resource_id=resource_id, user_id=user_id)


@router.post("/api/log", response_model=ActivityLogOut, status_code=201)
def add_entry(body: LogEntryIn, user: Staff, db: DB):
    """Manual log entry (``auto = false``)."""
    eid = run(resource_svc.resolve_event_id, db, body.event_id)
    return run(
        svc.add_manual_entry,
        db,
        eid,
        body.text,
        user.id,
        card_id=body.card_id,
        resource_id=body.resource_id,
    )


def _download(text: str, name: str) -> Response:
    return Response(
        text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/api/events/{event_id}/export/log.csv")
def export_log_csv(event_id: int, _: Staff, db: DB):
    return _download(run(svc.log_csv, db, event_id), f"event-{event_id}-log.csv")


@router.get("/api/events/{event_id}/export/cards.csv")
def export_cards_csv(event_id: int, _: Staff, db: DB):
    return _download(run(svc.cards_csv, db, event_id), f"event-{event_id}-cards.csv")


@router.get("/api/events/{event_id}/export/log.html", response_class=HTMLResponse)
def export_log_html(event_id: int, user: Staff, db: DB):
    """Printable ICS-214-style activity log."""
    return HTMLResponse(run(svc.log_printable_html, db, event_id, user.callsign))
