"""Public volunteer map-state (T31); T32 reuses ``build_map_state`` for the VPS mirror.

Contains no card, bib or phone data by construction: it reads only events, routes, markers,
resources and trackers, and copies an explicit allow-list of fields.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.db import utcnow
from rem.models import Marker, Resource, Route, Tracker
from rem.services import events as event_svc
from rem.services import resources as res_svc
from rem_shared.public import (
    MapEvent,
    MapMarker,
    MapResource,
    MapRoute,
    MapState,
    MapTracker,
)

SIMPLIFY_TOLERANCE_M = 5.0
_M_PER_DEG = 111_320.0


def simplify_indices(points: list[list[float]], tolerance_m: float) -> list[int]:
    """Douglas-Peucker on a local equirectangular projection; returns the kept indices.

    Iterative (no recursion limit). First and last points are always kept.
    """
    n = len(points)
    if n <= 2:
        return list(range(n))
    lat0 = math.radians(sum(p[0] for p in points) / n)
    kx = _M_PER_DEG * math.cos(lat0)
    xy = [(p[1] * kx, p[0] * _M_PER_DEG) for p in points]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = xy[a]
        bx, by = xy[b]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, best_i = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            if seg2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best:
                best, best_i = d, i
        if best > tolerance_m:
            keep[best_i] = True
            stack += [(a, best_i), (best_i, b)]
    return [i for i, k in enumerate(keep) if k]


def _route_out(route: Route) -> MapRoute:
    geom = route.geometry_json or []
    cum = route.cum_dist_m_json or []
    idx = simplify_indices(geom, SIMPLIFY_TOLERANCE_M)
    have_cum = len(cum) == len(geom)
    return MapRoute(
        id=route.id,
        name=route.name,
        color=route.color,
        visible=route.visible,
        length_m=round(route.length_m or 0.0, 1),
        geometry=[[round(geom[i][0], 5), round(geom[i][1], 5)] for i in idx],
        cum_dist_m=[round(cum[i], 1) for i in idx] if have_cum else [],
    )


def _is_stale(seen: datetime | None, now: datetime, stale_min: int) -> bool:
    return seen is None or now - seen > timedelta(minutes=stale_min)


def _map_resource(r: Resource, now: datetime, stale_min: int, seats_used: int) -> MapResource:
    stale = _is_stale(r.last_seen_at, now, stale_min)
    moving = not stale and r.last_course is not None and r.last_speed is not None
    return MapResource(
        id=r.id,
        name=r.name,
        type=str(r.type),
        label=r.label,
        lat=r.last_lat,
        lon=r.last_lon,
        last_seen_at=r.last_seen_at,
        stale=stale,
        seats_total=r.seats_total,
        seats_used=seats_used,
        course=round(r.last_course) % 360 if moving else None,
        speed_mps=round(r.last_speed, 1) if moving else None,
    )


def build_map_state(
    session: Session, event_id: int | None = None, now: datetime | None = None
) -> MapState:
    """Map-state for ``event_id`` (default: the active event). No active event -> empty state."""
    now = now or utcnow()
    event = event_svc.get_event(session, event_id) if event_id else event_svc.get_active(session)
    if event is None:
        return MapState(as_of=now)
    stale_min = int((event.settings_json or {}).get("stale_tracker_min", 10))

    routes = session.scalars(select(Route).where(Route.event_id == event.id).order_by(Route.id))
    markers = session.scalars(select(Marker).where(Marker.event_id == event.id).order_by(Marker.id))
    resources = res_svc.list_resources(session, event.id)
    usage = res_svc.card_usage(session, [r.id for r in resources])  # only counts, never cards
    trackers = session.scalars(
        select(Tracker).where(Tracker.event_id == event.id).order_by(Tracker.id)
    )
    names = {r.id: r.name for r in resources}

    return MapState(
        as_of=now,
        event=MapEvent(
            name=event.name,
            units=str(event.units),
            timezone=event.timezone,
            stale_tracker_min=stale_min,
        ),
        routes=[_route_out(r) for r in routes],
        markers=[
            MapMarker(id=m.id, kind=str(m.kind), name=m.name, lat=m.lat, lon=m.lon, notes=m.notes)
            for m in markers
        ],
        resources=[_map_resource(r, now, stale_min, usage[r.id][0]) for r in resources],
        trackers=[
            MapTracker(
                identifier=t.identifier,
                source_kind=str(t.source_kind),
                resource_name=names.get(t.resource_id) if t.resource_id else None,
                last_seen_at=t.last_seen_at,
                lat=t.last_lat,
                lon=t.last_lon,
            )
            for t in trackers
        ],
    )


def resource_position(
    session: Session, event_id: int, resource_id: int
) -> tuple[float, float, datetime | None] | None:
    """``(lat, lon, last_seen_at)`` of one resource, exactly as map-state shows it, or None.

    The Pi's own SAG portal status page uses this for the assigned SAG (the VPS reads the same
    fields from its map-state mirror)."""
    r = session.get(Resource, resource_id)
    if r is None or r.event_id != event_id or r.last_lat is None or r.last_lon is None:
        return None
    return r.last_lat, r.last_lon, r.last_seen_at
