import asyncio
import json
import struct
import time
import zlib
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from rem import tiles
from rem.app import create_app
from rem.config import Settings, get_settings
from rem.db import get_sessionmaker
from rem_shared.enums import Role

GPX_DIR = Path(__file__).parent / "fixtures" / "gpx"
UPSTREAM = "https://tiles.example.test/{z}/{x}/{y}.png?key=SECRET"


def tile_png(z, x, y) -> bytes:
    return tiles._png(4, 4, (z + x + y) % 256)


class FakeUpstream:
    def __init__(self):
        self.mode = "ok"  # ok | offline | 404 | html | 500
        self.delay = 0.0
        self.calls: list[str] = []
        self.user_agents: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        self.user_agents.append(request.headers.get("user-agent", ""))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.mode == "offline":
            raise httpx.ConnectError("Name or service not known", request=request)
        if self.mode == "404":
            return httpx.Response(404)
        if self.mode == "500":
            return httpx.Response(500)
        if self.mode == "html":
            return httpx.Response(200, text="<html>blocked</html>")
        z, x, y = (int(p) for p in request.url.path.removesuffix(".png").strip("/").split("/"))
        return httpx.Response(200, content=tile_png(z, x, y))


@pytest.fixture
def cache_dir(tmp_path):
    return tmp_path / "tiles"


