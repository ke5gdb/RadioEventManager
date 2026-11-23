"""The Pi's own SAG request portal (rem/api/pi_portal.py, rem/services/pi_portal.py).

Runs side by side with the VPS portal, needs no sync, and is open whenever the event is active
(``portal_open`` only controls the VPS portal)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from rem.config import get_settings
from rem.models import ActivityLog, Card, CardEvent, PortalLink, Resource
from rem.schemas import EventCreate, ResourceCreate
from rem.services import cards as card_svc
from rem.services import events as ev_svc
from rem.services import pi_portal as svc
from rem.services import portal_sync
from rem.services import resources as res_svc
from rem.sync import portal as channels
from rem_shared.enums import CardSource, CardStatus, EventStatus, Resolution, Role
from rem_shared.portal import PortalStatusOut
from rem_shared.sync import FeedItem, PortalSubmission, SubmissionsBatch
from tests.test_t22_sync import LINE, _route

ROOT = Path(__file__).resolve().parent.parent
BANNER = "TEST MODE: rate limits off"


@pytest.fixture(autouse=True)
def _no_sync(monkeypatch):
    monkeypatch.delenv("REM_PORTAL_SYNC_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def world(Session):
    """An active event with the VPS portal checkbox OFF, two overlapping routes and a SAG."""
    with Session() as s, s.begin():
        ev = ev_svc.create_event(
            s, EventCreate(name="Turkey Roll", portal_open=False, net_control_phone="555-0100")
        )
        ev_svc.activate_event(s, ev.id)
        a = _route(s, ev.id, "A", LINE)
        b = _route(s, ev.id, "B", LINE)
        sag = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="SAG 3", type="sag", seats_total=4), None
        )
        return {"event": ev.id, "token": ev.portal_token, "a": a, "b": b, "sag": sag.id}


def req(**kw) -> dict:
    body = {
        "bib": "123",
        "callback_phone": "(555) 123-4567",
        "subtype": "ride.mechanical",
        "party_size": 2,
        "lat": 0.0,
        "lon": 0.05,
        "accuracy_m": 12,
        "description": "chain snapped",
    }
    body.update(kw)
    return body


def submit(client, token, **kw):
    return client.post(f"/api/portal/{token}/requests", json=req(**kw))


def cards(Session, event_id):
    with Session() as s:
        return list(s.scalars(select(Card).where(Card.event_id == event_id).order_by(Card.id)))


def status(client, token):
    r = client.get(f"/api/portal/status/{token}")
    assert r.status_code == 200, r.text
    return r.json()


def set_test_mode(Session, event_id, on: bool):
    with Session() as s, s.begin():
        ev = ev_svc.get_event(s, event_id)
        ev.settings_json = {**(ev.settings_json or {}), "portal_test_mode": on}


# --- pages, open/closed ---------------------------------------------------------------------


def test_works_without_sync_and_ignores_portal_open(client, world):
    assert not get_settings().PORTAL_SYNC_URL
    page = client.get(f"/e/{world['token']}")
    assert page.status_code == 200 and 'id="pt-form"' in page.text
    assert "{{TEST_BANNER}}" not in page.text and BANNER not in page.text
    # Shared page assets, served from rem_shared/static/portal on the Pi too.
    assert "/shared/portal/js/request.js" in page.text
    assert 'name="rem-tile-url" content=""' in page.text  # -> the Pi's tile proxy
    for path in (
        "/shared/portal/js/request.js",
        "/shared/portal/js/status.js",
        "/shared/portal/js/common.js",
        "/shared/portal/css/portal.css",
    ):
        assert client.get(path).status_code == 200, path
    info = client.get(f"/api/portal/{world['token']}").json()
    assert info["open"] is True and info["event_name"] == "Turkey Roll"
    assert [r["name"] for r in info["routes"]] == ["A", "B"]
    assert info["net_control_phone"] == "555-0100" and info["test_mode"] is False
    values = [o["value"] for g in info["choices"] for o in g["options"]]
    assert "ride.medical" in values and "assist.tube" in values
    assert submit(client, world["token"]).status_code == 201


@pytest.mark.parametrize("how", ["draft", "archived"])
def test_no_active_event_shows_not_open(client, world, Session, how):
    with Session() as s, s.begin():
        if how == "archived":
            ev_svc.archive_event(s, world["event"])
        else:
            ev_svc.get_event(s, world["event"]).status = EventStatus.DRAFT
    page = client.get(f"/e/{world['token']}")
    assert page.status_code == 200
    assert "not open" in page.text and "555-0100" in page.text
    assert client.get(f"/api/portal/{world['token']}").json()["open"] is False
    r = submit(client, world["token"])
    assert r.status_code == 403 and "555-0100" in r.json()["detail"]
    assert cards(Session, world["event"]) == []


def test_unknown_token_closed(client, world):
    page = client.get("/e/not-a-real-token")
    assert "not open" in page.text and "555-0100" in page.text  # active event's phone
    assert client.get("/api/portal/not-a-real-token").json()["open"] is False
    assert submit(client, "not-a-real-token").status_code == 403


def test_unknown_status_token_404(client, world):
    assert client.get("/api/portal/status/nope").status_code == 404
    assert client.get("/s/nope").status_code == 200  # the page shows "not found" itself


# --- submit ---------------------------------------------------------------------------------


def test_submit_creates_one_portal_card_and_status(client, world, Session):
    r = submit(client, world["token"], route_id=world["a"])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["deduped"] is False and out["status_url"] == f"/s/{out['status_token']}"
    [card] = cards(Session, world["event"])
    assert card.source == CardSource.PORTAL and card.status == CardStatus.REQUESTED
    assert card.bib == "123" and card.party_size == 2 and card.callback_phone == "(555) 123-4567"
    assert card.subtype == "ride.mechanical" and card.description == "chain snapped"
    # Located through the route geometry; the hint picks route A among the overlapping routes.
    assert card.route_id == world["a"] and card.route_mile_m == pytest.approx(5566, rel=0.01)
    assert "GPS ±12 m" in (card.location_text or "")
    assert card.portal_submission_id is None  # no VPS submission
    with Session() as s:
        [link] = s.scalars(select(PortalLink)).all()
        assert link.local is True and link.remote_submission_id.startswith("pi-")
        assert link.card_id == card.id and link.status_token == out["status_token"]
        logs = s.scalars(select(ActivityLog.text).where(ActivityLog.card_id == card.id)).all()
        assert any("via portal" in t for t in logs)

    page = client.get(out["status_url"])
    assert page.status_code == 200 and "/shared/portal/js/status.js" in page.text
    assert page.headers["cache-control"] == "no-store"
    st = status(client, out["status_token"])
    assert st["stage"] == "received" and st["card_number"] == card.number
    assert st["event_name"] == "Turkey Roll" and st["net_control_phone"] == "555-0100"
    assert st["steps"][0]["done"] and st["steps"][0]["at"]
    assert st["sag"] is None and st["requester"] is None


def test_submit_publishes_card_upsert(client, world, monkeypatch):
    from rem import realtime

    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    assert submit(client, world["token"]).status_code == 201
    types = {e.type for e in sent}
    assert {"card.upsert", "log.append"} <= types


def test_medical_flag(client, world, Session):
    assert submit(client, world["token"], subtype="ride.medical").status_code == 201
    assert cards(Session, world["event"])[0].is_medical is True


def test_status_privacy_matches_vps_shape(client, world):
    token = submit(client, world["token"]).json()["status_token"]
    r = client.get(f"/api/portal/status/{token}")
    assert set(r.json()) == set(PortalStatusOut.model_fields)
    assert "555) 123-4567" not in r.text and "chain snapped" not in r.text


def test_validation(client, world):
    assert submit(client, world["token"], bib="").status_code == 422
    assert submit(client, world["token"], callback_phone="12").status_code == 422
    assert submit(client, world["token"], lat=None, lon=None).status_code == 422


# --- bib dedupe -----------------------------------------------------------------------------


def test_bib_dedupe_adds_note(client, world, Session):
    first = submit(client, world["token"]).json()
    again = submit(client, world["token"], bib=" 123 ", description="still here").json()
    assert again["deduped"] is True and again["status_token"] == first["status_token"]
    [card] = cards(Session, world["event"])
    with Session() as s:
        notes = s.scalars(
            select(CardEvent).where(CardEvent.card_id == card.id, CardEvent.kind == "note")
        ).all()
        assert len(notes) == 1
        assert notes[0].data_json["text"].startswith("Repeat portal request (bib 123)")
        assert "still here" in notes[0].data_json["text"]
        assert s.scalar(select(func.count()).select_from(PortalLink)) == 1


def test_repeat_after_complete_opens_linked_card(client, world, Session):
    token = submit(client, world["token"]).json()["status_token"]
    [first] = cards(Session, world["event"])
    with Session() as s, s.begin():
        card_svc.move_status(s, first.id, CardStatus.COMPLETE, Resolution.COMPLETED, None)
    assert status(client, token)["stage"] == "complete"

    again = submit(client, world["token"], subtype="assist.tube", description="flat now").json()
    assert again["deduped"] is False and again["status_token"] == token
    first, second = cards(Session, world["event"])
    assert second.source == CardSource.PORTAL and second.subtype == "assist.tube"
    with Session() as s:
        links = s.scalars(select(PortalLink).order_by(PortalLink.id)).all()
        assert len(links) == 2 and all(lk.local for lk in links)
        assert links[1].repeat_of_submission_id == links[0].remote_submission_id
        texts = {
            e.card_id: e.data_json["text"]
            for e in s.scalars(select(CardEvent).where(CardEvent.kind == "note"))
        }
    assert texts[second.id] == f"Repeat request after #{first.number} was closed."
    assert f"opened as #{second.number}" in texts[first.id]
    st = status(client, token)  # the status page follows the newest card
    assert st["stage"] == "received" and st["card_number"] == second.number
    # ...and a third request while that one is open is a note on it.
    assert submit(client, world["token"]).json()["deduped"] is True
    assert len(cards(Session, world["event"])) == 2


def test_dedupe_onto_open_vps_card(client, world, Session):
    """A rider who already asked through the VPS portal gets a note on that card, not a second
    dispatch, and the VPS request's status page."""
    with Session() as s, s.begin():
        batch = _vps_batch(world)
        portal_sync.apply_batch(s, batch, 0)
    r = submit(client, world["token"]).json()
    assert r["deduped"] is True and r["status_token"] == "vps-token-1"
    assert len(cards(Session, world["event"])) == 1
    assert status(client, "vps-token-1")["stage"] == "received"


