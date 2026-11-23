"""Driver relay (T33): the shared driver page and its public JSON API on the VPS, plus the Pi's
``/sync/driver/*`` endpoints (bearer secret). Shapes: ``rem_shared/public.py`` and
``rem_shared/sync.py``."""

from __future__ import annotations

import asyncio
from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from portal.api.deps import DbDep, require_sync
from portal.db import utcnow
from portal.notify import FeedNotifier
from portal.services import driver as svc
from portal.services import state
from rem_shared.public import DriverActionIn, DriverActionResult, DriverFeed
from rem_shared.sync import (
    MAX_WAIT_S,
    DriverAcksResult,
    DriverActionAcks,
    DriverActionsBatch,
    DriverFeedsPush,
    DriverFeedsResult,
)

DRIVER_PAGE = (
    Path(__file__).resolve().parents[2] / "rem_shared" / "static" / "driver" / "index.html"
)
# The token is in the URL: never cache it or leak it to linked sites (e.g. "Open in Maps").
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_RECHECK_S = 5.0  # re-check the queue at least this often while long-polling

router = APIRouter(tags=["driver"])
sync_router = APIRouter(prefix="/sync/driver", tags=["sync"], dependencies=[Depends(require_sync)])


def driver_notifier(app) -> FeedNotifier:
    """Wakes the Pi's driver-actions long-poll when a tap is queued."""
    notifier = getattr(app.state, "driver_notifier", None)
    if notifier is None:
        notifier = app.state.driver_notifier = FeedNotifier()
    return notifier


def _http(e: svc.DriverRelayError) -> HTTPException:
    return HTTPException(e.status, str(e))


# --- driver page --------------------------------------------------------------------------------


@router.get("/d/{driver_token}", include_in_schema=False)
def driver_page(driver_token: str) -> FileResponse:
    """The shared driver page; it reads the token from its own URL."""
    return FileResponse(DRIVER_PAGE, headers=_PRIVATE)


@router.get("/api/driver/{driver_token}", response_model=DriverFeed)
def driver_feed(driver_token: str, db: DbDep, response: Response) -> DriverFeed:
    """The latest feed the Pi pushed, ``as_of`` the Pi's last confirmation of it."""
    response.headers.update(_PRIVATE)
    try:
        return svc.driver_feed(db, driver_token)
    except svc.DriverRelayError as e:
        raise _http(e) from e


@router.post("/api/driver/{driver_token}/actions", response_model=DriverActionResult)
def driver_action(
    driver_token: str, body: DriverActionIn, db: DbDep, request: Request, response: Response
) -> DriverActionResult:
    """Queue a tap for the Pi (``status: "queued"``). Idempotent on ``action_id``: a replay gets
    the tap's current state, which is the Pi's ``applied`` / ``rejected`` once it has answered."""
    response.headers.update(_PRIVATE)
    try:
        result, new = svc.queue_action(db, driver_token, body, utcnow())
    except svc.DriverRelayError as e:
        db.rollback()
        raise _http(e) from e
    db.commit()
    if new:
        driver_notifier(request.app).notify()
    return result


# --- Pi sync ------------------------------------------------------------------------------------


@sync_router.put("/feeds", response_model=DriverFeedsResult)
def put_feeds(body: DriverFeedsPush, db: DbDep) -> DriverFeedsResult:
    now = utcnow()
    result = svc.put_feeds(db, body, now)
    state.touch_pi_contact(db, now)
    db.commit()
    return result


def _fetch(request: Request, limit: int) -> DriverActionsBatch:
    with request.app.state.sessionmaker() as db:
        now = utcnow()
        batch = svc.pending_actions(db, now, limit)
        state.touch_pi_contact(db, now)
        db.commit()
        return batch


@sync_router.get("/actions", response_model=DriverActionsBatch)
async def actions(
    request: Request,
    wait: float = Query(0, ge=0, le=MAX_WAIT_S),
    limit: int = Query(100, ge=1, le=500),
) -> DriverActionsBatch:
    notifier = driver_notifier(request.app)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        token = notifier.token()  # before the DB check, so a wakeup in between isn't lost
        batch = await anyio.to_thread.run_sync(_fetch, request, limit)
        remaining = deadline - loop.time()
        if batch.items or remaining <= 0:
            return batch
        await notifier.wait(token, min(remaining, _RECHECK_S))


@sync_router.post("/acks", response_model=DriverAcksResult)
def acks(body: DriverActionAcks, db: DbDep) -> DriverAcksResult:
    now = utcnow()
    result = svc.apply_acks(db, body, now)
    state.touch_pi_contact(db, now)
    db.commit()
    return result
