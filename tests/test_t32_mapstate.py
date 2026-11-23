"""T32: volunteer map-state mirror to the VPS. The VPS is the real ``portal`` app in-process; the
Pi side is the real ``MapStateChannel`` (plus the T22 channels for the status-page loop)."""

from __future__ import annotations

import asyncio
import gzip
import json
import random
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from portal.app import create_app as create_portal
from portal.config import Settings as PortalSettings
from portal.services import mirror
from rem.db import utcnow
from rem.models import Card, Event, Marker, Resource, Route, Tracker
from rem.schemas import CardCreate, EventCreate, ResourceCreate
from rem.services import cards as card_svc
from rem.services import events as ev_svc
from rem.services import resources as res_svc
from rem.services.geometry import cumulative_distances
from rem.simulator import setup_demo
from rem.sync import portal as portal_channels
from rem.sync.client import SyncClient, default_channels
from rem.sync.mapstate import (
    MAP_STATE,
    MapStateChannel,
    build_map_push,
    content_signature,
    encode_push,
)
from rem_shared.enums import CardStatus, EventStatus
from rem_shared.public import MapResource, MapState
from rem_shared.sync import MapStatePush

SECRET = "t32-secret"
BASE = "http://vps.test"
BIB = "BIB48213"
PHONE = "555-867-5309"
NAME = "Zelda Requester"
DRIVER = "Quentin Driverson"  # resources.driver_name / vehicle_desc: rider-facing, not public
VEHICLE = "teal Subaru wagon"
SAG_POS = (0.0004, 0.0123)
VOLUNTEER_JS = (
    Path(__file__).resolve().parent.parent / "rem_shared" / "static" / "volunteer" / "volunteer.js"
)


# --- fixtures -------------------------------------------------------------------------------


@pytest.fixture
def world(Session, make_user):
    uid = make_user("KE5ABC")
    now = utcnow()
    with Session() as s, s.begin():
        ev = ev_svc.create_event(
            s, EventCreate(name="Turkey Roll", portal_open=True, net_control_phone="555-0100")
        )
        ev_svc.activate_event(s, ev.id)
        pts = [[0.0, i * 0.001] for i in range(101)]
        cum = cumulative_distances(pts)
        s.add(
            Route(
                event_id=ev.id,
                name="LINE",
                geometry_json=pts,
                cum_dist_m_json=cum,
                length_m=cum[-1],
            )
        )
        s.add(Marker(event_id=ev.id, kind="rest_stop", name="Rest 1", lat=0.0, lon=0.05))
        sag = res_svc.create_resource(
            s,
            ResourceCreate(
                event_id=ev.id,
                name="SAG 1",
                type="sag",
                seats_total=4,
                phone=PHONE,
                driver_name=DRIVER,
                vehicle_desc=VEHICLE,
            ),
            None,
        )
        sweep = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="Sweep", type="sweep"), None
        )
        s.flush()
        s.add(
            Tracker(
                event_id=ev.id,
                resource_id=sag.id,
                source_kind="aprs",
                identifier="W1XYZ-3",
                last_seen_at=now,
                last_lat=SAG_POS[0],
                last_lon=SAG_POS[1],
            )
        )
        s.add(
            Tracker(
                event_id=ev.id,
                resource_id=None,
                source_kind="http",
                identifier="N0CALL-9",
                last_seen_at=now - timedelta(minutes=30),
                last_lat=0.0,
                last_lon=0.02,
            )
        )
        sag.last_lat, sag.last_lon, sag.last_seen_at = SAG_POS[0], SAG_POS[1], now
        card = card_svc.create_card(
            s,
            CardCreate(
                event_id=ev.id,
                type="sag",
                subtype="ride.mechanical",
                bib=BIB,
                callback_phone=PHONE,
                requester_name=NAME,
                party_size=2,
                description=f"call {PHONE}",
            ),
            uid,
        )
        card_svc.assign(s, card.card.id, sag.id, uid)
        return {"event": ev.id, "token": ev.portal_token, "sag": sag.id, "sweep": sweep.id}


