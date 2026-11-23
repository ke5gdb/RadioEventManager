"""Per-type card fields (SAG / traffic / supply / other) and card snooze."""

import asyncio
import csv
import io
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from rem import realtime
from rem.db import utcnow
from rem.models import ActivityLog, Card, CardEvent, Marker
from rem.schemas import (
    CardCreate,
    CardSnoozeIn,
    CardUpdate,
    EventCreate,
    LocationIn,
    ResourceCreate,
)
from rem.services import card_snooze as snooze_svc
from rem.services import cards as svc
from rem.services import driver_actions as driver_svc
from rem.services import events as ev_svc
from rem.services import resources as res_svc
from rem.services import search as search_svc
from rem.services.errors import ServiceError
from rem.snooze import SnoozeScheduler
from rem_shared.enums import CardStatus, Role

# --- fixtures -------------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    """Realtime messages actually published (i.e. after commit)."""
    out = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: out.append(enc))
    return out


@pytest.fixture
def world(Session, make_user):
    uid = make_user("KE5ABC")
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E"))
        ev_svc.activate_event(s, ev.id)
        other = ev_svc.create_event(s, EventCreate(name="Other event"))
        sag = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 1", type="sag", seats_total=4), None
        )
        rest = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="Rest stop 3", type="rest_stop"), None
        )
        marker = Marker(event_id=ev.id, kind="rest_stop", name="Rest 2", lat=1.0, lon=2.0)
        far = Marker(event_id=other.id, kind="rest_stop", name="Elsewhere", lat=5.0, lon=5.0)
        s.add_all([marker, far])
        s.flush()
        return {
            "event": ev.id,
            "user": uid,
            "sag": sag.id,
            "rest": rest.id,
            "marker": marker.id,
            "far_marker": far.id,
        }


def create(Session, w, **kw):
    kw.setdefault("type", "sag")
    with Session() as s, s.begin():
        return svc.create_card(s, CardCreate(event_id=w["event"], **kw), w["user"])


def do(Session, fn, *args, **kw):
    with Session() as s, s.begin():
        return fn(s, *args, **kw)


def card(Session, card_id):
    with Session() as s:
        return s.get(Card, card_id)


def kinds(Session, card_id):
    with Session() as s:
        stmt = select(CardEvent).where(CardEvent.card_id == card_id).order_by(CardEvent.id)
        return [e.kind.value for e in s.scalars(stmt)]


def logs(Session, event_id):
    with Session() as s:
        stmt = select(ActivityLog).where(ActivityLog.event_id == event_id)
        return [r.text for r in s.scalars(stmt.order_by(ActivityLog.id))]


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def api(client, world):
    login(client, "KE5ABC")
    return client


# --- per-type validation --------------------------------------------------------------------


@pytest.mark.parametrize("ctype", ["traffic", "supply", "other"])
@pytest.mark.parametrize(
    "field", [{"bib": "12"}, {"party_size": 3}, {"subtype": "ride.mechanical"}]
)
def test_sag_fields_rejected_on_other_types(Session, world, ctype, field):
    with pytest.raises(ServiceError) as e:
        create(Session, world, type=ctype, description="x", **field)
    assert e.value.status == 422
    assert "only to SAG" in str(e.value)


def test_sag_fields_rejected_via_api_and_on_update(api, Session, world):
    r = api.post("/api/cards", json={"type": "traffic", "description": "m", "bib": "7"})
    assert r.status_code == 422 and "only to SAG" in r.json()["detail"]
    r = api.post("/api/cards", json={"type": "supply", "description": "ice", "party_size": 2})
    assert r.status_code == 422
    # party_size at its default of 1 isn't "a value": fine on any type.
    assert api.post("/api/cards", json={"type": "supply", "party_size": 1}).status_code == 201
    t = create(Session, world, type="traffic", description="m").card
    with pytest.raises(ServiceError, match="only to SAG"):
        do(Session, svc.update_card, t.id, CardUpdate(bib="9"), None)


def test_new_type_fields_rejected_on_other_types(Session, world):
    w = world
    with pytest.raises(ServiceError, match="only to traffic"):
        create(Session, w, type="supply", recipient="Race Director")
    with pytest.raises(ServiceError, match="only to traffic"):
        create(Session, w, subtype="ride.other", precedence="emergency")
    with pytest.raises(ServiceError, match="only to supply"):
        create(Session, w, type="traffic", requester_marker_id=w["marker"])
    with pytest.raises(ServiceError, match="not both"):
        create(
            Session,
            w,
            type="supply",
            requester_marker_id=w["marker"],
            requester_resource_id=w["rest"],
        )


