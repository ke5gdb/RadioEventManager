"""Map markers (T18). No FastAPI imports.

Every change writes an ``activity_log`` row and publishes (after commit) ``marker.upsert`` /
``marker.delete`` plus ``log.append``.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import realtime
from rem.models import Marker, User
from rem.schemas import MarkerCreate, MarkerOut, MarkerUpdate
from rem.services import log as log_svc
from rem.services import resources as resource_svc
from rem.services.errors import ServiceError


def get_marker(session: Session, marker_id: int) -> Marker:
    marker = session.get(Marker, marker_id)
    if marker is None:
        raise ServiceError("Marker not found", 404)
    return marker


def list_markers(session: Session, event_id: int) -> list[Marker]:
    return list(
        session.scalars(select(Marker).where(Marker.event_id == event_id).order_by(Marker.id))
    )


def _actor(session: Session, user_id: int | None) -> str:
    user = session.get(User, user_id) if user_id is not None else None
    return f" by {user.callsign}" if user else ""


def _log(session: Session, event_id: int, user_id: int | None, text: str) -> None:
    log_svc.add_log(session, event_id, text, user_id=user_id)


def _publish(session: Session, marker: Marker) -> None:
    realtime.publish_on_commit(
        session,
        {
            "type": "marker.upsert",
            "event_id": marker.event_id,
            "data": MarkerOut.model_validate(marker),
        },
    )


def create_marker(session: Session, data: MarkerCreate, user_id: int | None) -> Marker:
    event_id = resource_svc.resolve_event_id(session, data.event_id)
    marker = Marker(
        event_id=event_id,
        kind=data.kind,
        name=data.name.strip(),
        lat=data.lat,
        lon=data.lon,
        notes=data.notes,
        created_by=user_id,
    )
    if not marker.name:
        raise ServiceError("name must not be blank", 422)
    session.add(marker)
    session.flush()
    _log(
        session,
        event_id,
        user_id,
        f"Marker '{marker.name}' ({marker.kind.value}) added{_actor(session, user_id)}",
    )
    _publish(session, marker)
    return marker


def update_marker(
    session: Session, marker_id: int, data: MarkerUpdate, user_id: int | None
) -> Marker:
    marker = get_marker(session, marker_id)
    changes = data.model_dump(exclude_unset=True)
    for key in ("kind", "name", "lat", "lon"):
        if key in changes and changes[key] is None:
            raise ServiceError(f"{key} must not be null", 422)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise ServiceError("name must not be blank", 422)
    changed = [k for k, v in changes.items() if getattr(marker, k) != v]
    if not changed:
        return marker
    for k in changed:
        setattr(marker, k, changes[k])
    session.flush()
    if set(changed) <= {"lat", "lon"}:
        what = "moved"
    else:
        what = f"edited ({', '.join(changed)})"
    _log(
        session,
        marker.event_id,
        user_id,
        f"Marker '{marker.name}' {what}{_actor(session, user_id)}",
    )
    _publish(session, marker)
    return marker


def delete_marker(session: Session, marker_id: int, user_id: int | None) -> None:
    marker = get_marker(session, marker_id)
    event_id, name = marker.event_id, marker.name
    # Cards that used this marker keep their lat/lon; the FK clears marker_id (SET NULL).
    session.delete(marker)
    session.flush()
    _log(session, event_id, user_id, f"Marker '{name}' deleted{_actor(session, user_id)}")
    realtime.publish_on_commit(
        session, {"type": "marker.delete", "event_id": event_id, "data": {"id": marker_id}}
    )
