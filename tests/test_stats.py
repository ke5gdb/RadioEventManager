"""T26: post-event stats."""

from datetime import UTC, datetime, timedelta

import pytest

from rem.models import Card, Resource, Route
from rem.services import stats as svc
from rem_shared.enums import CardStatus, CardType, Resolution, ResourceType, Role

T0 = datetime(2026, 5, 2, 14, 0, tzinfo=UTC)


def m(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def test_percentile_and_duration_stat_skip_nulls():
    assert svc.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9
    assert svc.percentile([5], 90) == 5
    cards = [
        Card(created_at=m(0), assigned_at=m(2)),
        Card(created_at=m(0), assigned_at=m(4)),
        Card(created_at=m(0), assigned_at=None),  # skipped: left out, not zero
    ]
    d = svc.duration_stat(cards, "created_at", "assigned_at")
    assert d == {"count": 2, "left_out": 1, "median_s": 180, "p90_s": 240}
    empty = svc.duration_stat([Card(created_at=m(0))], "created_at", "assigned_at")
    assert empty["median_s"] is None and empty["left_out"] == 1


@pytest.fixture
def world(client, make_user, Session):
    make_user("ADMIN1", role=Role.ADMIN)
    r = client.post("/api/auth/login", json={"callsign": "ADMIN1", "password": "password1"})
    assert r.status_code == 200
    ev = client.post("/api/events", json={"name": "E"}).json()
    client.post(f"/api/events/{ev['id']}/activate")
    with Session() as s, s.begin():
        route = Route(
            event_id=ev["id"],
            name="Long",
            geometry_json=[[0, 0], [0, 1]],
            cum_dist_m_json=[0, 100000],
            length_m=100000,
        )
        sag = Resource(event_id=ev["id"], name="SAG 1", type=ResourceType.SAG, seats_total=4)
        rest = Resource(event_id=ev["id"], name="Rest 1", type=ResourceType.REST_STOP)
        s.add_all([route, sag, rest])
        s.flush()

        def card(n, **kw):
            base = dict(
                event_id=ev["id"],
                number=n,
                type=CardType.SAG,
                status=CardStatus.COMPLETE,
                resolution=Resolution.COMPLETED,
                created_at=m(0),
            )
            base.update(kw)
            s.add(Card(**base))

        card(
            1,
            subtype="ride.mechanical",
            party_size=2,
            assigned_resource_id=sag.id,
            assigned_at=m(5),
            in_route_at=m(10),
            completed_at=m(40),
            route_id=route.id,
            route_mile_m=1609.344 * 3,
        )
        card(
            2,
            subtype="assist.tube",
            assigned_resource_id=sag.id,
            assigned_at=m(75),
            completed_at=m(90),  # skipped in_route
            route_id=route.id,
            route_mile_m=1609.344 * 7,
            created_at=m(70),
        )
        card(
            3,
            subtype="ride.tapping_out",
            party_size=3,
            resolution=Resolution.CANCELLED,
            completed_at=m(8),
            assigned_resource_id=sag.id,
        )  # jumped straight to complete
        card(4, type=CardType.SUPPLY, status=CardStatus.REQUESTED, resolution=None)
    return ev


def test_stats_endpoint(client, world):
    r = client.get(f"/api/events/{world['id']}/stats")
    assert r.status_code == 200, r.text
    s = r.json()
    assert (s["total_cards"], s["open_cards"]) == (4, 1)
    types = {t["type"]: t for t in s["by_type"]}
    assert types["sag"]["count"] == 3 and types["supply"]["count"] == 1
    assert types["sag"]["subtypes"] == {
        "ride.mechanical": 1,
        "assist.tube": 1,
        "ride.tapping_out": 1,
    }
    assert s["resolutions"] == {"cancelled": 1, "completed": 2}

    d = s["durations"]
    r2a = d["requested_to_assigned"]
    assert r2a["count"] == 2 and r2a["left_out"] == 2
    a2i = d["assigned_to_in_route"]
    assert (a2i["count"], a2i["left_out"], a2i["median_s"]) == (1, 3, 300)
    i2c = d["in_route_to_complete"]
    assert (i2c["count"], i2c["left_out"], i2c["median_s"]) == (1, 3, 1800)

    # Riders: only completed ride.* cards count (card 3 was cancelled; card 2 is an assist).
    assert s["per_sag"] == [
        {
            "resource_id": s["per_sag"][0]["resource_id"],
            "name": "SAG 1",
            "cards": 3,
            "riders_transported": 2,
        }
    ]
    assert s["by_route"][0]["buckets"] == [
        {"from_mi": 0, "to_mi": 5, "count": 1},
        {"from_mi": 5, "to_mi": 10, "count": 1},
    ]
    assert s["no_route_location"] == 2
    hours = s["per_hour"]
    assert [h["count"] for h in hours] == [3, 1]  # 14:00 and 15:10 -> two contiguous hours


def test_active_endpoint_and_errors(client, world, make_user):
    assert client.get("/api/stats").json()["total_cards"] == 4
    assert client.get("/api/events/999/stats").status_code == 404
    client.post("/api/auth/logout")
    assert client.get("/api/stats").status_code == 401


def test_empty_event_and_page(client, world):
    ev = client.post("/api/events", json={"name": "Empty"}).json()
    s = client.get(f"/api/events/{ev['id']}/stats").json()
    assert s["total_cards"] == 0 and s["per_hour"] == [] and s["by_route"] == []
    assert s["durations"]["requested_to_assigned"]["median_s"] is None
    page = client.get("/stats")
    assert page.status_code == 200 and 'data-page="stats"' in page.text
    assert client.get("/static/js/stats.js").status_code == 200
