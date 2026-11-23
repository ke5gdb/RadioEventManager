import pytest

from rem import realtime
from rem.services import events as svc
from rem_shared.enums import Role


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


def as_admin(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")


def create(client, name="Turkey Roll", **kw):
    r = client.post("/api/events", json={"name": name, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def test_create_defaults_and_token(client, make_user):
    as_admin(client, make_user)
    ev = create(client, date="2026-11-22")
    assert ev["status"] == "draft"
    assert ev["units"] == "mi" and ev["timezone"] == "UTC"
    assert ev["settings"] == {
        "stale_tracker_min": 10,
        "aging_requested_min": 10,
        "aging_assigned_min": 30,
        "portal_test_mode": False,
    }
    assert len(ev["portal_token"]) >= 16
    assert create(client, "Other")["portal_token"] != ev["portal_token"]


def test_settings_partial_update_and_validation(client, make_user):
    as_admin(client, make_user)
    ev = create(client, settings={"aging_assigned_min": 45})
    assert ev["settings"]["aging_assigned_min"] == 45
    r = client.patch(f"/api/events/{ev['id']}", json={"settings": {"stale_tracker_min": 5}})
    s = r.json()["settings"]
    assert s["stale_tracker_min"] == 5 and s["aging_assigned_min"] == 45
    url = f"/api/events/{ev['id']}"
    assert client.patch(url, json={"settings": {"stale_tracker_min": 0}}).status_code == 422
    assert client.patch(url, json={"timezone": "Mars/Base"}).status_code == 422
    r = client.patch(url, json={"timezone": "America/Chicago", "units": "km"})
    assert r.json()["timezone"] == "America/Chicago" and r.json()["units"] == "km"


def test_activate_is_exclusive_and_archives_nothing(client, make_user):
    as_admin(client, make_user)
    a, b = create(client, "A"), create(client, "B")
    assert client.get("/api/events/active").status_code == 404
    assert client.post(f"/api/events/{a['id']}/activate").json()["status"] == "active"
    assert client.get("/api/events/active").json()["id"] == a["id"]
    assert client.post(f"/api/events/{b['id']}/activate").status_code == 200
    statuses = {e["id"]: e["status"] for e in client.get("/api/events").json()}
    assert statuses == {a["id"]: "draft", b["id"]: "active"}
    assert client.get("/api/events/active").json()["id"] == b["id"]


def test_archive(client, make_user):
    as_admin(client, make_user)
    a = create(client)
    client.post(f"/api/events/{a['id']}/activate")
    client.patch(f"/api/events/{a['id']}", json={"portal_open": True})
    r = client.post(f"/api/events/{a['id']}/archive")
    assert r.json()["status"] == "archived" and r.json()["portal_open"] is False
    assert client.get("/api/events/active").status_code == 404
    assert client.post(f"/api/events/{a['id']}/activate").status_code == 409


def test_regenerate_token(client, make_user):
    as_admin(client, make_user)
    ev = create(client)
    r = client.post(f"/api/events/{ev['id']}/portal-token/regenerate")
    assert r.status_code == 200
    assert r.json()["portal_token"] != ev["portal_token"]
    assert len(r.json()["portal_token"]) >= 16


def test_delete_rules(client, make_user):
    as_admin(client, make_user)
    ev = create(client)
    client.post(f"/api/events/{ev['id']}/activate")
    assert client.delete(f"/api/events/{ev['id']}").status_code == 409
    other = create(client, "B")
    assert client.delete(f"/api/events/{other['id']}").status_code == 204
    assert client.get(f"/api/events/{other['id']}").status_code == 404


def test_roles(client, make_user):
    make_user("OP1", role=Role.OPERATOR)
    assert client.get("/api/events").status_code == 401
    login(client, "OP1")
    assert client.get("/api/events").status_code == 200  # operators can read
    assert client.get("/api/events/active").status_code == 404
    assert client.post("/api/events", json={"name": "x"}).status_code == 403
    assert client.post("/api/events/1/activate").status_code == 403
    assert client.patch("/api/events/1", json={"name": "x"}).status_code == 403


def test_activation_updates_realtime_active_event(client, make_user):
    as_admin(client, make_user)
    ev = create(client)
    client.post(f"/api/events/{ev['id']}/activate")
    assert realtime.bus.active_event_id == ev["id"]
    client.post(f"/api/events/{ev['id']}/archive")
    assert realtime.bus.active_event_id is None


def test_event_updated_published_after_commit(Session, monkeypatch):
    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    from rem.schemas import EventCreate

    with Session() as s:
        ev = svc.create_event(s, EventCreate(name="Rollback"))
        s.rollback()
    assert sent == []
    with Session() as s, s.begin():
        ev = svc.create_event(s, EventCreate(name="Kept"))
        svc.activate_event(s, ev.id)
    # One message from create and one from activate; the rolled-back create sent nothing.
    # (Activation also writes an activity-log row, published as log.append.)
    assert [m.type for m in sent if m.type == "event.updated"] == ["event.updated"] * 2
    assert '"status":"active"' in sent[-1].text


def _log_rows(Session, event_id):
    from rem.models import ActivityLog

    with Session() as s:
        return [
            (r.id, r.text, r.user_id)
            for r in s.query(ActivityLog).filter_by(event_id=event_id).order_by(ActivityLog.id)
        ]


def _appends(sent):
    import json

    return [json.loads(m.text)["data"] for m in sent if m.type == "log.append"]


@pytest.mark.parametrize("action,word", [("activate", "activated"), ("archive", "archived")])
def test_activate_and_archive_write_one_log_row(
    client, make_user, Session, monkeypatch, action, word
):
    admin_id = make_user("KE5ABC", role=Role.ADMIN)
    login(client, "KE5ABC")
    ev = create(client)
    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    assert client.post(f"/api/events/{ev['id']}/{action}").status_code == 200
    rows = _log_rows(Session, ev["id"])
    assert len(rows) == 1
    row_id, text, user_id = rows[0]
    assert text == f"Event {word} by KE5ABC"
    assert user_id == admin_id
    appends = _appends(sent)
    assert [a["id"] for a in appends] == [row_id]
    assert appends[0]["user_callsign"] == "KE5ABC" and appends[0]["auto"] is True


@pytest.mark.parametrize("fn", [svc.activate_event, svc.archive_event])
def test_event_log_append_only_after_commit(Session, monkeypatch, fn):
    from rem.schemas import EventCreate

    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    with Session() as s, s.begin():
        ev = svc.create_event(s, EventCreate(name="E"))
    with Session() as s:
        fn(s, ev.id)
        assert _appends(sent) == []
        s.rollback()
    assert _appends(sent) == [] and _log_rows(Session, ev.id) == []
    with Session() as s, s.begin():
        fn(s, ev.id)
        assert _appends(sent) == []
    rows = _log_rows(Session, ev.id)
    assert len(rows) == 1 and rows[0][2] is None  # no acting user -> no attribution
    assert rows[0][1] in ("Event activated", "Event archived")
    assert [a["id"] for a in _appends(sent)] == [rows[0][0]]


def test_activate_without_previous_active_writes_no_deactivate_row(client, make_user, Session):
    from rem.models import ActivityLog

    as_admin(client, make_user)
    a, b = create(client, "A"), create(client, "B")
    client.post(f"/api/events/{a['id']}/activate")
    with Session() as s:
        texts = [r.text for r in s.query(ActivityLog)]
    assert texts == ["Event activated by ADMIN1"]
    assert _log_rows(Session, b["id"]) == []


def test_activating_b_deactivates_a_with_log_rows(client, make_user, Session, monkeypatch):
    admin_id = make_user("KE5ABC", role=Role.ADMIN)
    login(client, "KE5ABC")
    a, b = create(client, "A"), create(client, "B")
    client.post(f"/api/events/{a['id']}/activate")
    a_before = _log_rows(Session, a["id"])
    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    assert client.post(f"/api/events/{b['id']}/activate").status_code == 200
    a_new = [r for r in _log_rows(Session, a["id"]) if r not in a_before]
    b_rows = _log_rows(Session, b["id"])
    assert [(t, u) for _, t, u in a_new] == [("Event deactivated by KE5ABC", admin_id)]
    assert [(t, u) for _, t, u in b_rows] == [("Event activated by KE5ABC", admin_id)]
    appends = _appends(sent)
    assert sorted(x["id"] for x in appends) == sorted([a_new[0][0], b_rows[0][0]])
    assert {x["event_id"] for x in appends} == {a["id"], b["id"]}


def test_deactivate_log_append_only_after_commit(Session, monkeypatch):
    from rem.schemas import EventCreate

    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    with Session() as s, s.begin():
        a = svc.create_event(s, EventCreate(name="A"))
        b = svc.create_event(s, EventCreate(name="B"))
        svc.activate_event(s, a.id)
    a_before = _log_rows(Session, a.id)
    sent.clear()
    with Session() as s:
        svc.activate_event(s, b.id)
        assert _appends(sent) == []
        s.rollback()
    assert _appends(sent) == []
    assert _log_rows(Session, a.id) == a_before and _log_rows(Session, b.id) == []
    with Session() as s, s.begin():
        svc.activate_event(s, b.id)
        assert _appends(sent) == []
    a_new = [r for r in _log_rows(Session, a.id) if r not in a_before]
    b_rows = _log_rows(Session, b.id)
    assert [t for _, t, _ in a_new] == ["Event deactivated"]
    assert [t for _, t, _ in b_rows] == ["Event activated"]
    assert sorted(x["id"] for x in _appends(sent)) == sorted([a_new[0][0], b_rows[0][0]])
