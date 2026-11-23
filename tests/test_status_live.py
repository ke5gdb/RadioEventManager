"""The rider status page updates by itself: no-store on the JSON, live SAG position, polling JS."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from rem.models import Resource
from rem.services import cards as card_svc
from rem_shared.public import MapResource, MapState
from rem_shared.sync import MapStatePush
from tests.test_pi_portal import cards, status, submit, world  # noqa: F401  (fixture)
from tests.test_t21_portal import (  # noqa: F401  (fixtures + helpers)
    AUTH,
    feed,
    pc,
    push_event,
    settings,
    status_update,
)
from tests.test_t21_portal import submit as vps_submit

JS = (Path(__file__).resolve().parent.parent / "rem_shared/static/portal/js/status.js").read_text(
    encoding="utf-8"
)


def test_pi_status_no_store_and_position_follows_resource(client, world, Session):  # noqa: F811
    token = submit(client, world["token"]).json()["status_token"]
    [card] = cards(Session, world["event"])
    now = datetime.now(UTC)
    with Session() as s, s.begin():
        sag = s.get(Resource, world["sag"])
        sag.last_lat, sag.last_lon, sag.last_seen_at = 0.001, 0.04, now
        sag.last_course, sag.last_speed = 90.0, 10.0
        card_svc.assign(s, card.id, world["sag"], None)
    r = client.get(f"/api/portal/status/{token}")
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["sag"]["lat"] == 0.001
    assert r.json()["sag"]["course"] == 90 and r.json()["sag"]["speed_mps"] == 10.0
    with Session() as s, s.begin():
        s.get(Resource, world["sag"]).last_lat = 0.002
    assert status(client, token)["sag"]["lat"] == 0.002
    # A stale fix carries no heading.
    with Session() as s, s.begin():
        s.get(Resource, world["sag"]).last_seen_at = now - timedelta(hours=2)
    sag_out = status(client, token)["sag"]
    assert sag_out["course"] is None and sag_out["speed_mps"] is None


def _push(client, lat, seen, **kw):
    res = MapResource(id=3, name="SAG 3", type="sag", lat=lat, lon=-94.06, last_seen_at=seen, **kw)
    body = MapStatePush(event_id=7, state=MapState(as_of=seen, resources=[res]))
    r = client.put("/sync/map-state", content=body.model_dump_json(), headers=AUTH)
    assert r.status_code == 200, r.text


def test_vps_status_no_store_and_position_follows_map_push(pc):  # noqa: F811
    push_event(pc)
    token = vps_submit(pc).json()["status_token"]
    sid = feed(pc)["items"][0]["submission"]["submission_id"]
    t0 = datetime.now(UTC)
    upd = status_update(
        sid,
        "assigned",
        t0,
        card_id=41,
        card_number=14,
        assigned_resource_id=3,
        assigned_resource_name="SAG 3",
        assigned_at=t0.isoformat(),
    )
    pc.post("/sync/status", json={"updates": [upd]}, headers=AUTH)
    _push(pc, 39.06, t0, course=180, speed_mps=8.0)
    r = pc.get(f"/api/portal/status/{token}")
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["sag"]["lat"] == 39.06 and r.json()["sag"]["course"] == 180
    _push(pc, 39.07, t0 + timedelta(seconds=5))
    sag = pc.get(f"/api/portal/status/{token}").json()["sag"]
    assert sag["lat"] == 39.07 and sag["course"] is None


def test_status_js_polls_live():
    for needle in (
        "setLatLng",
        "visibilitychange",
        "POLL_ASSIGNED_MS = 5000",
        "POLL_OPEN_MS = 10000",
        "POLL_MAX_MS = 30000",
        "applyHeading",
        "document.hidden",
    ):
        assert needle in JS, needle
    common = Path(__file__).resolve().parent.parent / "rem_shared/static/portal/js/common.js"
    assert "cache: 'no-store'" in common.read_text(encoding="utf-8")
    assert "fitBounds" in JS and "eta_" not in JS and "arrival" not in JS.lower()
