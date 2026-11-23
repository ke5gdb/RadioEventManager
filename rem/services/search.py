"""Local (always available) search over route miles, markers, resources, and cards (T20).

Place search through Nominatim lives in :mod:`rem.geocode`. No FastAPI imports.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.models import Card, Event, Marker, Resource, Route
from rem.schemas import SearchResult
from rem.services import geometry as geo
from rem.tiles import BBox

PER_KIND_LIMIT = 8
VIEWBOX_BUFFER_KM = 10.0


def event_viewbox(session: Session, event_id: int) -> tuple[float, float, float, float] | None:
    """Route bounding box plus a buffer, to bias place search toward the event; None w/o routes."""
    geoms = session.scalars(select(Route.geometry_json).where(Route.event_id == event_id)).all()
    boxes = [BBox.of_points(g) for g in geoms if g]
    if not boxes:
        return None
    box = BBox(
        min(b.min_lat for b in boxes),
        min(b.min_lon for b in boxes),
        max(b.max_lat for b in boxes),
        max(b.max_lon for b in boxes),
    ).buffered(VIEWBOX_BUFFER_KM)
    return (box.min_lat, box.min_lon, box.max_lat, box.max_lon)


def _mile_results(session: Session, event: Event, q: str) -> list[SearchResult]:
    parsed = geo.parse_mile_query(q, event.units)
    if parsed is None:
        return []
    hint, distance_m = parsed
    routes = list(
        session.scalars(select(Route).where(Route.event_id == event.id).order_by(Route.id))
    )
    if hint is not None:
        wanted = set(geo.match_route_hint(hint, {r.id: r.name for r in routes}))
        routes = [r for r in routes if r.id in wanted]
    out = []
    for r in routes:
        if distance_m > r.length_m:
            continue  # this route isn't that long
        lat, lon = geo.point_at(geo.RouteGeom(r.id, r.geometry_json, r.cum_dist_m_json), distance_m)
        mile = round(geo.to_units(distance_m, event.units), 2)
        out.append(
            SearchResult(
                kind="mile",
                label=f"{r.name} · {event.units.value} {mile:g}",
                lat=lat,
                lon=lon,
                route_id=r.id,
                mile=mile,
            )
        )
    return out


def _marker_results(session: Session, event_id: int, needle: str) -> list[SearchResult]:
    rows = session.scalars(select(Marker).where(Marker.event_id == event_id).order_by(Marker.id))
    return [
        SearchResult(
            kind="marker",
            label=m.name,
            detail=m.kind.value.replace("_", " "),
            lat=m.lat,
            lon=m.lon,
            marker_id=m.id,
        )
        for m in rows
        if needle in m.name.casefold()
    ][:PER_KIND_LIMIT]


def _resource_results(session: Session, event_id: int, needle: str) -> list[SearchResult]:
    rows = session.scalars(
        select(Resource).where(Resource.event_id == event_id).order_by(Resource.id)
    )
    out = []
    for r in rows:
        if needle not in r.name.casefold() and needle not in (r.label or "").casefold():
            continue
        detail = r.type.value.replace("_", " ")
        if r.last_lat is None:
            detail += " · no position"
        out.append(
            SearchResult(
                kind="resource",
                label=r.name,
                detail=detail,
                lat=r.last_lat,
                lon=r.last_lon,
                resource_id=r.id,
            )
        )
    return out[:PER_KIND_LIMIT]


def _card_results(session: Session, event_id: int, q: str, needle: str) -> list[SearchResult]:
    stmt = select(Card).where(Card.event_id == event_id)
    if q.startswith("#"):
        number = q[1:].strip()
        if not number.isdigit():
            return []
        cards = list(session.scalars(stmt.where(Card.number == int(number))))
    else:
        # Bib, traffic recipient ("To") and requester (traffic "From" / supply "Requester").
        cards = [
            c
            for c in session.scalars(stmt)
            if any(needle in (v or "").casefold() for v in (c.bib, c.recipient, c.requester_name))
        ]
    # Open cards first, then newest.
    cards.sort(key=lambda c: (c.status.value == "complete", -c.number))
    out = []
    for c in cards[:PER_KIND_LIMIT]:
        label = f"#{c.number} {(c.subtype or c.type.value).replace('_', ' ')}"
        if c.bib:
            label += f" · bib {c.bib}"
        if c.recipient:
            label += f" · to {c.recipient}"
        if c.requester_name:
            label += f" · from {c.requester_name}"
        detail = c.status.value.replace("_", " ")
        if c.lat is None:
            detail += " · no location"
        out.append(
            SearchResult(
                kind="card", label=label, detail=detail, lat=c.lat, lon=c.lon, card_id=c.id
            )
        )
    return out


def local_search(session: Session, event: Event, query: str) -> list[SearchResult]:
    q = " ".join(query.split())
    if not q:
        return []
    needle = q.casefold()
    return [
        *_mile_results(session, event, q),
        *_card_results(session, event.id, q, needle),
        *_marker_results(session, event.id, needle),
        *_resource_results(session, event.id, needle),
    ]
