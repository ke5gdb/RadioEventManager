"""Pi -> VPS sync endpoints (protocol in rem_shared/sync.py). Bearer-secret protected."""

from __future__ import annotations

import asyncio

import anyio
from fastapi import APIRouter, Depends, Query, Request

from portal.api.deps import DbDep, require_sync
from portal.db import utcnow
from portal.services import state
from portal.services import sync as sync_svc
from rem_shared.sync import (
    MAX_WAIT_S,
    AckBatch,
    AckResult,
    StatusBatch,
    StatusResult,
    SubmissionsBatch,
    SyncEvent,
    SyncOk,
)

router = APIRouter(prefix="/sync", tags=["sync"], dependencies=[Depends(require_sync)])

# Re-check the DB at least this often while long-polling, even without a wakeup.
_RECHECK_S = 5.0


@router.put("/event", response_model=SyncOk)
def put_event(body: SyncEvent, db: DbDep) -> SyncOk:
    now = utcnow()
    sync_svc.put_event(db, body, now)
    state.touch_pi_contact(db, now)
    db.commit()
    return SyncOk(server_time=now)


def _fetch(request: Request, after: int, limit: int) -> SubmissionsBatch:
    with request.app.state.sessionmaker() as db:
        now = utcnow()
        batch = sync_svc.fetch_feed(db, after, now, limit)
        state.touch_pi_contact(db, now)
        db.commit()
        return batch


@router.get("/submissions", response_model=SubmissionsBatch)
async def submissions(
    request: Request,
    after: int = Query(0, ge=0),
    wait: float = Query(0, ge=0, le=MAX_WAIT_S),
    limit: int = Query(100, ge=1, le=500),
) -> SubmissionsBatch:
    notifier = request.app.state.notifier
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        token = notifier.token()  # before the DB check, so a wakeup in between isn't lost
        batch = await anyio.to_thread.run_sync(_fetch, request, after, limit)
        remaining = deadline - loop.time()
        if batch.items or batch.cursor != after or remaining <= 0:
            return batch
        await notifier.wait(token, min(remaining, _RECHECK_S))


@router.post("/ack", response_model=AckResult)
def ack(body: AckBatch, db: DbDep) -> AckResult:
    now = utcnow()
    result = sync_svc.apply_acks(db, body, now)
    state.touch_pi_contact(db, now)
    db.commit()
    return result


@router.post("/status", response_model=StatusResult)
def status(body: StatusBatch, db: DbDep) -> StatusResult:
    now = utcnow()
    result = sync_svc.apply_status(db, body)
    state.touch_pi_contact(db, now)
    db.commit()
    return result
