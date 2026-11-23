"""T15: cards service & API."""

import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from rem import realtime
from rem.models import ActivityLog, Card, CardEvent, Marker, Route
from rem.schemas import CardCreate, CardUpdate, EventCreate, LocationIn, ResourceCreate
from rem.services import cards as svc
from rem.services import events as ev_svc
from rem.services import resources as res_svc
from rem.services.errors import ServiceError
from rem.services.geometry import cumulative_distances
from rem_shared.enums import CardStatus, Role

# --- fixtures -------------------------------------------------------------------------------


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def sent(monkeypatch):
    """Realtime messages actually published (i.e. after commit)."""
    out = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: out.append(enc))
    return out


def _route(s, event_id, name, points):
    cum = cumulative_distances(points)
    r = Route(
        event_id=event_id,
        name=name,
        geometry_json=points,
        cum_dist_m_json=cum,
        length_m=cum[-1],
    )
    s.add(r)
    s.flush()
    return r


# A straight 0.1° (~11 km) line east along the equator, and an out-and-back further north.
LINE = [[0.0, 0.0], [0.0, 0.05], [0.0, 0.1]]
OUT_BACK = [[0.5, 0.0], [0.5, 0.05], [0.5, 0.1], [0.5, 0.05], [0.5, 0.0]]


@pytest.fixture
def world(Session, make_user):
    """An active event with two routes, two SAGs, a sweep, and an operator."""
    uid = make_user("KE5ABC")
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E"))
        ev_svc.activate_event(s, ev.id)
        line = _route(s, ev.id, "LINE", LINE)
        ob = _route(s, ev.id, "OUTBACK", OUT_BACK)
        sag1 = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 1", type="sag", seats_total=4), None
        )
        sag3 = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 3", type="sag", seats_total=4), None
        )
        sweep = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="Sweep", type="sweep"), None
        )
        marker = Marker(event_id=ev.id, kind="rest_stop", name="Rest 1", lat=0.0, lon=0.05)
        s.add(marker)
        s.flush()
        return {
            "event": ev.id,
            "user": uid,
            "line": line.id,
            "ob": ob.id,
            "sag1": sag1.id,
            "sag3": sag3.id,
            "sweep": sweep.id,
            "marker": marker.id,
        }


def create(Session, w, **kw):
    kw.setdefault("type", "sag")
    kw.setdefault("subtype", "ride.mechanical")
    with Session() as s, s.begin():
        return svc.create_card(s, CardCreate(event_id=w["event"], **kw), w["user"])


def do(Session, fn, *args, **kw):
    with Session() as s, s.begin():
        return fn(s, *args, **kw)


def card(Session, card_id):
    with Session() as s:
        return s.get(Card, card_id)


def timeline(Session, card_id):
    with Session() as s:
        return list(
            s.scalars(select(CardEvent).where(CardEvent.card_id == card_id).order_by(CardEvent.id))
        )


def log_texts(Session, event_id):
    with Session() as s:
        rows = s.scalars(
            select(ActivityLog).where(ActivityLog.event_id == event_id).order_by(ActivityLog.id)
        )
        return [r.text for r in rows]


# --- lifecycle ------------------------------------------------------------------------------


