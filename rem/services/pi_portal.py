"""The Pi's own SAG request portal, for riders on the Pi's Wi-Fi/LAN.

It serves the same shared pages and JSON shapes as the VPS portal (``rem_shared/portal.py``),
side by side with it, and needs no VPS: requests become cards in-process, through the same path
T22's import uses (``portal_sync.create_portal_card``).

* Open whenever the link's event is **active**. ``portal_open`` is ignored here; it only controls
  the VPS portal.
* No login: the portal token (form) and the status token (status page) in the URL are the access
  control.
* One open request per bib: a repeat becomes a note on the open portal card, and a repeat after
  that card completed opens a new card linked to it (``repeat_of_submission_id``, same status
  token), as T22 does for VPS repeats.
* Per-IP rate limit (in memory) unless the event's ``portal_test_mode`` is on.
* Each request gets a ``portal_links`` row with ``local = True`` and a Pi-made ``pi-...`` id; the
  status channel never pushes those to the VPS.
"""

from __future__ import annotations

import secrets
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.models import Card, Event, PortalLink, Resource, Route
from rem.services import cards as card_svc
from rem.services import events as event_svc
from rem.services import portal_sync
from rem.services.public_state import resource_position
from rem_shared.enums import CardStatus, EventStatus
from rem_shared.portal import (
    PortalInfo,
    PortalRequestIn,
    PortalRouteOut,
    PortalStatusOut,
    SagPosition,
    build_status,
    choice_groups,
    repeat_note_text,
)
from rem_shared.sync import PortalSubmission

LOCAL_ID_PREFIX = "pi-"
RATE_LIMIT_COUNT = 3  # same limits as the VPS portal
RATE_LIMIT_WINDOW = timedelta(minutes=10)

# One writer at a time for the check-then-insert of rate limit + bib dedupe.
submit_lock = threading.Lock()


class PortalClosed(Exception):
    def __init__(self, phone: str | None) -> None:
        super().__init__("portal not open")
        self.phone = phone


class RateLimited(Exception):
    def __init__(self, phone: str | None) -> None:
        super().__init__("too many requests")
        self.phone = phone


class RateLimiter:
    """At most ``count`` submissions per client key within ``window`` (in memory: a restart
    forgets the counts, which is fine for abuse protection on the event LAN)."""

    def __init__(self, count: int = RATE_LIMIT_COUNT, window: timedelta = RATE_LIMIT_WINDOW):
        self.count = count
        self.window = window
        self._hits: dict[str, deque[datetime]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: datetime) -> bool:
        """Record a submission; False (and nothing recorded) when over the limit."""
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.count:
                return False
            hits.append(now)
            return True


@dataclass
class SubmitResult:
    status_token: str
    card_id: int
    deduped: bool


# --- event / info ----------------------------------------------------------------------------


def event_by_token(session: Session, token: str) -> Event | None:
    if not token:
        return None
    return session.scalars(select(Event).where(Event.portal_token == token)).first()


def is_open(event: Event | None) -> bool:
    """Open while the event is active; ``portal_open`` only controls the VPS portal."""
    return event is not None and event.status == EventStatus.ACTIVE


def is_test_mode(event: Event | None) -> bool:
    return bool(event is not None and (event.settings_json or {}).get("portal_test_mode", False))


def contact_phone(session: Session, event: Event | None) -> str | None:
    """Net control phone: the link's event, else the active one."""
    if event is not None and event.net_control_phone:
        return event.net_control_phone
    active = event_svc.get_active(session)
    return active.net_control_phone if active is not None and active.net_control_phone else None


def portal_info(session: Session, token: str) -> PortalInfo:
    event = event_by_token(session, token)
    phone = contact_phone(session, event)
    if not is_open(event):
        return PortalInfo(
            open=False, event_name=event.name if event else None, net_control_phone=phone
        )
    assert event is not None
    routes = session.scalars(select(Route).where(Route.event_id == event.id).order_by(Route.id))
    return PortalInfo(
        open=True,
        event_name=event.name,
        net_control_phone=phone,
        units=str(event.units),
        routes=[
            PortalRouteOut(**portal_sync._sync_route(r).model_dump()) for r in routes if r.visible
        ],
        choices=choice_groups(),
        test_mode=is_test_mode(event),
    )


# --- submit ----------------------------------------------------------------------------------


def _route_hint(session: Session, event: Event, route_id: int | None) -> Route | None:
    if route_id is None:
        return None
    route = session.get(Route, route_id)
    return route if route is not None and route.event_id == event.id and route.visible else None


