import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from rem import realtime
from rem.db import utcnow
from rem.ingest.base import PositionReport
from rem.ingest.dispatcher import Dispatcher
from rem.models import ActivityLog, Event, Position, Resource, Tracker
from rem_shared.enums import EventStatus, ResourceType, TrackerSourceKind

APRS = TrackerSourceKind.APRS
T0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)


@pytest.fixture
def sent(monkeypatch):
    msgs = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: msgs.append(enc))
    return msgs


@pytest.fixture
def setup(Session):
    """Active event with one SAG that has two APRS trackers. Returns (event_id, resource_id)."""
    with Session() as s, s.begin():
        ev = Event(name="Turkey Roll", status=EventStatus.ACTIVE)
        s.add(ev)
        s.flush()
        res = Resource(event_id=ev.id, name="SAG 1", type=ResourceType.SAG, seats_total=4)
        s.add(res)
        s.flush()
        for ident in ("W1XYZ-3", "W1XYZ-9"):
            s.add(Tracker(event_id=ev.id, resource_id=res.id, source_kind=APRS, identifier=ident))
        return ev.id, res.id


def rep(ident, lat, lon, at=None, **kw) -> PositionReport:
    return PositionReport(APRS, ident, lat, lon, reported_at=at, **kw)


def test_latest_packet_wins_across_trackers_out_of_order(Session, setup, sent):
    _, rid = setup
    d = Dispatcher(Session)
    # Tracker -9 reports the newest position first; an older -3 packet arrives late.
    assert d.dispatch(rep("W1XYZ-9", 30.2, -97.2, T0 + timedelta(minutes=5))).resource_moved
    late = d.dispatch(rep("w1xyz-3", 30.1, -97.1, T0))
    assert late.status == "ok" and not late.resource_moved
    with Session() as s:
        res = s.get(Resource, rid)
        t3 = s.scalar(select(Tracker).where(Tracker.identifier == "W1XYZ-3"))
        t9 = s.scalar(select(Tracker).where(Tracker.identifier == "W1XYZ-9"))
        assert (res.last_lat, res.last_lon) == (30.2, -97.2)
        assert res.last_seen_at == T0 + timedelta(minutes=5)
        assert res.last_tracker_id == t9.id
        # The late packet still updates its own tracker and is kept in history.
        assert (t3.last_lat, t3.last_seen_at) == (30.1, T0)
        assert s.scalar(select(func.count()).select_from(Position)) == 2
        assert {p.resource_id for p in s.scalars(select(Position))} == {rid}

    # A newer packet from -3 takes over.
    newer = d.dispatch(
        rep("W1XYZ-3", 30.3, -97.3, T0 + timedelta(minutes=6), alt_m=200.0, speed_mps=8.0)
    )
    assert newer.resource_moved
    with Session() as s:
        res = s.get(Resource, rid)
        assert (res.last_lat, res.last_alt_m, res.last_speed, res.last_tracker_id) == (
            30.3,
            200.0,
            8.0,
            newer.tracker_id,
        )
    types = [m.type for m in sent]
    assert types.count("resource.upsert") == 2 and types.count("tracker.upsert") == 3
    last_res = json.loads([m for m in sent if m.type == "resource.upsert"][-1].text)
    assert last_res["data"]["last_lat"] == 30.3


def test_tracker_never_moves_backwards(Session, setup, sent):
    d = Dispatcher(Session)
    d.dispatch(rep("W1XYZ-3", 30.2, -97.2, T0 + timedelta(minutes=1)))
    d.dispatch(rep("W1XYZ-3", 30.1, -97.1, T0))
    with Session() as s:
        t = s.scalar(select(Tracker).where(Tracker.identifier == "W1XYZ-3"))
        assert (t.last_lat, t.last_seen_at) == (30.2, T0 + timedelta(minutes=1))


def test_unknown_callsign_creates_unassigned_tracker(Session, setup, sent):
    ev_id, _ = setup
    d = Dispatcher(Session)
    r = d.dispatch(rep("n0call-7", 30.0, -97.0, raw="N0CALL-7>APRS:!...", source_name="rf"))
    assert r.status == "ok" and r.tracker_created and r.resource_id is None
    assert not r.resource_moved
    with Session() as s:
        t = s.get(Tracker, r.tracker_id)
        assert (t.event_id, t.identifier, t.resource_id, t.source_kind) == (
            ev_id,
            "N0CALL-7",
            None,
            APRS,
        )
        assert t.last_lat == 30.0 and t.last_seen_at is not None
        p = s.scalar(select(Position))
        assert (p.raw, p.source_name, p.resource_id) == ("N0CALL-7>APRS:!...", "rf", None)
        # Unaffiliated trackers don't clutter the activity log.
        assert s.scalar(select(func.count()).select_from(ActivityLog)) == 0
    assert [m.type for m in sent] == ["tracker.upsert"]
    # Heard again: same tracker, no new log entry.
    r2 = d.dispatch(rep("N0CALL-7", 30.01, -97.0))
    assert r2.tracker_id == r.tracker_id and not r2.tracker_created
    assert d.stats.trackers_created == 1


def test_missing_timestamp_uses_receive_time_and_future_is_clamped(Session, setup, sent):
    d = Dispatcher(Session)
    before = utcnow()
    d.dispatch(rep("W1XYZ-3", 30.0, -97.0))
    d.dispatch(rep("W1XYZ-9", 30.1, -97.0, utcnow() + timedelta(days=3)))
    after = utcnow()
    with Session() as s:
        for p in s.scalars(select(Position)):
            assert before <= p.reported_at <= after


def test_no_active_event_drops(Session, sent):
    d = Dispatcher(Session)
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0)).status == "no_event"
    assert d.stats.no_event == 1
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(Tracker)) == 0
    assert sent == []


def test_explicit_event_id_overrides_active(Session, setup, sent):
    with Session() as s, s.begin():
        other = Event(name="Draft")
        s.add(other)
        s.flush()
        other_id = other.id
    r = Dispatcher(Session).dispatch(rep("W1XYZ-3", 30.0, -97.0), event_id=other_id)
    with Session() as s:
        assert s.get(Tracker, r.tracker_id).event_id == other_id


@pytest.mark.parametrize(
    "lat,lon", [(0.0, 0.0), (91.0, 0.0), (0.0, 181.0), (float("nan"), 1.0)], ids=str
)
def test_invalid_positions_rejected(Session, setup, sent, lat, lon):
    d = Dispatcher(Session)
    assert d.dispatch(rep("W1XYZ-3", lat, lon)).status == "invalid"
    assert d.dispatch(PositionReport(APRS, "  ", 30.0, -97.0)).status == "invalid"
    assert sent == []


def test_duplicates_within_window_dropped(Session, setup, sent):
    now = [1000.0]
    d = Dispatcher(Session, clock=lambda: now[0])
    # Same packet heard direct and via a digipeater (no timestamp in the packet).
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0, raw="a")).status == "ok"
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0, raw="a,WIDE1*")).status == "duplicate"
    # Different position is not a duplicate.
    assert d.dispatch(rep("W1XYZ-3", 30.001, -97.0)).status == "ok"
    # Outside the window the same position is accepted again (a parked vehicle still beacons).
    now[0] += 61
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0)).status == "ok"
    # Packets with their own distinct timestamps are distinct.
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0, T0)).status == "ok"
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0, T0 + timedelta(seconds=30))).status == "ok"
    assert d.dispatch(rep("W1XYZ-3", 30.0, -97.0, T0)).status == "duplicate"
    assert d.stats.duplicates == 2
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(Position)) == 5