def test_full_lifecycle_timestamps_and_timeline(Session, world):
    w = world
    c = create(Session, w, bib="123").card
    assert (c.number, c.status, c.created_by) == (1, CardStatus.REQUESTED, w["user"])
    assert c.status_changed_at == c.created_at
    assert c.assigned_at is None and c.in_route_at is None and c.completed_at is None

    # Assigning while requested moves to assigned.
    r = do(Session, svc.assign, c.id, w["sag3"], w["user"])
    assert r.card.status == CardStatus.ASSIGNED and r.card.assigned_at is not None
    assigned_at = r.card.assigned_at

    r = do(Session, svc.move_status, c.id, CardStatus.IN_ROUTE, None, w["user"])
    assert r.card.in_route_at is not None and r.card.status_changed_at == r.card.in_route_at

    # Complete requires a resolution.
    with pytest.raises(ServiceError) as e:
        do(Session, svc.move_status, c.id, CardStatus.COMPLETE, None, w["user"])
    assert e.value.status == 422
    r = do(Session, svc.move_status, c.id, CardStatus.COMPLETE, "completed", w["user"])
    assert (r.card.status, r.card.resolution) == (CardStatus.COMPLETE, "completed")
    completed_at = r.card.completed_at
    assert completed_at is not None

    # One step back clears the resolution but keeps first-entry timestamps.
    r = do(Session, svc.move_status, c.id, CardStatus.IN_ROUTE, None, w["user"])
    assert r.card.resolution is None and r.card.completed_at == completed_at
    r = do(Session, svc.move_status, c.id, CardStatus.ASSIGNED, None, w["user"])
    assert r.card.assigned_at == assigned_at and r.card.status_changed_at > assigned_at

    kinds = [e.kind.value for e in timeline(Session, c.id)]
    assert kinds == [
        "created",
        "assigned",
        "status",  # requested -> assigned (via assign)
        "status",
        "status",
        "status",
        "status",
    ]
    assert all(e.user_id == w["user"] for e in timeline(Session, c.id))
    texts = log_texts(Session, w["event"])
    assert "#1 assigned to SAG 3 by KE5ABC" in texts
    assert "#1 complete (completed) by KE5ABC" in texts
    assert "#1 In Route → Assigned by KE5ABC" in texts


def test_transition_rules(Session, world):
    w = world
    c = create(Session, w).card
    # Forward jumps are fine (e.g. close an unserviced request directly).
    r = do(Session, svc.move_status, c.id, CardStatus.COMPLETE, "duplicate", w["user"])
    assert r.card.assigned_at is None and r.card.in_route_at is None
    # Two steps back is not.
    with pytest.raises(ServiceError, match="one step back"):
        do(Session, svc.move_status, c.id, CardStatus.ASSIGNED, None, w["user"])
    # Resolution on a non-complete status is rejected.
    c2 = create(Session, w).card
    with pytest.raises(ServiceError):
        do(Session, svc.move_status, c2.id, CardStatus.ASSIGNED, "completed", w["user"])
    # Repeating the current status is a no-op (no timeline entry).
    n = len(timeline(Session, c2.id))
    do(Session, svc.move_status, c2.id, CardStatus.REQUESTED, None, w["user"])
    assert len(timeline(Session, c2.id)) == n
    # On a complete card, a new resolution replaces the old one.
    r = do(Session, svc.move_status, c.id, CardStatus.COMPLETE, "no_contact", w["user"])
    assert r.card.resolution == "no_contact"
    assert "#1 closed (no_contact) by KE5ABC" in log_texts(Session, w["event"])


def test_back_to_requested_unassigns(Session, world):
    w = world
    c = create(Session, w).card
    do(Session, svc.assign, c.id, w["sag1"], w["user"])
    r = do(Session, svc.move_status, c.id, CardStatus.REQUESTED, None, w["user"])
    assert r.card.assigned_resource_id is None
    assert [e.kind.value for e in timeline(Session, c.id)][-2:] == ["status", "unassigned"]


def test_assign_rules(Session, world, make_user):
    w = world
    c = create(Session, w).card
    do(Session, svc.assign, c.id, w["sag1"], w["user"])
    r = do(Session, svc.assign, c.id, w["sag3"], w["user"])
    assert r.card.assigned_resource_id == w["sag3"]
    assert "#1 reassigned from SAG 1 to SAG 3 by KE5ABC" in log_texts(Session, w["event"])
    # Unassign keeps the status.
    r = do(Session, svc.assign, c.id, None, w["user"])
    assert r.card.assigned_resource_id is None and r.card.status == CardStatus.ASSIGNED
    # Other event's resource, unknown resource, complete card.
    with Session() as s, s.begin():
        other = ev_svc.create_event(s, EventCreate(name="Other"))
        o = res_svc.create_resource(
            s, ResourceCreate(event_id=other.id, name="X", type="other"), None
        )
    with pytest.raises(ServiceError) as e:
        do(Session, svc.assign, c.id, o.id, w["user"])
    assert e.value.status == 422
    with pytest.raises(ServiceError) as e:
        do(Session, svc.assign, c.id, 9999, w["user"])
    assert e.value.status == 404
    do(Session, svc.move_status, c.id, CardStatus.COMPLETE, "cancelled", w["user"])
    with pytest.raises(ServiceError):
        do(Session, svc.assign, c.id, w["sag1"], w["user"])