def _latest_for_bib(session: Session, event_id: int, bib: str) -> tuple[PortalLink, Card] | None:
    """This bib's newest portal card in the event (from either portal) and its link."""
    row = session.execute(
        select(PortalLink, Card)
        .join(Card, PortalLink.card_id == Card.id)
        .where(PortalLink.event_id == event_id, Card.bib == bib)
        .order_by(Card.id.desc())
        .limit(1)
    ).first()
    return (row[0], row[1]) if row is not None else None


def submit_request(
    session: Session,
    token: str,
    data: PortalRequestIn,
    client_key: str,
    now: datetime,
    limiter: RateLimiter | None,
) -> SubmitResult:
    """Accept a request from the Pi's portal. The caller commits (which publishes the card).

    Raises PortalClosed unless the link's event is active, RateLimited when ``limiter`` (None in
    test mode) refuses ``client_key``."""
    event = event_by_token(session, token)
    if not is_open(event):
        raise PortalClosed(contact_phone(session, event))
    assert event is not None
    if limiter is not None and not is_test_mode(event) and not limiter.hit(client_key, now):
        raise RateLimited(contact_phone(session, event))

    hint = _route_hint(session, event, data.route_id)
    latest = _latest_for_bib(session, event.id, data.bib)
    if latest is not None and latest[1].status != CardStatus.COMPLETE:
        link, card = latest
        card_svc.add_note(
            session,
            card.id,
            repeat_note_text(data, hint.name if hint else None),
            None,
            actor=portal_sync.PORTAL_ACTOR,
        )
        return SubmitResult(link.status_token, card.id, deduped=True)

    sub = PortalSubmission(
        submission_id=LOCAL_ID_PREFIX + secrets.token_hex(16),
        event_id=event.id,
        # A repeat after the bib's card completed keeps that request's status page.
        status_token=latest[0].status_token if latest else secrets.token_urlsafe(18),
        bib=data.bib,
        callback_phone=data.callback_phone,
        subtype=data.subtype,
        party_size=data.party_size,
        description=data.description,
        lat=data.lat,
        lon=data.lon,
        accuracy_m=data.accuracy_m,
        location_text=data.location_text,
        route_id=hint.id if hint else None,
        route_name=hint.name if hint else None,
        submitted_at=now,
        requester_name=data.requester_name,
        for_someone_else=data.for_someone_else,
    )
    card = portal_sync.create_portal_card(
        session,
        event,
        sub,
        local=True,
        repeat_of_submission_id=latest[0].remote_submission_id if latest else None,
    )
    if latest is not None:
        portal_sync.note_repeat(session, latest[1], card, {})
    return SubmitResult(sub.status_token, card.id, deduped=False)


# --- status page -----------------------------------------------------------------------------


def status_view(session: Session, status_token: str, now: datetime) -> PortalStatusOut | None:
    """The status page for ``status_token`` (the newest card opened under it), or None."""
    if not status_token:
        return None
    row = session.execute(
        select(PortalLink, Card)
        .join(Card, PortalLink.card_id == Card.id)
        .where(PortalLink.status_token == status_token)
        .order_by(Card.id.desc())
        .limit(1)
    ).first()
    if row is None:
        return None
    card: Card = row[1]
    event = session.get(Event, card.event_id)
    if event is None or event.status == EventStatus.ARCHIVED:
        return None
    rid = card.assigned_resource_id
    resource = session.get(Resource, rid) if rid is not None else None
    sag = None
    if card.status == CardStatus.ASSIGNED and rid is not None:
        pos = resource_position(session, event.id, rid)
        if pos is not None:
            course = speed = None
            stale_min = int((event.settings_json or {}).get("stale_tracker_min", 10))
            seen = pos[2]
            fresh = seen is not None and now - seen <= timedelta(minutes=stale_min)
            if fresh and resource.last_course is not None and resource.last_speed is not None:
                course = round(resource.last_course) % 360
                speed = round(resource.last_speed, 1)
            sag = SagPosition(
                lat=pos[0], lon=pos[1], last_seen_at=pos[2], course=course, speed_mps=speed
            )
    return build_status(
        event_name=event.name,
        net_control_phone=event.net_control_phone,
        timezone=event.timezone,
        card_number=card.number,
        bib=card.bib,
        subtype=card.subtype or card.type.value,
        party_size=card.party_size,
        status=card.status,
        resolution=card.resolution,
        submitted_at=card.created_at,
        assigned_at=card.assigned_at,
        in_route_at=card.in_route_at,
        completed_at=card.completed_at,
        sag_name=resource.name if resource is not None else None,
        requester_lat=card.lat,
        requester_lon=card.lon,
        sag=sag,
        now=now,
        # Rider-facing: the driver's name and vehicle, never the callsign/label.
        sag_driver_name=resource.driver_name if resource is not None else None,
        sag_vehicle=resource.vehicle_desc if resource is not None else None,
        request_url=f"/e/{event.portal_token}" if is_open(event) and event.portal_token else None,
    )