class RecordingTransport(httpx.AsyncBaseTransport):
    """Forwards to the portal ASGI app and keeps every (decoded) map-state body it sent."""

    def __init__(self, app) -> None:
        self.inner = httpx.ASGITransport(app=app)
        self.map_bodies: list[dict] = []
        self.headers: list[httpx.Headers] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sync/map-state":
            raw = await request.aread()
            if request.headers.get("content-encoding") == "gzip":
                raw = gzip.decompress(raw)
            self.map_bodies.append(json.loads(raw))
            self.headers.append(request.headers)
        return await self.inner.handle_async_request(request)


class Rig:
    def __init__(self, Session, tmp_path, *, heartbeat_s: float = 30.0) -> None:
        self.Session = Session
        self.portal = create_portal(
            PortalSettings(
                DATABASE_URL=f"sqlite:///{tmp_path / 'portal.db'}",
                SYNC_SECRET=SECRET,
                RATE_LIMIT_COUNT=1000,
                PURGE_INTERVAL_S=3600,
            )
        )
        self.transport = RecordingTransport(self.portal)
        self.map_ch = MapStateChannel(heartbeat_s=heartbeat_s)
        self.event_ch = portal_channels.EventChannel()
        self.sub_ch = portal_channels.SubmissionsChannel(wait_s=0)
        self.status_ch = portal_channels.StatusChannel()
        self.client = SyncClient(
            BASE,
            SECRET,
            Session,
            channels=[self.event_ch, self.sub_ch, self.status_ch, self.map_ch],
            transport=self.transport,
            listen_bus=False,
        )
        self.web = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.portal), base_url=BASE)
        self.sync_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.portal),
            base_url=BASE,
            headers={"Authorization": f"Bearer {SECRET}"},
        )

    async def push_map(self) -> float | None:
        return await self.map_ch.run_once(self.client)

    async def vps_map(self) -> httpx.Response:
        return await self.web.get("/api/public/map-state")

    async def close(self) -> None:
        await self.client.http.aclose()
        await self.web.aclose()
        await self.sync_http.aclose()


@pytest.fixture
async def rig(Session, world, tmp_path):
    r = Rig(Session, tmp_path)
    yield r
    await r.close()


def _move_sag(Session, sag_id: int, lat: float, lon: float) -> None:
    with Session() as s, s.begin():
        res = s.get(Resource, sag_id)
        res.last_lat, res.last_lon, res.last_seen_at = lat, lon, utcnow()


# --- the mirror -------------------------------------------------------------------------------


async def test_vps_response_equals_what_pi_sent(rig, world):
    assert (await rig.vps_map()).status_code == 404  # nothing synced yet
    await rig.push_map()
    [sent] = rig.transport.map_bodies
    assert rig.transport.headers[0]["content-encoding"] == "gzip"
    assert sent["event_id"] == world["event"]
    r = await rig.vps_map()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    d = r.json()
    # Everything the Pi sent is untouched; the VPS only adds received_at / server_now.
    assert {k: v for k, v in d.items() if k not in ("received_at", "server_now")} == {
        k: v for k, v in sent["state"].items() if k not in ("received_at", "server_now")
    }
    assert d["as_of"] == sent["state"]["as_of"]
    assert d["received_at"] and d["server_now"]
    # Same shape as the Pi's own /api/public/map-state.
    assert set(d) == set(MapState.model_fields)
    MapState.model_validate(d)
    assert d["event"]["name"] == "Turkey Roll"
    assert {t["identifier"] for t in d["trackers"]} == {"W1XYZ-3", "N0CALL-9"}  # incl. unassigned
    sag = next(x for x in d["resources"] if x["id"] == world["sag"])
    assert (sag["lat"], sag["lon"], sag["seats_used"]) == (*SAG_POS, 2)