# --- rate limit -----------------------------------------------------------------------------


def test_rate_limit_per_ip(client, world):
    for i in range(3):
        assert submit(client, world["token"], bib=f"B{i}").status_code == 201
    r = submit(client, world["token"], bib="B9")
    assert r.status_code == 429 and "555-0100" in r.json()["detail"]
    assert r.headers["retry-after"] == "600"


def test_rate_limiter_window():
    lim = svc.RateLimiter(count=2, window=timedelta(minutes=10))
    t0 = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    assert lim.hit("a", t0) and lim.hit("a", t0)
    assert not lim.hit("a", t0 + timedelta(minutes=5))
    assert lim.hit("b", t0)  # per client
    assert lim.hit("a", t0 + timedelta(minutes=10, seconds=1))


def test_test_mode_skips_limit_and_shows_banner(client, world, Session):
    set_test_mode(Session, world["event"], True)
    for i in range(6):
        assert submit(client, world["token"], bib=f"B{i}").status_code == 201
    assert BANNER in client.get(f"/e/{world['token']}").text
    assert BANNER in client.get("/s/anything").text
    assert client.get(f"/api/portal/{world['token']}").json()["test_mode"] is True
    set_test_mode(Session, world["event"], False)
    assert BANNER not in client.get(f"/e/{world['token']}").text
    for i in range(3):  # test-mode submissions weren't counted
        assert submit(client, world["token"], bib=f"X{i}").status_code == 201
    assert submit(client, world["token"], bib="X9").status_code == 429


