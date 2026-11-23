"""SAG driver view (T24): the per-resource driver feed and idempotent driver actions.

No FastAPI imports. The same functions serve the Pi-local API (``rem/api/driver.py``) and the VPS
relay (T33, which pushes :func:`feed_for_resource` and applies pulled actions with
:func:`apply_action`).

Rules (ARCHITECTURE "Driver view"; TASKS T24):

* A driver link token identifies exactly one resource. Unknown or revoked tokens, and tokens of an
  archived event, are "not found".
* The feed holds only that resource's own **open** cards (``assigned`` / ``in_route``).
* Actions carry a client-generated ``action_id`` (unique). Replaying an id returns the stored
  result and changes nothing, so the driver page can retry until it hears back.
* An action is rejected (stored with ``reject_reason``, plus a timeline note on the card) when the
  card is no longer assigned to this resource or the transition doesn't fit the card's status.
  Accepted actions go through the cards service, attributed "via driver link (<resource>)".
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from rem.db import utcnow
from rem.models import Card, CardEvent, DriverAction, Event, Marker, Resource, Route, User
from rem.services import cards as card_svc
from rem.services import geometry as geo
from rem.services import log as log_svc
from rem.services import resources as resource_svc
from rem.services.errors import ServiceError
from rem_shared.enums import CardEventKind, CardStatus, DriverActionKind, EventStatus, Resolution
from rem_shared.public import (
    DriverActionIn,
    DriverActionResult,
    DriverCard,
    DriverEvent,
    DriverFeed,
    DriverNote,
    DriverResource,
)

RECENT_ACTIONS = 50
_KIND_LABEL = {
    DriverActionKind.PICKED_UP: "Picked up",
    DriverActionKind.COMPLETE: "Complete",
    DriverActionKind.NOTE: "Note",
}


def driver_actor(resource: Resource) -> str:
    return f"via driver link ({resource.name})"


# --- lookups ----------------------------------------------------------------------------------


def resource_for_token(session: Session, token: str) -> Resource:
    """The resource a driver link points at, or a 404 ServiceError."""
    resource = (
        session.scalar(select(Resource).where(Resource.driver_token == token)) if token else None
    )
    if resource is not None:
        event = session.get(Event, resource.event_id)
        if event is not None and event.status != EventStatus.ARCHIVED:
            return resource
    raise ServiceError("Driver link not found or revoked", 404)


def _result(row: DriverAction) -> DriverActionResult:
    return DriverActionResult(
        action_id=row.action_id,
        card_id=row.card_id if row.card_id is not None else row.payload_json.get("card_id"),
        kind=row.kind.value,
        status="applied" if row.applied else "rejected",
        reason=row.reject_reason,
        at=row.received_at,
    )


# --- feed -------------------------------------------------------------------------------------


def _notes(session: Session, card_ids: list[int]) -> dict[int, list[DriverNote]]:
    out: dict[int, list[DriverNote]] = {cid: [] for cid in card_ids}
    if not card_ids:
        return out
    rows = session.execute(
        select(CardEvent, User.callsign)
        .outerjoin(User, User.id == CardEvent.user_id)
        .where(CardEvent.card_id.in_(card_ids), CardEvent.kind == CardEventKind.NOTE)
        .order_by(CardEvent.id)
    )
    for entry, callsign in rows:
        data = entry.data_json or {}
        out[entry.card_id].append(
            DriverNote(at=entry.at, text=str(data.get("text", "")), by=callsign or data.get("by"))
        )
    return out


def _names(session: Session, model, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict(session.execute(select(model.id, model.name).where(model.id.in_(ids))).all())


def feed_for_resource(session: Session, resource: Resource) -> DriverFeed:
    """The driver view of one resource: its seats and its own open cards, nothing else."""
    event = session.get(Event, resource.event_id)
    assert event is not None
    cards = card_svc.list_cards(
        session,
        resource.event_id,
        statuses=list(resource_svc.OPEN_STATUSES),
        resource_id=resource.id,
    )
    cards.sort(key=lambda c: (card_svc.urgency_rank(c), c.number))  # medical/emergency first
    seats_used = resource_svc.card_usage(session, [resource.id])[resource.id][0]
    routes = _names(session, Route, {c.route_id for c in cards if c.route_id is not None})
    markers = _names(session, Marker, {c.marker_id for c in cards if c.marker_id is not None})
    notes = _notes(session, [c.id for c in cards])
    actions = session.scalars(
        select(DriverAction)
        .where(DriverAction.resource_id == resource.id)
        .order_by(DriverAction.id.desc())
        .limit(RECENT_ACTIONS)
    )
    return DriverFeed(
        as_of=utcnow(),
        event=DriverEvent(
            name=event.name,
            units=event.units.value,
            timezone=event.timezone,
            net_control_phone=event.net_control_phone,
        ),
        resource=DriverResource(
            id=resource.id,
            name=resource.name,
            type=resource.type.value,
            label=resource.label,
            seats_total=resource.seats_total,
            seats_used=seats_used,
            driver_name=resource.driver_name,
            vehicle_desc=resource.vehicle_desc,
        ),
        cards=[
            DriverCard(
                id=c.id,
                number=c.number,
                type=c.type.value,
                subtype=c.subtype,
                status=c.status.value,
                is_medical=c.is_medical,
                bib=c.bib,
                party_size=c.party_size,
                callback_phone=c.callback_phone,
                description=c.description,
                lat=c.lat,
                lon=c.lon,
                location_text=c.location_text,
                route_name=routes.get(c.route_id) if c.route_id is not None else None,
                route_mile=(
                    round(geo.to_units(c.route_mile_m, event.units), 2)
                    if c.route_mile_m is not None
                    else None
                ),
                marker_name=markers.get(c.marker_id) if c.marker_id is not None else None,
                notes=notes[c.id],
                recipient=c.recipient,
                requester_name=c.requester_name,
                precedence=str(c.precedence) if c.precedence else None,
            )
            for c in cards
        ],
        actions=[_result(a) for a in actions],
    )


def driver_feed(session: Session, token: str) -> DriverFeed:
    return feed_for_resource(session, resource_for_token(session, token))


# --- actions ----------------------------------------------------------------------------------


def _reject_reason(resource: Resource, card: Card | None, kind: DriverActionKind) -> str | None:
    if card is None:
        return "Card not found"
    label = f"#{card.number}"
    if card.assigned_resource_id != resource.id:
        return f"{label} is no longer assigned to {resource.name}"
    if kind == DriverActionKind.PICKED_UP:
        if card.status == CardStatus.IN_ROUTE:
            return f"{label} is already picked up"
        if card.status != CardStatus.ASSIGNED:
            return f"{label} is already complete"
    elif kind == DriverActionKind.COMPLETE and card.status not in resource_svc.OPEN_STATUSES:
        return f"{label} is already complete"
    return None


def apply_action(session: Session, token: str, data: DriverActionIn) -> DriverActionResult:
    """Apply one driver action exactly once. Returns ``applied`` or ``rejected``; a replayed
    ``action_id`` returns the original result without doing anything again."""
    resource = resource_for_token(session, token)
    kind = DriverActionKind(data.kind)
    note = (data.note or "").strip()
    if kind == DriverActionKind.NOTE and not note:
        raise ServiceError("Note text is required", 422)

    # Take the database write lock before looking for the action id, so two deliveries of the
    # same action (e.g. a retry racing the original) serialize and only one applies it.
    session.execute(
        update(Resource)
        .where(Resource.id == resource.id)
        .values(name=Resource.name)
        .execution_options(synchronize_session=False)
    )
    existing = session.scalar(select(DriverAction).where(DriverAction.action_id == data.action_id))
    if existing is not None:
        if existing.resource_id != resource.id:
            raise ServiceError("action_id was already used by another driver link", 409)
        return _result(existing)

    card = session.get(Card, data.card_id)
    if card is not None and card.event_id != resource.event_id:
        card = None
    reason = _reject_reason(resource, card, kind)
    row = DriverAction(
        action_id=data.action_id,
        resource_id=resource.id,
        card_id=card.id if card is not None else None,
        kind=kind,
        payload_json={"card_id": data.card_id, **({"note": note} if note else {})},
        received_at=utcnow(),
        applied=reason is None,
        reject_reason=reason,
    )
    session.add(row)
    session.flush()

    actor = driver_actor(resource)
    if reason is None:
        assert card is not None
        if kind == DriverActionKind.PICKED_UP:
            card_svc.move_status(session, card.id, CardStatus.IN_ROUTE, None, None, actor=actor)
        elif kind == DriverActionKind.COMPLETE:
            card_svc.move_status(
                session, card.id, CardStatus.COMPLETE, Resolution.COMPLETED, None, actor=actor
            )
        else:
            card_svc.add_note(session, card.id, note, None, actor=actor)
    elif card is not None:
        # Keep the rejection on the card's timeline so net control sees the driver tried.
        what = _KIND_LABEL[kind] + (f' "{note}"' if note else "")
        card_svc.add_note(
            session, card.id, f"Driver action rejected ({what}): {reason}", None, actor=actor
        )
    else:
        log_svc.add_log(
            session,
            resource.event_id,
            f"Driver action rejected ({_KIND_LABEL[kind]}, card {data.card_id}) {actor}: {reason}",
            resource_id=resource.id,
        )
    return _result(row)
