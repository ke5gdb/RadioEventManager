"""Volunteer map mirror (T32): ``PUT /sync/map-state`` from the Pi, the public
``GET /api/public/map-state`` (same shape as the Pi's) and the shared volunteer page at ``/map``."""

from __future__ import annotations

import html
import json
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from portal.api.deps import DbDep, SettingsDep, require_sync
from portal.config import Settings
from portal.db import utcnow
from portal.services import mirror, state
from rem_shared.public import MapState
from rem_shared.sync import MAP_STATE_MAX_BYTES, MapStatePush, SyncOk

SHARED_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "rem_shared" / "static"

sync_router = APIRouter(prefix="/sync", tags=["sync"], dependencies=[Depends(require_sync)])
router = APIRouter(tags=["public"])


def _gunzip(raw: bytes) -> bytes:
    d = zlib.decompressobj(wbits=31)  # gzip container
    try:
        out = d.decompress(raw, MAP_STATE_MAX_BYTES + 1)
    except zlib.error as e:
        raise HTTPException(400, "bad gzip body") from e
    if len(out) > MAP_STATE_MAX_BYTES or d.unconsumed_tail:
        raise HTTPException(413, "map-state too large")
    return out


async def map_push_body(request: Request) -> MapStatePush:
    """The pushed snapshot; accepts a plain or ``Content-Encoding: gzip`` JSON body."""
    raw = await request.body()
    if len(raw) > MAP_STATE_MAX_BYTES:
        raise HTTPException(413, "map-state too large")
    encoding = request.headers.get("content-encoding", "identity").strip().lower()
    if encoding == "gzip":
        raw = _gunzip(raw)
    elif encoding not in ("", "identity"):
        raise HTTPException(415, f"unsupported content-encoding {encoding!r}")
    try:
        return MapStatePush.model_validate_json(raw)
    except ValidationError as e:
        raise HTTPException(422, f"invalid map-state ({e.error_count()} error(s))") from e


@sync_router.put("/map-state", response_model=SyncOk)
def put_map_state(push: Annotated[MapStatePush, Depends(map_push_body)], db: DbDep) -> SyncOk:
    now = utcnow()
    mirror.store_snapshot(db, push, now)
    state.touch_pi_contact(db, now)
    db.commit()
    return SyncOk(server_time=now)


@router.get(
    "/api/public/map-state",
    responses={200: {"model": MapState}, 404: {"description": "nothing synced yet"}},
)
def map_state(db: DbDep) -> Response:
    """The latest snapshot exactly as the Pi sent it (no auth; it has no participant data)."""
    row = mirror.get_snapshot(db)
    if row is None:
        raise HTTPException(404, "no map data yet; please try again shortly")
    data = json.loads(row.state_json)
    data["received_at"] = row.received_at.isoformat()
    data["server_now"] = utcnow().isoformat()
    return Response(
        json.dumps(data), media_type="application/json", headers={"Cache-Control": "no-store"}
    )


@lru_cache(maxsize=1)
def _volunteer_template() -> str:
    return (SHARED_STATIC_DIR / "volunteer" / "index.html").read_text(encoding="utf-8")


def volunteer_page(settings: Settings) -> str:
    """The shared volunteer page with the VPS tile source (it has no caching tile proxy)."""
    metas = (
        '\n  <meta name="robots" content="noindex">'
        f'\n  <meta name="rem-tile-url" content="{html.escape(settings.TILE_URL, quote=True)}">'
        '\n  <meta name="rem-tile-attribution" '
        f'content="{html.escape(settings.TILE_ATTRIBUTION, quote=True)}">'
    )
    return _volunteer_template().replace("<head>", "<head>" + metas, 1)


@router.get("/map", response_class=HTMLResponse, include_in_schema=False)
def map_page(settings: SettingsDep) -> str:
    return volunteer_page(settings)
