"""Resources and trackers (no FastAPI imports).

``resource_out`` computes the seat usage every UI shows (ARCHITECTURE §4). Any code that changes a
card's assignment, status or party size must publish ``resource.upsert`` via ``publish_resource``.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import realtime
from rem.db import utcnow
from rem.models import Card, Position, Resource, Tracker
from rem.schemas import (
    ResourceCreate,
    ResourceOut,
    ResourceUpdate,
    TrackerCreate,
    TrackerOut,
)
from rem.services import events as event_svc
from rem.services import log as log_svc
from rem.services.errors import ServiceError
from rem_shared.enums import CardStatus, ResourceType

OPEN_STATUSES = (CardStatus.ASSIGNED, CardStatus.IN_ROUTE)


# --- output ---------------------------------------------------------------------------------


def card_usage(session: Session, resource_ids: list[int]) -> dict[int, tuple[int, list[int]]]:
    """resource id -> (seats_used, assigned card ids). Only ``ride.*`` cards occupy seats."""
    usage: dict[int, tuple[int, list[int]]] = {rid: (0, []) for rid in resource_ids}
    if not resource_ids:
        return usage
    rows = session.execute(
        select(Card.id, Card.assigned_resource_id, Card.subtype, Card.party_size)
        .where(Card.assigned_resource_id.in_(resource_ids), Card.status.in_(OPEN_STATUSES))
        .order_by(Card.id)
    )
    for card_id, rid, subtype, party_size in rows:
        seats, ids = usage[rid]
        if subtype and subtype.startswith("ride."):
            seats += party_size or 1
        ids.append(card_id)
        usage[rid] = (seats, ids)
    return usage


def list_out(session: Session, resources: list[Resource]) -> list[ResourceOut]:
    usage = card_usage(session, [r.id for r in resources])
    return [
        ResourceOut(
            id=r.id,
            event_id=r.event_id,
            name=r.name,
            type=r.type,
            label=r.label,
            driver_name=r.driver_name,
            vehicle_desc=r.vehicle_desc,
            phone=r.phone,
            status=r.status,
            seats_total=r.seats_total,
            seats_used=usage[r.id][0],
            assigned_card_ids=usage[r.id][1],
            driver_token=r.driver_token,
            last_lat=r.last_lat,
            last_lon=r.last_lon,
            last_alt_m=r.last_alt_m,
            last_course=r.last_course,
            last_speed=r.last_speed,
            last_seen_at=r.last_seen_at,
            last_tracker_id=r.last_tracker_id,
        )
        for r in resources
    ]


def resource_out(session: Session, resource: Resource) -> ResourceOut:
    return list_out(session, [resource])[0]


def publish_resource(session: Session, resource: Resource) -> None:
    realtime.publish_on_commit(
        session,
        {
            "type": "resource.upsert",
            "event_id": resource.event_id,
            "data": resource_out(session, resource),
        },
    )


def _publish_tracker(session: Session, tracker: Tracker) -> None:
    realtime.publish_on_commit(
        session,
        {
            "type": "tracker.upsert",
            "event_id": tracker.event_id,
            "data": TrackerOut.model_validate(tracker),
        },
    )


def _log(session: Session, resource: Resource, text: str, user_id: int | None) -> None:
    log_svc.add_log(session, resource.event_id, text, user_id=user_id, resource_id=resource.id)


# --- helpers --------------------------------------------------------------------------------


def resolve_event_id(session: Session, event_id: int | None) -> int:
    """An explicit event id (validated) or the active event."""
    if event_id is not None:
        return event_svc.get_event(session, event_id).id
    event = event_svc.get_active(session)
    if event is None:
        raise ServiceError("No active event", 404)
    return event.id


def get_resource(session: Session, resource_id: int) -> Resource:
    resource = session.get(Resource, resource_id)
    if resource is None:
        raise ServiceError("Resource not found", 404)
    return resource


def _text(value: str | None) -> str | None:
    value = " ".join((value or "").split())
    return value or None


def operator_name(resource: Resource) -> str:
    """For log lines: the resource name operators use, plus the driver's name if set.

    E.g. "SAG 3 (Jane D.)"."""
    return f"{resource.name} ({resource.driver_name})" if resource.driver_name else resource.name


def _check_seats(type_: ResourceType, seats_total: int | None) -> None:
    if type_ == ResourceType.SAG and seats_total is None:
        raise ServiceError(
            "seats_total is required for SAG resources "
            "(the lower of people seats and bike capacity)",
            422,
        )


# --- resources ------------------------------------------------------------------------------


def list_resources(session: Session, event_id: int) -> list[Resource]:
    return list(
        session.scalars(select(Resource).where(Resource.event_id == event_id).order_by(Resource.id))
    )


def create_resource(session: Session, data: ResourceCreate, user_id: int | None) -> Resource:
    event_id = resolve_event_id(session, data.event_id)
    _check_seats(data.type, data.seats_total)
    resource = Resource(
        event_id=event_id,
        name=data.name.strip(),
        type=data.type,
        label=data.label,
        driver_name=_text(data.driver_name),
        vehicle_desc=_text(data.vehicle_desc),
        phone=data.phone,
        status=data.status,
        seats_total=data.seats_total,
    )
    session.add(resource)
    session.flush()
    _log(session, resource, f"Resource {resource.name} ({resource.type.value}) added", user_id)
    publish_resource(session, resource)
    return resource


def update_resource(
    session: Session, resource_id: int, data: ResourceUpdate, user_id: int | None
) -> Resource:
    resource = get_resource(session, resource_id)
    fields = data.model_fields_set
    new_type = data.type if "type" in fields and data.type is not None else resource.type
    new_seats = data.seats_total if "seats_total" in fields else resource.seats_total
    _check_seats(new_type, new_seats)
    old_status = resource.status
    if "name" in fields and data.name is not None:
        resource.name = data.name.strip()
    resource.type = new_type
    resource.seats_total = new_seats
    if "label" in fields:
        resource.label = data.label
    if "driver_name" in fields:
        resource.driver_name = _text(data.driver_name)
    if "vehicle_desc" in fields:
        resource.vehicle_desc = _text(data.vehicle_desc)
    if "phone" in fields:
        resource.phone = data.phone
    if "status" in fields and data.status is not None:
        resource.status = data.status
    session.flush()
    if resource.status != old_status:
        _log(
            session,
            resource,
            f"Resource {resource.name} status {old_status.value} -> {resource.status.value}",
            user_id,
        )
    publish_resource(session, resource)
    return resource


def delete_resource(session: Session, resource_id: int, user_id: int | None) -> None:
    resource = get_resource(session, resource_id)
    if resource_out(session, resource).assigned_card_ids:
        raise ServiceError("Resource has assigned cards; reassign them first")
    event_id, name = resource.event_id, resource.name
    # Trackers survive as unassigned (their history is worth keeping); the FK SET NULL would do
    # this too, but doing it here lets us publish the change.
    trackers = list(resource.trackers)
    log_svc.add_log(session, event_id, f"Resource {name} removed", user_id=user_id)
    for t in trackers:
        t.resource_id = None
    resource.last_tracker_id = None
    session.flush()
    session.delete(resource)
    session.flush()
    for t in trackers:
        _publish_tracker(session, t)
    realtime.publish_on_commit(
        session, {"type": "resource.delete", "event_id": event_id, "data": {"id": resource_id}}
    )


def new_driver_token() -> str:
    return secrets.token_urlsafe(16)


def set_driver_token(
    session: Session, resource_id: int, user_id: int | None, *, revoke: bool = False
) -> Resource:
    """Generate or regenerate the driver link token (the old link stops working), or revoke it."""
    resource = get_resource(session, resource_id)
    resource.driver_token = None if revoke else new_driver_token()
    session.flush()
    _log(
        session,
        resource,
        f"Driver link {'revoked' if revoke else 'generated'} for {resource.name}",
        user_id,
    )
    publish_resource(session, resource)
    return resource


# --- trackers -------------------------------------------------------------------------------


def normalize_identifier(identifier: str) -> str:
    ident = identifier.strip().upper()
    if not ident:
        raise ServiceError("identifier is required", 422)
    return ident


def get_tracker(session: Session, tracker_id: int) -> Tracker:
    tracker = session.get(Tracker, tracker_id)
    if tracker is None:
        raise ServiceError("Tracker not found", 404)
    return tracker


def list_trackers(
    session: Session,
    event_id: int,
    *,
    unassigned: bool | None = None,
    resource_id: int | None = None,
) -> list[Tracker]:
    stmt = select(Tracker).where(Tracker.event_id == event_id)
    if unassigned is True:
        stmt = stmt.where(Tracker.resource_id.is_(None))
    elif unassigned is False:
        stmt = stmt.where(Tracker.resource_id.is_not(None))
    if resource_id is not None:
        stmt = stmt.where(Tracker.resource_id == resource_id)
    return list(session.scalars(stmt.order_by(Tracker.id)))


def refresh_resource_fix(
    session: Session, resource: Resource, *, removed_tracker_id: int | None = None
) -> bool:
    """Recompute ``resource``'s last position from its currently assigned trackers.

    The assigned tracker with the newest ``last_seen_at`` (and a position) wins ("most recent packet
    across its trackers wins"). Altitude, course and speed come from that tracker's newest
    ``positions`` row, since ``trackers`` only keeps lat/lon/seen. Returns True if the resource's
    fix changed (the caller publishes ``resource.upsert``; this does not).

    * Normal use (after an assign): the fix is only replaced by a strictly newer one, so a resource
      never moves backwards in time. With no candidate nothing changes.
    * ``removed_tracker_id`` (after an unassign or move away): if the resource's fix came from that
      tracker, it is replaced by the best remaining tracker's fix even if that is older; if no
      remaining tracker has a fix, the position is cleared (its whereabouts are unknown).
      If the fix came from some other tracker it is left alone.
    """
    session.flush()  # make a just-changed tracker.resource_id visible to the query
    best = session.scalar(
        select(Tracker)
        .where(
            Tracker.resource_id == resource.id,
            Tracker.last_seen_at.is_not(None),
            Tracker.last_lat.is_not(None),
            Tracker.last_lon.is_not(None),
        )
        .order_by(Tracker.last_seen_at.desc(), Tracker.id.desc())
        .limit(1)
    )
    lost_source = removed_tracker_id is not None and resource.last_tracker_id == removed_tracker_id
    if best is None:
        if not lost_source:
            return False
        resource.last_lat = resource.last_lon = resource.last_alt_m = None
        resource.last_course = resource.last_speed = None
        resource.last_seen_at = resource.last_tracker_id = None
        return True
    if not lost_source and resource.last_seen_at is not None:
        if best.last_seen_at <= resource.last_seen_at:
            return False
    pos = session.scalar(
        select(Position)
        .where(Position.tracker_id == best.id)
        .order_by(Position.reported_at.desc(), Position.id.desc())
        .limit(1)
    )
    resource.last_lat = best.last_lat
    resource.last_lon = best.last_lon
    resource.last_alt_m = pos.alt_m if pos else None
    resource.last_course = pos.course if pos else None
    resource.last_speed = pos.speed_mps if pos else None
    resource.last_seen_at = best.last_seen_at
    resource.last_tracker_id = best.id
    return True


def add_tracker(
    session: Session, resource_id: int, data: TrackerCreate, user_id: int | None
) -> Tracker:
    """Map an identifier to a resource, adopting the tracker if it was already heard unassigned."""
    resource = get_resource(session, resource_id)
    ident = normalize_identifier(data.identifier)
    tracker = session.scalar(
        select(Tracker).where(
            Tracker.event_id == resource.event_id,
            Tracker.source_kind == data.source_kind,
            Tracker.identifier == ident,
        )
    )
    if tracker is None:
        tracker = Tracker(
            event_id=resource.event_id,
            resource_id=resource.id,
            source_kind=data.source_kind,
            identifier=ident,
        )
        session.add(tracker)
    elif tracker.resource_id == resource.id:
        return tracker
    elif tracker.resource_id is not None:
        other = session.get(Resource, tracker.resource_id)
        raise ServiceError(
            f"{ident} is already assigned to {other.name if other else 'another resource'}"
        )
    else:
        tracker.resource_id = resource.id
    session.flush()
    _log(session, resource, f"Tracker {ident} assigned to {resource.name}", user_id)
    _publish_tracker(session, tracker)
    if refresh_resource_fix(session, resource):
        publish_resource(session, resource)
    return tracker


def reassign_tracker(
    session: Session, tracker_id: int, resource_id: int | None, user_id: int | None
) -> Tracker:
    """Move a tracker to another resource of the same event, or unassign it (``None``)."""
    tracker = get_tracker(session, tracker_id)
    old = session.get(Resource, tracker.resource_id) if tracker.resource_id else None
    new = None
    if resource_id is not None:
        new = get_resource(session, resource_id)
        if new.event_id != tracker.event_id:
            raise ServiceError("Resource belongs to a different event", 422)
    if (old.id if old else None) == resource_id:
        return tracker
    tracker.resource_id = resource_id
    session.flush()
    old_changed = old is not None and refresh_resource_fix(
        session, old, removed_tracker_id=tracker.id
    )
    new_changed = new is not None and refresh_resource_fix(session, new)
    where = f"to {new.name}" if new else "(unassigned)"
    anchor = new or old
    if anchor is not None:
        _log(session, anchor, f"Tracker {tracker.identifier} moved {where}", user_id)
    _publish_tracker(session, tracker)
    if old is not None and old_changed:
        publish_resource(session, old)
    if new is not None and new_changed:
        publish_resource(session, new)
    return tracker


def recent_positions(
    session: Session, resource_id: int, minutes: int, limit: int = 2000
) -> list[Position]:
    """Position reports of the last ``minutes`` (breadcrumb trail), oldest first."""
    get_resource(session, resource_id)
    since = utcnow() - timedelta(minutes=minutes)
    rows = session.scalars(
        select(Position)
        .where(Position.resource_id == resource_id, Position.reported_at >= since)
        .order_by(Position.reported_at.desc(), Position.id.desc())
        .limit(limit)
    )
    return list(reversed(list(rows)))
