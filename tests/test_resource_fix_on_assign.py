"""Assigning/reassigning/unassigning a tracker carries its last fix to the resource."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from rem import realtime
from rem.models import Event, Position, Resource, Tracker
from rem.schemas import TrackerCreate
from rem.services import resources as svc
from rem_shared.enums import EventStatus, ResourceType, TrackerSourceKind

APRS = TrackerSourceKind.APRS
T0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)


@pytest.fixture
def sent(monkeypatch):
    msgs = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: msgs.append(enc))
    return msgs


@pytest.fixture
def world(Session):
    """Event, two SAGs (no fix), and unassigned trackers A (newer) and B (older) with fixes."""
    with Session() as s, s.begin():
        ev = Event(name="E", status=EventStatus.ACTIVE)
        s.add(ev)
        s.flush()
        r1 = Resource(event_id=ev.id, name="SAG 1", type=ResourceType.SAG, seats_total=4)
        r2 = Resource(event_id=ev.id, name="SAG 2", type=ResourceType.SAG, seats_total=4)
        s.add_all([r1, r2])
        s.flush()
        ids = {}
        for ident, lat, minutes, course, speed in (
            ("A-1", 30.2, 10, 90.0, 5.0),
            ("B-1", 30.1, 0, 10.0, 2.0),
        ):
            t = Tracker(
                event_id=ev.id,
                source_kind=APRS,
                identifier=ident,
                last_lat=lat,
                last_lon=-97.0,
                last_seen_at=T0 + timedelta(minutes=minutes),
            )
            s.add(t)
            s.flush()
            s.add(
                Position(
                    event_id=ev.id,
                    tracker_id=t.id,
                    lat=lat,
                    lon=-97.0,
                    alt_m=100.0,
                    course=course,
                    speed_mps=speed,
                    reported_at=T0 + timedelta(minutes=minutes),
                )
            )
            ids[ident] = t.id
        return {"r1": r1.id, "r2": r2.id, **ids}


def add(Session, rid, ident):
    with Session() as s, s.begin():
        svc.add_tracker(s, rid, TrackerCreate(identifier=ident, source_kind=APRS), None)


def move(Session, tid, rid):
    with Session() as s, s.begin():
        svc.reassign_tracker(s, tid, rid, None)


def fix(Session, rid):
    with Session() as s:
        r = s.get(Resource, rid)
        return (r.last_lat, r.last_course, r.last_speed, r.last_seen_at, r.last_tracker_id)


def test_assign_adopts_tracker_fix_and_publishes(Session, world, sent):
    add(Session, world["r1"], "A-1")
    assert fix(Session, world["r1"]) == (
        30.2,
        90.0,
        5.0,
        T0 + timedelta(minutes=10),
        world["A-1"],
    )
    ups = [json.loads(m.text) for m in sent if m.type == "resource.upsert"]
    assert ups and ups[-1]["data"]["last_lat"] == 30.2 and ups[-1]["data"]["last_course"] == 90.0


def test_assign_older_fix_does_not_move_back(Session, world):
    add(Session, world["r1"], "A-1")
    add(Session, world["r1"], "B-1")
    assert fix(Session, world["r1"])[4] == world["A-1"]


def test_unassign_newer_falls_back_to_remaining(Session, world, sent):
    add(Session, world["r1"], "A-1")
    add(Session, world["r1"], "B-1")
    sent.clear()
    move(Session, world["A-1"], None)
    assert fix(Session, world["r1"]) == (30.1, 10.0, 2.0, T0, world["B-1"])
    assert any(m.type == "resource.upsert" for m in sent)


def test_unassign_only_tracker_clears_fix(Session, world):
    add(Session, world["r1"], "A-1")
    move(Session, world["A-1"], None)
    assert fix(Session, world["r1"]) == (None, None, None, None, None)


def test_reassign_updates_both_resources(Session, world, sent):
    add(Session, world["r1"], "A-1")
    sent.clear()
    move(Session, world["A-1"], world["r2"])
    assert fix(Session, world["r1"])[4] is None
    assert fix(Session, world["r2"])[4] == world["A-1"]
    ids = {json.loads(m.text)["data"]["id"] for m in sent if m.type == "resource.upsert"}
    assert ids == {world["r1"], world["r2"]}