def test_traffic_fields_and_default_precedence(Session, world):
    w = world
    c = create(
        Session,
        w,
        type="traffic",
        recipient=" Race Director ",
        requester_name="Rest 3",
        description="Route closed at XYZ",
    ).card
    assert (c.recipient, c.requester_name, c.precedence) == ("Race Director", "Rest 3", "routine")
    assert c.bib is None and c.subtype is None and c.party_size == 1
    e = create(Session, w, type="traffic", precedence="emergency", recipient="Medical").card
    assert e.precedence == "emergency"
    texts = logs(Session, w["event"])
    assert any("created: traffic to Race Director from Rest 3" in t for t in texts)
    assert any(t.startswith(f"#{e.number} EMERGENCY created: traffic to Medical") for t in texts)
    # Shared contact fields a type doesn't show are dropped, not rejected.
    p = create(Session, w, type="traffic", callback_phone="555-1", description="m").card
    assert p.callback_phone is None
    # (SAG cards keep requester_name: "Requested by", e.g. someone asking for the rider.)
    s = create(Session, w, type="other", requester_name="nobody", description="m").card
    assert s.requester_name is None


def test_type_change_clears_fields_that_dont_apply(Session, world):
    w = world
    c = create(
        Session, w, subtype="ride.mechanical", bib="12", party_size=2, callback_phone="555-2"
    ).card
    do(Session, svc.assign, c.id, w["sag"], w["user"])
    r = do(Session, svc.update_card, c.id, CardUpdate(type="traffic", recipient="NCS"), None)
    got = r.card
    assert (got.type, got.subtype, got.bib, got.party_size) == ("traffic", None, None, 1)
    assert got.callback_phone is None and got.precedence == "routine"
    assert got.recipient == "NCS"
    with Session() as s:
        assert res_svc.card_usage(s, [w["sag"]])[w["sag"]][0] == 0  # no seats any more
    # traffic -> supply: recipient/precedence go, the requester text stays.
    do(Session, svc.update_card, c.id, CardUpdate(requester_name="Rest 3"), None)
    r = do(Session, svc.update_card, c.id, CardUpdate(type="supply"), None)
    got = r.card
    assert (got.recipient, got.precedence, got.requester_name) == (None, None, "Rest 3")
    # supply -> other: the requester link and text go.
    do(Session, svc.update_card, c.id, CardUpdate(requester_marker_id=w["marker"]), None)
    r = do(Session, svc.update_card, c.id, CardUpdate(type="other"), None)
    assert (r.card.requester_marker_id, r.card.requester_name) == (None, None)
    with Session() as s:
        last = s.scalars(
            select(CardEvent).where(CardEvent.card_id == c.id).order_by(CardEvent.id.desc())
        ).first()
    assert "requester_marker_id" in last.data_json["changes"]


def test_existing_rows_without_new_fields_still_work(Session, world, api):
    w = world
    with Session() as s, s.begin():
        legacy = Card(event_id=w["event"], number=99, type="traffic", description="old")
        s.add(legacy)
    out = api.get(f"/api/cards/{legacy.id}").json()
    assert out["precedence"] is None and out["recipient"] is None and out["snoozed_until"] is None
    r = api.patch(f"/api/cards/{legacy.id}", json={"recipient": "NCS"})
    assert r.status_code == 200 and r.json()["precedence"] == "routine"


# --- traffic precedence sorting -------------------------------------------------------------


def test_urgency_rank_and_driver_feed_order(Session, world):
    w = world
    routine = create(Session, w, type="traffic", description="a").card
    prio = create(Session, w, type="traffic", precedence="priority", description="b").card
    sag = create(Session, w, subtype="ride.mechanical").card
    emerg = create(Session, w, type="traffic", precedence="emergency", description="c").card
    medical = create(Session, w, subtype="ride.medical").card
    with Session() as s:
        cards = [s.get(Card, c.id) for c in (routine, prio, sag, emerg, medical)]
        ranks = {c.id: svc.urgency_rank(c) for c in cards}
    assert ranks[emerg.id] == ranks[medical.id] == 0
    assert ranks[prio.id] == 1
    assert ranks[routine.id] == ranks[sag.id] == 2
    for c in (routine, prio, sag, emerg, medical):
        do(Session, svc.assign, c.id, w["sag"], w["user"])
    with Session() as s:
        feed = driver_svc.feed_for_resource(s, res_svc.get_resource(s, w["sag"]))
    assert [c.id for c in feed.cards] == [emerg.id, medical.id, prio.id, routine.id, sag.id]
    t = next(c for c in feed.cards if c.id == emerg.id)
    assert (t.precedence, t.bib, t.recipient) == ("emergency", None, None)


