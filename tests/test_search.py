"""T20: search / geocoding."""

import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from rem import geocode
from rem.app import create_app
from rem.tiles import RateLimiter
from rem_shared.enums import Role

GPX_DIR = Path(__file__).parent / "fixtures" / "gpx"


class FakeNominatim:
    def __init__(self):
        self.mode = "ok"  # ok | offline | empty_free | 500
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(time.monotonic())
        if self.mode == "offline":
            raise httpx.ConnectError("Name or service not known", request=request)
        if self.mode == "500":
            return httpx.Response(500)
        p = request.url.params
        if self.mode == "empty_free" and "q" in p:
            return httpx.Response(200, json=[])
        what = p.get("q") or p.get("street")
        return httpx.Response(
            200,
            json=[
                {
                    "display_name": f"Hit for {what}",
                    "lat": "33.1",
                    "lon": "-96.2",
                    "type": "residential",
                }
            ],
        )


@pytest.fixture
def nominatim():
    return FakeNominatim()


@pytest.fixture
def sclient(db_url, nominatim, monkeypatch):
    monkeypatch.setenv("REM_CONTACT_URL", "https://example.test/contact")
    from rem.config import get_settings

    get_settings.cache_clear()
    with TestClient(create_app()) as c:
        c.app.state.geocoder.transport = httpx.MockTransport(nominatim)
        c.app.state.geocoder.limiter = RateLimiter(0)  # no waiting in tests
        yield c
    get_settings.cache_clear()


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def event(sclient, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(sclient, "ADMIN1")
    ev = sclient.post("/api/events", json={"name": "Turkey Roll"}).json()
    sclient.post(f"/api/events/{ev['id']}/activate")
    files = [
        ("files", (p.name, p.read_bytes(), "application/gpx+xml"))
        for p in sorted(GPX_DIR.glob("*.gpx"))
    ]
    assert sclient.post(f"/api/events/{ev['id']}/routes", files=files).status_code == 201
    return ev


def search(client, q, **params):
    r = client.get("/api/search", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


def kinds(data, kind):
    return [r for r in data["results"] if r["kind"] == kind]


# --- local results -------------------------------------------------------------------------


def test_requires_login(sclient):
    assert sclient.get("/api/search", params={"q": "x"}).status_code == 401


def test_mile_gives_one_result_per_route_and_a_hint_narrows(sclient, event):
    routes = sclient.get(f"/api/events/{event['id']}/routes").json()
    data = search(sclient, "3", places=False)
    miles = kinds(data, "mile")
    # One result per route that is at least 3 miles long.
    long_enough = [r for r in routes if r["length"] >= 3]
    assert len(miles) == len(long_enough) > 1
    assert all(m["mile"] == 3 and m["lat"] is not None for m in miles)
    assert {m["route_id"] for m in miles} == {r["id"] for r in long_enough}

    hinted = kinds(search(sclient, "route 44 mile 3", places=False), "mile")
    assert len(hinted) == 1
    assert hinted[0]["label"].startswith("ROUTE 44")

    assert kinds(search(sclient, "no such route 3", places=False), "mile") == []
    # Past the end of every route.
    assert kinds(search(sclient, "9999", places=False), "mile") == []


def test_markers_resources_and_cards(sclient, event):
    m = sclient.post(
        "/api/markers", json={"kind": "rest_stop", "name": "Rest Stop 2", "lat": 33.0, "lon": -96.0}
    ).json()
    sag = sclient.post(
        "/api/resources", json={"name": "SAG 7", "type": "sag", "seats_total": 3}
    ).json()
    card = sclient.post(
        "/api/cards",
        json={
            "type": "sag",
            "subtype": "ride.mechanical",
            "bib": "1234",
            "location": {"lat": 33.2, "lon": -96.3},
        },
    ).json()
    # Bib is SAG-only (ARCHITECTURE §4 "Card types").
    no_loc = sclient.post("/api/cards", json={"type": "sag", "bib": "99"}).json()

    d = search(sclient, "rest stop", places=False)
    assert [(r["marker_id"], r["lat"]) for r in kinds(d, "marker")] == [(m["id"], 33.0)]

    d = search(sclient, "sag 7", places=False)
    (res,) = kinds(d, "resource")
    assert res["resource_id"] == sag["id"] and res["lat"] is None
    assert "no position" in res["detail"]

    d = search(sclient, f"#{card['number']}", places=False)
    (c,) = kinds(d, "card")
    assert (c["card_id"], c["lat"], c["lon"]) == (card["id"], 33.2, -96.3)

    d = search(sclient, "1234", places=False)
    assert [r["card_id"] for r in kinds(d, "card")] == [card["id"]]
    # A bare number is also a mile query, but no route is 1234 miles long.
    assert not kinds(d, "mile")

    (c,) = kinds(search(sclient, "99", places=False), "card")
    assert c["card_id"] == no_loc["id"] and "no location" in c["detail"]
    assert kinds(search(sclient, "#9999", places=False), "card") == []
    assert kinds(search(sclient, "#abc", places=False), "card") == []


def test_results_are_scoped_to_the_event(sclient, event):
    sclient.post("/api/markers", json={"name": "Aid Station", "lat": 1, "lon": 1})
    other = sclient.post("/api/events", json={"name": "Other"}).json()
    sclient.post(f"/api/events/{other['id']}/activate")
    assert kinds(search(sclient, "aid", places=False), "marker") == []
    assert len(kinds(search(sclient, "aid", places=False, event_id=event["id"]), "marker")) == 1


def test_no_places_means_no_upstream_call(sclient, event, nominatim):
    d = search(sclient, "main street", places=False)
    assert d["online"] is None and not nominatim.requests


def test_search_without_active_event_still_finds_places(sclient, make_user, nominatim):
    make_user("ADMIN1", role=Role.ADMIN)
    login(sclient, "ADMIN1")
    d = search(sclient, "main street")
    assert [r["kind"] for r in d["results"]] == ["place"]
    assert "viewbox" not in nominatim.requests[0].url.params


# --- places --------------------------------------------------------------------------------


def test_place_search_viewbox_user_agent_and_cache(sclient, event, nominatim):
    d = search(sclient, "  100   Main St, Plano ")
    (place,) = kinds(d, "place")
    assert (place["lat"], place["lon"]) == (33.1, -96.2)
    assert d["online"] is True
    req = nominatim.requests[0]
    assert req.url.params["q"] == "100 Main St, Plano"
    assert req.url.params["format"] == "jsonv2"
    left, top, right, bottom = (float(v) for v in req.url.params["viewbox"].split(","))
    assert left < right and bottom < top
    assert req.headers["user-agent"].startswith("RadioEventManager/")
    assert "example.test/contact" in req.headers["user-agent"]

    # Same query again (different case/spacing): served from the SQLite cache.
    d2 = search(sclient, "100 main st,  PLANO")
    assert kinds(d2, "place") == [place] and d2["online"] is True
    assert len(nominatim.requests) == 1


def test_viewbox_is_part_of_the_cache_key():
    a = geocode.cache_key("x", (1, 2, 3, 4))
    assert a != geocode.cache_key("x", (1, 2, 3, 5)) != geocode.cache_key("x", None)


def test_offline_is_silent_and_remembered(sclient, event, nominatim):
    nominatim.mode = "offline"
    sclient.post("/api/markers", json={"name": "Water Main", "lat": 1, "lon": 1})
    d = search(sclient, "water main")
    assert d["online"] is False
    assert len(kinds(d, "marker")) == 1 and not kinds(d, "place")
    assert len(nominatim.requests) == 1
    # While backing off, further searches don't wait on the network.
    d = search(sclient, "something else")
    assert d["online"] is False and len(nominatim.requests) == 1
    # Failed lookups are never cached; once back online it works.
    sclient.app.state.geocoder._offline_until = 0.0
    nominatim.mode = "ok"
    d = search(sclient, "water main")
    assert d["online"] is True and kinds(d, "place")


def test_http_error_counts_as_offline(sclient, event, nominatim):
    nominatim.mode = "500"
    assert search(sclient, "anything")["online"] is False


def test_intersection_free_text_then_structured_fallback(sclient, event, nominatim):
    d = search(sclient, "Main and 1st, Plano")
    assert nominatim.requests[0].url.params["q"] == "Main & 1st, Plano"
    assert len(nominatim.requests) == 1 and kinds(d, "place")

    nominatim.mode = "empty_free"
    d = search(sclient, "Elm & Oak, Frisco")
    assert [("q" in r.url.params) for r in nominatim.requests[1:]] == [True, False]
    structured = nominatim.requests[-1].url.params
    assert structured["street"] == "Elm & Oak" and structured["city"] == "Frisco"
    assert kinds(d, "place")


def test_ordinary_queries_do_not_use_the_fallback(sclient, event, nominatim):
    nominatim.mode = "empty_free"
    d = search(sclient, "Nowhere Lane, Plano")
    assert len(nominatim.requests) == 1 and not kinds(d, "place") and d["online"] is True


def test_intersection_detection():
    assert geocode.is_intersection("Main & 1st, Plano")
    assert geocode.is_intersection("Main at 1st")
    assert geocode.is_intersection("Main/1st")
    assert not geocode.is_intersection("100 Main St, Plano")
    assert geocode.intersection_text("Main and 1st, Plano") == "Main & 1st, Plano"


async def test_requests_are_rate_limited_to_one_per_second(db_url, nominatim):
    from rem.config import Settings
    from rem.db import get_sessionmaker

    g = geocode.Geocoder(Settings(), get_sessionmaker(), httpx.MockTransport(nominatim))
    assert g.limiter.interval == 1.0
    g.limiter = RateLimiter(20)  # same mechanism, faster so the test stays quick
    await g.search("one")
    await g.search("two")
    await g.search("three")
    gaps = [b - a for a, b in zip(nominatim.times, nominatim.times[1:], strict=False)]
    assert all(gap >= 0.045 for gap in gaps)
    await g.aclose()
