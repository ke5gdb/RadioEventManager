"""T33: driver relay through the VPS.

The VPS is the real ``portal`` app in-process. Two kinds of "Pi": a scripted fake Pi that calls the
``/sync/driver/*`` endpoints directly (protocol-level checks), and the real Pi channels
(``rem.sync.driver``) over a transport that can be switched offline.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from portal.app import create_app as create_portal
from portal.app import run_purge
from portal.config import Settings as PortalSettings
from portal.db import utcnow
from portal.models import RelayDriverAction, RelayDriverFeed
from rem.models import Card, CardEvent, DriverAction
from rem.schemas import CardCreate, EventCreate, LocationIn, ResourceCreate
from rem.services import cards as card_svc
from rem.services import driver_relay as relay
from rem.services import events as ev_svc
from rem.services import resources as res_svc
from rem.sync import driver as channels
from rem.sync.client import SyncClient
from rem.sync.portal import EventChannel
from rem_shared.enums import CardEventKind, CardStatus, Resolution
from rem_shared.public import DriverActionIn
from rem_shared.sync import RelayedDriverAction, driver_token_hash

SECRET = "t33-secret"
BASE = "http://vps.test"
AUTH = {"Authorization": f"Bearer {SECRET}"}


# --- fixtures -------------------------------------------------------------------------------


def do(Session, fn, *args, **kw):
    with Session() as s, s.begin():
        return fn(s, *args, **kw)


def new_card(s, event_id, user_id, resource_id=None, **kw):
    kw.setdefault("type", "sag")
    kw.setdefault("subtype", "ride.mechanical")
    card = card_svc.create_card(s, CardCreate(event_id=event_id, **kw), user_id).card
    if resource_id is not None:
        card_svc.assign(s, card.id, resource_id, user_id)
    return card.id


@pytest.fixture
def world(Session, make_user):
    """Active event; SAG 1 (driver link) with one open card, SAG 2 (driver link) with its own."""
    uid = make_user("KE5ABC")
    with Session() as s, s.begin():
        ev = ev_svc.create_event(
            s, EventCreate(name="Turkey Roll", net_control_phone="555-0100", portal_open=True)
        )
        ev_svc.activate_event(s, ev.id)
        sag1 = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 1", type="sag", seats_total=4), None
        )
        sag2 = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 2", type="sag", seats_total=3), None
        )
        t1 = res_svc.set_driver_token(s, sag1.id, uid).driver_token
        t2 = res_svc.set_driver_token(s, sag2.id, uid).driver_token
        a = new_card(
            s,
            ev.id,
            uid,
            sag1.id,
            bib="BIB-101",
            party_size=2,
            callback_phone="555-1111",
            description="flat, no spare",
            location=LocationIn(lat=30.1, lon=-97.2, location_text="by the church"),
        )
        other = new_card(s, ev.id, uid, sag2.id, bib="BIB-201", callback_phone="555-2222")
    return {
        "event": ev.id,
        "user": uid,
        "sag1": sag1.id,
        "sag2": sag2.id,
        "t1": t1,
        "t2": t2,
        "a": a,
        "other": other,
    }


class SwitchTransport(httpx.AsyncBaseTransport):
    """Forwards to an ASGI app unless ``offline`` (then every call fails to connect)."""

    def __init__(self, app) -> None:
        self.inner = httpx.ASGITransport(app=app)
        self.offline = False
        self.calls: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.offline:
            raise httpx.ConnectError("no cell signal", request=request)
        resp = await self.inner.handle_async_request(request)
        content = await resp.aread()
        return httpx.Response(resp.status_code, headers=resp.headers, content=content)


def portal_settings(tmp_path, name="portal.db") -> PortalSettings:
    return PortalSettings(
        DATABASE_URL=f"sqlite:///{tmp_path / name}", SYNC_SECRET=SECRET, PURGE_INTERVAL_S=3600
    )


class Rig:
    def __init__(self, Session, world, tmp_path) -> None:
        self.Session = Session
        self.w = world
        self.portal = create_portal(portal_settings(tmp_path))
        self.transport = SwitchTransport(self.portal)
        self.feeds = channels.DriverFeedsChannel()
        self.actions = channels.DriverActionsChannel(wait_s=0)
        self.client = SyncClient(
            BASE,
            SECRET,
            Session,
            channels=[self.feeds, self.actions],
            transport=self.transport,
            listen_bus=False,
        )
        # The driver's phone, talking to the VPS.
        self.web = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.portal), base_url=BASE)

    async def push(self):
        return await self.feeds.run_once(self.client)

    async def pull(self):
        return await self.actions.run_once(self.client)

    async def feed(self, token: str) -> httpx.Response:
        return await self.web.get(f"/api/driver/{token}")

    async def tap(self, token, card_id, kind, action_id, note=None) -> httpx.Response:
        body = {"action_id": action_id, "card_id": card_id, "kind": kind}
        if note is not None:
            body["note"] = note
        return await self.web.post(f"/api/driver/{token}/actions", json=body)

    def vps(self, model):
        with self.portal.state.sessionmaker() as s:
            return list(s.scalars(select(model)))

    def card(self, card_id) -> Card:
        with self.Session() as s:
            return s.get(Card, card_id)

    async def close(self) -> None:
        await self.client.http.aclose()
        await self.web.aclose()


@pytest.fixture
async def rig(Session, world, tmp_path):
    r = Rig(Session, world, tmp_path)
    yield r
    await r.close()


def card_ids(resp: httpx.Response) -> list[int]:
    assert resp.status_code == 200, resp.text
    return [c["id"] for c in resp.json()["cards"]]


def statuses(resp: httpx.Response) -> dict[str, tuple[str, str | None]]:
    return {a["action_id"]: (a["status"], a["reason"]) for a in resp.json()["actions"]}


def vps_dump(rig) -> str:
    """Everything the VPS stores about drivers, as text."""
    feeds = [repr(f.feed_json) + f.token_hash for f in rig.vps(RelayDriverFeed)]
    acts = [repr((a.token_hash, a.note, a.reason)) for a in rig.vps(RelayDriverAction)]
    return "\n".join(feeds + acts)


# --- protocol, with a scripted fake Pi ---------------------------------------------------------


def _fake_feed(resource_id: int, cards: list[dict]) -> dict:
    return {
        "as_of": "2026-11-22T15:00:00Z",
        "event": {"name": "Turkey Roll", "units": "mi", "timezone": "UTC"},
        "resource": {"id": resource_id, "name": "SAG 9", "type": "sag", "seats_total": 4},
        "cards": cards,
        "actions": [],
    }


async def test_full_loop_with_fake_pi(tmp_path):
    portal = create_portal(portal_settings(tmp_path))
    token = "fake-driver-token-123"
    h = driver_token_hash(token)
    card = {"id": 7, "number": 14, "type": "sag", "status": "assigned", "bib": "777"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=portal), base_url=BASE) as c:
        # No feed yet: unknown link. Sync endpoints need the secret.
        assert (await c.get(f"/api/driver/{token}")).status_code == 404
        assert (await c.put("/sync/driver/feeds", json={})).status_code == 401

        r = await c.put(
            "/sync/driver/feeds",
            headers=AUTH,
            json={
                "as_of": "2026-11-22T15:00:05Z",
                "tokens": [h],
                "feeds": [{"token_hash": h, "event_id": 1, "feed": _fake_feed(9, [card])}],
            },
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"stored": 1, "removed": 0, "missing": []}

        page = await c.get(f"/d/{token}")
        assert page.status_code == 200 and "driver.js" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert (await c.get("/shared/driver/driver.js")).status_code == 200
        r = await c.get(f"/api/driver/{token}")
        assert r.status_code == 200
        assert r.json()["as_of"].startswith("2026-11-22T15:00:05")  # the push's as_of
        assert [x["bib"] for x in r.json()["cards"]] == ["777"]

        # The Pi is waiting in a long-poll when the driver taps: the tap wakes it.
        poll = asyncio.create_task(c.get("/sync/driver/actions?wait=10", headers=AUTH))
        await asyncio.sleep(0.2)
        assert not poll.done()
        r = await c.post(
            f"/api/driver/{token}/actions",
            json={"action_id": "tap-0001", "card_id": 7, "kind": "picked_up"},
        )
        assert r.status_code == 200 and r.json()["status"] == "queued"
        batch = (await asyncio.wait_for(poll, 5)).json()
        [item] = batch["items"]
        assert item["token_hash"] == h and item["action"]["action_id"] == "tap-0001"
        assert item["action"]["kind"] == "picked_up" and item["action"]["card_id"] == 7

        r = await c.get(f"/api/driver/{token}")
        assert statuses(r) == {"tap-0001": ("queued", None)}

        # The Pi acks: the page sees "applied", and the tap leaves the queue.
        ack = {"action_id": "tap-0001", "card_id": 7, "kind": "picked_up", "status": "applied"}
        r = await c.post("/sync/driver/acks", headers=AUTH, json={"results": [ack]})
        assert r.json() == {"recorded": ["tap-0001"], "unknown": []}
        r = await c.get(f"/api/driver/{token}")
        assert statuses(r) == {"tap-0001": ("applied", None)}
        assert r.json()["cards"][0]["status"] == "in_route"  # shown before the next push
        assert (await c.get("/sync/driver/actions", headers=AUTH)).json()["items"] == []
        # Replaying the tap now returns the Pi's answer.
        r = await c.post(
            f"/api/driver/{token}/actions",
            json={"action_id": "tap-0001", "card_id": 7, "kind": "picked_up"},
        )
        assert r.json()["status"] == "applied"
        # An unknown ack is reported, not an error.
        r = await c.post(
            "/sync/driver/acks", headers=AUTH, json={"results": [{**ack, "action_id": "nope-0001"}]}
        )
        assert r.json() == {"recorded": [], "unknown": ["nope-0001"]}


async def test_vps_validates_taps(tmp_path):
    portal = create_portal(portal_settings(tmp_path))
    t1, t2 = "fake-token-one-1", "fake-token-two-2"
    feeds = [
        {"token_hash": driver_token_hash(t), "event_id": 1, "feed": _fake_feed(i, [])}
        for i, t in ((1, t1), (2, t2))
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=portal), base_url=BASE) as c:
        await c.put(
            "/sync/driver/feeds",
            headers=AUTH,
            json={
                "as_of": "2026-11-22T15:00:05Z",
                "tokens": [f["token_hash"] for f in feeds],
                "feeds": feeds,
            },
        )
        tap = {"action_id": "tap-0001", "card_id": 7, "kind": "note"}
        assert (await c.post(f"/api/driver/{t1}/actions", json=tap)).status_code == 422
        tap["note"] = "rider found"
        assert (await c.post(f"/api/driver/{t1}/actions", json=tap)).json()["status"] == "queued"
        # Same action id from another link: conflict, not queued twice.
        assert (await c.post(f"/api/driver/{t2}/actions", json=tap)).status_code == 409
        assert (await c.post("/api/driver/not-a-token/actions", json=tap)).status_code == 404


# --- with the real Pi channels -----------------------------------------------------------------


async def test_full_loop_with_pi(rig, world):
    w = world
    await rig.push()
    assert card_ids(await rig.feed(w["t1"])) == [w["a"]]
    assert card_ids(await rig.feed(w["t2"])) == [w["other"]]
    body = (await rig.feed(w["t1"])).json()
    assert body["resource"]["name"] == "SAG 1" and body["resource"]["seats_used"] == 2
    assert body["cards"][0]["bib"] == "BIB-101"
    # The VPS stores links only by hash.
    assert w["t1"] not in vps_dump(rig) and w["t2"] not in vps_dump(rig)

    r = await rig.tap(w["t1"], w["a"], "picked_up", "tap-pick-1")
    assert r.json()["status"] == "queued"
    await rig.pull()
    c = rig.card(w["a"])
    assert c.status == CardStatus.IN_ROUTE
    with rig.Session() as s:
        status = s.scalars(
            select(CardEvent)
            .where(CardEvent.card_id == w["a"], CardEvent.kind == CardEventKind.STATUS)
            .order_by(CardEvent.id.desc())
        ).first()
    assert status.data_json["by"] == "via driver link (SAG 1)"
    r = await rig.feed(w["t1"])
    assert statuses(r)["tap-pick-1"] == ("applied", None)
    await rig.push()
    r = await rig.feed(w["t1"])
    assert r.json()["cards"][0]["status"] == "in_route"
    assert statuses(r)["tap-pick-1"] == ("applied", None)


async def test_duplicate_action(rig, world):
    w = world
    await rig.push()
    for _ in range(3):
        r = await rig.tap(w["t1"], w["a"], "note", "tap-note-1", note="rider waving")
        assert r.status_code == 200 and r.json()["status"] == "queued"
    assert len(rig.vps(RelayDriverAction)) == 1

    # The Pi applies it but the ack is lost: it comes back, and re-applying changes nothing.
    orig = rig.transport.handle_async_request

    async def lose_acks(request):
        if request.url.path == "/sync/driver/acks":
            raise httpx.ReadError("connection reset", request=request)
        return await orig(request)

    rig.transport.handle_async_request = lose_acks
    with pytest.raises(httpx.ReadError):
        await rig.pull()
    rig.transport.handle_async_request = orig
    assert [a.status for a in rig.vps(RelayDriverAction)] == ["queued"]
    await rig.pull()
    assert [a.status for a in rig.vps(RelayDriverAction)] == ["applied"]

    with rig.Session() as s:
        assert s.scalar(select(func.count()).select_from(DriverAction)) == 1
        notes = s.scalars(
            select(CardEvent).where(
                CardEvent.card_id == w["a"], CardEvent.kind == CardEventKind.NOTE
            )
        ).all()
    assert [n.data_json["text"] for n in notes] == ["rider waving"]
    # A replay after the answer gets the answer; the note text no longer sits on the VPS.
    r = await rig.tap(w["t1"], w["a"], "note", "tap-note-1", note="rider waving")
    assert r.json()["status"] == "applied"
    assert "rider waving" not in "".join(repr(a.note) for a in rig.vps(RelayDriverAction))


async def test_pi_offline_actions_queue_and_apply_in_order(rig, world):
    w = world
    await rig.push()
    rig.transport.offline = True  # the Pi loses its uplink; drivers keep tapping the VPS
    with pytest.raises(httpx.ConnectError):
        await rig.pull()
    taps = [
        ("tap-0001", "picked_up", None),
        ("tap-0002", "note", "dropped rider at rest stop 2"),
        ("tap-0003", "complete", None),
    ]
    for action_id, kind, note in taps:
        r = await rig.tap(w["t1"], w["a"], kind, action_id, note=note)
        assert r.json()["status"] == "queued"
    r = await rig.feed(w["t1"])
    assert {k: v[0] for k, v in statuses(r).items()} == {t[0]: "queued" for t in taps}
    assert rig.card(w["a"]).status == CardStatus.ASSIGNED

    rig.transport.offline = False
    await rig.pull()
    c = rig.card(w["a"])
    # In order: "Picked up" before "Complete" (the other way round would reject the pick-up).
    assert (c.status, c.resolution) == (CardStatus.COMPLETE, Resolution.COMPLETED)
    assert c.in_route_at is not None and c.in_route_at <= c.completed_at
    with rig.Session() as s:
        applied = s.execute(
            select(DriverAction.action_id, DriverAction.applied).order_by(DriverAction.id)
        ).all()
    assert applied == [("tap-0001", True), ("tap-0002", True), ("tap-0003", True)]
    r = await rig.feed(w["t1"])
    assert {k: v[0] for k, v in statuses(r).items()} == {t[0]: "applied" for t in taps}
    assert card_ids(r) == []  # the completed card left the VPS at once


async def test_revoked_token_returns_404(rig, world):
    w = world
    await rig.push()
    assert (await rig.feed(w["t1"])).status_code == 200
    await rig.tap(w["t1"], w["a"], "picked_up", "tap-late-1")

    do(rig.Session, res_svc.set_driver_token, w["sag1"], w["user"], revoke=True)
    await rig.push()
    assert (await rig.feed(w["t1"])).status_code == 404
    assert (await rig.tap(w["t1"], w["a"], "complete", "tap-late-2")).status_code == 404
    assert (await rig.web.get(f"/d/{w['t1']}")).status_code == 200  # the page shows "revoked"
    # Its queued taps went with it; the other link is untouched.
    assert [a.action_id for a in rig.vps(RelayDriverAction)] == []
    assert card_ids(await rig.feed(w["t2"])) == [w["other"]]

    # Regenerating: the old link stays dead, the new one works after the next push.
    new = do(rig.Session, res_svc.set_driver_token, w["sag1"], w["user"]).driver_token
    await rig.push()
    assert (await rig.feed(w["t1"])).status_code == 404
    assert card_ids(await rig.feed(new)) == [w["a"]]


async def test_tap_for_link_revoked_before_the_pi_pulled_it(rig, world):
    """Revoked between the VPS queueing a tap and the Pi pulling it: rejected, nothing applied."""
    w = world
    await rig.push()
    await rig.tap(w["t1"], w["a"], "picked_up", "tap-race-1")
    do(rig.Session, res_svc.set_driver_token, w["sag1"], w["user"], revoke=True)
    await rig.pull()  # the feeds channel hasn't pushed the revocation yet
    assert rig.card(w["a"]).status == CardStatus.ASSIGNED
    [a] = rig.vps(RelayDriverAction)
    assert (a.status, a.reason) == ("rejected", relay.LINK_INVALID)


async def test_pi_rejects_unknown_hash_directly(Session, world):
    item = RelayedDriverAction(
        seq=1,
        token_hash="0" * 64,
        action=DriverActionIn(action_id="tap-0001", card_id=world["a"], kind="complete"),
        received_at=utcnow(),
    )
    res = do(Session, relay.apply_relayed, item)
    assert (res.status, res.reason) == ("rejected", relay.LINK_INVALID)


# --- purge rules -------------------------------------------------------------------------------


async def test_purge_on_complete_and_reassign(rig, world):
    w = world
    await rig.push()
    assert "BIB-101" in vps_dump(rig)
    # Reassigned on the Pi: the card leaves SAG 1's feed and shows up in SAG 2's.
    do(rig.Session, card_svc.assign, w["a"], w["sag2"], w["user"])
    await rig.push()
    assert card_ids(await rig.feed(w["t1"])) == []
    assert set(card_ids(await rig.feed(w["t2"]))) == {w["a"], w["other"]}

    # SAG 1's driver still taps it (stale screen): rejected, and the note stays on the card,
    # so SAG 2's driver sees it too (user decision).
    await rig.tap(w["t1"], w["a"], "picked_up", "tap-stale-1")
    await rig.pull()
    r = await rig.feed(w["t1"])
    status, reason = statuses(r)["tap-stale-1"]
    assert status == "rejected" and "no longer assigned to SAG 1" in reason
    await rig.push()
    feed2 = (await rig.feed(w["t2"])).json()
    card_a = next(c for c in feed2["cards"] if c["id"] == w["a"])
    assert any("Driver action rejected" in n["text"] for n in card_a["notes"])

    # Completed by net control: gone from every VPS feed with the next push.
    do(
        rig.Session,
        card_svc.move_status,
        w["a"],
        CardStatus.COMPLETE,
        Resolution.COMPLETED,
        w["user"],
    )
    await rig.push()
    assert card_ids(await rig.feed(w["t2"])) == [w["other"]]
    dump = vps_dump(rig)
    assert "BIB-101" not in dump and "555-1111" not in dump and "by the church" not in dump


async def test_purge_on_event_archive(rig, world):
    w = world
    await rig.push()
    await rig.tap(w["t1"], w["a"], "note", "tap-arch-1", note="still waiting")
    assert rig.vps(RelayDriverFeed) and rig.vps(RelayDriverAction)

    # Archiving reaches the VPS through the event push (T22) ...
    event_ch = EventChannel()
    await event_ch.run_once(rig.client)
    do(rig.Session, ev_svc.archive_event, w["event"], w["user"])
    await event_ch.run_once(rig.client)
    assert rig.vps(RelayDriverFeed) == [] and rig.vps(RelayDriverAction) == []
    assert (await rig.feed(w["t1"])).status_code == 404

    # ... and the driver push lists no links of an archived event either.
    assert do(rig.Session, relay.build_feeds) == []
    await rig.push()
    assert rig.vps(RelayDriverFeed) == []


async def test_purge_stale_feeds(rig, world):
    w = world
    await rig.push()
    run_purge(rig.portal)
    assert card_ids(await rig.feed(w["t1"])) == [w["a"]]
    with rig.portal.state.sessionmaker() as s:
        for row in s.scalars(select(RelayDriverFeed)):
            row.confirmed_at = utcnow() - timedelta(hours=25)
        s.commit()
    run_purge(rig.portal)
    assert card_ids(await rig.feed(w["t1"])) == []
    assert "BIB-101" not in vps_dump(rig)


# --- push behaviour ----------------------------------------------------------------------------


async def test_unchanged_feeds_not_resent_and_heartbeat(rig, world):
    w = world
    await rig.push()
    pushes = lambda: rig.transport.calls.count(("PUT", "/sync/driver/feeds"))  # noqa: E731
    assert pushes() == 1
    await rig.push()
    assert pushes() == 1  # nothing changed, heartbeat not due
    first = (await rig.feed(w["t1"])).json()["as_of"]

    do(rig.Session, card_svc.add_note, w["a"], "call back in 5", w["user"])
    await rig.push()
    assert pushes() == 2
    [body] = [b for b in [(await rig.feed(w["t1"])).json()]]
    assert body["cards"][0]["notes"][-1]["text"] == "call back in 5"

    rig.feeds.heartbeat_s = 0  # heartbeat due: unchanged feeds are only re-confirmed
    await asyncio.sleep(0.01)
    await rig.push()
    assert pushes() == 3
    assert (await rig.feed(w["t1"])).json()["as_of"] > first
    assert card_ids(await rig.feed(w["t2"])) == [w["other"]]


async def test_vps_rebuilt_gets_full_feeds(rig, world, tmp_path):
    w = world
    await rig.push()
    # A fresh VPS database: the next (heartbeat) push reports the links as missing, and the
    # channel re-sends them in full right away.
    await rig.web.aclose()
    rig.portal = create_portal(portal_settings(tmp_path, "rebuilt.db"))
    rig.transport.inner = httpx.ASGITransport(app=rig.portal)
    rig.web = httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.portal), base_url=BASE)
    rig.feeds.heartbeat_s = 0
    assert await rig.push() == 0.0
    assert (await rig.feed(w["t1"])).status_code == 404
    await rig.push()
    assert card_ids(await rig.feed(w["t1"])) == [w["a"]]


def test_feeds_channel_wakes_on_card_and_resource_changes():
    ch = channels.DriverFeedsChannel()
    for t in ("card.upsert", "card.timeline", "resource.upsert", "event.updated"):
        assert ch.wants({"type": t})
    assert not ch.wants({"type": "tracker.upsert"})