async def test_change_is_pushed_unchanged_only_as_heartbeat(rig, world):
    await rig.push_map()
    delay = await rig.push_map()  # nothing changed, heartbeat not due
    assert len(rig.transport.map_bodies) == 1
    assert delay is not None and 0 < delay <= rig.map_ch.heartbeat_s
    _move_sag(rig.Session, world["sag"], 0.001, 0.02)
    await rig.push_map()
    assert len(rig.transport.map_bodies) == 2
    sag = next(x for x in (await rig.vps_map()).json()["resources"] if x["id"] == world["sag"])
    assert (sag["lat"], sag["lon"]) == (0.001, 0.02)


async def test_heartbeat_keeps_as_of_fresh(rig, world):
    await rig.push_map()
    first = (await rig.vps_map()).json()["as_of"]
    await asyncio.sleep(0.01)
    rig.map_ch._sent_at -= rig.map_ch.heartbeat_s  # 30 s pass with no change
    await rig.push_map()
    assert len(rig.transport.map_bodies) == 2
    second = (await rig.vps_map()).json()["as_of"]
    assert second > first
    a, b = rig.transport.map_bodies
    a["state"].pop("as_of"), b["state"].pop("as_of")
    assert a == b  # a heartbeat re-sends the same content


async def test_loop_coalesces_and_heartbeats(Session, world, tmp_path):
    """Real worker loop: a burst of changes + wakes is pushed at most once per min interval,
    and with no changes at all a heartbeat still goes out."""
    rig = Rig(Session, tmp_path, heartbeat_s=0.4)
    rig.map_ch.min_interval_s = 0.25
    rig.client.channels = [rig.map_ch]
    loop = asyncio.get_running_loop()
    try:
        await rig.client.start()
        started = loop.time()
        for i in range(12):
            _move_sag(Session, world["sag"], 0.001 * i, 0.02)
            rig.client.wake(MAP_STATE)
            await asyncio.sleep(0.05)
        elapsed = loop.time() - started
        await asyncio.sleep(0.3)  # let the last change go out
        burst = len(rig.transport.map_bodies)
        assert 2 <= burst <= int(elapsed / 0.25) + 2
        sag = next(x for x in (await rig.vps_map()).json()["resources"] if x["id"] == world["sag"])
        assert sag["lat"] == pytest.approx(0.011)  # the last change made it
        await asyncio.sleep(1.0)  # no changes: heartbeats only
        assert len(rig.transport.map_bodies) >= burst + 1
    finally:
        await rig.client.stop()
        await rig.close()


def test_wakes_on_map_changes_only():
    ch = MapStateChannel()
    for kind in (
        "resource.upsert",
        "resource.delete",
        "tracker.upsert",
        "marker.upsert",
        "marker.delete",
        "route.upsert",
        "route.delete",
        "event.updated",
    ):
        assert ch.wants({"type": kind}), kind
    for kind in ("card.upsert", "card.timeline", "log.append", "hello"):
        assert not ch.wants({"type": kind}), kind
    assert ch.min_interval_s == 5.0 and ch.heartbeat_s == 30.0


def test_registered_in_default_channels():
    assert any(isinstance(ch, MapStateChannel) for ch in default_channels())


async def test_stale_banner_condition(rig, world):
    """The VPS serves the Pi's own as_of, never its own clock, so 'Pi silent > 60 s' shows as an
    as_of older than 60 s, which is what the shared page's banner checks."""
    with rig.Session() as s:
        push = build_map_push(s)
    old = utcnow() - timedelta(seconds=90)
    push.state.as_of = old
    r = await rig.sync_http.put("/sync/map-state", content=push.model_dump_json())
    assert r.status_code == 200, r.text
    served = MapState.model_validate((await rig.vps_map()).json())
    assert served.as_of == old
    assert (utcnow() - served.as_of).total_seconds() > 60  # banner shown
    await rig.push_map()  # the Pi is back
    served = MapState.model_validate((await rig.vps_map()).json())
    assert (utcnow() - served.as_of).total_seconds() < 60  # banner hidden
    js = VOLUNTEER_JS.read_text(encoding="utf-8")
    assert "const WARN_AFTER_S = 60;" in js
    assert "banner.hidden = age <= WARN_AFTER_S;" in js