# --- SAG position ---------------------------------------------------------------------------


def test_sag_position_only_while_assigned(client, world, Session):
    token = submit(client, world["token"]).json()["status_token"]
    [card] = cards(Session, world["event"])
    seen = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    with Session() as s, s.begin():
        sag = s.get(Resource, world["sag"])
        sag.last_lat, sag.last_lon, sag.last_seen_at = 0.001, 0.04, seen
        card_svc.assign(s, card.id, world["sag"], None)
    st = status(client, token)
    assert st["stage"] == "assigned" and st["sag_name"] == "SAG 3"
    assert st["sag"]["lat"] == 0.001 and st["sag"]["lon"] == 0.04
    assert st["sag"]["last_seen_at"].startswith("2026-11-22T15:00")
    assert st["requester"] == [0.0, 0.05]
    assert not any(k == "eta" or k.startswith("eta_") or "arriv" in k for k in st)  # no ETA

    with Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.IN_ROUTE, None, None)
    st = status(client, token)
    assert st["stage"] == "picked_up" and st["sag"] is None and st["requester"] is None
    steps = {s["key"]: s for s in st["steps"]}
    assert steps["assigned"]["at"] and steps["picked_up"]["at"]

    with Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.COMPLETE, Resolution.COMPLETED, None)
    st = status(client, token)
    assert st["stage"] == "complete" and st["sag"] is None
    assert all(s["done"] for s in st["steps"])


