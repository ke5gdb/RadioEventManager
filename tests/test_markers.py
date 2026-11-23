"""T18: markers API."""

import pytest

from rem import realtime
from rem.models import ActivityLog, Card
from rem_shared.enums import Role


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: out.append(enc))
    return out


@pytest.fixture
def event(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")
    ev = client.post("/api/events", json={"name": "E"}).json()
    client.post(f"/api/events/{ev['id']}/activate")
    return ev


def logs(Session):
    with Session() as s:  # marker rows only (the fixture's activation also writes a log row)
        rows = s.query(ActivityLog).filter(ActivityLog.text.like("Marker %"))
        return [r.text for r in rows.order_by(ActivityLog.id)]


def test_crud_log_and_publish(client, event, Session, sent):
    r = client.post(
        "/api/markers",
        json={"kind": "water", "name": " Water stop ", "lat": 33.1, "lon": -96.2, "notes": "n"},
    )
    assert r.status_code == 201, r.text
    m = r.json()
    assert (m["event_id"], m["kind"], m["name"]) == (event["id"], "water", "Water stop")
    assert m["notes"] == "n"
    assert client.get("/api/markers").json() == [m]

    # Moving only changes position; the log says "moved".
    r = client.patch(f"/api/markers/{m['id']}", json={"lat": 33.2, "lon": -96.3})
    assert r.status_code == 200 and (r.json()["lat"], r.json()["lon"]) == (33.2, -96.3)
    r = client.patch(f"/api/markers/{m['id']}", json={"name": "Water 2", "kind": "rest_stop"})
    assert r.json()["name"] == "Water 2"
    # A no-op edit writes nothing.
    before = len(logs(Session))
    client.patch(f"/api/markers/{m['id']}", json={"name": "Water 2"})
    assert len(logs(Session)) == before

    assert client.delete(f"/api/markers/{m['id']}").status_code == 204
    assert client.get("/api/markers").json() == []
    assert client.get(f"/api/markers/{m['id']}").status_code == 404

    texts = logs(Session)
    assert "added by ADMIN1" in texts[0] and "'Water stop'" in texts[0]
    assert "moved by ADMIN1" in texts[1]
    assert "edited (" in texts[2] and "by ADMIN1" in texts[2]
    assert "deleted by ADMIN1" in texts[-1]

    types = [e.type for e in sent]
    assert types.count("marker.upsert") == 2 + 1  # create, move, edit
    assert types.count("marker.delete") == 1
    assert types.count("log.append") == 4


def test_validation_and_permissions(client, event, make_user):
    bad = {"name": "x", "lat": 95, "lon": 0}
    assert client.post("/api/markers", json=bad).status_code == 422
    assert client.post("/api/markers", json={"name": "  ", "lat": 1, "lon": 1}).status_code == 422
    m = client.post("/api/markers", json={"name": "A", "lat": 1, "lon": 1}).json()
    assert client.patch(f"/api/markers/{m['id']}", json={"lat": None}).status_code == 422
    assert client.patch(f"/api/markers/{m['id']}", json={"name": " "}).status_code == 422
    assert client.patch("/api/markers/999", json={"name": "B"}).status_code == 404
    # Operators may manage markers; anonymous may not.
    make_user("OP1", role=Role.OPERATOR)
    login(client, "OP1")
    assert client.patch(f"/api/markers/{m['id']}", json={"name": "B"}).status_code == 200
    client.post("/api/auth/logout")
    assert client.get("/api/markers").status_code == 401


def test_delete_keeps_card_location(client, event, Session):
    m = client.post("/api/markers", json={"name": "A", "lat": 1.5, "lon": 2.5}).json()
    c = client.post("/api/cards", json={"type": "other", "location": {"marker_id": m["id"]}}).json()
    assert c["marker_id"] == m["id"]
    assert client.delete(f"/api/markers/{m['id']}").status_code == 204
    with Session() as s:
        card = s.get(Card, c["id"])
        assert card.marker_id is None and (card.lat, card.lon) == (1.5, 2.5)
