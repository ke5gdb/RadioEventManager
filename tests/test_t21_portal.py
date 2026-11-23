"""T21: field relay app (portal/) - SAG request portal + Pi sync endpoints (VPS side)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from portal.app import create_app
from portal.config import Settings
from portal.db import init_db, make_engine
from portal.schemas import PortalRequestIn, SagPosition
from portal.services import mirror, requests
from portal.services import sync as sync_svc
from rem_shared.sync import StatusBatch, SyncEvent

SECRET = "test-sync-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
TOKEN = "portal-token-abc123"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'portal.db'}",
        SYNC_SECRET=SECRET,
        PURGE_INTERVAL_S=3600,
        TRUST_PROXY_HEADERS=True,  # tests vary the client IP with X-Forwarded-For
    )


@pytest.fixture
def pc(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def event_body(**kw) -> dict:
    body = {
        "event_id": 7,
        "name": "Turkey Roll",
        "status": "active",
        "portal_token": TOKEN,
        "portal_open": True,
        "net_control_phone": "555-867-5309",
        "timezone": "America/Chicago",
        "units": "mi",
        "routes": [
            {
                "id": 1,
                "name": "ROUTE 44",
                "color": "#c00",
                "geometry": [[39.0, -94.0], [39.1, -94.1]],
            },
            {"id": 2, "name": "32", "color": "#00c", "geometry": []},
        ],
    }
    body.update(kw)
    return body


def push_event(pc, **kw):
    r = pc.put("/sync/event", json=event_body(**kw), headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def req(**kw) -> dict:
    body = {
        "bib": "123",
        "callback_phone": "(555) 123-4567",
        "subtype": "ride.mechanical",
        "party_size": 2,
        "lat": 39.05,
        "lon": -94.05,
        "accuracy_m": 12,
        "description": "chain snapped",
        "route_id": 1,
    }
    body.update(kw)
    return body


def submit(pc, ip="10.0.0.1", **kw):
    return pc.post(f"/api/portal/{TOKEN}/requests", json=req(**kw), headers={"X-Forwarded-For": ip})


def feed(pc, after=0, wait=0):
    r = pc.get(f"/sync/submissions?after={after}&wait={wait}", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def status_update(sub_id: str, status: str, changed_at: datetime, **kw) -> dict:
    upd = {"submission_id": sub_id, "status": status, "changed_at": changed_at.isoformat()}
    upd.update(kw)
    return upd


# --- pages & closed portal ---------------------------------------------------------------------


def test_health_and_shared_static(pc):
    assert pc.get("/api/health").json()["ok"] is True
    assert pc.get("/shared/vendor/leaflet-1.9.4.js").status_code == 200
    assert pc.get("/shared/js/maplayers.js").status_code == 200
    for path in (
        "/static/js/request.js",
        "/static/js/status.js",
        "/static/js/common.js",
        "/static/css/portal.css",
    ):
        assert pc.get(path).status_code == 200, path


def test_unknown_token_shows_closed_page(pc):
    r = pc.get("/e/nope-not-a-token")
    assert r.status_code == 200
    assert "not open" in r.text
    push_event(pc)
    r = pc.get("/e/nope-not-a-token")
    assert "not open" in r.text and "555-867-5309" in r.text  # current event's net control phone


def test_open_portal_serves_form_with_tile_meta(pc):
    push_event(pc)
    r = pc.get(f"/e/{TOKEN}")
    assert r.status_code == 200
    assert 'id="pt-form"' in r.text
    assert "tile.openstreetmap.org" in r.text and "{{TILE_URL}}" not in r.text
    info = pc.get(f"/api/portal/{TOKEN}").json()
    assert info["open"] is True
    assert [r["name"] for r in info["routes"]] == ["ROUTE 44", "32"]
    values = [o["value"] for g in info["choices"] for o in g["options"]]
    assert "ride.medical" in values and "assist.tube" in values


@pytest.mark.parametrize(
    "kw",
    [{"portal_open": False}, {"status": "draft"}, {"status": "archived"}],
)
def test_closed_portal_rejects(pc, kw):
    push_event(pc, **kw)
    page = pc.get(f"/e/{TOKEN}")
    assert "not open" in page.text
    assert pc.get(f"/api/portal/{TOKEN}").json()["open"] is False
    r = submit(pc)
    assert r.status_code == 403
    assert "555-867-5309" in r.json()["detail"]


def test_other_event_activated_closes_old_token(pc):
    push_event(pc)
    push_event(pc, event_id=8, portal_token="second-event-token", name="Other ride")
    assert submit(pc).status_code == 403
    r = pc.post("/api/portal/second-event-token/requests", json=req())
    assert r.status_code == 201


def test_validation(pc):
    push_event(pc)
    assert submit(pc, bib="").status_code == 422
    assert submit(pc, callback_phone="12").status_code == 422
    assert submit(pc, callback_phone="call me maybe").status_code == 422
    assert submit(pc, subtype="ride.unicorn").status_code == 422
    # No pin and no description -> needs a location.
    assert submit(pc, lat=None, lon=None, location_text="  ").status_code == 422
    # Text-only location is fine (geolocation denied).
    r = submit(pc, lat=None, lon=None, location_text="Main & 5th")
    assert r.status_code == 201


def test_assist_request_forces_party_size_one():
    data = PortalRequestIn(**req(subtype="assist.tube", party_size=4))
    assert data.party_size == 1
    assert PortalRequestIn(**req(bib="  ab 12 ")).bib == "AB 12"


# --- submission, feed, status page ----------------------------------------------------------------


def test_submit_feed_ack_and_status(pc):
    push_event(pc)
    r = submit(pc)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["deduped"] is False and out["status_url"] == f"/s/{out['status_token']}"
    assert pc.get(out["status_url"]).status_code == 200

    batch = feed(pc)
    assert batch["cursor"] == 1 and len(batch["items"]) == 1
    item = batch["items"][0]
    assert item["kind"] == "submission"
    sub = item["submission"]
    assert sub["bib"] == "123" and sub["subtype"] == "ride.mechanical" and sub["party_size"] == 2
    assert sub["route_id"] == 1 and sub["route_name"] == "ROUTE 44"
    assert sub["status_token"] == out["status_token"] and sub["event_id"] == 7
    assert feed(pc, after=batch["cursor"])["items"] == []

    st = pc.get(f"/api/portal/status/{out['status_token']}").json()
    assert st["stage"] == "received" and st["card_number"] is None
    assert st["requester"] is None and st["sag"] is None
    assert st["net_control_phone"] == "555-867-5309"
    assert "callback_phone" not in st

    ack = {
        "acks": [
            {
                "submission_id": sub["submission_id"],
                "card_id": 41,
                "card_number": 14,
                "status_token": sub["status_token"],
            }
        ]
    }
    r = pc.post("/sync/ack", json=ack, headers=AUTH)
    assert r.json() == {"acked": [sub["submission_id"]], "unknown": [], "mismatched": []}
    # Idempotent replay.
    assert pc.post("/sync/ack", json=ack, headers=AUTH).json()["acked"] == [sub["submission_id"]]
    st = pc.get(f"/api/portal/status/{out['status_token']}").json()
    assert st["card_number"] == 14


def test_ack_unknown_and_mismatched(pc):
    push_event(pc)
    submit(pc)
    sub = feed(pc)["items"][0]["submission"]
    sid = sub["submission_id"]
    body = {
        "acks": [
            {"submission_id": "does-not-exist", "card_id": 1},
            {"submission_id": sid, "card_id": 5},
        ]
    }
    res = pc.post("/sync/ack", json=body, headers=AUTH).json()
    assert res["unknown"] == ["does-not-exist"] and res["acked"] == [sid]
    # A different card id for the same submission is reported, not applied.
    res = pc.post(
        "/sync/ack", json={"acks": [{"submission_id": sid, "card_id": 6}]}, headers=AUTH
    ).json()
    assert res["mismatched"] == [sid]
    res = pc.post(
        "/sync/ack",
        json={"acks": [{"submission_id": sid, "card_id": 5, "status_token": "wrong"}]},
        headers=AUTH,
    ).json()
    assert res["mismatched"] == [sid]


def test_status_page_stages_and_sag_map(pc, monkeypatch):
    push_event(pc)
    token = submit(pc).json()["status_token"]
    sid = feed(pc)["items"][0]["submission"]["submission_id"]
    t0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    calls = []

    def fake_sag(session, event_id, resource_id):
        calls.append((event_id, resource_id))
        return SagPosition(lat=39.06, lon=-94.06, last_seen_at=t0)

    monkeypatch.setattr(mirror, "sag_position", fake_sag)

    def push(status, at, **kw):
        body = {"updates": [status_update(sid, status, at, card_id=41, card_number=14, **kw)]}
        return pc.post("/sync/status", json=body, headers=AUTH).json()

    def view():
        return pc.get(f"/api/portal/status/{token}").json()

    assigned = {
        "assigned_resource_id": 3,
        "assigned_resource_name": "SAG 3",
        "assigned_at": t0.isoformat(),
    }
    assert push("assigned", t0, **assigned)["applied"] == [sid]
    st = view()
    assert st["stage"] == "assigned" and st["sag_name"] == "SAG 3"
    assert st["requester"] == [39.05, -94.05]
    assert st["sag"]["lat"] == 39.06 and calls == [(7, 3)]
    steps = {s["key"]: s for s in st["steps"]}
    assert steps["assigned"]["done"] and steps["assigned"]["at"].startswith("2026-11-22T15:00")
    assert not steps["picked_up"]["done"]
    assert not any(k == "eta" or k.startswith("eta_") or "arriv" in k for k in st)  # no ETA

    t1 = t0 + timedelta(minutes=12)
    push("in_route", t1, **assigned, in_route_at=t1.isoformat())
    st = view()
    assert st["stage"] == "picked_up" and st["stage_label"] == "Picked up"
    assert st["sag"] is None and st["requester"] is None  # map hidden from "Picked up" on

    t2 = t1 + timedelta(minutes=20)
    push(
        "complete",
        t2,
        **assigned,
        in_route_at=t1.isoformat(),
        completed_at=t2.isoformat(),
        resolution="completed",
    )
    st = view()
    assert st["stage"] == "complete" and st["stage_label"] == "Complete"
    assert all(s["done"] for s in st["steps"])


def test_status_cancelled_and_skipped_steps(pc):
    push_event(pc)
    token = submit(pc, subtype="assist.air").json()["status_token"]
    sid = feed(pc)["items"][0]["submission"]["submission_id"]
    t0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    body = {
        "updates": [
            status_update(sid, "complete", t0, resolution="cancelled", completed_at=t0.isoformat())
        ]
    }
    pc.post("/sync/status", json=body, headers=AUTH)
    st = pc.get(f"/api/portal/status/{token}").json()
    assert st["stage"] == "cancelled" and st["stage_label"] == "Cancelled"
    steps = {s["key"]: s for s in st["steps"]}
    assert steps["assigned"]["done"] and steps["assigned"]["at"] is None  # skipped (Q4)
    assert steps["picked_up"]["label"] == "Help arrived"


def test_status_out_of_order_and_unknown(pc):
    push_event(pc)
    submit(pc)
    sid = feed(pc)["items"][0]["submission"]["submission_id"]
    t0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    newer = status_update(sid, "in_route", t0 + timedelta(minutes=5))
    older = status_update(sid, "assigned", t0)
    res = pc.post("/sync/status", json={"updates": [newer, older]}, headers=AUTH).json()
    assert res["applied"] == [sid] and res["stale"] == [sid]
    res = pc.post(
        "/sync/status", json={"updates": [status_update("ghost", "assigned", t0)]}, headers=AUTH
    ).json()
    assert res["unknown"] == ["ghost"]
    # Replaying the same batch is harmless.
    res = pc.post("/sync/status", json={"updates": [newer]}, headers=AUTH).json()
    assert res["applied"] == [sid]


def test_unknown_status_token_404(pc):
    assert pc.get("/api/portal/status/nope").status_code == 404
    assert pc.get("/s/nope").status_code == 200  # page renders "not found" client-side


# --- rate limits & bib dedupe --------------------------------------------------------------------


def test_ip_rate_limit(pc):
    push_event(pc)
    for i in range(3):
        assert submit(pc, ip="10.0.0.9", bib=f"B{i}").status_code == 201
    r = submit(pc, ip="10.0.0.9", bib="B9")
    assert r.status_code == 429
    assert "555-867-5309" in r.json()["detail"]
    # Another client is unaffected.
    assert submit(pc, ip="10.0.0.10", bib="B9").status_code == 201


def test_rate_limit_ignores_forwarded_header_unless_trusted(settings):
    settings.TRUST_PROXY_HEADERS = False
    with TestClient(create_app(settings)) as pc:
        push_event(pc)
        for i in range(3):
            assert submit(pc, ip=f"10.1.0.{i}", bib=f"C{i}").status_code == 201
        # Spoofed X-Forwarded-For doesn't help: they all come from the same socket address.
        assert submit(pc, ip="10.1.0.99", bib="C9").status_code == 429


def test_rate_limit_window_expires(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    init_db(engine)
    from sqlalchemy.orm import sessionmaker

    maker = sessionmaker(bind=engine, expire_on_commit=False)
    t0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    with maker() as s:
        sync_svc.put_event(s, SyncEvent(**event_body()), t0)
        for i in range(3):
            requests.submit_request(s, TOKEN, PortalRequestIn(**req(bib=f"R{i}")), "ip", t0)
        with pytest.raises(requests.RateLimited):
            requests.submit_request(
                s, TOKEN, PortalRequestIn(**req(bib="R9")), "ip", t0 + timedelta(minutes=9)
            )
        res = requests.submit_request(
            s, TOKEN, PortalRequestIn(**req(bib="R9")), "ip", t0 + timedelta(minutes=10, seconds=1)
        )
        assert res.deduped is False
        s.commit()


def test_bib_dedupe_adds_note_and_returns_same_status(pc):
    push_event(pc)
    first = submit(pc, ip="10.2.0.1").json()
    again = submit(
        pc,
        ip="10.2.0.2",
        bib=" 123 ",
        subtype="ride.medical",
        party_size=1,
        description="now cramping",
        location_text="by the gas station",
    ).json()
    assert again["deduped"] is True and again["status_token"] == first["status_token"]

    items = feed(pc)["items"]
    assert [i["kind"] for i in items] == ["submission", "note"]
    sid = items[0]["submission"]["submission_id"]
    note = items[1]["note"]
    assert note["submission_id"] == sid
    assert "Repeat portal request (bib 123)" in note["text"]
    assert "Medical issue" in note["text"] and "now cramping" in note["text"]
    assert "by the gas station" in note["text"]
    assert items[0]["seq"] < items[1]["seq"]

    # Once the request is complete, the same bib can open a new one.
    t0 = datetime.now(UTC)
    pc.post(
        "/sync/status",
        headers=AUTH,
        json={
            "updates": [
                status_update(
                    sid, "complete", t0, resolution="completed", completed_at=t0.isoformat()
                )
            ]
        },
    )
    third = submit(pc, ip="10.2.0.3").json()
    assert third["deduped"] is False and third["status_token"] != first["status_token"]


def test_dedupe_is_per_event(pc):
    push_event(pc)
    a = submit(pc).json()
    push_event(pc, event_id=8, portal_token="second-event-token")
    b = pc.post("/api/portal/second-event-token/requests", json=req()).json()
    assert b["deduped"] is False and b["status_token"] != a["status_token"]


# --- sync auth, long-poll, purge ------------------------------------------------------------------


def test_sync_auth(pc, settings):
    assert pc.get("/sync/submissions").status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert pc.get("/sync/submissions", headers=bad).status_code == 401
    assert pc.put("/sync/event", json=event_body(), headers=bad).status_code == 401
    assert pc.post("/sync/ack", json={"acks": []}, headers=bad).status_code == 401
    assert pc.post("/sync/status", json={"updates": []}, headers=bad).status_code == 401


def test_sync_disabled_without_secret(tmp_path):
    s = Settings(DATABASE_URL=f"sqlite:///{tmp_path / 'p.db'}", SYNC_SECRET="")
    with TestClient(create_app(s)) as pc:
        assert pc.get("/sync/submissions", headers=AUTH).status_code == 503


def test_feed_id_stable_and_cursor(pc):
    push_event(pc)
    a = feed(pc)
    for i in range(3):
        submit(pc, ip=f"10.3.0.{i}", bib=f"F{i}")
    b = feed(pc, after=0)
    assert a["feed_id"] == b["feed_id"]
    assert [i["seq"] for i in b["items"]] == [1, 2, 3]
    c = feed(pc, after=2)
    assert [i["submission"]["bib"] for i in c["items"]] == ["F2"]
    assert c["cursor"] == 3


def test_long_poll_times_out_empty(pc):
    push_event(pc)
    r = pc.get("/sync/submissions?after=0&wait=0.3", headers=AUTH)
    assert r.status_code == 200 and r.json()["items"] == [] and r.json()["cursor"] == 0
    assert pc.get("/sync/submissions?wait=31", headers=AUTH).status_code == 422


async def test_long_poll_wakes_on_submission(settings):
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://portal") as ac:
        r = await ac.put("/sync/event", json=event_body(), headers=AUTH)
        assert r.status_code == 200
        loop = asyncio.get_running_loop()
        start = loop.time()
        poll = asyncio.create_task(ac.get("/sync/submissions?after=0&wait=10", headers=AUTH))
        await asyncio.sleep(0.3)
        assert not poll.done()
        r = await ac.post(f"/api/portal/{TOKEN}/requests", json=req())
        assert r.status_code == 201
        resp = await asyncio.wait_for(poll, 5)
        assert loop.time() - start < 4  # woken, not the 5 s recheck or the 10 s timeout
        assert resp.json()["items"][0]["submission"]["bib"] == "123"


def test_archive_purges_event_data(pc):
    push_event(pc)
    token = submit(pc).json()["status_token"]
    submit(pc, ip="10.4.0.2")  # dedupe note
    push_event(pc, status="archived")
    assert pc.get(f"/api/portal/status/{token}").status_code == 404
    assert feed(pc)["items"] == []
    assert "not open" in pc.get(f"/e/{TOKEN}").text


def test_purge_24h_after_complete(pc, settings):
    push_event(pc)
    token = submit(pc).json()["status_token"]
    submit(pc, ip="10.5.0.2")  # dedupe note
    items = feed(pc)["items"]
    sid = items[0]["submission"]["submission_id"]
    done = datetime.now(UTC) - timedelta(hours=25)
    pc.post(
        "/sync/status",
        headers=AUTH,
        json={
            "updates": [
                status_update(
                    sid, "complete", done, resolution="completed", completed_at=done.isoformat()
                )
            ]
        },
    )
    # A recently completed one stays.
    submit(pc, ip="10.5.0.3", bib="777")
    sid2 = feed(pc, after=items[-1]["seq"])["items"][0]["submission"]["submission_id"]
    now = datetime.now(UTC)
    pc.post(
        "/sync/status",
        headers=AUTH,
        json={
            "updates": [
                status_update(
                    sid2, "complete", now, resolution="completed", completed_at=now.isoformat()
                )
            ]
        },
    )

    from portal.app import run_purge

    assert run_purge(pc.app) == 1
    st = pc.get(f"/api/portal/status/{token}").json()
    assert st["details_purged"] is True and st["bib"] is None and st["stage"] == "complete"
    text = pc.get("/sync/submissions?after=0", headers=AUTH).text
    assert "(555) 123-4567" in text  # only the recent one still carries details
    assert text.count("(555) 123-4567") == 1
    assert "Repeat portal request" not in text  # the purged request's note is gone


def test_portal_does_not_import_rem():
    code = (
        "import sys, portal.app, portal.cli\n"
        "bad = [m for m in sys.modules if m == 'rem' or m.startswith('rem.')]\n"
        "assert not bad, bad\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_status_batch_schema_rejects_bad_status():
    with pytest.raises(ValueError):
        StatusBatch(
            updates=[
                {"submission_id": "x", "status": "flying", "changed_at": "2026-11-22T00:00:00Z"}
            ]
        )
