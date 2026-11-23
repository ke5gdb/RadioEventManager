"""Volunteer map-state mirror on the VPS (T32).

The Pi pushes its full ``map-state`` snapshot (``PUT /sync/map-state``, rem_shared/sync.py); the
VPS keeps only the latest one and serves it unchanged at ``GET /api/public/map-state``. The T21
status page reads the assigned SAG's position from it by ``assigned_resource_id``.

The snapshot is re-serialized through ``MapState`` before it is stored, so a field the shape
doesn't have (say, a bib a buggy Pi slipped in) can never reach the public endpoint.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import delete
from sqlalchemy.orm import Session

from portal.models import MapSnapshot, PortalEvent
from portal.schemas import SagPosition
from rem_shared.enums import EventStatus
from rem_shared.sync import MapStatePush

SNAPSHOT_ID = 1


def store_snapshot(session: Session, push: MapStatePush, now: datetime) -> bool:
    """Keep ``push`` as the latest snapshot. Returns False (and stores nothing) when it is for an
    event the VPS already knows as archived: a snapshot in flight during the archive mustn't
    bring the purged map back."""
    if push.event_id is not None:
        ev = session.get(PortalEvent, push.event_id)
        if ev is not None and ev.status == EventStatus.ARCHIVED.value:
            purge_event(session, push.event_id)
            return False
    row = session.get(MapSnapshot, SNAPSHOT_ID)
    if row is None:
        row = MapSnapshot(id=SNAPSHOT_ID)
        session.add(row)
    row.event_id = push.event_id
    row.as_of = push.state.as_of
    row.received_at = now
    # received_at / server_now are the VPS's to add on read; never keep a Pi-supplied value.
    row.state_json = push.state.model_dump_json(exclude={"received_at", "server_now"})
    return True


def get_snapshot(session: Session) -> MapSnapshot | None:
    return session.get(MapSnapshot, SNAPSHOT_ID)


def purge_event(session: Session, event_id: int) -> None:
    """Drop the stored snapshot if it belongs to ``event_id`` (event archived)."""
    session.execute(delete(MapSnapshot).where(MapSnapshot.event_id == event_id))


def sag_position(session: Session, event_id: int, resource_id: int) -> SagPosition | None:
    """Latest known position of resource ``resource_id`` from the mirrored map-state, or None."""
    row = get_snapshot(session)
    if row is None or row.event_id != event_id:
        return None
    for res in json.loads(row.state_json).get("resources", []):
        if res.get("id") != resource_id:
            continue
        if res.get("lat") is None or res.get("lon") is None:
            return None
        seen = res.get("last_seen_at")
        return SagPosition(
            lat=res["lat"],
            lon=res["lon"],
            last_seen_at=datetime.fromisoformat(seen) if seen else None,
            course=None if res.get("stale") else res.get("course"),
            speed_mps=None if res.get("stale") else res.get("speed_mps"),
        )
    return None
