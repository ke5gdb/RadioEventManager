import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from rem import __version__, realtime
from rem.api import auth as auth_api
from rem.api import cards as cards_api
from rem.api import driver as driver_api
from rem.api import events as events_api
from rem.api import ingest as ingest_api
from rem.api import links as links_api
from rem.api import log as log_api
from rem.api import markers as markers_api
from rem.api import pi_portal as pi_portal_api
from rem.api import public as public_api
from rem.api import resources as resources_api
from rem.api import routes as routes_api
from rem.api import search as search_api
from rem.api import stats as stats_api
from rem.api import sync as sync_api
from rem.api import tiles as tiles_api
from rem.api import users as users_api
from rem.config import get_settings
from rem.db import get_sessionmaker
from rem.geocode import Geocoder
from rem.ingest.supervisor import Supervisor
from rem.simulator import Simulator
from rem.snooze import SnoozeScheduler
from rem.sync.client import SyncClient
from rem.tiles import TileService

WEB_DIR = Path(__file__).parent / "web"
STATIC_DIR = WEB_DIR / "static"
SHARED_STATIC_DIR = Path(__file__).resolve().parent.parent / "rem_shared" / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    simulator: Simulator | None = getattr(app.state, "simulator", None)
    realtime.bus.bind(asyncio.get_running_loop())
    realtime.bus.set_active_event(await anyio.to_thread.run_sync(realtime.load_active_event_id))
    tiles = TileService(get_settings())
    app.state.tiles = tiles
    geocoder = Geocoder(get_settings(), get_sessionmaker())
    app.state.geocoder = geocoder
    supervisor = Supervisor()
    app.state.ingest = supervisor
    await supervisor.start()
    sim_task: asyncio.Task | None = None
    if simulator is not None:
        await anyio.to_thread.run_sync(simulator.prepare)
        supervisor.attach(simulator.source)
        sim_task = asyncio.create_task(simulator.drive(), name="simulator")
    # Pi <-> VPS portal sync (T22): only when REM_PORTAL_SYNC_URL is set.
    portal_sync: SyncClient | None = None
    if get_settings().PORTAL_SYNC_URL:
        portal_sync = SyncClient.from_settings(get_settings(), get_sessionmaker())
        await portal_sync.start()
    app.state.portal_sync = portal_sync
    # Wakes snoozed cards at expiry and publishes card.upsert (no browser needed).
    snoozer = SnoozeScheduler(get_sessionmaker())
    await snoozer.start()
    app.state.snooze = snoozer
    try:
        yield
    finally:
        await snoozer.stop()
        app.state.snooze = None
        if portal_sync is not None:
            await portal_sync.stop()
        app.state.portal_sync = None
        if sim_task is not None:
            sim_task.cancel()
            await asyncio.gather(sim_task, return_exceptions=True)
        await supervisor.stop()
        app.state.ingest = None
        await tiles.aclose()
        app.state.tiles = None
        await geocoder.aclose()
        app.state.geocoder = None
        realtime.bus.unbind()


def create_app(simulator: Simulator | None = None) -> FastAPI:
    app = FastAPI(title="RadioEventManager", version=__version__, lifespan=lifespan)
    app.state.simulator = simulator

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # Operator pages; their JS redirects to /login on a 401.
    for page_name in ("board", "map", "ops", "stats", "admin", "log"):

        @app.get(f"/{page_name}", include_in_schema=False)
        def operator_page(page_name: str = page_name) -> FileResponse:
            return FileResponse(STATIC_DIR / f"{page_name}.html")

    # Public volunteer map (T31): shared page, no auth.
    @app.get("/volunteer", include_in_schema=False)
    def volunteer_page() -> FileResponse:
        return FileResponse(SHARED_STATIC_DIR / "volunteer" / "index.html")

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "login.html")

    app.include_router(auth_api.router)
    app.include_router(users_api.router)
    app.include_router(events_api.router)
    app.include_router(routes_api.router)
    app.include_router(resources_api.router)
    app.include_router(cards_api.router)
    app.include_router(markers_api.router)
    app.include_router(ingest_api.router)
    app.include_router(tiles_api.router)
    app.include_router(search_api.router)
    app.include_router(stats_api.router)
    app.include_router(log_api.router)
    app.include_router(public_api.router)
    app.include_router(driver_api.router)
    app.include_router(sync_api.router)
    app.include_router(links_api.router)
    app.include_router(pi_portal_api.router)  # Pi-local SAG portal: /e/, /s/, /api/portal/
    app.include_router(realtime.router)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/shared", StaticFiles(directory=SHARED_STATIC_DIR), name="shared")
    return app


app = create_app()