# --- seats ------------------------------------------------------------------------------------


def seats(Session, rid):
    with Session() as s:
        out = res_svc.resource_out(s, res_svc.get_resource(s, rid))
        return out.seats_used, out.assigned_card_ids


def test_seat_math_and_over_capacity_warning(Session, world):
    w = world
    a = create(Session, w, party_size=3).card
    b = create(Session, w, party_size=2).card
    tube = create(Session, w, subtype="assist.tube", party_size=5).card

    r = do(Session, svc.assign, a.id, w["sag3"], w["user"])
    assert r.warnings == [] and seats(Session, w["sag3"]) == (3, [a.id])
    r = do(Session, svc.assign, tube.id, w["sag3"], w["user"])  # assist: no seat
    assert r.warnings == [] and seats(Session, w["sag3"]) == (3, [a.id, tube.id])
    # Over capacity is allowed, with a warning.
    r = do(Session, svc.assign, b.id, w["sag3"], w["user"])
    assert r.card.assigned_resource_id == w["sag3"]
    assert r.warnings == ["SAG 3 over capacity: 5/4 seats"]
    assert timeline(Session, b.id)[-1].data_json["warnings"] == r.warnings
    # A note doesn't change seats, so no warning repeats.
    assert do(Session, svc.add_note, b.id, "on the way", w["user"]).warnings == []
    # Raising party size re-warns; lowering it doesn't.
    r = do(Session, svc.update_card, b.id, CardUpdate(party_size=3), w["user"])
    assert r.warnings == ["SAG 3 over capacity: 6/4 seats"]
    r = do(Session, svc.update_card, b.id, CardUpdate(party_size=1), w["user"])
    assert r.warnings == [] and seats(Session, w["sag3"])[0] == 4
    # Changing a ride card to an assist frees its seats.
    do(Session, svc.update_card, a.id, CardUpdate(subtype="assist.air"), w["user"])
    assert seats(Session, w["sag3"])[0] == 1
    # Completing frees seats; moving back re-occupies them.
    do(Session, svc.move_status, b.id, CardStatus.COMPLETE, "completed", w["user"])
    assert seats(Session, w["sag3"]) == (0, [a.id, tube.id])
    do(Session, svc.move_status, b.id, CardStatus.IN_ROUTE, None, w["user"])
    assert seats(Session, w["sag3"])[0] == 1
    # Reassigning moves the seats.
    do(Session, svc.assign, b.id, w["sag1"], w["user"])
    assert seats(Session, w["sag3"])[0] == 0 and seats(Session, w["sag1"]) == (1, [b.id])


def test_out_of_service_warning_and_non_sag(Session, world):
    w = world
    with Session() as s, s.begin():
        res_svc.get_resource(s, w["sag1"]).status = "out_of_service"
    c = create(Session, w, party_size=9).card
    r = do(Session, svc.assign, c.id, w["sag1"], w["user"])
    assert r.warnings == ["SAG 1 is marked out of service", "SAG 1 over capacity: 9/4 seats"]
    # A non-SAG (no seats_total) never gets a capacity warning.
    c2 = create(Session, w, party_size=9).card
    assert do(Session, svc.assign, c2.id, w["sweep"], w["user"]).warnings == []


# --- publishing -------------------------------------------------------------------------------