def test_driver_feed_shows_traffic_and_supply_fields(Session, world):
    w = world
    t = create(
        Session, w, type="traffic", recipient="Race Director", requester_name="Rest 3",
        description="Route closed",
    ).card  # fmt: skip
    s_ = create(Session, w, type="supply", requester_name="Rest 2", description="bananas").card
    for c in (t, s_):
        do(Session, svc.assign, c.id, w["sag"], w["user"])
    with Session() as s:
        feed = driver_svc.feed_for_resource(s, res_svc.get_resource(s, w["sag"]))
    by_id = {c.id: c for c in feed.cards}
    assert (by_id[t.id].recipient, by_id[t.id].requester_name) == ("Race Director", "Rest 3")
    assert by_id[t.id].precedence == "routine" and by_id[t.id].bib is None
    assert (by_id[s_.id].requester_name, by_id[s_.id].description) == ("Rest 2", "bananas")


# --- supply requester -----------------------------------------------------------------------


def test_supply_requester_marker_fills_location(Session, world):
    w = world
    r = create(Session, w, type="supply", requester_marker_id=w["marker"], description="ice")
    c = r.card
    assert c.requester_marker_id == w["marker"] and c.requester_name == "Rest 2"
    assert (c.marker_id, c.lat, c.lon) == (w["marker"], 1.0, 2.0)
    assert "located" in kinds(Session, c.id)
    # The location stays editable (and the requester link stays).
    r = do(Session, svc.set_location, c.id, LocationIn(lat=1.5, lon=2.5), None)
    assert (r.card.lat, r.card.marker_id, r.card.requester_marker_id) == (1.5, None, w["marker"])


def test_supply_requester_resource_fills_location_and_explicit_location_wins(Session, world):
    w = world
    with Session() as s, s.begin():
        res = res_svc.get_resource(s, w["rest"])
        res.last_lat, res.last_lon = 3.0, 4.0
    c = create(Session, w, type="supply", requester_resource_id=w["rest"]).card
    assert (c.requester_name, c.lat, c.lon) == ("Rest stop 3", 3.0, 4.0)
    c2 = create(
        Session,
        w,
        type="supply",
        requester_resource_id=w["rest"],
        requester_name="RS3 captain",
        location=LocationIn(location_text="at the tent"),
    ).card
    assert (c2.requester_name, c2.lat, c2.location_text) == ("RS3 captain", None, "at the tent")
    # Changing the requester (without sending a location or name) moves both to it.
    change = CardUpdate(requester_marker_id=w["marker"], requester_resource_id=None)
    r = do(Session, svc.update_card, c2.id, change, None)
    assert (r.card.requester_name, r.card.marker_id, r.card.lat) == ("Rest 2", w["marker"], 1.0)


def test_supply_requester_must_be_in_the_event(Session, world):
    with pytest.raises(ServiceError) as e:
        create(Session, world, type="supply", requester_marker_id=world["far_marker"])
    assert e.value.status == 404
    with pytest.raises(ServiceError):
        create(Session, world, type="supply", requester_resource_id=9999)


# --- search ---------------------------------------------------------------------------------


def test_search_matches_recipient_and_requester(Session, world):
    w = world
    t = create(Session, w, type="traffic", recipient="Race Director", description="m").card
    s_ = create(Session, w, type="supply", requester_name="Rest stop 3", description="ice").card
    with Session() as s:
        ev = ev_svc.get_event(s, w["event"])
        hits = search_svc.local_search(s, ev, "director")
        assert [h.card_id for h in hits if h.kind == "card"] == [t.id]
        assert "to Race Director" in hits[0].label
        hits = search_svc.local_search(s, ev, "rest stop")
        assert s_.id in [h.card_id for h in hits if h.kind == "card"]


# --- snooze ---------------------------------------------------------------------------------


