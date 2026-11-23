"""T25: activity log helper, manual entries, filters and exports."""

import csv
import io
import json

import pytest

from rem import realtime
from rem.models import ActivityLog
from rem.schemas import EventCreate
from rem.services import events as ev_svc
from rem.services import log as log_svc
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
    ev = client.post("/api/events", json={"name": "Ride <1>", "timezone": "UTC"}).json()
    client.post(f"/api/events/{ev['id']}/activate")
    return ev


def appended_ids(sent):
    return [json.loads(m.text)["data"]["id"] for m in sent if m.type == "log.append"]


def test_helper_publishes_once_after_commit(Session, sent):
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E"))
    sent.clear()
    with Session() as s:
        log_svc.add_log(s, ev.id, "rolled back")
        assert sent == []
        s.rollback()
    assert sent == []
    with Session() as s, s.begin():
        row = log_svc.add_log(s, ev.id, "kept", auto=False)
        assert sent == []
    assert appended_ids(sent) == [row.id]
    msg = json.loads(sent[0].text)["data"]
    assert (msg["text"], msg["auto"]) == ("kept", False)


def test_every_log_row_has_exactly_one_append(client, event, Session, sent):
    with Session() as s:  # rows from the fixture (e.g. "Event activated") predate sent.clear()
        before = {r.id for r in s.query(ActivityLog)}
    sent.clear()
    r = client.post("/api/resources", json={"name": "SAG 1", "type": "sag", "seats_total": 3})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert (
        client.post(
            f"/api/resources/{rid}/trackers", json={"source_kind": "aprs", "identifier": "W1AW-1"}
        ).status_code
        == 201
    )
    assert client.patch(f"/api/resources/{rid}", json={"name": "SAG One"}).status_code == 200
    m = client.post("/api/markers", json={"kind": "water", "name": "W", "lat": 1, "lon": 2})
    assert m.status_code == 201
    c = client.post(
        "/api/cards", json={"type": "sag", "subtype": "ride.mechanical", "description": "x"}
    )
    assert c.status_code == 201, c.text
    cid = c.json()["id"]
    assert client.post(f"/api/cards/{cid}/assign", json={"resource_id": rid}).status_code == 200
    assert client.post(f"/api/cards/{cid}/notes", json={"text": "hi"}).status_code == 201
    assert client.post("/api/log", json={"text": "manual"}).status_code == 201
    assert client.delete(f"/api/markers/{m.json()['id']}").status_code == 204

    with Session() as s:
        db_ids = [r.id for r in s.query(ActivityLog).order_by(ActivityLog.id) if r.id not in before]
    assert len(db_ids) >= 8
    assert sorted(appended_ids(sent)) == db_ids  # exactly one each, none extra


def test_manual_entry_and_filters(client, event, make_user):
    rid = client.post("/api/resources", json={"name": "S", "type": "sweep"}).json()["id"]
    cid = client.post("/api/cards", json={"type": "other", "description": "d"}).json()["id"]
    r = client.post("/api/log", json={"text": "  net opened  "})
    assert r.status_code == 201
    body = r.json()
    assert (body["text"], body["auto"], body["user_callsign"]) == ("net opened", False, "ADMIN1")
    assert client.post("/api/log", json={"text": "   "}).status_code == 422
    assert client.post("/api/log", json={"text": "x", "card_id": 9999}).status_code == 404
    assert client.post("/api/log", json={"text": "x", "resource_id": 9999}).status_code == 404
    client.post("/api/log", json={"text": "about card", "card_id": cid})
    client.post("/api/log", json={"text": "about res", "resource_id": rid})

    allrows = client.get("/api/log").json()
    assert [r["at"] for r in allrows] == sorted(r["at"] for r in allrows)
    by_card = client.get(f"/api/log?card_id={cid}").json()
    assert by_card and all(r["card_id"] == cid for r in by_card)
    assert "about card" in [r["text"] for r in by_card]
    by_res = client.get(f"/api/log?resource_id={rid}").json()
    assert by_res and all(r["resource_id"] == rid for r in by_res)
    uid = body["user_id"]
    assert client.get(f"/api/log?user_id={uid}").json()
    assert client.get("/api/log?user_id=424242").json() == []
    assert not any(r["auto"] for r in client.get("/api/log?user_id=424242").json())


def test_exports(client, event):
    eid = event["id"]
    client.post("/api/resources", json={"name": "SAG 1", "type": "sag", "seats_total": 2})
    client.post(
        "/api/cards",
        json={
            "type": "sag",
            "subtype": "ride.mechanical",
            "bib": "=cmd()",
            "description": "flat, tire",
        },
    )
    client.post("/api/log", json={"text": "<script>alert(1)</script>"})

    r = client.get(f"/api/events/{eid}/export/log.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][:3] == ["time_utc", "time_local", "operator"]
    assert any(row[-1] == "<script>alert(1)</script>" and row[5] == "manual" for row in rows[1:])

    r = client.get(f"/api/events/{eid}/export/cards.csv")
    assert r.status_code == 200
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 1
    assert rows[0]["description"] == "flat, tire"
    assert rows[0]["bib"] == "'=cmd()"  # formula injection defused
    assert rows[0]["created_at"].endswith("Z")

    r = client.get(f"/api/events/{eid}/export/log.html")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "Ride &lt;1&gt;" in r.text and "ADMIN1" in r.text
    assert "Operational period" in r.text
    assert "<script>alert" not in r.text and "&lt;script&gt;" in r.text

    assert client.get("/api/events/9999/export/log.csv").status_code == 404


def test_exports_require_login(client):
    assert client.get("/api/events/1/export/log.csv").status_code == 401
    assert client.get("/api/log").status_code == 401


def test_log_page(client):
    assert client.get("/log").status_code == 200
