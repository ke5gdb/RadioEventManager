"""Per-event portal test mode: Pi setting, activity log, sync field, portal effective flag."""

from __future__ import annotations

from rem.services import events as ev_svc
from rem.services import portal_sync as svc
from rem_shared.enums import Role
from rem_shared.sync import SyncEvent
from tests.test_events import _log_rows, create, login
from tests.test_portal_test_mode import make
from tests.test_t21_portal import TOKEN, push_event, submit

BANNER = "TEST MODE: rate limits off"


def test_toggle_via_api_stores_logs_and_syncs(client, make_user, Session):
    make_user("KE5ABC", role=Role.ADMIN)
    login(client, "KE5ABC")
    ev = create(client)
    assert ev["settings"]["portal_test_mode"] is False
    r = client.patch(f"/api/events/{ev['id']}", json={"settings": {"portal_test_mode": True}})
    assert r.status_code == 200 and r.json()["settings"]["portal_test_mode"] is True
    # an unrelated edit does not log again
    client.patch(f"/api/events/{ev['id']}", json={"name": "Renamed"})
    assert [t for _, t, _ in _log_rows(Session, ev["id"])] == ["Portal test mode on by KE5ABC"]
    with Session() as s, s.begin():
        ev_svc.activate_event(s, ev["id"])
    with Session() as s:
        assert svc.build_sync_event(s).test_mode is True
    client.patch(f"/api/events/{ev['id']}", json={"settings": {"portal_test_mode": False}})
    assert _log_rows(Session, ev["id"])[-1][1] == "Portal test mode off by KE5ABC"
    with Session() as s:
        assert svc.build_sync_event(s).test_mode is False


def test_old_sync_event_payload_validates():
    ev = SyncEvent.model_validate(
        {"event_id": 1, "name": "x", "status": "active", "portal_token": "abcdefgh12"}
    )
    assert ev.test_mode is False


def test_event_flag_skips_limit_and_shows_banner(tmp_path):
    with make(tmp_path) as pc:
        push_event(pc, test_mode=True)
        for i in range(6):
            assert submit(pc, ip="10.0.0.9", bib=f"B{i}").status_code == 201
        assert BANNER in pc.get(f"/e/{TOKEN}").text
        assert BANNER in pc.get("/s/anything").text
        assert pc.get(f"/api/portal/{TOKEN}").json()["test_mode"] is True
        push_event(pc, test_mode=False)
        assert pc.get(f"/api/portal/{TOKEN}").json()["test_mode"] is False
        assert BANNER not in pc.get(f"/e/{TOKEN}").text
        for i in range(3):
            assert submit(pc, ip="10.0.0.9", bib=f"X{i}").status_code == 201
        assert submit(pc, ip="10.0.0.9", bib="X9").status_code == 429


def test_both_off_limit_applies(tmp_path):
    with make(tmp_path) as pc:
        push_event(pc)
        for i in range(3):
            assert submit(pc, ip="10.0.0.8", bib=f"B{i}").status_code == 201
        assert submit(pc, ip="10.0.0.8", bib="B9").status_code == 429