def test_snooze_sets_time_keeps_status_and_logs(Session, world, sent):
    w = world
    c = create(Session, w, type="traffic", description="m").card
    sent.clear()
    before = utcnow()
    r = do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(minutes=10), w["user"])
    got = r.card
    assert got.status == CardStatus.REQUESTED and got.snoozed_by == w["user"]
    assert timedelta(minutes=9.9) < got.snoozed_until - before < timedelta(minutes=10.1)
    assert kinds(Session, c.id)[-1] == "snoozed"
    assert any(
        t.startswith(f"#{c.number} snoozed 10 min (until ") for t in logs(Session, w["event"])
    )
    types = [m.type for m in sent]
    assert types.count("card.upsert") == 1 and "card.timeline" in types and "log.append" in types
    up = json.loads(next(m.text for m in sent if m.type == "card.upsert"))["data"]
    assert up["snoozed_until"].endswith("Z") and up["snoozed_by_callsign"] == "KE5ABC"
    # A custom time works too, and re-snoozing replaces it.
    until = utcnow() + timedelta(minutes=42)
    r = do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(until=until), w["user"])
    assert r.card.snoozed_until == until.replace(microsecond=0)


def test_snooze_rejects_bad_times_and_complete_cards(Session, world):
    w = world
    c = create(Session, w).card
    with pytest.raises(ServiceError) as e:
        do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(until=utcnow() - timedelta(seconds=5)),
           None)  # fmt: skip
    assert e.value.status == 422
    with pytest.raises(ServiceError):
        do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(until=utcnow() + timedelta(days=2)), None)
    with pytest.raises(ValueError):
        CardSnoozeIn(minutes=5, until=utcnow())
    with pytest.raises(ValueError):
        CardSnoozeIn()
    do(Session, svc.move_status, c.id, CardStatus.COMPLETE, "cancelled", None)
    with pytest.raises(ServiceError, match="complete"):
        do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(minutes=5), None)


def test_expiry_wakes_card_and_publishes_without_any_client(Session, world, sent):
    w = world
    c = create(Session, w, type="traffic", precedence="emergency", description="m").card
    other = create(Session, w).card
    do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(minutes=5), w["user"])
    do(Session, snooze_svc.snooze, other.id, CardSnoozeIn(minutes=30), w["user"])
    sent.clear()
    # Not due yet: nothing happens.
    assert do(Session, snooze_svc.expire_due) == []
    assert sent == []
    woken = do(Session, snooze_svc.expire_due, utcnow() + timedelta(minutes=6))
    assert woken == [c.id]
    assert card(Session, c.id).snoozed_until is None
    assert card(Session, other.id).snoozed_until is not None
    assert kinds(Session, c.id)[-1] == "snooze_expired"
    assert f"#{c.number} snooze ended (snoozed by KE5ABC)" in logs(Session, w["event"])
    msgs = [json.loads(m.text) for m in sent]
    ups = [m for m in msgs if m["type"] == "card.upsert"]
    assert (
        len(ups) == 1 and ups[0]["data"]["id"] == c.id and ups[0]["data"]["snoozed_until"] is None
    )
    tl = [m for m in msgs if m["type"] == "card.timeline"]
    assert tl[0]["data"]["entry"]["kind"] == "snooze_expired"
    assert any(m["type"] == "log.append" for m in msgs)


def test_scheduler_run_once_and_loop(Session, world, sent, db_url):
    from rem.db import get_sessionmaker

    w = world
    c = create(Session, w).card
    with Session() as s, s.begin():
        s.get(Card, c.id).snoozed_until = utcnow() - timedelta(seconds=1)
    sched = SnoozeScheduler(get_sessionmaker(), interval=0.05)
    assert sched.run_once() == [c.id]
    assert sched.run_once() == []

    async def loop():
        with Session() as s, s.begin():
            s.get(Card, c.id).snoozed_until = utcnow() - timedelta(seconds=1)
        sent.clear()
        await sched.start()
        try:
            for _ in range(100):
                if any(m.type == "card.upsert" for m in sent):
                    break
                await asyncio.sleep(0.05)
        finally:
            await sched.stop()

    asyncio.run(loop())
    assert any(m.type == "card.upsert" for m in sent)
    assert card(Session, c.id).snoozed_until is None


def test_lifespan_scheduler_wakes_cards(client, Session, world, sent):
    """The app's lifespan runs the scheduler: a due snooze is cleared with no request made."""
    import time

    c = create(Session, world).card
    with Session() as s, s.begin():
        s.get(Card, c.id).snoozed_until = utcnow() - timedelta(seconds=1)
    sent.clear()
    for _ in range(60):
        if card(Session, c.id).snoozed_until is None:
            break
        time.sleep(0.1)
    assert card(Session, c.id).snoozed_until is None
    assert kinds(Session, c.id)[-1] == "snooze_expired"