@pytest.fixture
def tile_settings(db_url, cache_dir, monkeypatch):
    monkeypatch.setenv("REM_TILE_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("REM_TILE_URL", UPSTREAM)
    monkeypatch.setenv("REM_TILE_PRECACHE_RATE", "0")  # no rate limit in tests
    monkeypatch.setenv("REM_CONTACT_URL", "https://example.test/contact")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def upstream():
    return FakeUpstream()


def _client(upstream):
    c = TestClient(create_app())
    c.__enter__()
    svc = c.app.state.tiles
    svc.transport = httpx.MockTransport(upstream)
    svc.retry_backoff_s = 0.0
    return c


@pytest.fixture
def tclient(tile_settings, upstream):
    c = _client(upstream)
    yield c
    c.__exit__(None, None, None)


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def admin(tclient, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(tclient, "ADMIN1")


@pytest.fixture
def event_id(tclient, admin):
    ev = tclient.post("/api/events", json={"name": "Turkey Roll"}).json()
    files = [
        ("files", (p.name, p.read_bytes(), "application/gpx+xml"))
        for p in sorted(GPX_DIR.glob("*.gpx"))
    ]
    r = tclient.post(f"/api/events/{ev['id']}/routes", files=files)
    assert r.status_code == 201, r.text
    return ev["id"]


def wait_job(client, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = client.get("/api/tiles/precache").json()
        if st["state"] != "running":
            return st
        time.sleep(0.02)
    raise AssertionError(f"pre-cache job still running: {st}")


SMALL = {"min_zoom": 10, "max_zoom": 12, "buffer_km": 0.5}


# --- pure helpers ------------------------------------------------------------------------------


def test_tile_xy_known_values():
    assert tiles.tile_xy(0, 0, 0) == (0, 0)
    assert tiles.tile_xy(0.1, 0.1, 1) == (1, 0)
    assert tiles.tile_xy(51.5074, -0.1278, 10) == (511, 340)  # London
    assert tiles.tile_xy(89.9, 179.999, 3) == (7, 0)  # clamped into range
    assert tiles.tile_xy(-89.9, -180, 3) == (0, 7)


def test_plan_merges_overlapping_boxes():
    a = tiles.BBox(30.0, -97.8, 30.3, -97.5)
    b = tiles.BBox(30.2, -97.6, 30.5, -97.3)  # overlaps a
    plan = tiles.TilePlan([a, b], 10, 13)
    listed = list(plan)
    assert len(listed) == len(set(listed)) == plan.total()
    alone = tiles.TilePlan([a], 10, 13).total() + tiles.TilePlan([b], 10, 13).total()
    assert plan.total() < alone
    assert sorted(plan.counts()) == [10, 11, 12, 13]
    assert all(tiles.valid_tile(*t) for t in listed)


def test_buffer_grows_bbox_by_about_the_distance():
    b = tiles.BBox(30.0, -97.0, 30.1, -96.9).buffered(2.0)
    assert b.min_lat == pytest.approx(30.0 - 2 / 110.574)
    width_km = (b.max_lon - b.min_lon) * 111.32 * 0.8634  # cos(30.3°)
    assert width_km == pytest.approx(0.1 * 111.32 * 0.8634 + 4, rel=0.02)


def test_osm_detection_and_redaction():
    assert tiles.is_osm_tile_server("https://tile.openstreetmap.org/{z}/{x}/{y}.png")
    assert tiles.is_osm_tile_server("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png")
    assert tiles.is_osm_tile_server("https://A.TILE.OPENSTREETMAP.ORG/{z}/{x}/{y}.png")
    assert not tiles.is_osm_tile_server("https://tile.thunderforest.com/{z}/{x}/{y}.png")
    assert not tiles.is_osm_tile_server("https://tile.openstreetmap.org.evil.test/{z}.png")
    assert "SECRET" not in tiles.redact_url(UPSTREAM)


def test_placeholder_is_a_256px_gray_png():
    png = tiles.PLACEHOLDER_PNG
    assert tiles.image_media_type(png) == "image/png"
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (256, 256)
    idat_len = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41 : 41 + idat_len])
    assert len(raw) == 256 * 257 and set(raw) == {0, 0xDD}


def test_running_job_file_loads_as_interrupted(tile_settings, cache_dir):
    job = tiles.PrecacheJob(
        event_id=1, min_zoom=10, max_zoom=11, buffer_km=1, bboxes=[[0, 0, 1, 1]]
    )
    cache_dir.mkdir(parents=True)
    (cache_dir / tiles.JOB_FILE).write_text(json.dumps(job.to_json()))
    svc = tiles.TileService(Settings())
    assert svc.job is not None and svc.job.state == "interrupted" and svc.job.id == job.id
    (cache_dir / tiles.JOB_FILE).write_text("{not json")
    assert tiles.TileService(Settings()).job is None


# --- tile proxy --------------------------------------------------------------------------------


def test_miss_fetches_stores_then_hits(tclient, upstream, cache_dir):
    r = tclient.get("/tiles/12/960/1700.png")  # no login needed
    assert r.status_code == 200
    assert r.headers["x-tile-cache"] == "miss"
    assert r.headers["content-type"] == "image/png"
    assert "max-age" in r.headers["cache-control"]
    assert r.content == tile_png(12, 960, 1700)
    assert (cache_dir / "12" / "960" / "1700.png").read_bytes() == r.content
    assert upstream.calls == ["https://tiles.example.test/12/960/1700.png?key=SECRET"]
    assert upstream.user_agents[0].startswith("RadioEventManager/")
    assert "example.test/contact" in upstream.user_agents[0]

    r2 = tclient.get("/tiles/12/960/1700.png")
    assert r2.headers["x-tile-cache"] == "hit" and r2.content == r.content
    assert len(upstream.calls) == 1


def test_offline_returns_placeholder_and_backs_off(tclient, upstream, cache_dir):
    upstream.mode = "offline"
    r = tclient.get("/tiles/5/1/2.png")
    assert r.status_code == 200
    assert r.content == tiles.PLACEHOLDER_PNG
    assert r.headers["x-tile-cache"] == "placeholder"
    assert r.headers["cache-control"] == "no-store"
    assert not (cache_dir / "5" / "1" / "2.png").exists()
    # Within the cooldown no further upstream attempts are made.
    tclient.get("/tiles/5/1/3.png")
    assert len(upstream.calls) == 1
    # Cached tiles are still served while offline.
    tiles._write_atomic(cache_dir / "5" / "2" / "2.png", tile_png(5, 2, 2))
    assert tclient.get("/tiles/5/2/2.png").headers["x-tile-cache"] == "hit"


@pytest.mark.parametrize("mode", ["404", "html", "500"])
def test_bad_upstream_response_is_not_cached(tclient, upstream, cache_dir, mode):
    upstream.mode = mode
    r = tclient.get("/tiles/3/1/1.png")
    assert r.status_code == 200 and r.content == tiles.PLACEHOLDER_PNG
    assert not (cache_dir / "3").exists()
    upstream.mode = "ok"  # not an offline error, so no cooldown
    assert tclient.get("/tiles/3/1/1.png").headers["x-tile-cache"] == "miss"


@pytest.mark.parametrize("path", ["/tiles/2/4/0.png", "/tiles/2/0/4.png", "/tiles/20/0/0.png"])
def test_out_of_range_tile_is_404(tclient, upstream, path):
    assert tclient.get(path).status_code == 404
    assert upstream.calls == []


# --- admin endpoints ---------------------------------------------------------------------------


def test_admin_endpoints_require_admin(tclient, make_user, event_id):
    tclient.post("/api/auth/logout")
    make_user("OPER1", role=Role.OPERATOR)
    login(tclient, "OPER1")
    body = {"event_id": event_id, **SMALL}
    assert tclient.get("/api/tiles/cache").status_code == 403
    assert tclient.delete("/api/tiles/cache").status_code == 403
    assert tclient.post("/api/tiles/precache/estimate", json=body).status_code == 403
    assert tclient.post("/api/tiles/precache", json=body).status_code == 403
    assert tclient.get("/api/tiles/precache").status_code == 403


def test_estimate_counts_tiles_and_size(tclient, event_id, cache_dir):
    body = {"event_id": event_id, **SMALL}
    est = tclient.post("/api/tiles/precache/estimate", json=body).json()
    assert est["allowed"] and est["reason"] is None
    assert est["tiles"] > 0 and est["cached"] == 0 and est["to_fetch"] == est["tiles"]
    assert est["est_bytes"] == est["tiles"] * tiles.DEFAULT_TILE_BYTES
    assert [z["zoom"] for z in est["zooms"]] == [10, 11, 12]
    assert sum(z["tiles"] for z in est["zooms"]) == est["tiles"]

    bigger = tclient.post(
        "/api/tiles/precache/estimate", json={**body, "max_zoom": 14, "buffer_km": 3}
    ).json()
    assert bigger["tiles"] > est["tiles"]

    # A tile already on disk is counted as cached.
    z, x, y = next(iter(tiles.TilePlan([tiles.BBox(*b) for b in _job_bboxes(event_id)], 10, 10)))
    tiles._write_atomic(cache_dir / str(z) / str(x) / f"{y}.png", tile_png(z, x, y))
    again = tclient.post("/api/tiles/precache/estimate", json=body).json()
    assert again["cached"] == 1 and again["to_fetch"] == est["tiles"] - 1


def _job_bboxes(event_id):
    with get_sessionmaker()() as s:
        boxes = tiles.event_route_bboxes(s, event_id)
    return [b.buffered(SMALL["buffer_km"]).as_list() for b in boxes]


def test_estimate_errors(tclient, admin):
    assert tclient.post("/api/tiles/precache/estimate", json={"event_id": 999}).status_code == 404
    ev = tclient.post("/api/events", json={"name": "Empty"}).json()
    r = tclient.post("/api/tiles/precache", json={"event_id": ev["id"]})
    assert r.status_code == 422 and "no routes" in r.json()["detail"]
    r = tclient.post(
        "/api/tiles/precache/estimate", json={"event_id": ev["id"], "min_zoom": 12, "max_zoom": 10}
    )
    assert r.status_code == 422


def test_precache_runs_to_completion_and_resumes(tclient, upstream, event_id, cache_dir):
    body = {"event_id": event_id, **SMALL}
    total = tclient.post("/api/tiles/precache/estimate", json=body).json()["tiles"]
    r = tclient.post("/api/tiles/precache", json=body)
    assert r.status_code == 202, r.text
    assert r.json()["total"] == total
    st = wait_job(tclient)
    assert st["state"] == "done", st
    assert st["fetched"] == total and st["skipped"] == 0 and st["failed"] == 0
    assert st["done"] == total and st["percent"] == 100.0 and st["finished_at"]
    assert len(upstream.calls) == total == len(set(upstream.calls))
    assert st["bytes"] > 0

    report = tclient.get("/api/tiles/cache").json()
    assert report["tiles"] == total and report["bytes"] == st["bytes"]
    assert [z["zoom"] for z in report["zooms"]] == [10, 11, 12]
    assert "SECRET" not in report["tile_url"] and report["precache_allowed"]
    assert report["upstream_online"] is True

    saved = json.loads((cache_dir / tiles.JOB_FILE).read_text())
    assert saved["state"] == "done" and saved["fetched"] == total

    # Re-running skips everything already on disk.
    st2 = tclient.post("/api/tiles/precache/resume").json()
    assert st2["state"] in ("running", "done")
    st2 = wait_job(tclient)
    assert st2["state"] == "done" and st2["skipped"] == total and st2["fetched"] == 0
    assert len(upstream.calls) == total


def test_precache_fails_when_offline_then_resumes(tclient, upstream, event_id):
    svc = tclient.app.state.tiles
    svc.max_consecutive_failures = 3
    upstream.mode = "offline"
    tclient.post("/api/tiles/precache", json={"event_id": event_id, **SMALL})
    st = wait_job(tclient)
    assert st["state"] == "failed" and st["resumable"]
    assert "Resume" in st["error"] and "ConnectError" in st["error"]
    assert st["fetched"] == 0

    upstream.mode = "ok"
    r = tclient.post("/api/tiles/precache/resume")
    assert r.status_code == 202
    st = wait_job(tclient)
    assert st["state"] == "done" and st["fetched"] == st["total"]


def test_cancel_and_single_job(tclient, upstream, event_id, cache_dir):
    upstream.delay = 0.05
    body = {"event_id": event_id, "min_zoom": 10, "max_zoom": 14, "buffer_km": 1}
    assert tclient.post("/api/tiles/precache", json=body).status_code == 202
    assert tclient.post("/api/tiles/precache", json=body).status_code == 409
    assert tclient.delete("/api/tiles/cache").status_code == 409  # no purge mid-job
    st = tclient.post("/api/tiles/precache/cancel").json()
    assert st["state"] == "cancelled" and st["resumable"] and st["done"] < st["total"]
    assert json.loads((cache_dir / tiles.JOB_FILE).read_text())["state"] == "cancelled"
    assert tclient.post("/api/tiles/precache/cancel").status_code == 409


def test_shutdown_mid_job_reports_interrupted(tile_settings, upstream, make_user, cache_dir):
    upstream.delay = 0.05
    c = _client(upstream)
    try:
        make_user("ADMIN1", role=Role.ADMIN)
        login(c, "ADMIN1")
        ev = c.post("/api/events", json={"name": "E"}).json()
        p = next(GPX_DIR.glob("ROUTE 44.gpx"))
        c.post(
            f"/api/events/{ev['id']}/routes",
            files=[("files", (p.name, p.read_bytes(), "application/gpx+xml"))],
        )
        body = {"event_id": ev["id"], "min_zoom": 10, "max_zoom": 14}
        assert c.post("/api/tiles/precache", json=body).status_code == 202
    finally:
        c.__exit__(None, None, None)
    assert json.loads((cache_dir / tiles.JOB_FILE).read_text())["state"] == "interrupted"

    c = _client(upstream)
    try:
        login(c, "ADMIN1")
        st = c.get("/api/tiles/precache").json()
        assert st["state"] == "interrupted" and st["resumable"]
    finally:
        c.__exit__(None, None, None)


def test_refuses_precache_against_osm(tile_settings, monkeypatch, upstream, make_user):
    monkeypatch.setenv("REM_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
    get_settings.cache_clear()
    c = _client(upstream)
    try:
        make_user("ADMIN1", role=Role.ADMIN)
        login(c, "ADMIN1")
        ev = c.post("/api/events", json={"name": "E"}).json()
        p = next(GPX_DIR.glob("8 MILE LOOP.gpx"))
        c.post(
            f"/api/events/{ev['id']}/routes",
            files=[("files", (p.name, p.read_bytes(), "application/gpx+xml"))],
        )
        body = {"event_id": ev["id"], **SMALL}
        est = c.post("/api/tiles/precache/estimate", json=body).json()
        assert est["allowed"] is False and "tile.openstreetmap.org" in est["reason"]
        r = c.post("/api/tiles/precache", json=body)
        assert r.status_code == 409 and "tile usage policy" in r.json()["detail"]
        assert c.get("/api/tiles/cache").json()["precache_allowed"] is False
        assert upstream.calls == []
        # On-demand browsing through the proxy still works.
        assert c.get("/tiles/1/0/0.png").headers["x-tile-cache"] == "miss"
    finally:
        c.__exit__(None, None, None)


def test_precache_refuses_oversized_area(tclient, event_id):
    tclient.app.state.tiles.max_tiles = 10
    body = {"event_id": event_id, **SMALL}
    est = tclient.post("/api/tiles/precache/estimate", json=body).json()
    assert not est["allowed"] and "limit" in est["reason"]
    r = tclient.post("/api/tiles/precache", json=body)
    assert r.status_code == 422 and "REM_TILE_PRECACHE_MAX_TILES" in r.json()["detail"]


def test_cache_report_and_purge(tclient, admin, cache_dir):
    for z, x, y in [(10, 1, 1), (10, 1, 2), (11, 3, 4)]:
        tiles._write_atomic(cache_dir / str(z) / str(x) / f"{y}.png", tile_png(z, x, y))
    (cache_dir / "notes.txt").write_text("keep me")
    (cache_dir / tiles.JOB_FILE).write_text("{}")

    report = tclient.get("/api/tiles/cache").json()
    assert report["tiles"] == 3
    assert {z["zoom"]: z["tiles"] for z in report["zooms"]} == {10: 2, 11: 1}

    r = tclient.delete("/api/tiles/cache", params={"zoom": 10}).json()
    assert r["removed_tiles"] == 2 and r["removed_bytes"] > 0
    assert not (cache_dir / "10").exists() and (cache_dir / "11" / "3" / "4.png").exists()

    assert tclient.delete("/api/tiles/cache").json()["removed_tiles"] == 1
    assert tclient.get("/api/tiles/cache").json()["tiles"] == 0
    assert (cache_dir / "notes.txt").exists() and (cache_dir / tiles.JOB_FILE).exists()


def test_tile_info_is_public_and_carries_attribution(tclient):
    r = tclient.get("/tiles/info.json")  # no login: the volunteer map needs it
    assert r.status_code == 200
    info = r.json()
    assert info["url"] == "/tiles/{z}/{x}/{y}.png" and info["max_zoom"] == tiles.MAX_ZOOM
    assert "OpenStreetMap" in info["attribution"] and "/copyright" in info["attribution"]


def test_tile_attribution_is_configurable(tile_settings, monkeypatch, upstream):
    credit = "Maps &copy; Example Tiles, Data &copy; OpenStreetMap contributors"
    monkeypatch.setenv("REM_TILE_ATTRIBUTION", credit)
    get_settings.cache_clear()
    c = _client(upstream)
    try:
        assert c.get("/tiles/info.json").json()["attribution"] == credit
    finally:
        c.__exit__(None, None, None)
