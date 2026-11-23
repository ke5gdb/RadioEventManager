import pytest

from rem import realtime
from rem.models import Card, Tracker
from rem.services import cards as card_svc
from rem_shared.enums import CardStatus, CardType, Role


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def op(client, make_user):
    make_user("OP1", role=Role.OPERATOR)
    login(client, "OP1")


@pytest.fixture
def event(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")
    ev = client.post("/api/events", json={"name": "E"}).json()
    client.post(f"/api/events/{ev['id']}/activate")
    return ev


def sag(client, name="SAG 1", seats=4, **kw):
    r = client.post(
        "/api/resources", json={"name": name, "type": "sag", "seats_total": seats, **kw}
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_create_defaults_to_active_event_and_seat_rules(client, event):
    r = sag(client)
    assert r["event_id"] == event["id"]
    assert (r["seats_total"], r["seats_used"], r["assigned_card_ids"]) == (4, 0, [])
    assert r["status"] == "available" and r["driver_token"] is None
    # SAG needs seats_total; other types don't.
    assert client.post("/api/resources", json={"name": "X", "type": "sag"}).status_code == 422
    rs = client.post("/api/resources", json={"name": "Net", "type": "net_control"})
    assert rs.status_code == 201 and rs.json()["seats_total"] is None
    # Changing a non-SAG to SAG without seats fails; clearing a SAG's seats fails.
    assert (
        client.patch(f"/api/resources/{rs.json()['id']}", json={"type": "sag"}).status_code == 422
    )
    assert client.patch(f"/api/resources/{r['id']}", json={"seats_total": None}).status_code == 422
    ok = client.patch(f"/api/resources/{rs.json()['id']}", json={"type": "sag", "seats_total": 2})
    assert ok.status_code == 200 and ok.json()["seats_total"] == 2


def test_no_active_event(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")
    assert client.get("/api/resources").status_code == 404
    assert client.post("/api/resources", json={"name": "A", "type": "other"}).status_code == 404


def test_crud_and_event_scoping(client, event):
    a = sag(client, "A")
    other = client.post("/api/events", json={"name": "Other"}).json()
    b = client.post(
        "/api/resources", json={"event_id": other["id"], "name": "B", "type": "other"}
    ).json()
    assert [r["id"] for r in client.get("/api/resources").json()] == [a["id"]]
    assert [r["id"] for r in client.get(f"/api/resources?event_id={other['id']}").json()] == [
        b["id"]
    ]
    r = client.patch(
        f"/api/resources/{a['id']}", json={"label": "Van", "phone": "555-1", "status": "busy"}
    )
    assert (r.json()["label"], r.json()["status"]) == ("Van", "busy")
    r = client.patch(f"/api/resources/{a['id']}", json={"label": None})
    assert r.json()["label"] is None and r.json()["phone"] == "555-1"
    assert client.get(f"/api/resources/{a['id']}").status_code == 200
    assert client.delete(f"/api/resources/{a['id']}").status_code == 204
    assert client.get(f"/api/resources/{a['id']}").status_code == 404


def test_requires_login(client):
    assert client.get("/api/resources").status_code == 401
    assert client.get("/api/trackers").status_code == 401


def test_operators_can_manage(client, event, make_user):
    client.post("/api/auth/logout")
    make_user("OP2", role=Role.OPERATOR)
    login(client, "OP2")
    r = sag(client)
    assert client.post(f"/api/resources/{r['id']}/driver-link").status_code == 200


def test_driver_link_regenerate_and_revoke(client, event):
    r = sag(client)
    t1 = client.post(f"/api/resources/{r['id']}/driver-link").json()["driver_token"]
    assert t1 and len(t1) >= 16
    t2 = client.post(f"/api/resources/{r['id']}/driver-link").json()["driver_token"]
    assert t2 and t2 != t1
    gone = client.delete(f"/api/resources/{r['id']}/driver-link")
    assert gone.status_code == 200 and gone.json()["driver_token"] is None
    assert client.get(f"/api/resources/{r['id']}").json()["driver_token"] is None


def _add_card(Session, event_id, resource_id, *, subtype, party_size=1, status=CardStatus.ASSIGNED):
    with Session() as s, s.begin():
        s.add(
            Card(
                event_id=event_id,
                number=card_svc.allocate_card_number(s, event_id),
                type=CardType.SAG,
                subtype=subtype,
                status=status,
                party_size=party_size,
                assigned_resource_id=resource_id,
            )
        )


def test_seats_used_counts_only_open_ride_cards(client, event, Session):
    r = sag(client, seats=6)
    _add_card(Session, event["id"], r["id"], subtype="ride.mechanical", party_size=2)
    _add_card(Session, event["id"], r["id"], subtype="ride.medical", status=CardStatus.IN_ROUTE)
    _add_card(Session, event["id"], r["id"], subtype="assist.tube", party_size=3)  # no seat
    _add_card(Session, event["id"], r["id"], subtype="ride.other", status=CardStatus.COMPLETE)
    _add_card(Session, event["id"], r["id"], subtype="ride.other", status=CardStatus.REQUESTED)
    out = client.get(f"/api/resources/{r['id']}").json()
    assert out["seats_used"] == 3
    assert len(out["assigned_card_ids"]) == 3
    # Over capacity is allowed; it just reports the numbers.
    _add_card(Session, event["id"], r["id"], subtype="ride.other", party_size=9)
    assert client.get("/api/resources").json()[0]["seats_used"] == 12
    # Can't delete a resource that still has open cards.
    assert client.delete(f"/api/resources/{r['id']}").status_code == 409


def test_trackers_add_uppercase_and_list(client, event):
    r = sag(client)
    t = client.post(
        f"/api/resources/{r['id']}/trackers",
        json={"source_kind": "aprs", "identifier": " w1xyz-3 "},
    )
    assert t.status_code == 201, t.text
    assert t.json()["identifier"] == "W1XYZ-3" and t.json()["resource_id"] == r["id"]
    again = client.post(
        f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "W1XYZ-3"}
    )
    assert again.json()["id"] == t.json()["id"]
    assert [x["id"] for x in client.get(f"/api/resources/{r['id']}/trackers").json()] == [
        t.json()["id"]
    ]
    assert (
        client.post(
            f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "  "}
        ).status_code
        == 422
    )


def test_identifier_belongs_to_one_resource(client, event):
    a, b = sag(client, "A"), sag(client, "B")
    body = {"source_kind": "aprs", "identifier": "N0CALL-9"}
    t = client.post(f"/api/resources/{a['id']}/trackers", json=body).json()
    assert client.post(f"/api/resources/{b['id']}/trackers", json=body).status_code == 409
    # Same identifier under a different source kind is a different tracker.
    other_kind = client.post(
        f"/api/resources/{b['id']}/trackers", json={**body, "source_kind": "http"}
    )
    assert other_kind.status_code == 201
    # Reassign, then unassign.
    r = client.patch(f"/api/trackers/{t['id']}", json={"resource_id": b["id"]})
    assert r.json()["resource_id"] == b["id"]
    r = client.patch(f"/api/trackers/{t['id']}", json={"resource_id": None})
    assert r.json()["resource_id"] is None
    assert client.patch(f"/api/trackers/{t['id']}", json={"resource_id": 999}).status_code == 404
    assert client.patch("/api/trackers/999", json={"resource_id": None}).status_code == 404


def test_cannot_reassign_across_events(client, event):
    a = sag(client)
    other = client.post("/api/events", json={"name": "Other"}).json()
    b = client.post(
        "/api/resources", json={"event_id": other["id"], "name": "B", "type": "other"}
    ).json()
    t = client.post(
        f"/api/resources/{a['id']}/trackers", json={"source_kind": "aprs", "identifier": "A-1"}
    ).json()
    r = client.patch(f"/api/trackers/{t['id']}", json={"resource_id": b["id"]})
    assert r.status_code == 422


def test_unassigned_filter_adopts_heard_tracker(client, event, Session):
    # Simulate T09's dispatcher auto-creating a tracker for an unknown identifier.
    with Session() as s, s.begin():
        s.add(Tracker(event_id=event["id"], source_kind="aprs", identifier="HEARD-1"))
    r = sag(client)
    t = client.post(
        f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "heard-1"}
    )
    assert t.status_code == 201
    mapped = client.post(
        f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "MAPPED"}
    ).json()
    with Session() as s, s.begin():
        s.add(Tracker(event_id=event["id"], source_kind="aprs", identifier="STRAY-2"))
    un = client.get("/api/trackers?unassigned=true").json()
    assert [x["identifier"] for x in un] == ["STRAY-2"]
    assert len(client.get("/api/trackers").json()) == 3
    assert mapped["resource_id"] == r["id"]
    assert [x["identifier"] for x in client.get("/api/trackers?unassigned=false").json()] == [
        "HEARD-1",
        "MAPPED",
    ]