def test_assigned_sag_without_position(client, world, Session):
    token = submit(client, world["token"]).json()["status_token"]
    [card] = cards(Session, world["event"])
    with Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    st = status(client, token)
    assert st["stage"] == "assigned" and st["sag"] is None and st["requester"] == [0.0, 0.05]


# --- with sync configured -------------------------------------------------------------------


def _vps_sub(world) -> PortalSubmission:
    return PortalSubmission(
        submission_id="vps-sub-1",
        event_id=world["event"],
        status_token="vps-token-1",
        bib="123",
        callback_phone="555-111-2222",
        subtype="ride.other",
        lat=0.0,
        lon=0.05,
        submitted_at=datetime(2026, 11, 22, 15, 0, tzinfo=UTC),
    )


def _vps_batch(world) -> SubmissionsBatch:
    return SubmissionsBatch(
        feed_id="f1",
        cursor=1,
        server_time=datetime(2026, 11, 22, 15, 0, tzinfo=UTC),
        items=[FeedItem(seq=1, kind="submission", submission=_vps_sub(world))],
    )


class FakeSyncClient:
    """Just enough of SyncClient for StatusChannel.run_once; records what it would send."""

    def __init__(self, Session) -> None:
        self.Session = Session
        self.sent: list[tuple[str, dict]] = []

    async def db(self, fn, *args):
        with self.Session() as s:
            out = fn(s, *args)
            s.commit()
            return out

    async def request(self, method, path, json_body=None, **kw):
        self.sent.append((path, json_body))

        class R:
            def json(self_inner):
                return {}

        return R()