def test_publishes_after_commit(Session, world, sent):
    w = world
    sent.clear()
    c = create(Session, w).card
    assert sorted(m.type for m in sent) == ["card.timeline", "card.upsert", "log.append"]
    sent.clear()
    do(Session, svc.assign, c.id, w["sag3"], w["user"])
    types = [m.type for m in sent]
    assert types.count("card.upsert") == 1
    assert types.count("card.timeline") == 2 and types.count("log.append") == 2
    assert types[-1] == "resource.upsert" and types.count("resource.upsert") == 1
    assert '"seats_used":1' in sent[-1].text
    # Reassign publishes both resources.
    sent.clear()
    do(Session, svc.assign, c.id, w["sag1"], w["user"])
    res_msgs = [m for m in sent if m.type == "resource.upsert"]
    assert sorted(m.key[2] for m in res_msgs) == sorted([w["sag1"], w["sag3"]])
    # A note publishes no resource change.
    sent.clear()
    do(Session, svc.add_note, c.id, "hello", w["user"])
    assert sorted(m.type for m in sent) == ["card.timeline", "card.upsert", "log.append"]
    # Nothing goes out on rollback or on a no-op.
    sent.clear()
    with Session() as s:
        svc.add_note(s, c.id, "never", w["user"])
        s.rollback()
    do(Session, svc.assign, c.id, w["sag1"], w["user"])
    assert sent == []


# --- fields -----------------------------------------------------------------------------------


def test_medical_flag_and_edits(Session, world):
    w = world
    c = create(Session, w, subtype="ride.medical").card
    assert c.is_medical is True
    assert "#1 MEDICAL created: ride.medical via radio by KE5ABC" in log_texts(Session, w["event"])
    r = do(Session, svc.update_card, c.id, CardUpdate(subtype="ride.other"), w["user"])
    assert r.card.is_medical is False
    r = do(Session, svc.update_card, c.id, CardUpdate(is_medical=True, bib=" 42 "), w["user"])
    assert r.card.is_medical is True and r.card.bib == "42"
    edit = timeline(Session, c.id)[-1]
    assert edit.kind.value == "edited"
    assert edit.data_json["changes"] == {"is_medical": [False, True], "bib": [None, "42"]}
    # An edit setting ride.medical always means medical.
    r = do(
        Session, svc.update_card, c.id, CardUpdate(subtype="ride.medical", is_medical=False), None
    )
    assert r.card.is_medical is True
    with pytest.raises(ServiceError):
        do(Session, svc.update_card, c.id, CardUpdate(subtype="ride.unicycle"), None)
    with pytest.raises(ServiceError):
        do(Session, svc.update_card, c.id, CardUpdate(party_size=None), None)
    with pytest.raises(ServiceError):
        create(Session, w, subtype="nope")
    # A no-change edit writes nothing.
    n = len(timeline(Session, c.id))
    do(Session, svc.update_card, c.id, CardUpdate(bib="42"), None)
    assert len(timeline(Session, c.id)) == n


def test_numbers_and_archived_event(Session, world):
    w = world
    assert [create(Session, w).card.number for _ in range(3)] == [1, 2, 3]
    do(Session, ev_svc.archive_event, w["event"])
    with pytest.raises(ServiceError, match="archived"):
        create(Session, w)


def test_actor_label_for_non_users(Session, world):
    w = world
    with Session() as s, s.begin():
        c = svc.create_card(
            s,
            CardCreate(event_id=w["event"], type="sag", subtype="ride.other", source="portal"),
            None,
            actor="portal",
            portal_submission_id="sub-1",
        ).card
    assert c.portal_submission_id == "sub-1" and c.created_by is None
    assert log_texts(Session, w["event"])[-1] == "#1 created: ride.other via portal by portal"


# --- location ---------------------------------------------------------------------------------


def loc(Session, w, card_id, **kw):
    return do(Session, svc.set_location, card_id, LocationIn(**kw), w["user"])


