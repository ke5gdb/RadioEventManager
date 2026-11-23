"""Route management and geo lookups (no FastAPI imports)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import realtime
from rem.models import Event, Route
from rem.schemas import CandidateOut, GeoPointOut, RouteOut, RouteUpdate
from rem.services import events as event_svc
from rem.services import geometry as geo
from rem.services.errors import ServiceError

# Distinct, colour-blind-friendly-ish palette; assigned in order, reused only when exhausted.
PALETTE = [
    "#e6194b",  # red
    "#3cb44b",  # green
    "#4363d8",  # blue
    "#f58231",  # orange
    "#911eb4",  # purple
    "#008080",  # teal
    "#f032e6",  # magenta
    "#9a6324",  # brown
    "#808000",  # olive
    "#000075",  # navy
]


def to_out(route: Route, event: Event) -> RouteOut:
    return RouteOut(
        id=route.id,
        event_id=route.event_id,
        name=route.name,
        color=route.color,
        visible=route.visible,
        length_m=route.length_m,
        length=geo.to_units(route.length_m, event.units),
        source_filename=route.source_filename,
        geometry=route.geometry_json,
    )


def _event(session: Session, event_id: int) -> Event:
    return event_svc.get_event(session, event_id)


def get_route(session: Session, route_id: int) -> Route:
    route = session.get(Route, route_id)
    if route is None:
        raise ServiceError("Route not found", 404)
    return route


def list_routes(session: Session, event_id: int) -> list[Route]:
    _event(session, event_id)
    return list(session.scalars(select(Route).where(Route.event_id == event_id).order_by(Route.id)))


def next_colors(used: list[str], count: int) -> list[str]:
    """Pick ``count`` colours, preferring palette entries not already used."""
    taken = {c.lower() for c in used}
    free = [c for c in PALETTE if c not in taken]
    out: list[str] = []
    for i in range(count):
        out.append(free[i] if i < len(free) else PALETTE[(len(used) + i) % len(PALETTE)])
    return out


def add_gpx_files(
    session: Session, event_id: int, files: list[tuple[str, bytes]]
) -> tuple[list[Route], list[str]]:
    """Import GPX files (filename, bytes). All-or-nothing: any bad file raises ServiceError 422."""
    event = _event(session, event_id)
    if not files:
        raise ServiceError("No files uploaded", 422)
    warnings: list[str] = []
    parsed: list[tuple[str, geo.ParsedRoute]] = []
    for filename, data in files:
        file_warnings: list[str] = []
        try:
            for pr in geo.load_gpx(data, warnings=file_warnings):
                parsed.append((filename, pr))
        except geo.GpxError as e:
            raise ServiceError(f"{filename}: {e}", 422) from e
        warnings.extend(f"{filename}: {w}" for w in file_warnings)

    used = [r.color for r in list_routes(session, event_id)]
    colors = next_colors(used, len(parsed))
    routes: list[Route] = []
    for (filename, pr), color in zip(parsed, colors, strict=True):
        cum = geo.cumulative_distances(pr.points)
        route = Route(
            event_id=event.id,
            name=pr.name[:200],
            color=color,
            visible=True,
            geometry_json=[[lat, lon] for lat, lon in pr.points],
            cum_dist_m_json=cum,
            length_m=cum[-1],
            source_filename=filename[:255] if filename else None,
        )
        session.add(route)
        routes.append(route)
    session.flush()
    for route in routes:
        _publish_upsert(session, route, event)
    return routes, warnings


def update_route(session: Session, route_id: int, data: RouteUpdate) -> Route:
    route = get_route(session, route_id)
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        route.name = data.name.strip()
    if "color" in fields and data.color is not None:
        route.color = data.color.lower()
    if "visible" in fields and data.visible is not None:
        route.visible = data.visible
    session.flush()
    _publish_upsert(session, route, _event(session, route.event_id))
    return route


def delete_route(session: Session, route_id: int) -> None:
    route = get_route(session, route_id)
    event_id = route.event_id
    session.delete(route)
    session.flush()
    realtime.publish_on_commit(
        session, {"type": "route.delete", "event_id": event_id, "data": {"id": route_id}}
    )


def _publish_upsert(session: Session, route: Route, event: Event) -> None:
    realtime.publish_on_commit(
        session, {"type": "route.upsert", "event_id": route.event_id, "data": to_out(route, event)}
    )


def _geoms(routes: list[Route]) -> list[geo.RouteGeom]:
    return [geo.RouteGeom(r.id, r.geometry_json, r.cum_dist_m_json) for r in routes]


def locate(
    session: Session,
    lat: float,
    lon: float,
    event_id: int | None = None,
    max_offset_m: float = geo.DEFAULT_MAX_OFFSET_M,
) -> list[CandidateOut]:
    """Every pass of every route of the event (default: the active one) near the point."""
    event = _resolve_event(session, event_id)
    routes = list_routes(session, event.id)
    by_id = {r.id: r for r in routes}
    out = []
    for c in geo.locate(_geoms(routes), lat, lon, max_offset_m):
        r = by_id[c.route_id]
        out.append(
            CandidateOut(
                route_id=r.id,
                route_name=r.name,
                color=r.color,
                mile=geo.to_units(c.distance_m, event.units),
                distance_m=c.distance_m,
                offset_m=c.offset_m,
            )
        )
    return out


def point_at_mile(session: Session, route_id: int, mile: float) -> GeoPointOut:
    route = get_route(session, route_id)
    event = _event(session, route.event_id)
    wanted_m = geo.from_units(mile, event.units)
    used_m = max(0.0, min(wanted_m, route.length_m))
    lat, lon = geo.point_at(
        geo.RouteGeom(route.id, route.geometry_json, route.cum_dist_m_json), used_m
    )
    return GeoPointOut(
        route_id=route.id,
        lat=lat,
        lon=lon,
        mile=geo.to_units(used_m, event.units),
        distance_m=used_m,
        clamped=used_m != wanted_m,
    )


def _resolve_event(session: Session, event_id: int | None) -> Event:
    if event_id is not None:
        return _event(session, event_id)
    event = event_svc.get_active(session)
    if event is None:
        raise ServiceError("No active event", 404)
    return event