async def test_received_at_uses_vps_clock_not_pi_as_of(rig, world):
    with rig.Session() as s:
        push = build_map_push(s)
    push.state.as_of = utcnow() - timedelta(hours=5)  # Pi clock badly wrong
    before = utcnow()
    r = await rig.sync_http.put("/sync/map-state", content=push.model_dump_json())
    assert r.status_code == 200, r.text
    d = (await rig.vps_map()).json()
    served = MapState.model_validate(d)
    assert served.as_of == push.state.as_of  # Pi's value passed through untouched
    assert served.received_at is not None and served.server_now is not None
    assert before <= served.received_at <= served.server_now <= utcnow()
    assert (served.server_now - served.received_at).total_seconds() < 60  # fresh by VPS time
    # A Pi-supplied received_at/server_now is never trusted.
    body = push.model_dump(mode="json")
    body["state"]["received_at"] = "2000-01-01T00:00:00Z"
    await rig.sync_http.put("/sync/map-state", json=body)
    assert MapState.model_validate((await rig.vps_map()).json()).received_at.year > 2000


def test_pi_map_state_has_no_vps_fields(client):
    r = client.get("/api/public/map-state")
    assert r.status_code == 200
    assert "received_at" not in r.json() and "server_now" not in r.json()
    MapState.model_validate(r.json())


def test_volunteer_js_prefers_vps_clock_age():
    js = VOLUNTEER_JS.read_text(encoding="utf-8")
    assert "state.received_at && state.server_now" in js
    assert "new Date(state.server_now) - new Date(state.received_at)" in js
    assert "age = (Date.now() - asOf.getTime()) / 1000;" in js  # fallback on the Pi's as_of


# --- privacy (T31's test, repeated against the VPS) -------------------------------------------


async def test_privacy_no_bibs_or_phones_on_vps(rig, world):
    await rig.push_map()
    text = (await rig.vps_map()).text
    for secret in (BIB, PHONE, NAME, "5678", "555-867", "bib", "phone", "card", "description"):
        assert secret not in text, secret
    assert "driver_token" not in text
    # Driver names and vehicle descriptions never reach the VPS map (not even in the push).
    sent = json.dumps(rig.transport.map_bodies)
    for secret in (DRIVER, VEHICLE, "driver_name", "vehicle_desc"):
        assert secret not in text, secret
        assert secret not in sent, secret
    assert "SAG 1" in text


async def test_vps_strips_fields_the_shape_does_not_have(rig, world):
    with rig.Session() as s:
        body = build_map_push(s).model_dump(mode="json")
    body["state"]["cards"] = [{"bib": BIB, "callback_phone": PHONE}]
    body["state"]["resources"][0]["phone"] = PHONE
    body["state"]["trackers"][0]["requester_name"] = NAME
    r = await rig.sync_http.put("/sync/map-state", json=body)
    assert r.status_code == 200, r.text
    text = (await rig.vps_map()).text
    for secret in (BIB, PHONE, NAME, "cards", "phone"):
        assert secret not in text, secret


# --- protocol ---------------------------------------------------------------------------------