def test_location_route_and_mile(Session, world):
    w = world
    c = create(Session, w).card
    r = loc(Session, w, c.id, route_id=w["line"], mile=2)
    assert r.card.route_id == w["line"] and r.card.route_mile_m == pytest.approx(2 * 1609.344)
    assert r.card.lat == pytest.approx(0.0, abs=1e-6) and r.card.lon > 0.02
    assert r.candidates == []
    # Past the end clamps.
    with Session() as s:
        length = s.get(Route, w["line"]).length_m
    r = loc(Session, w, c.id, route_id=w["line"], route_mile_m=1e9)
    assert r.card.route_mile_m == pytest.approx(length)
    assert "LINE mi " in log_texts(Session, w["event"])[-1]


def test_location_point_one_candidate_fills_route(Session, world):
    w = world
    c = create(Session, w).card
    r = loc(Session, w, c.id, lat=0.0001, lon=0.05, location_text="by the church")
    assert (r.card.lat, r.card.lon) == (0.0001, 0.05)
    assert r.card.route_id == w["line"] and r.candidates == []
    assert r.card.route_mile_m == pytest.approx(5565, rel=0.01)
    assert r.card.location_text == "by the church"


def test_location_point_several_candidates_keeps_point(Session, world):
    w = world
    c = create(Session, w).card
    loc(Session, w, c.id, route_id=w["line"], mile=1)  # had a route before
    r = loc(Session, w, c.id, lat=0.5, lon=0.05)
    assert (r.card.lat, r.card.lon) == (0.5, 0.05)
    assert r.card.route_id is None and r.card.route_mile_m is None
    assert len(r.candidates) == 2 and {x.route_id for x in r.candidates} == {w["ob"]}
    assert "(2 route passes nearby)" in log_texts(Session, w["event"])[-1]
    # The UI then sends the chosen pass with the point.
    pick = max(r.candidates, key=lambda x: x.distance_m)
    r = loc(
        Session, w, c.id, lat=0.5, lon=0.05, route_id=pick.route_id, route_mile_m=pick.distance_m
    )
    assert (r.card.lat, r.card.lon) == (0.5, 0.05)
    assert r.card.route_id == w["ob"] and r.card.route_mile_m == pytest.approx(pick.distance_m)
    # No route nearby: just the point.
    r = loc(Session, w, c.id, lat=10.0, lon=10.0)
    assert r.card.route_id is None and r.candidates == []


def test_location_marker_and_clear(Session, world):
    w = world
    c = create(Session, w).card
    r = loc(Session, w, c.id, marker_id=w["marker"])
    assert (r.card.lat, r.card.lon, r.card.marker_id) == (0.0, 0.05, w["marker"])
    assert r.card.route_id == w["line"]
    assert "at Rest 1" in log_texts(Session, w["event"])[-1]
    r = loc(Session, w, c.id)
    assert r.card.lat is None and r.card.marker_id is None and r.card.route_id is None
    # Same location twice: no new entry.
    n = len(timeline(Session, c.id))
    loc(Session, w, c.id)
    assert len(timeline(Session, c.id)) == n
    assert [e.kind.value for e in timeline(Session, c.id)].count("located") == 2


@pytest.mark.parametrize(
    "kw",
    [
        {"lat": 1.0},
        {"route_id": 1},
        {"mile": 1},
        {"route_id": 1, "mile": 1, "route_mile_m": 5},
    ],
)
def test_location_validation(Session, world, kw):
    c = create(Session, world).card
    with pytest.raises(ServiceError) as e:
        loc(Session, world, c.id, **kw)
    assert e.value.status == 422


def test_location_other_event_route_and_marker(Session, world):
    w = world
    with Session() as s, s.begin():
        other = ev_svc.create_event(s, EventCreate(name="Other"))
        rid = _route(s, other.id, "X", LINE).id
        m = Marker(event_id=other.id, name="M", lat=0, lon=0)
        s.add(m)
        s.flush()
        mid = m.id
    c = create(Session, w).card
    with pytest.raises(ServiceError):
        loc(Session, w, c.id, route_id=rid, mile=1)
    with pytest.raises(ServiceError):
        loc(Session, w, c.id, marker_id=mid)


