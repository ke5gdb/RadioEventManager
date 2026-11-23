"""Field relay app for the VPS. Imports nothing from ``rem``; may import ``rem_shared``.

T21: app skeleton, SAG request portal, Pi sync endpoints.
T32 adds the volunteer map mirror (``/map``, ``/api/public/map-state``); T33 the driver relay.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import anyio
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import sessionmaker

from portal import __version__
from portal.api import driver as driver_api
from portal.api import mirror as mirror_api
from portal.api import pages as pages_api
from portal.api import public as public_api
from portal.api import sync as sync_api
from portal.config import Settings, get_settings
from portal.db import init_db, make_engine, utcnow
from portal.notify import FeedNotifier
from portal.services import driver as driver_svc
from portal.services import sync as sync_svc

log = logging.getLogger("portal")

SHARED_STATIC_DIR = Path(__file__).resolve().parent.parent / "rem_shared" / "static"
# The SAG portal pages are shared with the Pi (rem_shared/static/portal, served at
# /shared/portal/...). /static keeps serving the same files for pages cached before the move.
STATIC_DIR = SHARED_STATIC_DIR / "portal"


def run_purge(app: FastAPI) -> int:
    settings: Settings = app.state.settings
    with app.state.sessionmaker() as db:
        n = sync_svc.purge_expired(db, utcnow(), timedelta(hours=settings.PURGE_AFTER_HOURS))
        driver_svc.purge_stale(db, utcnow(), timedelta(hours=settings.PURGE_AFTER_HOURS))  # T33
        db.commit()
        return n


async def _purge_loop(app: FastAPI) -> None:
    while True:
        try:
            await anyio.to_thread.run_sync(run_purge, app)
        except Exception:  # keep purging on the next tick
            log.exception("purge failed")
        await asyncio.sleep(app.state.settings.PURGE_INTERVAL_S)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.notifier.token()  # bind to this loop so commits from worker threads can wake polls
    task = asyncio.create_task(_purge_loop(app), name="portal-purge")
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="RadioEventManager field relay", version=__version__, lifespan=lifespan)
    engine = make_engine(settings.DATABASE_URL)
    init_db(engine)
    app.state.settings = settings
    if settings.TEST_MODE:
        log.warning(
            "PORTAL_TEST_MODE is ON: per-IP rate limits are disabled. Do not use in production."
        )
    app.state.engine = engine
    app.state.sessionmaker = sessionmaker(bind=engine, expire_on_commit=False)
    app.state.notifier = FeedNotifier()
    app.state.driver_notifier = FeedNotifier()  # T33: wakes the Pi's driver-actions long-poll

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": __version__, "app": "portal"}

    app.include_router(pages_api.router)
    app.include_router(public_api.router)
    app.include_router(sync_api.router)
    app.include_router(driver_api.router)  # T33
    app.include_router(driver_api.sync_router)  # T33
    app.include_router(mirror_api.router)  # T32: /map, /api/public/map-state
    app.include_router(mirror_api.sync_router)  # T32: PUT /sync/map-state

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/shared", StaticFiles(directory=SHARED_STATIC_DIR), name="shared")
    return app


def __getattr__(name: str):
    # `uvicorn portal.app:app` builds the app lazily, so importing this module (tests) doesn't
    # create ./data/portal.db.
    if name == "app":
        app = create_app()
        globals()["app"] = app
        return app
    raise AttributeError(name)
