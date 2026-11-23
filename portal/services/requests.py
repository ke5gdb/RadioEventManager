"""Public SAG request portal: form info, submissions (rate limit + bib dedupe), status view."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from portal.config import Settings
from portal.models import FeedEntry, PortalEvent, RateHit, Submission, SubmissionNote
from portal.schemas import (
    PortalInfo,
    PortalRequestIn,
    PortalRouteOut,
    PortalStatusOut,
    SagPosition,
)
from rem_shared.enums import CardStatus, EventStatus
from rem_shared.portal import build_status, choice_groups, repeat_note_text

# One writer at a time for the check-then-insert of rate limit + bib dedupe (single-process app).
submit_lock = threading.Lock()


class PortalClosed(Exception):
    def __init__(self, phone: str | None) -> None:
        super().__init__("portal not open")
        self.phone = phone


class RateLimited(Exception):
    def __init__(self, phone: str | None) -> None:
        super().__init__("too many requests")
        self.phone = phone


@dataclass
class SubmitResult:
    submission_id: str
    status_token: str
    deduped: bool


def current_event(session: Session) -> PortalEvent | None:
    return session.scalars(select(PortalEvent).where(PortalEvent.current.is_(True))).first()


def event_by_token(session: Session, token: str) -> PortalEvent | None:
    return session.scalars(select(PortalEvent).where(PortalEvent.portal_token == token)).first()


def effective_test_mode(settings: Settings, event: PortalEvent | None) -> bool:
    """Env PORTAL_TEST_MODE or the event's synced per-event flag."""
    return bool(settings.TEST_MODE or (event is not None and event.test_mode))


def is_open(event: PortalEvent | None) -> bool:
    return bool(
        event is not None
        and event.current
        and event.status == EventStatus.ACTIVE
        and event.portal_open
    )


def contact_phone(session: Session, event: PortalEvent | None, fallback: str = "") -> str | None:
    """Net control phone for the 'portal not open' page (the link's event, else the current one)."""
    if event is not None and event.net_control_phone:
        return event.net_control_phone
    cur = current_event(session)
    if cur is not None and cur.net_control_phone:
        return cur.net_control_phone
    return fallback or None


def portal_info(session: Session, token: str, fallback_phone: str = "") -> PortalInfo:
    event = event_by_token(session, token)
    phone = contact_phone(session, event, fallback_phone)
    if not is_open(event):
        return PortalInfo(
            open=False, event_name=event.name if event else None, net_control_phone=phone
        )
    assert event is not None
    return PortalInfo(
        open=True,
        event_name=event.name,
        net_control_phone=phone,
        units=event.units,
        routes=[PortalRouteOut(**r) for r in event.routes_json or []],
        choices=choice_groups(),
    )


def _new_id() -> str:
    return secrets.token_hex(16)


def _route_name(event: PortalEvent, route_id: int | None) -> str | None:
    for r in event.routes_json or []:
        if r.get("id") == route_id:
            return r.get("name")
    return None


def _open_request(session: Session, event_id: int, bib: str) -> Submission | None:
    return session.scalars(
        select(Submission)
        .where(
            Submission.event_id == event_id,
            Submission.bib == bib,
            Submission.status != CardStatus.COMPLETE,
            Submission.purged_at.is_(None),
        )
        .order_by(Submission.submitted_at.desc())
    ).first()


def submit_request(
    session: Session,
    token: str,
    data: PortalRequestIn,
    ip_hash: str,
    now: datetime,
    *,
    rate_count: int | None = 3,
    rate_window: timedelta = timedelta(minutes=10),
    fallback_phone: str = "",
) -> SubmitResult:
    """Accept a portal request. The caller commits (and then wakes the Pi's long-poll).

    Raises PortalClosed if the link's event isn't active with the portal open, RateLimited after
    ``rate_count`` accepted submissions from the same client within ``rate_window``. A bib that
    already has an open request gets a note on it instead of a second request.
    """
    event = event_by_token(session, token)
    if not is_open(event):
        raise PortalClosed(contact_phone(session, event, fallback_phone))
    assert event is not None
    if rate_count is not None:  # None = test mode: no per-IP limit
        hits = session.scalar(
            select(func.count())
            .select_from(RateHit)
            .where(RateHit.ip_hash == ip_hash, RateHit.at > now - rate_window)
        )
        if (hits or 0) >= rate_count:
            raise RateLimited(contact_phone(session, event, fallback_phone))
        session.add(RateHit(ip_hash=ip_hash, at=now))

    route_name = _route_name(event, data.route_id)
    route_id = data.route_id if route_name is not None else None
    existing = _open_request(session, event.id, data.bib)
    if existing is not None:
        note = SubmissionNote(
            id=_new_id(),
            submission_id=existing.id,
            text=repeat_note_text(data, route_name),
            at=now,
        )
        session.add(note)
        session.add(
            FeedEntry(
                event_id=event.id,
                kind="note",
                submission_id=existing.id,
                note_id=note.id,
                created_at=now,
            )
        )
        session.flush()
        return SubmitResult(existing.id, existing.status_token, deduped=True)

    sub = Submission(
        id=_new_id(),
        event_id=event.id,
        status_token=secrets.token_urlsafe(18),
        bib=data.bib,
        callback_phone=data.callback_phone,
        subtype=data.subtype.value,
        party_size=data.party_size,
        description=data.description,
        lat=data.lat,
        lon=data.lon,
        accuracy_m=data.accuracy_m,
        location_text=data.location_text,
        route_id=route_id,
        route_name=route_name,
        submitted_at=now,
        status=CardStatus.REQUESTED.value,
        requester_name=data.requester_name,
        for_someone_else=data.for_someone_else,
    )
    session.add(sub)
    session.add(
        FeedEntry(event_id=event.id, kind="submission", submission_id=sub.id, created_at=now)
    )
    session.flush()
    return SubmitResult(sub.id, sub.status_token, deduped=False)


# --- status page ---------------------------------------------------------------------------------

SagLookup = Callable[[Session, int, int], SagPosition | None]


def status_view(
    session: Session, status_token: str, sag_lookup: SagLookup, now: datetime
) -> PortalStatusOut | None:
    sub = session.scalars(select(Submission).where(Submission.status_token == status_token)).first()
    if sub is None:
        return None
    # A repeat request reopened on the Pi after this card was closed: show the newest card.
    for _ in range(50):
        nxt = session.get(Submission, sub.followed_by) if sub.followed_by else None
        if nxt is None or nxt.id == sub.id:
            break
        sub = nxt
    event = session.get(PortalEvent, sub.event_id)
    assert event is not None
    sag = None
    if sub.status == CardStatus.ASSIGNED.value and sub.assigned_resource_id is not None:
        sag = sag_lookup(session, sub.event_id, sub.assigned_resource_id)
    return build_status(
        event_name=event.name,
        net_control_phone=event.net_control_phone,
        timezone=event.timezone,
        card_number=sub.card_number,
        bib=sub.bib,
        subtype=sub.subtype,
        party_size=sub.party_size,
        status=sub.status,
        resolution=sub.resolution,
        submitted_at=sub.submitted_at,
        assigned_at=sub.assigned_at,
        in_route_at=sub.in_route_at,
        completed_at=sub.completed_at,
        sag_name=sub.assigned_resource_name,
        requester_lat=sub.lat,
        requester_lon=sub.lon,
        sag=sag,
        now=now,
        details_purged=sub.purged_at is not None,
        sag_driver_name=sub.assigned_driver_name,
        sag_vehicle=sub.assigned_vehicle_desc,
        request_url=f"/e/{event.portal_token}" if is_open(event) else None,
    )