def test_create_with_location(Session, world):
    w = world
    r = create(Session, world, location=LocationIn(lat=0.5, lon=0.05))
    assert len(r.candidates) == 2 and r.card.lat == 0.5
    assert [e.kind.value for e in timeline(Session, r.card.id)] == ["created", "located"]
    assert log_texts(Session, w["event"])[-1].startswith("#1 location: 0.50000, 0.05000")


# --- API --------------------------------------------------------------------------------------


@pytest.fixture
def api(client, world):
    login(client, "KE5ABC")
    return client


def test_api_lifecycle(api, world):
    w = world
    r = api.post(
        "/api/cards",
        json={
            "type": "sag",
            "subtype": "ride.mechanical",
            "bib": "123",
            "party_size": 5,
            "location": {"route_id": w["line"], "mile": 1.5},
        },
    )
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["number"] == 1 and c["event_id"] == w["event"] and c["status"] == "requested"
    assert c["route_name"] == "LINE" and c["route_mile"] == pytest.approx(1.5)
    assert c["created_at"].endswith("Z") and c["warnings"] == [] and c["candidates"] == []

    r = api.post(f"/api/cards/{c['id']}/assign", json={"resource_id": w["sag3"]})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "assigned" and body["assigned_resource_name"] == "SAG 3"
    assert body["warnings"] == ["SAG 3 over capacity: 5/4 seats"]
    sag = api.get(f"/api/resources/{w['sag3']}").json()
    assert (sag["seats_used"], sag["assigned_card_ids"]) == (5, [c["id"]])

    assert api.post(f"/api/cards/{c['id']}/status", json={"status": "complete"}).status_code == 422
    r = api.post(f"/api/cards/{c['id']}/status", json={"status": "in_route"})
    assert r.json()["in_route_at"] is not None
    r = api.post(
        f"/api/cards/{c['id']}/status", json={"status": "complete", "resolution": "completed"}
    )
    assert r.json()["resolution"] == "completed"
    assert api.post(f"/api/cards/{c['id']}/status", json={"status": "requested"}).status_code == 409

    r = api.post(f"/api/cards/{c['id']}/notes", json={"text": "rider home safe"})
    assert r.status_code == 201
    assert api.post(f"/api/cards/{c['id']}/notes", json={"text": ""}).status_code == 422

    r = api.patch(f"/api/cards/{c['id']}", json={"description": "flat", "location": {}})
    assert r.json()["description"] == "flat" and r.json()["route_id"] is None

    tl = api.get(f"/api/cards/{c['id']}/timeline").json()
    assert [e["kind"] for e in tl] == [
        "created",
        "located",
        "assigned",
        "status",
        "status",
        "status",
        "note",
        "edited",
        "located",
    ]
    assert all(e["user_callsign"] == "KE5ABC" for e in tl)
    assert tl[6]["data"] == {"text": "rider home safe"}
    assert api.get(f"/api/cards/{c['id']}").json()["id"] == c["id"]


def test_api_list_filters_and_errors(api, world):
    w = world
    ids = [
        api.post("/api/cards", json={"type": t}).json()["id"] for t in ("sag", "supply", "traffic")
    ]
    api.post(f"/api/cards/{ids[0]}/assign", json={"resource_id": w["sag1"]})
    assert [c["id"] for c in api.get("/api/cards").json()] == ids
    assert [c["id"] for c in api.get("/api/cards?status=assigned").json()] == [ids[0]]
    got = api.get("/api/cards", params=[("type", "supply"), ("type", "traffic")]).json()
    assert [c["id"] for c in got] == ids[1:]
    assert [c["id"] for c in api.get(f"/api/cards?resource_id={w['sag1']}").json()] == [ids[0]]
    assert api.get("/api/cards?status=bogus").status_code == 422
    assert api.get("/api/cards/999").status_code == 404
    assert api.get("/api/cards/999/timeline").status_code == 404
    assert api.patch("/api/cards/999", json={}).status_code == 404
    assert api.post("/api/cards", json={"type": "sag", "subtype": "x"}).status_code == 422
    assert api.post("/api/cards", json={"type": "sag", "party_size": 0}).status_code == 422
    r = api.patch(f"/api/cards/{ids[0]}", json={"location": {"lat": 0.5, "lon": 0.05}})
    assert len(r.json()["candidates"]) == 2