def test_local_links_never_go_to_vps(client, world, Session, monkeypatch):
    monkeypatch.setenv("REM_PORTAL_SYNC_URL", "https://portal.example.org")
    get_settings.cache_clear()
    # A Pi-local request (bib 9) and one that came from the VPS (bib 123).
    local_token = submit(client, world["token"], bib="9").json()["status_token"]
    with Session() as s, s.begin():
        batch = _vps_batch(world)
        assert portal_sync.apply_batch(s, batch, 0).created
    with Session() as s:
        pending = portal_sync.pending_pushes(s)
        assert [p.submission_id for p in pending] == ["vps-sub-1"]
        s.rollback()

    fake = FakeSyncClient(Session)
    asyncio.run(channels.StatusChannel().run_once(fake))
    sent_ids = {
        item["submission_id"]
        for _, body in fake.sent
        for item in (body.get("acks") or body.get("updates") or [])
    }
    assert sent_ids == {"vps-sub-1"}
    assert local_token not in str(fake.sent)

    # Local card changes later: still nothing to push (no error, no request).
    local_card = next(c for c in cards(Session, world["event"]) if c.bib == "9")
    with Session() as s, s.begin():
        card_svc.assign(s, local_card.id, world["sag"], None)
    fake.sent.clear()
    assert asyncio.run(channels.StatusChannel().run_once(fake)) is None
    assert fake.sent == []
    # The VPS submission is unaffected and the event config push ignores the Pi portal.
    with Session() as s:
        assert portal_sync.build_sync_event(s).portal_open is False


# --- links / QR -----------------------------------------------------------------------------


def _login_admin(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    r = client.post("/api/auth/login", json={"callsign": "ADMIN1", "password": "password1"})
    assert r.status_code == 200


def test_links_show_pi_portal_always(client, world, make_user):
    _login_admin(client, make_user)
    data = client.get("/api/links").json()
    assert data["portal_url"] is None
    assert data["portal_pi_url"] == f"http://testserver/e/{world['token']}"
    r = client.get("/api/links/portal/pi/qr.svg")
    assert r.status_code == 200 and "<svg" in r.text
    page = client.get("/print/portal").text
    assert f"http://testserver/e/{world['token']}" in page


def test_links_with_relay_keep_vps_primary(client, world, make_user, monkeypatch):
    _login_admin(client, make_user)
    monkeypatch.setenv("REM_PORTAL_SYNC_URL", "https://portal.example.org/x")
    get_settings.cache_clear()
    data = client.get("/api/links").json()
    assert data["portal_url"] == f"https://portal.example.org/e/{world['token']}"
    assert data["portal_pi_url"] == f"http://testserver/e/{world['token']}"
    page = client.get("/print/portal").text
    vps_at = page.index(f"https://portal.example.org/e/{world['token']}")
    pi_at = page.index(f"On the event Wi-Fi: http://testserver/e/{world['token']}")
    assert vps_at < pi_at  # VPS is the QR; the Pi URL is a small extra line


def test_admin_links_js_labels(client):
    src = client.get("/static/js/admin_links.js").text
    assert "Pi (local Wi-Fi)" in src and "Public (VPS)" in src and "portal_pi_url" in src


# --- shared code stays importable by the VPS app ---------------------------------------------


def test_shared_portal_modules_do_not_import_rem():
    code = (
        "import sys\n"
        "import rem_shared.portal, rem_shared.portal_pages, portal.app\n"
        "bad = [m for m in sys.modules if m == 'rem' or m.startswith('rem.')]\n"
        "assert not bad, bad\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_vps_serves_moved_pages(tmp_path):
    from fastapi.testclient import TestClient

    from portal.app import create_app as create_portal
    from portal.config import Settings as PortalSettings
    from tests.test_t21_portal import TOKEN, event_body

    s = PortalSettings(DATABASE_URL=f"sqlite:///{tmp_path / 'p.db'}", SYNC_SECRET="x")
    with TestClient(create_portal(s)) as pc:
        pc.put("/sync/event", json=event_body(), headers={"Authorization": "Bearer x"})
        page = pc.get(f"/e/{TOKEN}").text
        assert "/shared/portal/js/request.js" in page and "tile.openstreetmap.org" in page
        assert pc.get("/shared/portal/js/request.js").status_code == 200
        assert pc.get("/static/js/request.js").status_code == 200  # old path still served
        assert "/shared/portal/css/portal.css" in pc.get("/e/unknown").text
