import asyncio
import time
from typing import ClassVar

import pytest
from sqlalchemy import select

from rem.ingest import registry
from rem.ingest.base import Emit, IngestSource, PositionReport, QueueSource, SourceConfig
from rem.ingest.dispatcher import Dispatcher
from rem.ingest.supervisor import BACKOFF, DISABLED, ERROR, RUNNING, Supervisor
from rem.models import Event, Tracker
from rem.models import IngestSource as IngestSourceRow
from rem_shared.enums import EventStatus, Role, TrackerSourceKind


class FlakyConfig(SourceConfig):
    fail_times: int = 2


class FlakySource(IngestSource):
    """Crashes ``fail_times`` times, then emits one report and idles."""

    kind: ClassVar[str] = "flaky"
    Config: ClassVar[type[SourceConfig]] = FlakyConfig
    runs: ClassVar[int] = 0

    async def run(self, emit: Emit) -> None:
        type(self).runs += 1
        self.stats.connected = True
        if type(self).runs <= self.config.fail_times:
            raise ConnectionError(f"boom {type(self).runs}")
        self.stats.packet()
        await emit(PositionReport(TrackerSourceKind.APRS, "FLAKY-1", 30.0, -97.0))
        await asyncio.Event().wait()


@pytest.fixture
def flaky_kind(monkeypatch):
    FlakySource.runs = 0
    monkeypatch.setitem(registry.KINDS, "flaky", f"{__name__}:FlakySource")


@pytest.fixture
def active_event(Session):
    with Session() as s, s.begin():
        ev = Event(name="E", status=EventStatus.ACTIVE)
        s.add(ev)
        s.flush()
        return ev.id


async def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def add_row(Session, name, kind, enabled=True, config=None) -> int:
    with Session() as s, s.begin():
        row = IngestSourceRow(name=name, kind=kind, enabled=enabled, config_json=config or {})
        s.add(row)
        s.flush()
        return row.id


async def test_crashing_source_restarts_with_backoff(Session, active_event, flaky_kind):
    sid = add_row(Session, "flaky", "flaky")
    sup = Supervisor(Dispatcher(Session), Session, backoff_initial_s=0.01, backoff_max_s=0.05)
    await sup.start()
    try:
        r = sup.runners[sid]
        await wait_for(lambda: r.source.stats.positions == 1)
        st = sup.status()["sources"][0]
        assert st["state"] == RUNNING and st["restarts"] == 2 and st["id"] == sid
        assert st["last_error"] == "ConnectionError: boom 2"
        assert st["packets"] == 1 and st["last_position_at"] is not None
        await wait_for(lambda: sup.dispatcher.stats.accepted == 1)
        with Session() as s:
            t = s.scalar(select(Tracker))
            assert t.identifier == "FLAKY-1" and t.resource_id is None
    finally:
        await sup.stop()
    assert sup.runners == {}


async def test_backoff_state_visible_and_grows(Session, flaky_kind):
    sid = add_row(Session, "flaky", "flaky", config={"fail_times": 100})
    sup = Supervisor(Dispatcher(Session), Session, backoff_initial_s=0.2, backoff_max_s=10)
    await sup.start()
    try:
        r = sup.runners[sid]
        await wait_for(lambda: r.state == BACKOFF)
        assert sup.status()["sources"][0]["next_retry_at"] is not None
        await asyncio.sleep(0.5)
        # 0.2 s then 0.4 s: two or three runs by now, not dozens.
        assert 2 <= FlakySource.runs <= 3
    finally:
        await sup.stop()


async def test_disabled_and_bad_config_rows(Session, flaky_kind):
    off = add_row(Session, "off", "flaky", enabled=False)
    bad = add_row(Session, "bad", "flaky", config={"fail_times": "lots"})
    unknown = add_row(Session, "unknown", "nope")
    sup = Supervisor(Dispatcher(Session), Session)
    await sup.start()
    try:
        assert sup.runners[off].state == DISABLED and sup.runners[off].task is None
        assert sup.runners[bad].state == ERROR and "invalid config" in sup.runners[bad].last_error
        assert sup.runners[unknown].state == ERROR
        assert FlakySource.runs == 0
    finally:
        await sup.stop()


async def test_reload_restarts_only_changed_source(Session, flaky_kind):
    a = add_row(Session, "a", "flaky", config={"fail_times": 0})
    b = add_row(Session, "b", "flaky", config={"fail_times": 0})
    sup = Supervisor(Dispatcher(Session), Session)
    await sup.start()
    try:
        await wait_for(lambda: FlakySource.runs == 2)
        task_a, task_b = sup.runners[a].task, sup.runners[b].task
        with Session() as s, s.begin():
            s.get(IngestSourceRow, b).enabled = False
        await sup.reload(b)
        assert sup.runners[b].state == DISABLED and task_b.cancelled()
        assert sup.runners[a].task is task_a and not task_a.done()
        with Session() as s, s.begin():
            s.delete(s.get(IngestSourceRow, a))
        await sup.reload(a)
        assert a not in sup.runners and task_a.cancelled()
    finally:
        await sup.stop()


