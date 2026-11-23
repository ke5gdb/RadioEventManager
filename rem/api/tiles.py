"""Tile proxy and pre-cache endpoints (T19). Logic lives in ``rem.tiles``."""

from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from rem import auth
from rem import tiles as tiles_mod
from rem.db import get_db
from rem.models import User
from rem.schemas import (
    TileCacheReport,
    TileInfo,
    TilePrecacheEstimate,
    TilePrecacheIn,
    TilePrecacheStatus,
    TilePurgeOut,
    TileZoomCount,
)
from rem.services.errors import ServiceError
from rem_shared.enums import Role

router = APIRouter(tags=["tiles"])
Admin = Annotated[User, Depends(auth.require_role(Role.ADMIN))]
DB = Annotated[Session, Depends(get_db)]


def _service(request: Request) -> tiles_mod.TileService:
    svc = getattr(request.app.state, "tiles", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Tile service is not running")
    return svc


Tiles = Annotated[tiles_mod.TileService, Depends(_service)]


def _http(e: ServiceError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=str(e))


async def _bboxes(db: Session, event_id: int) -> list[tiles_mod.BBox]:
    try:
        return await anyio.to_thread.run_sync(tiles_mod.event_route_bboxes, db, event_id)
    except ServiceError as e:
        raise _http(e) from e


def _status(svc: tiles_mod.TileService) -> TilePrecacheStatus:
    job = svc.job
    if job is None:
        return TilePrecacheStatus(state="idle")
    pct = 100.0 * job.done / job.total if job.total else (100.0 if job.state == "done" else 0.0)
    return TilePrecacheStatus(
        state=job.state,
        id=job.id,
        event_id=job.event_id,
        min_zoom=job.min_zoom,
        max_zoom=job.max_zoom,
        buffer_km=job.buffer_km,
        total=job.total,
        done=job.done,
        fetched=job.fetched,
        skipped=job.skipped,
        failed=job.failed,
        bytes=job.bytes,
        percent=round(pct, 1),
        started_at=job.started_at,
        updated_at=job.updated_at,
        finished_at=job.finished_at,
        error=job.error,
        resumable=job.state in ("cancelled", "failed", "interrupted"),
    )


@router.get("/tiles/{z}/{x}/{y}.png", include_in_schema=False)
async def tile(z: int, x: int, y: int, svc: Tiles) -> Response:
    """Cached tile, fetched on a miss; a gray placeholder when offline. No auth (LAN pages)."""
    if not tiles_mod.valid_tile(z, x, y):
        raise HTTPException(status_code=404, detail="No such tile")
    data, how = await svc.get_tile(z, x, y)
    cache = (
        tiles_mod.CACHE_CONTROL_PLACEHOLDER
        if how == "placeholder"
        else (tiles_mod.CACHE_CONTROL_TILE)
    )
    return Response(
        content=data,
        media_type=tiles_mod.image_media_type(data) or "image/png",
        headers={"Cache-Control": cache, "X-Tile-Cache": how},
    )


@router.get("/tiles/info.json", response_model=TileInfo)
def tile_info(svc: Tiles, response: Response):
    """Base-layer settings for maps (no auth: the public volunteer map uses it too)."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return TileInfo(
        url="/tiles/{z}/{x}/{y}.png", attribution=svc.attribution, max_zoom=tiles_mod.MAX_ZOOM
    )


@router.get("/api/tiles/cache", response_model=TileCacheReport)
async def cache_report(_: Admin, svc: Tiles):
    usage = await svc.usage()
    reason = svc.precache_blocked_reason
    return TileCacheReport(
        path=str(svc.cache_dir.resolve()),
        tiles=sum(n for n, _ in usage.values()),
        bytes=sum(b for _, b in usage.values()),
        zooms=[TileZoomCount(zoom=z, tiles=n, bytes=b) for z, (n, b) in usage.items()],
        tile_url=tiles_mod.redact_url(svc.tile_url),
        precache_allowed=reason is None,
        precache_blocked_reason=reason,
        upstream_online=svc.upstream_online,
        last_upstream_error=svc.last_upstream_error,
    )


@router.delete("/api/tiles/cache", response_model=TilePurgeOut)
async def purge(
    _: Admin, svc: Tiles, zoom: Annotated[int | None, Query(ge=0, le=tiles_mod.MAX_ZOOM)] = None
):
    """Delete every cached tile, or only one zoom level."""
    try:
        tiles, size = await svc.purge(zoom)
    except ServiceError as e:
        raise _http(e) from e
    return TilePurgeOut(removed_tiles=tiles, removed_bytes=size)


@router.post("/api/tiles/precache/estimate", response_model=TilePrecacheEstimate)
async def estimate(body: TilePrecacheIn, _: Admin, db: DB, svc: Tiles):
    """Tile count and disk size for a pre-cache, to show before starting it."""
    boxes = await _bboxes(db, body.event_id)
    est = await svc.estimate(boxes, body.min_zoom, body.max_zoom, body.buffer_km)
    return TilePrecacheEstimate(**body.model_dump(), **est)


@router.post("/api/tiles/precache", response_model=TilePrecacheStatus, status_code=202)
async def start_precache(body: TilePrecacheIn, _: Admin, db: DB, svc: Tiles):
    boxes = await _bboxes(db, body.event_id)
    try:
        svc.start(body.event_id, boxes, body.min_zoom, body.max_zoom, body.buffer_km)
    except ServiceError as e:
        raise _http(e) from e
    return _status(svc)


@router.get("/api/tiles/precache", response_model=TilePrecacheStatus)
def precache_status(_: Admin, svc: Tiles):
    return _status(svc)


@router.post("/api/tiles/precache/cancel", response_model=TilePrecacheStatus)
async def cancel_precache(_: Admin, svc: Tiles):
    try:
        await svc.cancel()
    except ServiceError as e:
        raise _http(e) from e
    return _status(svc)


@router.post("/api/tiles/precache/resume", response_model=TilePrecacheStatus, status_code=202)
async def resume_precache(_: Admin, svc: Tiles):
    """Re-run the last job; tiles already on disk are skipped."""
    try:
        svc.resume()
    except ServiceError as e:
        raise _http(e) from e
    return _status(svc)
