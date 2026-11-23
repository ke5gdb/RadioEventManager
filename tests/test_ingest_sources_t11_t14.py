"""Tests for the APRS-IS (T11), HTTP push (T12), Horus UDP (T13) sources and the simulator (T14)."""

import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from rem.db import utcnow
from rem.ingest.aprs_is import AprsIsConfig, AprsIsSource, build_filter, login_line
from rem.ingest.horus_udp import HorusUdpConfig, HorusUdpSource, parse_datagram
from rem.ingest.http_push import PayloadError, parse_payload
from rem.models import Event, Position, Resource, Route, Tracker
from rem.models import IngestSource as IngestSourceRow
from rem.simulator import SimConfig, Simulator
from rem_shared.enums import EventStatus, ResourceType, TrackerSourceKind

APRS = TrackerSourceKind.APRS
UNCOMPRESSED = "W1XYZ-3>APRS,WIDE1-1:!3000.00N/09700.00W>Test"


async def until(cond, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        assert asyncio.get_running_loop().time() < end, "timed out"
        await asyncio.sleep(0.01)


# --- T11 APRS-IS ---------------------------------------------------------------------------------


def test_build_filter():
    assert build_filter([]) == ""
    assert build_filter(["w1xyz-3", "K5ABC", "W1XYZ-3"]) == "b/K5ABC/W1XYZ-3"
    f = build_filter(["K5ABC"], [(30.0, -97.0), (30.1, -97.1)], extra="m/50")
    b, r, m = f.split()
    assert b == "b/K5ABC" and m == "m/50"
    _, lat, lon, km = r.split("/")
    assert float(lat) == pytest.approx(30.05) and float(lon) == pytest.approx(-97.05)
    assert int(km) >= 9  # half-diagonal ~7 km + 2 km buffer


def test_build_filter_splits_long_budlist():
    calls = [f"W1AAA-{i}" for i in range(1, 15)] + [f"K5BB{i:02d}" for i in range(80)]
    parts = build_filter(calls).split()
    assert len(parts) > 1 and all(p.startswith("b/") and len(p) <= 305 for p in parts)
    heard = {c for p in parts for c in p[2:].split("/")}
    assert heard == set(calls)


def test_login_line():
    cfg = AprsIsConfig(callsign="ke5gdb")
    line = login_line(cfg, "b/K5ABC r/30/-97/10")
    assert line.startswith("user KE5GDB pass -1 vers RadioEventManager ")
    assert line.endswith(" filter b/K5ABC r/30/-97/10\r\n")
    assert "filter" not in login_line(cfg, "")


def test_aprs_is_config_requires_callsign():
    with pytest.raises(ValueError):
        AprsIsConfig()


async def test_aprs_is_handle_line():
    src = AprsIsSource("is", AprsIsConfig(callsign="N0CALL"))
    got = []

    async def emit(r):
        got.append(r)

    await src.handle_line(b"# javAPRSSrvr 4.3.0\r\n", emit)
    await src.handle_line(b"# logresp N0CALL unverified, server T2TEST\r\n", emit)
    assert src.stats.packets == 0 and "unverified" in src.stats.detail
    await src.handle_line((UNCOMPRESSED + "\r\n").encode(), emit)
    await src.handle_line(b"W1XYZ-3>APRS:>just a status\r\n", emit)
    await src.handle_line(b"garbage with no header\r\n", emit)
    assert [r.identifier for r in got] == ["W1XYZ-3"]
    assert got[0].lat == pytest.approx(30.0) and got[0].source_name == "is"
    assert (src.stats.packets, src.stats.ignored, src.stats.errors) == (3, 1, 1)


@pytest.fixture
def aprs_env(Session):
    with Session() as s, s.begin():
        ev = Event(name="E", status=EventStatus.ACTIVE)
        s.add(ev)
        s.flush()
        res = Resource(event_id=ev.id, name="SAG 1", type=ResourceType.SAG, seats_total=4)
        s.add(res)
        s.flush()
        s.add(Tracker(event_id=ev.id, resource_id=res.id, source_kind=APRS, identifier="K5ABC-1"))
        s.add(Tracker(event_id=ev.id, source_kind=APRS, identifier="HEARD-1"))  # unassigned
        s.add(
            Route(
                event_id=ev.id,
                name="R",
                geometry_json=[[30.0, -97.0], [30.1, -97.0]],
                cum_dist_m_json=[0.0, 11000.0],
                length_m=11000.0,
            )
        )
        return ev.id, res.id


async def test_aprs_is_login_filter_update_and_packets(Session, aprs_env):
    event_id, res_id = aprs_env
    lines: list[str] = []
    conn_ready = asyncio.Event()

    async def server(reader, writer):
        lines.append((await reader.readline()).decode().strip())
        writer.write(b"# logresp N0CALL unverified, server TEST\r\n")
        writer.write((UNCOMPRESSED + "\r\n").encode())
        await writer.drain()
        conn_ready.set()
        while data := await reader.readline():
            lines.append(data.decode().strip())

    srv = await asyncio.start_server(server, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    cfg = AprsIsConfig(callsign="N0CALL", host="127.0.0.1", port=port, filter_refresh_s=0.05)
    src = AprsIsSource("is", cfg, session_factory=Session)
    got = []

    async def emit(r):
        got.append(r)

    task = asyncio.create_task(src.run(emit))
    try:
        await asyncio.wait_for(conn_ready.wait(), 3)
        await until(lambda: got)
        assert lines[0].startswith("user N0CALL pass -1 vers RadioEventManager ")
        assert " filter b/K5ABC-1 r/30.050/-97.000/" in lines[0]
        assert "HEARD-1" not in lines[0]

        with Session() as s, s.begin():  # assign a second tracker -> filter is resent
            s.add(
                Tracker(
                    event_id=event_id, resource_id=res_id, source_kind=APRS, identifier="K5ABC-2"
                )
            )
        await until(lambda: any(ln.startswith("#filter") for ln in lines))
        new = next(ln for ln in lines if ln.startswith("#filter"))
        assert new.startswith("#filter b/K5ABC-1/K5ABC-2 r/")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        srv.close()
        await srv.wait_closed()
    assert got[0].identifier == "W1XYZ-3"


async def test_aprs_is_reconnects(Session, aprs_env):
    connects = 0

    async def server(reader, writer):
        nonlocal connects
        connects += 1
        await reader.readline()
        writer.close()  # drop immediately

    srv = await asyncio.start_server(server, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    cfg = AprsIsConfig(callsign="N0CALL", host="127.0.0.1", port=port, reconnect_initial_s=0.02)
    src = AprsIsSource("is", cfg, session_factory=Session)
    task = asyncio.create_task(src.run(lambda r: asyncio.sleep(0)))
    try:
        await until(lambda: connects >= 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        srv.close()


# --- T12 HTTP push -------------------------------------------------------------------------------


def test_parse_native_single_and_array():
    reps, ot = parse_payload(
        {
            "identifier": "bike1",
            "lat": 30.5,
            "lon": -97.5,
            "alt_m": 200,
            "course": 90,
            "speed_mps": 5,
            "timestamp": "2026-11-22T15:00:00Z",
        }
    )
    assert not ot and len(reps) == 1
    r = reps[0]
    assert (r.source_kind, r.identifier, r.lat, r.alt_m, r.course, r.speed_mps) == (
        TrackerSourceKind.HTTP,
        "bike1",
        30.5,
        200.0,
        90.0,
        5.0,
    )
    assert r.reported_at == datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    reps, _ = parse_payload(
        [
            {"identifier": "a", "lat": 1, "lon": 2, "timestamp": 1700000000},
            {"identifier": "b", "lat": 1, "lon": 2, "timestamp": "2026-01-01T00:00:00"},
        ]
    )
    assert [x.identifier for x in reps] == ["a", "b"]
    assert reps[0].reported_at == datetime.fromtimestamp(1700000000, UTC)
    assert reps[1].reported_at.tzinfo is not None


def test_parse_owntracks():
    reps, ot = parse_payload(
        {
            "_type": "location",
            "tid": "ab",
            "topic": "owntracks/u/d",
            "lat": 30.0,
            "lon": -97.0,
            "alt": 150,
            "vel": 36,
            "cog": 270,
            "tst": 1700000000,
        }
    )
    assert ot and reps[0].identifier == "ab"
    assert reps[0].speed_mps == pytest.approx(10.0) and reps[0].course == 270
    assert reps[0].reported_at == datetime.fromtimestamp(1700000000, UTC)
    reps, _ = parse_payload({"_type": "location", "topic": "owntracks/u/d", "lat": 1, "lon": 2})
    assert reps[0].identifier == "owntracks/u/d"
    reps, ot = parse_payload({"_type": "lwt", "tst": 1})
    assert ot and reps == []


@pytest.mark.parametrize(
    "body",
    [
        {"lat": 1, "lon": 2},
        {"identifier": "a", "lat": "x", "lon": 2},
        {"identifier": "a", "lat": 1},
        {"identifier": "a", "lat": 1, "lon": 2, "timestamp": "yesterday"},
        {"identifier": "a", "lat": True, "lon": 2},
        "text",
        [{"identifier": "a", "lat": 1, "lon": 2}, 5],
    ],
)
def test_parse_payload_rejects(body):
    with pytest.raises(PayloadError):
        parse_payload(body)


@pytest.fixture
def http_env(client, Session):
    with Session() as s, s.begin():
        s.add(Event(name="E", status=EventStatus.ACTIVE))
        s.add(
            IngestSourceRow(
                name="push", kind="http", enabled=True, config_json={"api_keys": ["secret-key-1"]}
            )
        )
        s.add(
            IngestSourceRow(
                name="off", kind="http", enabled=False, config_json={"api_keys": ["disabled-key"]}
            )
        )
    return client


def test_http_push_end_to_end(http_env, Session):
    c = http_env
    # The supervisor loaded the row at startup only if it existed then; reload via the API path.
    with Session() as s:
        ids = [r.id for r in s.scalars(select(IngestSourceRow))]
    for i in ids:
        c.app.state.ingest.reload_threadsafe(i)
    import time

    time.sleep(0.3)
    body = {"identifier": "bike1", "lat": 30.5, "lon": -97.5}
    assert c.post("/api/ingest/position", json=body).status_code == 401
    assert (
        c.post("/api/ingest/position", json=body, headers={"X-API-Key": "nope"}).status_code == 401
    )
    assert (
        c.post("/api/ingest/position", json=body, headers={"X-API-Key": "disabled-key"}).status_code
        == 401
    )
    h = {"X-API-Key": "secret-key-1"}
    r = c.post("/api/ingest/position", json=body, headers=h)
    assert r.status_code == 200 and r.json()["accepted"] == 1
    r = c.post("/api/ingest/position", json=body, headers=h)  # identical -> deduped
    assert r.json()["duplicate"] == 1
    assert c.post("/api/ingest/position", json={"lat": 1}, headers=h).status_code == 422
    r = c.post(
        "/api/ingest/position",
        headers=h,
        json={"_type": "location", "tid": "ot", "lat": 30.6, "lon": -97.6},
    )
    assert r.status_code == 200 and r.json() == []
    with Session() as s:
        idents = {(t.source_kind, t.identifier) for t in s.scalars(select(Tracker))}
        pos = s.scalar(select(func.count(Position.id)))
    assert idents == {(TrackerSourceKind.HTTP, "BIKE1"), (TrackerSourceKind.HTTP, "OT")}
    assert pos == 2


def test_http_config_rejects_short_key():
    from rem.ingest.http_push import HttpPushConfig

    with pytest.raises(ValueError):
        HttpPushConfig(api_keys=["short"])


# --- T13 Horus -----------------------------------------------------------------------------------

SUMMARY = {
    "type": "PAYLOAD_SUMMARY",
    "callsign": "4FSKTEST",
    "latitude": -34.5,
    "longitude": 138.25,
    "altitude": 1234,
    "speed": 36.0,
    "heading": -1,
    "time": "01:02:03",
    "comment": "HorusDemodLib",
    "temp": -1,
    "sats": 9,
    "batt_voltage": 3.1,
}


def test_horus_parse():
    r = parse_datagram(json.dumps(SUMMARY).encode(), "h")
    assert r.source_kind == TrackerSourceKind.HORUS and r.identifier == "4FSKTEST"
    assert (r.lat, r.lon, r.alt_m) == (-34.5, 138.25, 1234.0)
    assert r.speed_mps == pytest.approx(10.0) and r.course is None
    assert (r.reported_at.hour, r.reported_at.minute, r.reported_at.second) == (1, 2, 3)
    assert r.reported_at <= utcnow() + timedelta(minutes=5)


def test_horus_unknown_speed_and_heading_and_time_rollover():
    now = utcnow()
    future = (now + timedelta(hours=2)).strftime("%H:%M:%S")
    msg = {**SUMMARY, "speed": -1, "heading": 270, "time": future}
    r = parse_datagram(json.dumps(msg).encode())
    assert r.speed_mps is None and r.course == 270
    assert r.reported_at <= now + timedelta(minutes=5)
    assert parse_datagram(json.dumps({**SUMMARY, "time": "bogus"}).encode()).reported_at is None


def test_horus_ignores_and_errors():
    assert parse_datagram(b"not json") is None
    assert parse_datagram(json.dumps({"type": "OTHER"}).encode()) is None
    assert parse_datagram(b"[1,2]") is None
    from rem.ingest.horus_udp import DatagramError

    with pytest.raises(DatagramError):
        parse_datagram(json.dumps({"type": "PAYLOAD_SUMMARY", "callsign": "X"}).encode())


async def test_horus_udp_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    src = HorusUdpSource("horus", HorusUdpConfig(host="127.0.0.1", port=port))
    got = []

    async def emit(r):
        got.append(r)

    task = asyncio.create_task(src.run(emit))
    try:
        await until(lambda: src.stats.connected)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.sendto(json.dumps({"type": "OTHER"}).encode(), ("127.0.0.1", port))
        tx.sendto(json.dumps(SUMMARY).encode(), ("127.0.0.1", port))
        tx.close()
        await until(lambda: got)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert got[0].identifier == "4FSKTEST"
    assert src.stats.ignored == 1 and src.stats.connected is False


# --- T14 simulator -------------------------------------------------------------------------------


@pytest.fixture
def sim_event(Session):
    with Session() as s, s.begin():
        ev = Event(name="Sim", status=EventStatus.ACTIVE)
        s.add(ev)
        s.flush()
        return ev.id


def test_simulator_setup_is_idempotent(Session, sim_event):
    sim = Simulator(SimConfig(event_id=sim_event, seed=1), Session)
    sim.prepare()
    sim.prepare()
    with Session() as s:
        res = list(s.scalars(select(Resource).where(Resource.event_id == sim_event)))
        assert len(res) == 6
        sags = [r for r in res if r.type == ResourceType.SAG]
        assert len(sags) == 4 and all(r.seats_total in (3, 4) for r in sags)
        assert s.scalar(select(func.count(Tracker.id))) == 10  # 4 SAGs x 2 + sweep + lead
        assert s.scalar(select(func.count(Route.id))) == 5


def test_simulator_moves_at_realistic_speed(Session, sim_event):
    sim = Simulator(SimConfig(event_id=sim_event, interval_s=5, seed=2), Session)
    sim.prepare()
    assert all(15 * 0.44704 <= r.speed_mps <= 25 * 0.44704 for r in sim.riders)
    first = {r.identifier: r for r in sim.tick()}
    second = {r.identifier: r for r in sim.tick()}
    from rem.services.geometry import haversine_m

    moved = haversine_m(
        first["SIM1-1"].lat, first["SIM1-1"].lon, second["SIM1-1"].lat, second["SIM1-1"].lon
    )
    assert 20 < moved < 70  # 5 s at 15-25 mph is ~33-56 m (less if it turned at an end)
    assert sim.source.queue.qsize() == 20  # 10 trackers x 2 ticks


async def test_simulator_through_supervisor(Session, sim_event):
    from rem.ingest.supervisor import Supervisor

    sim = Simulator(SimConfig(event_id=sim_event, interval_s=0.05, seed=3), Session)
    sim.prepare()
    sup = Supervisor(session_factory=Session)
    await sup.start()
    sup.attach(sim.source)
    drive = asyncio.create_task(sim.drive())
    try:
        await until(lambda: sup.dispatcher.stats.accepted >= 10, timeout=5)
    finally:
        drive.cancel()
        await asyncio.gather(drive, return_exceptions=True)
        await sup.stop()
    with Session() as s:
        moved = s.scalars(select(Resource).where(Resource.last_seen_at.is_not(None))).all()
        assert len(moved) == 6
        assert s.scalar(select(func.count(Tracker.id))) == 10  # nothing auto-created


def test_simulator_cards(Session, sim_event):
    from rem.models import Card

    sim = Simulator(SimConfig(event_id=sim_event, seed=4), Session)
    sim.prepare()
    assert sim.add_random_card() == 1
    assert sim.add_random_card() == 2
    with Session() as s:
        cards = list(s.scalars(select(Card).order_by(Card.number)))
    assert [c.number for c in cards] == [1, 2] and all(c.lat and c.route_id for c in cards)


def test_registry_lists_new_kinds():
    from rem.ingest import registry

    assert {"aprs_is", "http", "horus_udp", "kiss_tcp"} <= set(registry.known_kinds())
    for k in registry.known_kinds():
        registry.source_class(k).Config.model_json_schema()
