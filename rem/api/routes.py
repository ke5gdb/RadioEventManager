from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.models import User
from rem.schemas import CandidateOut, GeoPointOut, RouteOut, RouteUpdate, RouteUpload
from rem.services import events as event_svc
from rem.services import geometry as geo
from rem.services import routes as svc
from rem_shared.enums import Role

router = APIRouter(tags=["routes"])
Admin = Annotated[User, Depends(auth.require_role(Role.ADMIN))]
AnyUser = Annotated[User, Depends(auth.require_user)]
DB = Annotated[Session, Depends(get_db)]

MAX_GPX_BYTES = 20 * 1024 * 1024


@router.post("/api/events/{event_id}/routes", response_model=RouteUpload, status_code=201)
async def upload_routes(
    event_id: int, _: Admin, db: DB, files: Annotated[list[UploadFile], File()]
):
    """Upload one or more GPX files. Every track/route in them becomes a route (all-or-nothing)."""
    payload: list[tuple[str, bytes]] = []
    for f in files:
        data = await f.read(MAX_GPX_BYTES + 1)
        if len(data) > MAX_GPX_BYTES:
            raise HTTPException(413, f"{f.filename}: file too large (max 20 MB)")
        payload.append((f.filename or "route.gpx", data))
    routes, warnings = run(svc.add_gpx_files, db, event_id, payload)
    event = event_svc.get_event(db, event_id)
    return RouteUpload(routes=[svc.to_out(r, event) for r in routes], warnings=warnings)


@router.get("/api/events/{event_id}/routes", response_model=list[RouteOut])
def list_routes(event_id: int, _: AnyUser, db: DB):
    routes = run(svc.list_routes, db, event_id)
    event = event_svc.get_event(db, event_id)
    return [svc.to_out(r, event) for r in routes]


@router.patch("/api/routes/{route_id}", response_model=RouteOut)
def update_route(route_id: int, body: RouteUpdate, _: Admin, db: DB):
    route = run(svc.update_route, db, route_id, body)
    return svc.to_out(route, event_svc.get_event(db, route.event_id))


@router.delete("/api/routes/{route_id}", status_code=204)
def delete_route(route_id: int, _: Admin, db: DB):
    run(svc.delete_route, db, route_id)


@router.get("/api/geo/locate", response_model=list[CandidateOut])
def locate(
    _: AnyUser,
    db: DB,
    lat: Annotated[float, Query(ge=-90, le=90)],
    lon: Annotated[float, Query(ge=-180, le=180)],
    event_id: int | None = None,
    max_offset_m: Annotated[float, Query(gt=0, le=5000)] = geo.DEFAULT_MAX_OFFSET_M,
):
    """Every pass of every route near the point, never a single guess (default: active event)."""
    return run(svc.locate, db, lat, lon, event_id, max_offset_m)


@router.get("/api/geo/point", response_model=GeoPointOut)
def point(
    _: AnyUser,
    db: DB,
    route_id: int,
    mile: Annotated[float, Query(ge=0)],
):
    """lat/lon at ``mile`` (in the event's units) along a route; clamped to the route's length."""
    return run(svc.point_at_mile, db, route_id, mile)
