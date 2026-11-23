"""T24: SAG driver view (Pi-local driver API + idempotent driver actions)."""

import json
import threading

import pytest
from sqlalchemy import func, select

from rem import realtime
from rem.models import ActivityLog, Card, CardEvent, DriverAction
from rem.schemas import CardCreate, EventCreate, LocationIn, ResourceCreate
from rem.services import cards as card_svc
from rem.services import driver_actions as svc
from rem.services import events as ev_svc
from rem.services import resources as res_svc
from rem.services.errors import ServiceError
from rem_shared.enums import CardEventKind, CardStatus, Resolution
from rem_shared.public import DriverActionIn

# --- fixtures -------------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    """Realtime messages actually published (i.e. after commit)."""
    out = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: out.append(enc))
    return out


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
    """Active event; SAG 1 (driver link) with two open cards and a closed one, SAG 2 (driver link)
    with its own card, and an unassigned card."""
    uid = make_user("KE5ABC")
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="Turkey Roll", net_control_phone="555-0100"))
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
            bib="101",
            party_size=2,
            callback_phone="555-1111",
            description="flat, no spare",
            location=LocationIn(lat=30.1, lon=-97.2, location_text="by the church"),
        )
        b = new_card(s, ev.id, uid, sag1.id, subtype="ride.medical", bib="102")
        done = new_card(s, ev.id, uid, sag1.id, bib="103")
        card_svc.move_status(s, done, CardStatus.COMPLETE, Resolution.COMPLETED, uid)
        other = new_card(s, ev.id, uid, sag2.id, bib="SECRET-201", callback_phone="555-9999")
        loose = new_card(s, ev.id, uid, None, bib="301")
        card_svc.add_note(s, a, "rider is at the gas station", uid)
    return {
        "event": ev.id,
        "user": uid,
        "sag1": sag1.id,
        "sag2": sag2.id,
        "t1": t1,
        "t2": t2,
        "a": a,
        "b": b,
        "done": done,
        "other": other,
        "loose": loose,
    }


def act(Session, token, card_id, kind, action_id="act-0001", note=None):
    data = DriverActionIn(action_id=action_id, card_id=card_id, kind=kind, note=note)
    return do(Session, svc.apply_action, token, data)


def card(Session, card_id):
    with Session() as s:
        return s.get(Card, card_id)


def events_of(Session, card_id, kind=None):
    with Session() as s:
        stmt = select(CardEvent).where(CardEvent.card_id == card_id).order_by(CardEvent.id)
        if kind is not None:
            stmt = stmt.where(CardEvent.kind == kind)
        return list(s.scalars(stmt))


def count_actions(Session):
    with Session() as s:
        return s.scalar(select(func.count()).select_from(DriverAction))


# --- feed -------------------------------------------------------------------------------------


def test_feed_shows_own_open_cards_only(Session, world):
    w = world
    feed = do(Session, svc.driver_feed, w["t1"])
    assert feed.resource.name == "SAG 1"
    assert (feed.resource.seats_used, feed.resource.seats_total) == (3, 4)  # 2 + 1 riders
    assert feed.event.name == "Turkey Roll" and feed.event.net_control_phone == "555-0100"
    # Medical first, then by number; the completed card and other resources' cards are absent.
    assert [c.id for c in feed.cards] == [w["b"], w["a"]]
    a = feed.cards[1]
    assert (a.bib, a.party_size, a.callback_phone, a.subtype) == (
        "101",
        2,
        "555-1111",
        "ride.mechanical",
    )
    assert (a.lat, a.lon, a.location_text) == (30.1, -97.2, "by the church")
    assert a.description == "flat, no spare"
    assert [(n.text, n.by) for n in a.notes] == [("rider is at the gas station", "KE5ABC")]
    assert feed.cards[0].is_medical


def test_feed_never_contains_other_resources_cards(Session, world):
    w = world
    for token, own, foreign in (
        (w["t1"], {w["a"], w["b"]}, ["SECRET-201", "555-9999", '"301"']),
        (w["t2"], {w["other"]}, ['"101"', '"102"', '"103"', "555-1111", '"301"']),
    ):
        feed = do(Session, svc.driver_feed, token)
        assert {c.id for c in feed.cards} == own
        blob = feed.model_dump_json()
        for value in foreign:
            assert value not in blob


def test_feed_via_api(client, world):
    w = world
    r = client.get(f"/api/driver/{w['t1']}")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert {c["id"] for c in body["cards"]} == {w["a"], w["b"]}
    assert "SECRET-201" not in r.text
    page = client.get(f"/d/{w['t1']}")
    assert page.status_code == 200 and "driver.js" in page.text
    assert client.get("/shared/driver/driver.js").status_code == 200
    assert client.get("/shared/driver/driver.css").status_code == 200


# --- applying actions --------------------------------------------------------------------------