def test_deleting_resource_unassigns_its_trackers(client, event):
    r = sag(client)
    client.post(
        f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "GONE-1"}
    )
    assert client.delete(f"/api/resources/{r['id']}").status_code == 204
    un = client.get("/api/trackers?unassigned=true").json()
    assert [x["identifier"] for x in un] == ["GONE-1"]


def test_messages_published_after_commit(Session, monkeypatch):
    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    from rem.schemas import EventCreate, ResourceCreate, TrackerCreate
    from rem.services import events as ev_svc
    from rem.services import resources as svc

    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E"))
        sent.clear()
        res = svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="S", type="sag", seats_total=2), None
        )
        svc.add_tracker(s, res.id, TrackerCreate(source_kind="aprs", identifier="x-1"), None)
        svc.set_driver_token(s, res.id, None)
    skip = ("event.", "log.")  # log.append is covered in test_log_export.py
    assert [m.type for m in sent if not m.type.startswith(skip)] == [
        "resource.upsert",
        "tracker.upsert",
        "resource.upsert",
    ]

    sent.clear()
    with Session() as s:
        svc.create_resource(s, ResourceCreate(event_id=ev.id, name="T", type="other"), None)
        s.rollback()
    assert sent == []


def test_recent_positions_for_breadcrumbs(client, event, Session):
    from datetime import timedelta

    from rem.db import utcnow
    from rem.models import Position

    r = sag(client)
    t = client.post(
        f"/api/resources/{r['id']}/trackers", json={"source_kind": "aprs", "identifier": "W1AW-1"}
    ).json()
    now = utcnow()
    with Session() as s, s.begin():
        for i, mins in enumerate((90, 20, 5)):
            s.add(
                Position(
                    event_id=event["id"],
                    tracker_id=t["id"],
                    resource_id=r["id"],
                    lat=30 + i,
                    lon=-97,
                    reported_at=now - timedelta(minutes=mins),
                )
            )
    got = client.get(f"/api/resources/{r['id']}/positions").json()
    assert [p["lat"] for p in got] == [31, 32]  # last 30 min, oldest first
    wide = client.get(f"/api/resources/{r['id']}/positions?minutes=120").json()
    assert [p["lat"] for p in wide] == [30, 31, 32]
    assert client.get("/api/resources/999/positions").status_code == 404
