"""T22: Pi <-> portal sync. The VPS is the real ``portal`` app in-process, behind a transport that
can drop connections (before or after the server handled the request) and replay old batches;
a scripted fake VPS covers a ``feed_id`` change with repeated submission ids."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from portal.app import create_app as create_portal
from portal.config import Settings as PortalSettings
from rem.app import create_app
from rem.config import get_settings
from rem.models import ActivityLog, Card, CardEvent, PortalLink
from rem.schemas import EventCreate, ResourceCreate
from rem.services import cards as card_svc
from rem.services import events as ev_svc
from rem.services import portal_sync as svc
from rem.services import resources as res_svc
from rem.services.geometry import cumulative_distances
from rem.sync import portal as channels
from rem.sync.client import Backoff, Channel, LinkState, SyncClient
from rem_shared.enums import CardSource, CardStatus, CardSubtype, EventStatus, Resolution
from rem_shared.sync import FeedItem, PortalNote, PortalSubmission, SubmissionsBatch

SECRET = "t22-secret"
BASE = "http://vps.test"

# Two fully overlapping routes along the equator, and an out-and-back further north.
LINE = [[0.0, 0.0], [0.0, 0.05], [0.0, 0.1]]
OUT_BACK = [[0.5, 0.0], [0.5, 0.05], [0.5, 0.1], [0.5, 0.05], [0.5, 0.0]]


# --- fixtures -------------------------------------------------------------------------------


def _route(s, event_id, name, points):
    from rem.models import Route

    cum = cumulative_distances(points)
    r = Route(
        event_id=event_id, name=name, geometry_json=points, cum_dist_m_json=cum, length_m=cum[-1]
    )
    s.add(r)
    s.flush()
    return r.id


@pytest.fixture
def world(Session):
    with Session() as s, s.begin():
        ev = ev_svc.create_event(
            s,
            EventCreate(name="Turkey Roll", portal_open=True, net_control_phone="555-0100"),
        )
        ev_svc.activate_event(s, ev.id)
        a = _route(s, ev.id, "A", LINE)
        b = _route(s, ev.id, "B", LINE)
        ob = _route(s, ev.id, "OUTBACK", OUT_BACK)
        sag = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 3", type="sag", seats_total=4), None
        )
        return {
            "event": ev.id,
            "token": ev.portal_token,
            "a": a,
            "b": b,
            "ob": ob,
            "sag": sag.id,
        }


class FaultyTransport(httpx.AsyncBaseTransport):
    """Forwards to an ASGI app. ``plan`` holds one-shot faults: (path, mode) with mode
    ``drop_before`` (never reaches the server), ``drop_after`` (server handled it, response
    lost) or ``replay`` (answer /sync/submissions with an earlier response)."""

    def __init__(self, app) -> None:
        self.set_app(app)
        self.plan: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str]] = []
        self.bodies: dict[str, list[bytes]] = {}
        self.feed_responses: list[bytes] = []

    def set_app(self, app) -> None:
        self.inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        body = await request.aread()
        self.bodies.setdefault(path, []).append(body)
        mode = None
        for i, (p, _m) in enumerate(self.plan):
            if p == path:
                mode = self.plan.pop(i)[1]
                break
        if mode == "drop_before":
            raise httpx.ConnectError("connection dropped", request=request)
        if mode == "replay":
            return httpx.Response(
                200, content=self.feed_responses[0], headers={"content-type": "application/json"}
            )
        resp = await self.inner.handle_async_request(request)
        content = await resp.aread()
        if path == "/sync/submissions":
            self.feed_responses.append(content)
        if mode == "drop_after":
            raise httpx.ReadError("connection reset", request=request)
        return httpx.Response(resp.status_code, headers=resp.headers, content=content)


def portal_settings(tmp_path, name="portal.db") -> PortalSettings:
    return PortalSettings(
        DATABASE_URL=f"sqlite:///{tmp_path / name}",
        SYNC_SECRET=SECRET,
        RATE_LIMIT_COUNT=1000,
        PURGE_INTERVAL_S=3600,
    )


class Rig:
    def __init__(self, Session, world, tmp_path) -> None:
        self.Session = Session
        self.world = world
        self.tmp_path = tmp_path
        self.portal = create_portal(portal_settings(tmp_path))
        self.transport = FaultyTransport(self.portal)
        self.client = self.new_client()
        self.web = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.portal), base_url=BASE)

    def new_client(self) -> SyncClient:
        """A fresh Pi process: new client, new channels, same Pi database."""
        ev, sub, st = (
            channels.EventChannel(),
            channels.SubmissionsChannel(wait_s=0),
            channels.StatusChannel(),
        )
        client = SyncClient(
            BASE, SECRET, self.Session, channels=[ev, sub, st], transport=self.transport
        )
        self.event_ch, self.sub_ch, self.status_ch = ev, sub, st
        return client

    async def push_event(self) -> None:
        await self.event_ch.run_once(self.client)

    async def poll(self) -> None:
        await self.sub_ch.run_once(self.client)

    async def push_status(self) -> None:
        await self.status_ch.run_once(self.client)

    async def submit(self, **kw) -> dict:
        body = {
            "bib": "123",
            "callback_phone": "(555) 123-4567",
            "subtype": "ride.mechanical",
            "party_size": 2,
            "lat": 0.0,
            "lon": 0.05,
            "accuracy_m": 8,
            "description": "chain snapped",
        }
        body.update(kw)
        r = await self.web.post(f"/api/portal/{self.world['token']}/requests", json=body)
        assert r.status_code == 201, r.text
        return r.json()

    async def portal_status(self, status_token: str) -> dict:
        r = await self.web.get(f"/api/portal/status/{status_token}")
        assert r.status_code == 200, r.text
        return r.json()

    def cards(self) -> list[Card]:
        with self.Session() as s:
            return list(s.scalars(select(Card).order_by(Card.number)))

    def links(self) -> list[PortalLink]:
        with self.Session() as s:
            return list(s.scalars(select(PortalLink).order_by(PortalLink.id)))

    def position(self) -> svc.FeedPosition:
        with self.Session() as s:
            return svc.load_feed_position(s)

    async def close(self) -> None:
        await self.client.http.aclose()
        await self.web.aclose()


@pytest.fixture
async def rig(Session, world, tmp_path):
    r = Rig(Session, world, tmp_path)
    await r.push_event()
    yield r
    await r.close()


def _vps_subs(rig):
    from portal.models import Submission

    with rig.portal.state.sessionmaker() as s:
        return {x.id: x for x in s.scalars(select(Submission))}


# --- the happy path ---------------------------------------------------------------------------


async def test_event_push_opens_portal(rig, world):
    r = await rig.web.get(f"/api/portal/{world['token']}")
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["event_name"] == "Turkey Roll"
    assert {rt["name"] for rt in info["routes"]} == {"A", "B", "OUTBACK"}
    assert ("PUT", "/sync/event") in rig.transport.calls
    # Unchanged config is not pushed again; a change is.
    n = rig.transport.calls.count(("PUT", "/sync/event"))
    await rig.push_event()
    assert rig.transport.calls.count(("PUT", "/sync/event")) == n
    with rig.Session() as s, s.begin():
        from rem.schemas import EventUpdate

        ev_svc.update_event(s, world["event"], EventUpdate(portal_open=False))
    await rig.push_event()
    assert rig.transport.calls.count(("PUT", "/sync/event")) == n + 1
    r = await rig.web.get(f"/api/portal/{world['token']}")
    assert r.json()["open"] is False


async def test_submission_becomes_portal_card_and_status_flows_back(rig, world):
    out = await rig.submit()
    await rig.poll()
    [card] = rig.cards()
    assert card.source == CardSource.PORTAL
    assert card.subtype == "ride.mechanical" and card.party_size == 2 and card.bib == "123"
    assert card.callback_phone and card.description == "chain snapped"
    assert card.lat == 0.0 and card.lon == 0.05
    assert "GPS ±8 m" in (card.location_text or "")
    [link] = rig.links()
    assert link.card_id == card.id and link.status_token == out["status_token"]
    assert link.last_pushed_status is None
    assert rig.position().cursor == 1

    await rig.push_status()  # ack + first status
    sub = _vps_subs(rig)[link.remote_submission_id]
    assert sub.card_id == card.id and sub.card_number == card.number
    assert rig.links()[0].last_pushed_status == "requested||"

    with rig.Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    await rig.push_status()
    st = await rig.portal_status(out["status_token"])
    assert st["stage"] == "assigned" and st["sag_name"] == "SAG 3"
    assert st["card_number"] == card.number

    with rig.Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.COMPLETE, Resolution.COMPLETED, None)
    await rig.push_status()
    st = await rig.portal_status(out["status_token"])
    assert st["stage"] == "complete"

    calls = len(rig.transport.calls)
    await rig.push_status()  # nothing pending -> no calls
    assert len(rig.transport.calls) == calls


async def test_bib_repeat_becomes_note_once(rig):
    await rig.submit(bib="77")
    await rig.submit(bib="77", description="still waiting")
    await rig.poll()
    [card] = rig.cards()
    with rig.Session() as s:
        notes = s.scalars(
            select(CardEvent).where(CardEvent.card_id == card.id, CardEvent.kind == "note")
        ).all()
        assert len(notes) == 1
        assert "still waiting" in notes[0].data_json["text"]
        assert notes[0].data_json["portal_note_id"]
        assert notes[0].data_json["by"] == svc.PORTAL_ACTOR
    # Feeding the same note again (cursor rewound) doesn't duplicate it.
    with rig.Session() as s, s.begin():
        svc.put_state(s, svc.KEY_CURSOR, "0")
    await rig.poll()
    assert len(rig.cards()) == 1
    with rig.Session() as s:
        n = s.scalar(
            select(func.count()).where(CardEvent.card_id == card.id, CardEvent.kind == "note")
        )
    assert n == 1


# --- location + route hint ----------------------------------------------------------------------


def _sub(world, **kw) -> PortalSubmission:
    base = {
        "submission_id": "s-" + str(kw.pop("n", 1)),
        "event_id": world["event"],
        "status_token": "tok-" + str(kw.get("submission_id", "x")),
        "bib": "9",
        "callback_phone": "5550001111",
        "subtype": CardSubtype.RIDE_OTHER,
        "submitted_at": datetime.now(UTC),
        "lat": 0.0,
        "lon": 0.05,
    }
    base.update(kw)
    return PortalSubmission(**base)


def _batch(*subs: PortalSubmission, feed_id="feed-1", start=1, notes=()) -> SubmissionsBatch:
    items = [FeedItem(seq=start + i, kind="submission", submission=s) for i, s in enumerate(subs)]
    for j, note in enumerate(notes):
        items.append(FeedItem(seq=start + len(subs) + j, kind="note", note=note))
    return SubmissionsBatch(
        feed_id=feed_id,
        cursor=items[-1].seq if items else start - 1,
        items=items,
        server_time=datetime.now(UTC),
    )


def test_route_hint_picks_pass_on_overlapping_routes(Session, world):
    with Session() as s, s.begin():
        res = svc.apply_batch(
            s,
            _batch(
                _sub(world, n=1, route_id=world["b"]),  # hint resolves the overlap
                _sub(world, n=2),  # no hint: two candidates, left for the operator
                _sub(world, n=3, route_id=world["ob"], lat=0.5, lon=0.05),  # out-and-back
                _sub(world, n=4, lat=None, lon=None, location_text="by the church"),
                _sub(world, n=5, route_id=999, lat=None, lon=None, route_name="Ghost"),
            ),
            0,
        )
        assert len(res.created) == 5 and not res.failed
        c1, c2, c3, c4, c5 = (s.get(Card, cid) for cid in res.created)
        assert c1.route_id == world["b"] and c1.route_mile_m == pytest.approx(5566, rel=0.01)
        assert c2.route_id is None and c2.lat == 0.0
        assert c3.route_id is None and "rider says route OUTBACK" in c3.location_text
        assert c4.lat is None and c4.location_text == "by the church"
        assert c5.location_text == "rider says route Ghost"
        located = s.scalars(
            select(CardEvent).where(CardEvent.card_id == c2.id, CardEvent.kind == "located")
        ).one()
        assert len(located.data_json["candidates"]) == 2


def test_medical_and_assist(Session, world):
    with Session() as s, s.begin():
        res = svc.apply_batch(
            s,
            _batch(
                _sub(world, n=1, subtype=CardSubtype.RIDE_MEDICAL),
                _sub(world, n=2, subtype=CardSubtype.ASSIST_TUBE, party_size=3),
            ),
            0,
        )
        med, tube = (s.get(Card, c) for c in res.created)
        assert med.is_medical and med.source == CardSource.PORTAL
        assert tube.party_size == 1 and tube.subtype == "assist.tube"


def test_bad_item_is_logged_and_does_not_block_feed(Session, world):
    with Session() as s, s.begin():
        res = svc.apply_batch(s, _batch(_sub(world, n=1, event_id=4242), _sub(world, n=2)), 0)
        assert res.failed == ["s-1"] and len(res.created) == 1 and res.cursor == 2
        texts = s.scalars(select(ActivityLog.text)).all()
        assert any("could not be added as a card" in t and "bib 9" in t for t in texts)
    with Session() as s:
        assert svc.load_feed_position(s).cursor == 2


def test_orphan_note_is_logged(Session, world):
    note = PortalNote(note_id="n1", submission_id="nope", text="Repeat", at=datetime.now(UTC))
    with Session() as s, s.begin():
        res = svc.apply_batch(s, _batch(notes=[note]), 0)
        assert res.failed == ["n1"] and res.cursor == 1


# --- dropped connections, replays, out-of-order ------------------------------------------------


async def test_dropped_connection_before_poll(rig):
    await rig.submit()
    rig.transport.plan.append(("/sync/submissions", "drop_before"))
    with pytest.raises(httpx.ConnectError):
        await rig.poll()
    assert rig.cards() == [] and rig.position().cursor == 0
    assert rig.client.status().state in ("amber", "green")  # contact was just made
    assert rig.client.link.last_error.startswith("ConnectError")
    await rig.poll()
    assert len(rig.cards()) == 1 and rig.position().cursor == 1
    assert rig.client.status().state == "green"


async def test_poll_response_lost_after_server_sent_it(rig):
    """Cursor-only feed: the VPS doesn't know the Pi missed the batch; the Pi re-asks from its
    own (unchanged) cursor and gets the same items."""
    await rig.submit(bib="1")
    await rig.submit(bib="2")
    rig.transport.plan.append(("/sync/submissions", "drop_after"))
    with pytest.raises(httpx.ReadError):
        await rig.poll()
    assert rig.cards() == []
    await rig.poll()
    assert [c.bib for c in rig.cards()] == ["1", "2"]


async def test_replayed_batch_is_ignored(rig):
    await rig.submit(bib="1")
    await rig.poll()
    await rig.submit(bib="2")
    await rig.poll()
    assert rig.position().cursor == 2
    rig.transport.plan.append(("/sync/submissions", "replay"))  # the first batch again
    await rig.poll()
    assert [c.bib for c in rig.cards()] == ["1", "2"]
    assert rig.position().cursor == 2  # never moves backwards
    # A replay of a batch whose items are *above* the cursor but already imported (e.g. the Pi
    # DB was restored to an older cursor) is stopped by remote_submission_id uniqueness.
    first = SubmissionsBatch.model_validate_json(rig.transport.feed_responses[0])
    with rig.Session() as s, s.begin():
        svc.put_state(s, svc.KEY_CURSOR, "0")
        res = svc.apply_batch(s, first, 0)
    assert res.created == [] and len(res.duplicates) == 1
    assert len(rig.cards()) == 2


async def test_ack_response_lost_then_resent(rig):
    out = await rig.submit()
    await rig.poll()
    rig.transport.plan.append(("/sync/ack", "drop_after"))
    with pytest.raises(httpx.ReadError):
        await rig.push_status()
    assert rig.links()[0].last_pushed_status is None  # not marked: will be resent
    await rig.push_status()
    acks = [json.loads(b) for b in rig.transport.bodies["/sync/ack"]]
    assert len(acks) == 2 and acks[0] == acks[1]
    sid = rig.links()[0].remote_submission_id
    assert _vps_subs(rig)[sid].card_id == rig.cards()[0].id
    assert (await rig.portal_status(out["status_token"]))["card_number"] == rig.cards()[0].number


async def test_status_push_lost_then_resent(rig, world):
    out = await rig.submit()
    await rig.poll()
    await rig.push_status()
    card = rig.cards()[0]
    with rig.Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    rig.transport.plan.append(("/sync/status", "drop_before"))
    with pytest.raises(httpx.ConnectError):
        await rig.push_status()
    assert (await rig.portal_status(out["status_token"]))["stage"] == "received"
    await rig.push_status()
    assert (await rig.portal_status(out["status_token"]))["stage"] == "assigned"


async def test_out_of_order_acks_and_status(rig, world):
    a = await rig.submit(bib="1")
    await rig.poll()
    rig.transport.plan.append(("/sync/ack", "drop_before"))  # the ack for #1 doesn't get out
    with pytest.raises(httpx.ConnectError):
        await rig.push_status()
    b = await rig.submit(bib="2")
    await rig.poll()
    await rig.push_status()  # acks #1 and #2 together
    c1, c2 = rig.cards()
    with rig.Session() as s, s.begin():
        card_svc.assign(s, c1.id, world["sag"], None)
    await rig.push_status()
    with rig.Session() as s, s.begin():
        card_svc.move_status(s, c1.id, CardStatus.IN_ROUTE, None, None)
    await rig.push_status()

    # Now the network delivers the old requests late, newest first.
    acks = rig.transport.bodies["/sync/ack"]
    statuses = rig.transport.bodies["/sync/status"]
    headers = {"Authorization": f"Bearer {SECRET}", "content-type": "application/json"}
    for body in reversed(acks):
        r = await rig.web.post("/sync/ack", content=body, headers=headers)
        assert r.json()["mismatched"] == [] and r.json()["unknown"] == []
    late = await rig.web.post("/sync/status", content=statuses[1], headers=headers)  # "assigned"
    assert late.json()["stale"] == [rig.links()[0].remote_submission_id]

    assert (await rig.portal_status(a["status_token"]))["stage"] == "picked_up"
    assert (await rig.portal_status(b["status_token"]))["stage"] == "received"
    subs = _vps_subs(rig)
    assert {subs[lk.remote_submission_id].card_id for lk in rig.links()} == {c1.id, c2.id}


# --- feed_id change, Pi restart ----------------------------------------------------------------


async def test_feed_id_change_restarts_from_zero(rig, world, tmp_path):
    for i in range(3):
        await rig.submit(bib=f"OLD{i}")
    await rig.poll()
    await rig.push_status()
    old_feed = rig.position().feed_id
    assert rig.position().cursor == 3

    # The VPS database is rebuilt: new feed_id, empty feed, no event config.
    rig.portal = create_portal(portal_settings(tmp_path, "rebuilt.db"))
    rig.transport.set_app(rig.portal)
    rig.web = httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.portal), base_url=BASE)
    await rig.poll()  # sees the new feed_id -> reset, nothing imported
    pos = rig.position()
    assert pos.feed_id != old_feed and pos.cursor == 0
    await rig.push_event()  # on_feed_reset forgot what was pushed -> pushed again
    new = await rig.submit(bib="NEW")  # seq 1 on the new VPS, below the old cursor
    await rig.poll()
    assert [c.bib for c in rig.cards()] == ["OLD0", "OLD1", "OLD2", "NEW"]
    await rig.push_status()
    assert (await rig.portal_status(new["status_token"]))["card_number"] == 4


async def test_feed_id_change_with_repeated_ids_does_not_duplicate(Session, world):
    """A fake VPS that, after a feed_id change, serves submissions the Pi already has."""
    feeds = {
        "feed-A": [_sub(world, n=1), _sub(world, n=2)],
        # Restored elsewhere: the same two submissions plus a new one, renumbered.
        "feed-B": [_sub(world, n=1), _sub(world, n=2), _sub(world, n=3)],
    }
    cur = {"feed": "feed-A"}

    def handler(request: httpx.Request) -> httpx.Response:
        after = int(request.url.params["after"])
        items = feeds[cur["feed"]]
        newer = items[after:]
        if newer:
            batch = _batch(*newer, feed_id=cur["feed"], start=after + 1)
        else:
            batch = _batch(feed_id=cur["feed"], start=after + 1)
        return httpx.Response(200, content=batch.model_dump_json())

    ch = channels.SubmissionsChannel(wait_s=0)
    client = SyncClient(
        BASE, SECRET, Session, channels=[ch], transport=httpx.MockTransport(handler)
    )
    try:
        await ch.run_once(client)
        cur["feed"] = "feed-B"
        await ch.run_once(client)  # after=2 on feed-B: s-3 is NOT taken; reset to 0
        with Session() as s:
            assert svc.load_feed_position(s) == svc.FeedPosition("feed-B", 0)
        await ch.run_once(client)  # after=0: s-1, s-2 again plus s-3
        with Session() as s:
            assert s.scalar(select(func.count()).select_from(Card)) == 3
            assert svc.load_feed_position(s) == svc.FeedPosition("feed-B", 3)
    finally:
        await client.http.aclose()


class Crash(BaseException):
    """Stands in for the Pi losing power: not caught by the per-item error handling."""


async def test_pi_restart_in_the_middle_of_a_batch(rig, monkeypatch):
    for i in range(3):
        await rig.submit(bib=f"B{i}")
    real = svc._import_submission
    seen = []

    def crashing(session, sub):
        seen.append(sub.bib)
        if len(seen) == 2:
            raise Crash()
        return real(session, sub)

    monkeypatch.setattr(svc, "_import_submission", crashing)
    with pytest.raises(Crash):
        await rig.poll()
    assert rig.cards() == [] and rig.links() == [] and rig.position().cursor == 0
    monkeypatch.setattr(svc, "_import_submission", real)

    # "Reboot": a new client and channels, same DB.
    await rig.client.http.aclose()
    rig.client = rig.new_client()
    await rig.poll()
    assert [c.bib for c in rig.cards()] == ["B0", "B1", "B2"]
    assert rig.position().cursor == 3

    # Crash after the import committed but before the acks went out: the next process acks.
    await rig.submit(bib="B3")
    await rig.poll()
    await rig.client.http.aclose()
    rig.client = rig.new_client()
    await rig.push_status()
    vps = _vps_subs(rig)
    assert all(vps[lk.remote_submission_id].card_id == lk.card_id for lk in rig.links())
    assert len(rig.links()) == 4


# --- event config -----------------------------------------------------------------------------


def test_build_sync_event_and_archive(Session, world):
    with Session() as s, s.begin():
        body = svc.build_sync_event(s)
        assert body.event_id == world["event"] and body.status == EventStatus.ACTIVE
        assert body.portal_open and body.net_control_phone == "555-0100"
        ob = next(r for r in body.routes if r.name == "OUTBACK")
        assert ob.geometry[0] == [0.5, 0.0] and len(ob.geometry) <= 5
        svc.remember_pushed_event(s, body.event_id)
        ev_svc.archive_event(s, world["event"])
    with Session() as s:
        body = svc.build_sync_event(s)  # no active event: the last pushed one, now archived
        assert body.status == EventStatus.ARCHIVED and body.portal_open is False


async def test_archive_reaches_vps_and_purges(rig, world):
    await rig.submit()
    await rig.poll()
    with rig.Session() as s, s.begin():
        ev_svc.archive_event(s, world["event"])
    await rig.push_event()
    assert _vps_subs(rig) == {}
    r = await rig.web.get(f"/api/portal/{world['token']}")
    assert r.status_code == 200 and r.json().get("open") is not True


# --- loop, backoff, link status ---------------------------------------------------------------


def test_link_state_colors():
    now = datetime.now(UTC)
    st = LinkState()
    assert st.state(now) == "red"  # never reached
    st.record_ok(now - timedelta(seconds=10))
    assert st.state(now) == "green"
    st.record_error("ReadError", now)
    assert st.state(now) == "amber"
    st.record_ok(now)
    assert st.state(now + timedelta(seconds=90)) == "amber"
    assert st.state(now + timedelta(seconds=200)) == "red"
    st.record_error("HTTP 401: bad sync credentials", now, fatal=True)
    assert st.state(now) == "red"


def test_backoff_grows_and_resets():
    b = Backoff(1, 8, jitter=0)
    assert [b.next() for _ in range(5)] == [1, 2, 4, 8, 8]
    b.reset()
    assert b.next() == 1


class FlakyChannel(Channel):
    name = "flaky"
    idle_s = 10.0

    def __init__(self, fail: int) -> None:
        self.fail = fail
        self.runs: list[float] = []
        self.done = asyncio.Event()

    def wants(self, msg):
        return msg.get("type") == "ping"

    async def run_once(self, client):
        self.runs.append(asyncio.get_running_loop().time())
        if len(self.runs) <= self.fail:
            raise httpx.ConnectError("down")
        self.done.set()
        return None


async def test_loop_backs_off_then_recovers_and_wakes(Session):
    ch = FlakyChannel(fail=3)
    client = SyncClient(
        BASE,
        SECRET,
        Session,
        channels=[ch],
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        backoff_initial_s=0.05,
        backoff_max_s=1.0,
        listen_bus=False,
    )
    await client.start()
    try:
        await asyncio.wait_for(ch.done.wait(), 5)
        gaps = [b - a for a, b in zip(ch.runs, ch.runs[1:], strict=False)]
        assert gaps[1] > gaps[0] * 1.3 and gaps[2] > gaps[1] * 1.3  # exponential
        n = len(ch.runs)
        client.wake("flaky")  # a wake runs it again well before idle_s
        for _ in range(100):
            if len(ch.runs) > n:
                break
            await asyncio.sleep(0.01)
        assert len(ch.runs) == n + 1
    finally:
        await client.stop()


async def test_bus_message_wakes_channel(Session):
    from rem import realtime

    ch = FlakyChannel(fail=0)
    client = SyncClient(
        BASE, SECRET, Session, channels=[ch], transport=httpx.MockTransport(lambda r: None)
    )
    realtime.bus.bind(asyncio.get_running_loop())
    try:
        await client.start()
        await asyncio.wait_for(ch.done.wait(), 5)
        n = len(ch.runs)
        await asyncio.sleep(0.05)  # let the listener subscribe
        realtime.publish({"type": "ping", "event_id": None})
        for _ in range(100):
            if len(ch.runs) > n:
                break
            await asyncio.sleep(0.01)
        assert len(ch.runs) == n + 1
        realtime.publish({"type": "other", "event_id": None})
        await asyncio.sleep(0.1)
        assert len(ch.runs) == n + 1
    finally:
        await client.stop()
        realtime.bus.unbind()


async def test_http_errors_update_link_status(rig):
    rig.client.http.headers["Authorization"] = "Bearer wrong"
    with pytest.raises(Exception, match="401"):
        await rig.poll()
    assert rig.client.status().state == "red"
    rig.client.http.headers["Authorization"] = f"Bearer {SECRET}"
    await rig.poll()
    s = rig.client.status()
    assert s.state == "green" and s.last_contact_at is not None
    with rig.Session() as db:
        assert svc.load_last_contact(db) is not None  # persisted for the next start


# --- app wiring + header API ------------------------------------------------------------------


def _login_admin(client, make_user):
    from rem_shared.enums import Role

    make_user("KE5ADM", role=Role.ADMIN)
    r = client.post("/api/auth/login", json={"callsign": "KE5ADM", "password": "password1"})
    assert r.status_code == 200


def test_sync_disabled_without_url(client, make_user):
    assert client.app.state.portal_sync is None
    _login_admin(client, make_user)
    r = client.get("/api/sync/status")
    assert r.status_code == 200 and r.json()["enabled"] is False and r.json()["state"] == "off"


def test_sync_status_requires_login(client):
    assert client.get("/api/sync/status").status_code == 401


def test_lifespan_starts_sync_when_url_set(db_url, make_user, monkeypatch):
    monkeypatch.setenv("REM_PORTAL_SYNC_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("REM_PORTAL_SYNC_SECRET", SECRET)
    get_settings.cache_clear()
    try:
        with TestClient(create_app()) as c:
            client = c.app.state.portal_sync
            assert isinstance(client, SyncClient) and client.started
            assert {ch.name for ch in client.channels} >= {
                "portal.event",
                "portal.submissions",
                "portal.status",
            }
            _login_admin(c, make_user)
            body = c.get("/api/sync/status").json()
            assert body["enabled"] is True and body["state"] in ("red", "amber")
        assert c.app.state.portal_sync is None
    finally:
        get_settings.cache_clear()


def test_header_module_is_served(client):
    r = client.get("/static/js/portalsync.js")
    assert r.status_code == 200 and "/api/sync/status" in r.text
    assert "portalsync.js" in client.get("/static/js/shell.js").text


async def test_vps_never_reuses_feed_seq_after_archive_purge(rig, world):
    """Archiving purges the event's feed rows; the next event's items must still get a seq above
    the Pi's cursor (SQLite AUTOINCREMENT on portal ``feed``), or the Pi would skip them."""
    await rig.submit(bib="1")
    await rig.submit(bib="2")
    await rig.poll()
    assert rig.position().cursor == 2
    with rig.Session() as s, s.begin():
        ev_svc.archive_event(s, world["event"])
    await rig.push_event()  # VPS purges the feed
    with rig.Session() as s, s.begin():
        ev2 = ev_svc.create_event(s, EventCreate(name="Next year", portal_open=True))
        ev_svc.activate_event(s, ev2.id)
        rig.world = {**world, "event": ev2.id, "token": ev2.portal_token}
    await rig.push_event()
    await rig.submit(bib="3")
    await rig.poll()
    assert sorted(c.bib for c in rig.cards()) == ["1", "2", "3"]
    assert rig.position().cursor == 3