def test_picked_up_then_complete(Session, world, sent):
    w = world
    sent.clear()
    r = act(Session, w["t1"], w["a"], "picked_up", "act-pick-1")
    assert (r.status, r.reason, r.card_id) == ("applied", None, w["a"])
    c = card(Session, w["a"])
    assert c.status == CardStatus.IN_ROUTE and c.in_route_at is not None
    status = events_of(Session, w["a"], CardEventKind.STATUS)[-1]
    assert status.user_id is None and status.data_json["by"] == "via driver link (SAG 1)"
    with Session() as s:
        texts = list(s.scalars(select(ActivityLog.text).order_by(ActivityLog.id)))
    assert texts[-1] == "#1 Assigned → In Route via driver link (SAG 1)"
    msgs = [json.loads(m.text) for m in sent]
    types = [m["type"] for m in msgs]
    assert {"card.upsert", "card.timeline", "log.append"} <= set(types)
    upsert = next(m for m in msgs if m["type"] == "card.upsert")
    assert upsert["data"]["status"] == "in_route"

    sent.clear()
    r = act(Session, w["t1"], w["a"], "complete", "act-done-1")
    assert r.status == "applied"
    assert "resource.upsert" in {json.loads(m.text)["type"] for m in sent}  # seats freed
    c = card(Session, w["a"])
    assert (c.status, c.resolution) == (CardStatus.COMPLETE, Resolution.COMPLETED)
    feed = do(Session, svc.driver_feed, w["t1"])
    assert [x.id for x in feed.cards] == [w["b"]]
    assert feed.resource.seats_used == 1
    assert [(x.action_id, x.status) for x in feed.actions] == [
        ("act-done-1", "applied"),
        ("act-pick-1", "applied"),
    ]


def test_complete_straight_from_assigned_and_note(Session, world):
    w = world
    assert act(Session, w["t1"], w["b"], "note", "act-note-1", note="  on my way  ").status == (
        "applied"
    )
    note = events_of(Session, w["b"], CardEventKind.NOTE)[-1]
    assert note.data_json == {"text": "on my way", "by": "via driver link (SAG 1)"}
    assert act(Session, w["t1"], w["b"], "complete", "act-done-2").status == "applied"
    assert card(Session, w["b"]).status == CardStatus.COMPLETE
    feed = do(Session, svc.driver_feed, w["t1"])
    assert [x.id for x in feed.cards] == [w["a"]]


def test_duplicate_action_id_applies_once(Session, world):
    w = world
    first = act(Session, w["t1"], w["a"], "picked_up", "act-dup-1")
    before = len(events_of(Session, w["a"]))
    again = act(Session, w["t1"], w["a"], "picked_up", "act-dup-1")
    assert again == first
    assert len(events_of(Session, w["a"])) == before  # nothing new on the timeline
    assert count_actions(Session) == 1
    # Even a replay with different content returns the stored result and does nothing.
    third = act(Session, w["t1"], w["a"], "complete", "act-dup-1")
    assert third == first and card(Session, w["a"]).status == CardStatus.IN_ROUTE


def test_concurrent_duplicate_delivery_applies_once(Session, world):
    w = world
    results, errors = [], []

    def worker():
        try:
            results.append(act(Session, w["t1"], w["a"], "note", "act-race-1", note="hi"))
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert {r.status for r in results} == {"applied"}
    assert (
        len([e for e in events_of(Session, w["a"], CardEventKind.NOTE) if e.user_id is None]) == 1
    )
    assert count_actions(Session) == 1


def test_action_id_reused_by_another_link_conflicts(Session, world):
    w = world
    act(Session, w["t1"], w["a"], "note", "act-shared", note="x")
    with pytest.raises(ServiceError) as e:
        act(Session, w["t2"], w["other"], "note", "act-shared", note="y")
    assert e.value.status == 409


def test_action_on_reassigned_card_is_rejected(Session, world):
    w = world
    do(Session, card_svc.assign, w["a"], w["sag2"], w["user"])  # net control moved it to SAG 2
    r = act(Session, w["t1"], w["a"], "picked_up", "act-stale-1")
    assert r.status == "rejected"
    assert r.reason == "#1 is no longer assigned to SAG 1"
    c = card(Session, w["a"])
    assert c.status == CardStatus.ASSIGNED and c.assigned_resource_id == w["sag2"]
    note = events_of(Session, w["a"], CardEventKind.NOTE)[-1]
    assert note.data_json["text"] == (
        "Driver action rejected (Picked up): #1 is no longer assigned to SAG 1"
    )
    assert note.data_json["by"] == "via driver link (SAG 1)"
    with Session() as s:
        row = s.scalar(select(DriverAction).where(DriverAction.action_id == "act-stale-1"))
    assert (row.applied, row.reject_reason, row.card_id) == (False, r.reason, w["a"])
    # The card left SAG 1's feed and the rejection shows in its action results.
    feed = do(Session, svc.driver_feed, w["t1"])
    assert w["a"] not in {x.id for x in feed.cards}
    assert feed.actions[0].status == "rejected"
    # Replaying the rejected action returns the same rejection without another note.
    n_notes = len(events_of(Session, w["a"], CardEventKind.NOTE))
    assert act(Session, w["t1"], w["a"], "picked_up", "act-stale-1") == r
    assert len(events_of(Session, w["a"], CardEventKind.NOTE)) == n_notes