def test_unsnooze(Session, world):
    w = world
    c = create(Session, w).card
    assert kinds(Session, c.id)[-1] == "created"
    do(Session, snooze_svc.unsnooze, c.id, w["user"])  # not snoozed: no-op
    assert kinds(Session, c.id)[-1] == "created"
    do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(minutes=15), w["user"])
    r = do(Session, snooze_svc.unsnooze, c.id, w["user"])
    assert r.card.snoozed_until is None and r.card.snoozed_by is None
    assert kinds(Session, c.id)[-2:] == ["snoozed", "unsnoozed"]
    assert f"#{c.number} unsnoozed by KE5ABC" in logs(Session, w["event"])


def test_status_change_clears_snooze(Session, world):
    w = world
    c = create(Session, w).card
    do(Session, snooze_svc.snooze, c.id, CardSnoozeIn(minutes=15), w["user"])
    r = do(Session, svc.assign, c.id, w["sag"], w["user"])  # requested -> assigned
    assert r.card.status == CardStatus.ASSIGNED and r.card.snoozed_until is None
    with Session() as s:
        ev = s.scalars(
            select(CardEvent)
            .where(CardEvent.card_id == c.id, CardEvent.kind == "status")
            .order_by(CardEvent.id.desc())
        ).first()
    assert ev.data_json["snooze_cleared"] is True
    assert any("Requested → Assigned (snooze cleared)" in t for t in logs(Session, w["event"]))
    # Nothing left for the scheduler.
    assert do(Session, snooze_svc.expire_due, utcnow() + timedelta(hours=1)) == []


def test_snooze_api(api, world):
    c = api.post("/api/cards", json={"type": "traffic", "description": "m"}).json()
    r = api.post(f"/api/cards/{c['id']}/snooze", json={"minutes": 5})
    assert r.status_code == 200 and r.json()["snoozed_until"]
    assert api.post(f"/api/cards/{c['id']}/snooze", json={}).status_code == 422
    assert api.post(f"/api/cards/{c['id']}/snooze", json={"minutes": 0}).status_code == 422
    r = api.post(f"/api/cards/{c['id']}/unsnooze")
    assert r.status_code == 200 and r.json()["snoozed_until"] is None
    assert api.post("/api/cards/999/snooze", json={"minutes": 5}).status_code == 404
    tl = [e["kind"] for e in api.get(f"/api/cards/{c['id']}/timeline").json()]
    assert tl[-2:] == ["snoozed", "unsnoozed"]


def test_snooze_api_requires_login(client, world):
    assert client.post("/api/cards/1/snooze", json={"minutes": 5}).status_code == 401


# --- exports & stats ------------------------------------------------------------------------


def test_exports_include_new_fields(client, Session, world, make_user):
    make_user("ADM", role=Role.ADMIN)
    login(client, "ADM")
    w = world
    t = create(
        Session, w, type="traffic", recipient="Race Director", requester_name="Rest 3",
        precedence="emergency", description="Route closed at XYZ",
    ).card  # fmt: skip
    create(Session, w, type="supply", requester_marker_id=w["marker"], description="bananas")
    do(Session, snooze_svc.snooze, t.id, CardSnoozeIn(minutes=10), w["user"])
    r = client.get(f"/api/events/{w['event']}/export/cards.csv")
    rows = {row["number"]: row for row in csv.DictReader(io.StringIO(r.text))}
    tr = rows[str(t.number)]
    assert (tr["recipient"], tr["precedence"], tr["requester_name"]) == (
        "Race Director",
        "emergency",
        "Rest 3",
    )
    assert tr["description"] == "Route closed at XYZ" and tr["snoozed_until"].endswith("Z")
    sup = next(row for row in rows.values() if row["type"] == "supply")
    assert (sup["requester_marker"], sup["requester_name"]) == ("Rest 2", "Rest 2")
    html = client.get(f"/api/events/{w['event']}/export/log.html").text
    assert "Traffic to Race Director from Rest 3 (EMERGENCY)" in html
    assert "Supply for Rest 2" in html
    assert "snoozed 10 min" in html


def test_stats_by_type_still_work(client, Session, world, make_user):
    make_user("ADM", role=Role.ADMIN)
    login(client, "ADM")
    w = world
    create(Session, w, type="traffic", description="m")
    create(Session, w, type="supply", description="ice")
    create(Session, w, subtype="ride.other")
    stats = client.get(f"/api/events/{w['event']}/stats").json()
    counts = {t["type"]: t["count"] for t in stats["by_type"]}
    assert counts == {"sag": 1, "supply": 1, "traffic": 1}