async def test_put_requires_secret_and_valid_body(rig, world):
    with rig.Session() as s:
        push = build_map_push(s)
    r = await rig.web.put("/sync/map-state", content=encode_push(push))
    assert r.status_code == 401
    r = await rig.sync_http.put(
        "/sync/map-state", content=b"not gzip", headers={"Content-Encoding": "gzip"}
    )
    assert r.status_code == 400
    r = await rig.sync_http.put("/sync/map-state", json={"state": {"routes": []}})
    assert r.status_code == 422
    r = await rig.sync_http.put(
        "/sync/map-state", content=b"{}", headers={"Content-Encoding": "br"}
    )
    assert r.status_code == 415
    r = await rig.sync_http.put(
        "/sync/map-state", content=encode_push(push), headers={"Content-Encoding": "gzip"}
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    r = await rig.sync_http.put("/sync/map-state", content=push.model_dump_json())  # plain JSON
    assert r.status_code == 200


async def test_no_active_event_pushes_empty_map(rig, world):
    await rig.push_map()
    with rig.Session() as s, s.begin():
        s.get(Event, world["event"]).status = EventStatus.DRAFT
    await rig.push_map()
    d = (await rig.vps_map()).json()
    assert rig.transport.map_bodies[-1]["event_id"] is None
    assert d["event"] is None and d["resources"] == [] and d["trackers"] == []


async def test_archive_purges_snapshot(rig, world):
    await rig.event_ch.run_once(rig.client)
    await rig.push_map()
    assert (await rig.vps_map()).status_code == 200
    with rig.Session() as s, s.begin():
        ev_svc.archive_event(s, world["event"])
    await rig.event_ch.run_once(rig.client)  # PUT /sync/event status=archived
    assert (await rig.vps_map()).status_code == 404
    # A snapshot of the archived event still in flight doesn't bring the map back.
    with rig.Session() as s:
        push = build_map_push(s)
    push.event_id = world["event"]
    r = await rig.sync_http.put("/sync/map-state", content=push.model_dump_json())
    assert r.status_code == 200
    assert (await rig.vps_map()).status_code == 404
    with rig.portal.state.sessionmaker() as s:
        assert mirror.get_snapshot(s) is None


# --- the status page's SAG position -----------------------------------------------------------


async def test_sag_position_end_to_end(rig, world):
    """Portal request -> Pi card -> assigned to SAG 1 -> status page shows SAG 1's mirrored
    position while assigned, and hides it once picked up."""
    await rig.event_ch.run_once(rig.client)
    r = await rig.web.post(
        f"/api/portal/{world['token']}/requests",
        json={
            "bib": "777",
            "callback_phone": "(555) 222-3333",
            "subtype": "ride.mechanical",
            "lat": 0.0,
            "lon": 0.05,
        },
    )
    assert r.status_code == 201, r.text
    status_token = r.json()["status_token"]
    await rig.sub_ch.run_once(rig.client)
    with rig.Session() as s, s.begin():
        card = s.scalars(select(Card).where(Card.bib == "777")).one()
        card_svc.assign(s, card.id, world["sag"], None)
        card_id = card.id
    await rig.status_ch.run_once(rig.client)

    st = (await rig.web.get(f"/api/portal/status/{status_token}")).json()
    assert st["stage"] == "assigned" and st["sag"] is None  # no mirror yet

    await rig.push_map()
    st = (await rig.web.get(f"/api/portal/status/{status_token}")).json()
    assert (st["sag"]["lat"], st["sag"]["lon"]) == SAG_POS
    assert st["sag"]["last_seen_at"] is not None

    _move_sag(rig.Session, world["sag"], 0.002, 0.03)
    await rig.push_map()
    st = (await rig.web.get(f"/api/portal/status/{status_token}")).json()
    assert (st["sag"]["lat"], st["sag"]["lon"]) == (0.002, 0.03)

    with rig.Session() as s, s.begin():
        card_svc.move_status(s, card_id, CardStatus.IN_ROUTE, None, None)
    await rig.status_ch.run_once(rig.client)
    st = (await rig.web.get(f"/api/portal/status/{status_token}")).json()
    assert st["sag"] is None  # hidden from "Picked up" onward


async def test_sag_position_lookup(rig, world):
    await rig.push_map()
    with rig.portal.state.sessionmaker() as s:
        pos = mirror.sag_position(s, world["event"], world["sag"])
        assert pos is not None and (pos.lat, pos.lon) == SAG_POS
        assert pos.last_seen_at is not None and pos.last_seen_at.tzinfo is not None
        assert mirror.sag_position(s, world["event"], world["sweep"]) is None  # no position
        assert mirror.sag_position(s, world["event"], 99999) is None  # unknown resource
        assert mirror.sag_position(s, world["event"] + 1, world["sag"]) is None  # other event


# --- the page ---------------------------------------------------------------------------------


async def test_map_page_and_assets(rig):
    r = await rig.web.get("/map")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "/shared/volunteer/volunteer.js" in r.text
    assert '<meta name="rem-tile-url" content="https://tile.openstreetmap.org/' in r.text
    assert 'name="rem-tile-attribution"' in r.text
    assert (await rig.web.get("/shared/volunteer/volunteer.js")).status_code == 200
    assert (await rig.web.get("/shared/js/maplayers.js")).status_code == 200


# --- size -------------------------------------------------------------------------------------


def test_snapshot_size_turkey_roll_plus_simulator(Session):
    """Full snapshots every time are fine while one stays well under ~50 KB gzipped."""
    rng = random.Random(7)
    now = utcnow()
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="Turkey Roll"))
        ev_svc.activate_event(s, ev.id)
        setup_demo(s, ev.id)  # all five Turkey Roll routes + the simulator's resources/trackers
        for t in s.scalars(select(Tracker).where(Tracker.event_id == ev.id)):
            t.last_seen_at, t.last_lat, t.last_lon = now, 35.123456, -97.123456
        for i in range(20):  # heard-but-unassigned trackers are always included
            s.add(
                Tracker(
                    event_id=ev.id,
                    source_kind="aprs",
                    identifier=f"N{i}XYZ-7",
                    last_seen_at=now,
                    last_lat=35 + rng.random(),
                    last_lon=-97 + rng.random(),
                )
            )
        for i in range(10):
            s.add(Marker(event_id=ev.id, kind="rest_stop", name=f"Rest {i}", lat=35.1, lon=-97.2))
    with Session() as s:
        push = build_map_push(s)
    assert len(push.state.routes) == 5 and len(push.state.trackers) == 30
    size = len(encode_push(push))
    assert size < 25_000, size  # measured ~8 KB