def test_invalid_transitions_are_rejected(Session, world):
    w = world
    act(Session, w["t1"], w["a"], "picked_up", "act-pp-1")
    r = act(Session, w["t1"], w["a"], "picked_up", "act-pp-2")  # second tap, new id
    assert (r.status, r.reason) == ("rejected", "#1 is already picked up")
    r = act(Session, w["t1"], w["done"], "complete", "act-cc-1")
    assert (r.status, r.reason) == ("rejected", "#3 is already complete")
    r = act(Session, w["t1"], w["done"], "picked_up", "act-cc-2")
    assert (r.status, r.reason) == ("rejected", "#3 is already complete")
    # A note on a card of another resource, and on an unassigned card, is rejected too.
    assert act(Session, w["t1"], w["other"], "note", "act-nn-1", note="hi").status == "rejected"
    assert act(Session, w["t1"], w["loose"], "complete", "act-nn-2").status == "rejected"
    assert card(Session, w["loose"]).status == CardStatus.REQUESTED


def test_unknown_or_foreign_card_is_rejected_and_logged(Session, world, make_user):
    w = world
    with Session() as s, s.begin():
        ev2 = ev_svc.create_event(s, EventCreate(name="Other"))
        foreign = new_card(s, ev2.id, w["user"], None)
    for cid, aid in ((99999, "act-uu-1"), (foreign, "act-uu-2")):
        r = act(Session, w["t1"], cid, "complete", aid)
        assert (r.status, r.reason) == ("rejected", "Card not found")
    with Session() as s:
        last = s.scalars(select(ActivityLog).order_by(ActivityLog.id.desc())).first()
    assert last.resource_id == w["sag1"] and "rejected" in last.text
    assert card(Session, foreign).status == CardStatus.REQUESTED


def test_note_requires_text(Session, world):
    w = world
    with pytest.raises(ServiceError) as e:
        act(Session, w["t1"], w["a"], "note", "act-empty", note="   ")
    assert e.value.status == 422
    assert count_actions(Session) == 0


# --- tokens -------------------------------------------------------------------------------------


def test_revoked_and_regenerated_tokens(Session, client, world):
    w = world
    old = w["t1"]
    do(Session, res_svc.set_driver_token, w["sag1"], w["user"])  # regenerate: old link dies
    body = {"action_id": "act-rev-1", "card_id": w["a"], "kind": "picked_up"}
    assert client.get(f"/api/driver/{old}").status_code == 404
    assert client.post(f"/api/driver/{old}/actions", json=body).status_code == 404
    with Session() as s:
        new = s.get(res_svc.Resource, w["sag1"]).driver_token
    assert client.get(f"/api/driver/{new}").status_code == 200
    do(Session, res_svc.set_driver_token, w["sag1"], w["user"], revoke=True)
    assert client.get(f"/api/driver/{new}").status_code == 404
    assert client.post(f"/api/driver/{new}/actions", json=body).status_code == 404
    assert card(Session, w["a"]).status == CardStatus.ASSIGNED
    assert count_actions(Session) == 0


def test_archived_event_link_is_dead(Session, client, world):
    w = world
    do(Session, ev_svc.archive_event, w["event"])
    assert client.get(f"/api/driver/{w['t1']}").status_code == 404


# --- API ----------------------------------------------------------------------------------------


def test_actions_via_api(client, world):
    w = world
    url = f"/api/driver/{w['t1']}/actions"
    body = {"action_id": "0b6f6a8e-6f9e-4bd5-9b1c-3c4f5f6a7b8c", "card_id": w["a"]}
    r = client.post(url, json={**body, "kind": "picked_up"})
    assert r.status_code == 200
    assert r.json()["status"] == "applied"
    again = client.post(url, json={**body, "kind": "picked_up"})
    assert again.status_code == 200 and again.json() == r.json()
    # Validation: unknown kind, too-short / odd action ids, and an empty note.
    assert client.post(url, json={**body, "kind": "cancel"}).status_code == 422
    assert (
        client.post(url, json={"action_id": "x", "card_id": w["a"], "kind": "note"}).status_code
        == 422
    )
    bad_id = {"action_id": "../../etc/x", "card_id": w["a"], "kind": "complete"}
    assert client.post(url, json=bad_id).status_code == 422
    empty = {"action_id": "act-empty-note", "card_id": w["a"], "kind": "note", "note": ""}
    assert client.post(url, json=empty).status_code == 422
    # A rejection is a 200 with a reason, not an HTTP error.
    r = client.post(url, json={"action_id": "act-api-2", "card_id": w["other"], "kind": "complete"})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected" and "no longer assigned" in r.json()["reason"]
    feed = client.get(f"/api/driver/{w['t1']}").json()
    assert {a["action_id"] for a in feed["actions"]} == {body["action_id"], "act-api-2"}
