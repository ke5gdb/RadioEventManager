"""T31: public map-state (no auth, no participant data) and the volunteer page."""

from datetime import timedelta

import pytest

from rem.db import utcnow
from rem.models import Marker, Route, Tracker
from rem.schemas import CardCreate, EventCreate, ResourceCreate
from rem.services import cards as card_svc
from rem.services import events as ev_svc
from rem.services import public_state
from rem.services import resources as res_svc
from rem.services.geometry import cumulative_distances

BIB = "BIB48213"
PHONE = "555-867-5309"
NAME = "Zelda Requester"
DRIVER = "Quentin Driverson"  # resources.driver_name / vehicle_desc: rider-facing, not public
VEHICLE = "teal Subaru wagon"


@pytest.fixture
def world(Session, make_user):
    uid = make_user("KE5ABC")
    now = utcnow()
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="Turkey Roll"))
        ev_svc.activate_event(s, ev.id)
        # A dense, nearly straight line: simplification must drop the collinear points.
        pts = [[0.0, i * 0.001] for i in range(101)]
        cum = cumulative_distances(pts)
        s.add(
            Route(
                event_id=ev.id,
                name="LINE",
                geometry_json=pts,
                cum_dist_m_json=cum,
                length_m=cum[-1],
            )
        )
        s.add(Marker(event_id=ev.id, kind="rest_stop", name="Rest 1", lat=0.0, lon=0.05))
        sag = res_svc.create_resource(
            s,
            ResourceCreate(
                event_id=ev.id,
                name="SAG 1",
                type="sag",
                seats_total=4,
                phone=PHONE,
                driver_name=DRIVER,
                vehicle_desc=VEHICLE,
            ),
            None,
        )
        idle = res_svc.create_resource(
            s, ResourceCreate(event_id=ev.id, name="Sweep", type="sweep"), None
        )
        s.flush()
        s.add(
            Tracker(
                event_id=ev.id,
                resource_id=sag.id,
                source_kind="aprs",
                identifier="W1XYZ-3",
                last_seen_at=now,
                last_lat=0.0,
                last_lon=0.01,
            )
        )
        s.add(
            Tracker(
                event_id=ev.id,
                resource_id=None,
                source_kind="http",
                identifier="N0CALL-9",
                last_seen_at=now - timedelta(minutes=30),
                last_lat=0.0,
                last_lon=0.02,
            )
        )
        sag.last_lat, sag.last_lon, sag.last_seen_at = 0.0, 0.01, now
        card = card_svc.create_card(
            s,
            CardCreate(
                event_id=ev.id,
                type="sag",
                subtype="ride.mechanical",
                bib=BIB,
                callback_phone=PHONE,
                requester_name=NAME,
                party_size=2,
                description=f"call {PHONE}",
            ),
            uid,
        )
        card_svc.assign(s, card.card.id, sag.id, uid)
        return {"event": ev.id, "sag": sag.id, "idle": idle.id}


def test_no_auth_and_shape(client, world):
    r = client.get("/api/public/map-state")  # no login
    assert r.status_code == 200
    d = r.json()
    assert d["as_of"].endswith("Z")
    assert d["event"]["name"] == "Turkey Roll" and d["event"]["units"] == "mi"
    assert [m["name"] for m in d["markers"]] == ["Rest 1"]
    sag = next(x for x in d["resources"] if x["name"] == "SAG 1")
    assert (sag["seats_total"], sag["seats_used"], sag["stale"]) == (4, 2, False)
    idle = next(x for x in d["resources"] if x["name"] == "Sweep")
    assert idle["lat"] is None and idle["stale"] is True
    by_id = {t["identifier"]: t for t in d["trackers"]}
    assert by_id["W1XYZ-3"]["resource_name"] == "SAG 1"
    assert by_id["N0CALL-9"]["resource_name"] is None  # unassigned trackers always included


def test_routes_simplified_keep_cum_distance(client, world):
    route = client.get("/api/public/map-state").json()["routes"][0]
    assert 2 <= len(route["geometry"]) < 10
    assert len(route["cum_dist_m"]) == len(route["geometry"])
    assert route["cum_dist_m"][-1] == pytest.approx(route["length_m"], abs=1)


def test_simplify_keeps_corners():
    pts = [[0.0, 0.0], [0.0, 0.01], [0.01, 0.01]]
    assert public_state.simplify_indices(pts, 5.0) == [0, 1, 2]
    assert public_state.simplify_indices([[0, 0], [0, 0.005], [0, 0.01]], 5.0) == [0, 2]


def test_privacy_no_bibs_or_phones(client, world):
    """No bib, phone, requester name, description or card data anywhere in the response."""
    text = client.get("/api/public/map-state").text
    for secret in (BIB, PHONE, NAME, "5678", "555-867", "bib", "phone", "card", "description"):
        assert secret not in text, secret
    assert "driver_token" not in text
    # Driver names and vehicle descriptions never reach the public map (resource names do).
    for secret in (DRIVER, VEHICLE, "driver_name", "vehicle_desc"):
        assert secret not in text, secret
    assert "SAG 1" in text


def test_no_active_event(client):
    d = client.get("/api/public/map-state").json()
    assert d["event"] is None and d["resources"] == [] and d["routes"] == []


def test_volunteer_page_and_assets(client):
    r = client.get("/volunteer")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "/shared/volunteer/volunteer.js" in r.text
    assert client.get("/shared/volunteer/volunteer.js").status_code == 200
    assert client.get("/shared/js/maplayers.js").status_code == 200