def test_signature_ignores_as_of():
    a = MapStatePush(
        event_id=1,
        state=MapState(as_of=utcnow(), resources=[MapResource(id=1, name="SAG", type="sag")]),
    )
    b = a.model_copy(deep=True)
    b.state.as_of = utcnow() + timedelta(seconds=5)
    assert content_signature(a) == content_signature(b)
    b.state.resources[0].lat = 1.0
    assert content_signature(a) != content_signature(b)


# --- heading arrow data (course / speed_mps) -----------------------------------------------------


def _set_fix(Session, sag_id: int, *, course, speed, age_s: int = 0) -> None:
    with Session() as s, s.begin():
        res = s.get(Resource, sag_id)
        res.last_course, res.last_speed = course, speed
        res.last_seen_at = utcnow() - timedelta(seconds=age_s)


async def test_heading_reaches_vps_when_fresh_and_moving(rig, world, Session):
    _set_fix(Session, world["sag"], course=269.6, speed=8.04)
    await rig.push_map()
    d = (await rig.vps_map()).json()
    sag = next(x for x in d["resources"] if x["id"] == world["sag"])
    assert (sag["course"], sag["speed_mps"]) == (270, 8.0)
    sweep = next(x for x in d["resources"] if x["name"] == "Sweep")
    assert sweep["course"] is None and sweep["speed_mps"] is None


async def test_heading_null_when_stale(rig, world, Session):
    _set_fix(Session, world["sag"], course=90.0, speed=9.0, age_s=3600)
    await rig.push_map()
    sag = next(x for x in (await rig.vps_map()).json()["resources"] if x["id"] == world["sag"])
    assert sag["stale"] is True
    assert sag["course"] is None and sag["speed_mps"] is None