def test_api_requires_login(client, world):
    assert client.get("/api/cards").status_code == 401
    assert client.post("/api/cards", json={"type": "sag"}).status_code == 401


def test_api_admin_can_manage_cards(client, world, make_user):
    make_user("OPS", role=Role.ADMIN)
    login(client, "OPS")
    assert client.post("/api/cards", json={"type": "other"}).status_code == 201


def test_status_changed_at_drives_age(Session, world):
    w = world
    c = create(Session, w).card
    r = do(Session, svc.move_status, c.id, CardStatus.ASSIGNED, None, w["user"])
    assert r.card.status_changed_at - c.created_at < timedelta(seconds=5)
    assert r.card.status_changed_at >= c.created_at


def test_concurrent_moves_decide_on_fresh_state(Session, world):
    """Operator A completes the card while B (who still sees In Route) moves it one step back.
    B must wait for A's lock and then see Complete, so its move is two steps back: rejected."""
    w = world
    c = create(Session, w).card
    do(Session, svc.move_status, c.id, CardStatus.IN_ROUTE, None, w["user"])
    outcome = {}

    def operator_b():
        try:
            do(Session, svc.move_status, c.id, CardStatus.ASSIGNED, None, w["user"])
            outcome["b"] = "applied"
        except ServiceError as e:
            outcome["b"] = str(e)

    with Session() as a:
        svc.move_status(a, c.id, CardStatus.COMPLETE, "completed", w["user"])  # holds the lock
        t = threading.Thread(target=operator_b)
        t.start()
        time.sleep(0.3)
        assert t.is_alive()  # B is waiting on A's write lock
        a.commit()
    t.join(10)
    assert "one step back" in outcome["b"]
    assert card(Session, c.id).status == CardStatus.COMPLETE


def test_subtypes_only_on_sag_cards(Session, world):
    """OPEN_QUESTIONS Q2: other card types carry no subtype; free text goes in description."""
    w = world
    for t in ("supply", "traffic", "other"):
        with pytest.raises(ServiceError, match="only to SAG") as e:
            create(Session, w, type=t, subtype="assist.tube")
        assert e.value.status == 422
    s = create(Session, w, type="supply", subtype=None, description="Rest 2 needs 40 lb ice").card
    assert s.subtype is None and s.description == "Rest 2 needs 40 lb ice"
    # A SAG card may have no subtype yet.
    assert create(Session, w, subtype=None).card.subtype is None
    # Adding a subtype to a non-SAG card is rejected.
    with pytest.raises(ServiceError):
        do(Session, svc.update_card, s.id, CardUpdate(subtype="ride.other"), None)
    # Changing type away from SAG drops the subtype (and its medical flag and seats).
    c = create(Session, w, subtype="ride.medical", party_size=2).card
    do(Session, svc.assign, c.id, w["sag1"], w["user"])
    assert seats(Session, w["sag1"])[0] == 2
    r = do(Session, svc.update_card, c.id, CardUpdate(type="other"), w["user"])
    assert (r.card.type, r.card.subtype, r.card.is_medical) == ("other", None, False)
    assert seats(Session, w["sag1"]) == (0, [c.id])
    assert timeline(Session, c.id)[-1].data_json["changes"]["subtype"] == ["ride.medical", None]
    # ...but not when the edit also sends a subtype for the new type.
    c2 = create(Session, w).card
    with pytest.raises(ServiceError):
        do(Session, svc.update_card, c2.id, CardUpdate(type="supply", subtype="assist.air"), None)
    # Switching back to SAG with a subtype in the same edit works.
    r = do(Session, svc.update_card, c.id, CardUpdate(type="sag", subtype="ride.other"), None)
    assert (r.card.type, r.card.subtype) == ("sag", "ride.other")