async def test_attached_memory_source(Session, active_event):
    sup = Supervisor(Dispatcher(Session), Session)
    await sup.start()
    try:
        src = QueueSource("sim")
        sup.attach(src)
        src.put(PositionReport(TrackerSourceKind.HTTP, "sim-1", 30.0, -97.0))
        await wait_for(lambda: sup.dispatcher.stats.accepted == 1)
        st = sup.status()["sources"]
        assert [(x["id"], x["name"], x["kind"], x["positions"]) for x in st] == [
            (None, "sim", "memory", 1)
        ]
        with Session() as s:
            assert s.scalar(select(Tracker.identifier)) == "SIM-1"
        await sup.detach("sim")
        assert sup.status()["sources"] == []
    finally:
        await sup.stop()


async def test_dispatch_failure_does_not_crash_source(Session, active_event):
    class Boom(Dispatcher):
        def dispatch(self, report, *, event_id=None):
            raise RuntimeError("db down")

    sup = Supervisor(Boom(Session), Session)
    await sup.start()
    try:
        src = QueueSource("sim")
        runner = sup.attach(src)
        src.put(PositionReport(TrackerSourceKind.HTTP, "X", 30.0, -97.0))
        src.put(PositionReport(TrackerSourceKind.HTTP, "Y", 30.0, -97.0))
        await wait_for(lambda: src.stats.positions == 2)
        assert runner.state == RUNNING and runner.restarts == 0
    finally:
        await sup.stop()


# --- API ---------------------------------------------------------------------------------------


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


def poll(client, pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = client.get("/api/ingest/status").json()
        if pred(st):
            return st
        time.sleep(0.02)
    raise AssertionError(f"status never matched: {st}")


def test_sources_crud_and_status(client, make_user, flaky_kind):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")
    assert client.get("/api/ingest/status").json() == {
        "sources": [],
        "dispatcher": {
            "accepted": 0,
            "duplicates": 0,
            "no_event": 0,
            "invalid": 0,
            "trackers_created": 0,
            "failures": 0,
        },
    }
    kinds = {k["kind"]: k for k in client.get("/api/ingest/kinds").json()}
    assert "kiss_tcp" in kinds and "port" in kinds["kiss_tcp"]["config_schema"]["properties"]

    # Defaults are filled in; unknown kinds and bad config are rejected.
    r = client.post(
        "/api/ingest/sources", json={"name": "RF", "kind": "kiss_tcp", "enabled": False}
    )
    assert r.status_code == 201, r.text
    rf = r.json()
    assert rf["config"]["host"] == "127.0.0.1" and rf["config"]["port"] == 8001
    assert client.post("/api/ingest/sources", json={"name": "X", "kind": "nope"}).status_code == 422
    bad = client.post(
        "/api/ingest/sources", json={"name": "X", "kind": "kiss_tcp", "config": {"port": 0}}
    )
    assert bad.status_code == 422 and "port" in bad.json()["detail"]
    extra = client.post(
        "/api/ingest/sources", json={"name": "X", "kind": "kiss_tcp", "config": {"hots": "x"}}
    )
    assert extra.status_code == 422
    dup = client.post("/api/ingest/sources", json={"name": "RF", "kind": "kiss_tcp"})
    assert dup.status_code == 409

    poll(client, lambda st: [s["state"] for s in st["sources"]] == ["disabled"])

    # Creating an enabled source starts it; editing restarts it; deleting removes it.
    r = client.post(
        "/api/ingest/sources",
        json={"name": "Flaky", "kind": "flaky", "config": {"fail_times": 0}},
    )
    fid = r.json()["id"]
    st = poll(client, lambda st: any(s["name"] == "Flaky" and s["packets"] for s in st["sources"]))
    assert [s["name"] for s in st["sources"]] == ["RF", "Flaky"]

    r = client.patch(f"/api/ingest/sources/{fid}", json={"name": "Flaky2", "enabled": False})
    assert r.json()["name"] == "Flaky2" and r.json()["enabled"] is False
    poll(
        client,
        lambda st: st["sources"][1]["name"] == "Flaky2" and st["sources"][1]["state"] == "disabled",
    )
    assert client.patch(f"/api/ingest/sources/{fid}", json={"name": "RF"}).status_code == 409
    r = client.patch(f"/api/ingest/sources/{rf['id']}", json={"config": {"port": 8002}})
    assert r.json()["config"]["port"] == 8002 and r.json()["config"]["host"] == "127.0.0.1"

    assert client.get(f"/api/ingest/sources/{fid}").status_code == 200
    assert client.delete(f"/api/ingest/sources/{fid}").status_code == 204
    assert client.get(f"/api/ingest/sources/{fid}").status_code == 404
    poll(client, lambda st: [s["name"] for s in st["sources"]] == ["RF"])
    assert [s["name"] for s in client.get("/api/ingest/sources").json()] == ["RF"]


def test_permissions(client, make_user):
    make_user("OP1", role=Role.OPERATOR)
    assert client.get("/api/ingest/status").status_code == 401
    login(client, "OP1")
    assert client.get("/api/ingest/status").status_code == 200  # operators can watch status
    assert client.get("/api/ingest/sources").status_code == 403
    assert (
        client.post("/api/ingest/sources", json={"name": "A", "kind": "kiss_tcp"}).status_code
        == 403
    )
    assert client.get("/api/ingest/kinds").status_code == 403
