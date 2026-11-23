from pathlib import Path

import pytest

from rem import realtime
from rem_shared.enums import Role

GPX_DIR = Path(__file__).parent / "fixtures" / "gpx"


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def admin(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")


@pytest.fixture
def event(client, admin):
    r = client.post("/api/events", json={"name": "Turkey Roll"})
    ev = r.json()
    client.post(f"/api/events/{ev['id']}/activate")
    return ev


def upload(client, event_id, *names):
    files = [("files", (n, (GPX_DIR / n).read_bytes(), "application/gpx+xml")) for n in names]
    return client.post(f"/api/events/{event_id}/routes", files=files)


def gpx_names():
    return sorted(p.name for p in GPX_DIR.glob("*.gpx"))


def test_upload_multiple_files_assigns_distinct_colors(client, event):
    r = upload(client, event["id"], *gpx_names())
    assert r.status_code == 201, r.text
    routes = r.json()["routes"]
    assert len(routes) == len(gpx_names())
    assert len({x["color"] for x in routes}) == len(routes)
    assert all(x["length_m"] > 0 and len(x["geometry"]) >= 2 for x in routes)
    assert all(x["source_filename"] for x in routes)
    listed = client.get(f"/api/events/{event['id']}/routes").json()
    assert [x["id"] for x in listed] == [x["id"] for x in routes]
    assert listed[0]["geometry"] == routes[0]["geometry"]


def test_lengths_in_event_units(client, event):
    routes = upload(client, event["id"], "ROUTE 44.gpx").json()["routes"]
    assert routes[0]["length"] == pytest.approx(routes[0]["length_m"] / 1609.344)
    client.patch(f"/api/events/{event['id']}", json={"units": "km"})
    listed = client.get(f"/api/events/{event['id']}/routes").json()
    assert listed[0]["length"] == pytest.approx(listed[0]["length_m"] / 1000)


def test_second_upload_avoids_used_colors(client, event):
    a = upload(client, event["id"], "ROUTE 44.gpx").json()["routes"][0]
    b = upload(client, event["id"], "62 EAST LOOP.gpx").json()["routes"][0]
    assert a["color"] != b["color"]


def test_bad_gpx_is_rejected_atomically(client, event):
    good = ("files", ("ROUTE 44.gpx", (GPX_DIR / "ROUTE 44.gpx").read_bytes(), "text/xml"))
    bad = ("files", ("bad.gpx", b"not xml at all", "text/xml"))
    r = client.post(f"/api/events/{event['id']}/routes", files=[good, bad])
    assert r.status_code == 422 and "bad.gpx" in r.json()["detail"]
    assert client.get(f"/api/events/{event['id']}/routes").json() == []


def test_upload_unknown_event_and_roles(client, make_user, event):
    assert upload(client, 999, "ROUTE 44.gpx").status_code == 404
    client.post("/api/auth/logout")
    make_user("OP1", role=Role.OPERATOR)
    login(client, "OP1")
    assert upload(client, event["id"], "ROUTE 44.gpx").status_code == 403
    assert client.get(f"/api/events/{event['id']}/routes").status_code == 200


def test_patch_and_delete(client, event):
    route = upload(client, event["id"], "ROUTE 44.gpx").json()["routes"][0]
    r = client.patch(
        f"/api/routes/{route['id']}", json={"name": "Century", "color": "#112233", "visible": False}
    )
    assert r.status_code == 200
    assert (r.json()["name"], r.json()["color"], r.json()["visible"]) == (
        "Century",
        "#112233",
        False,
    )
    assert client.patch(f"/api/routes/{route['id']}", json={"color": "red"}).status_code == 422
    assert client.delete(f"/api/routes/{route['id']}").status_code == 204
    assert client.delete(f"/api/routes/{route['id']}").status_code == 404
    assert client.get(f"/api/events/{event['id']}/routes").json() == []


def test_locate_returns_every_pass_in_event_units(client, event):
    routes = upload(client, event["id"], *gpx_names()).json()["routes"]
    by_name = {r["name"]: r for r in routes}
    start = by_name["ROUTE 44"]["geometry"][0]
    r = client.get("/api/geo/locate", params={"lat": start[0], "lon": start[1]})
    assert r.status_code == 200
    cands = r.json()
    # The shared start is on every route.
    assert {c["route_id"] for c in cands} == {x["id"] for x in routes}
    for c in cands:
        assert c["route_name"] == next(x["name"] for x in routes if x["id"] == c["route_id"])
        assert c["mile"] == pytest.approx(c["distance_m"] / 1609.344)
    # Event-scoped lookup works without an active event too.
    assert (
        client.get(
            "/api/geo/locate", params={"lat": start[0], "lon": start[1], "event_id": event["id"]}
        ).json()
        == cands
    )
    assert client.get("/api/geo/locate", params={"lat": 95, "lon": 0}).status_code == 422


def test_locate_without_active_event(client, admin):
    assert client.get("/api/geo/locate", params={"lat": 0, "lon": 0}).status_code == 404


def test_point_round_trips_with_locate(client, event):
    route = upload(client, event["id"], "ROUTE 44.gpx").json()["routes"][0]
    r = client.get("/api/geo/point", params={"route_id": route["id"], "mile": 10})
    assert r.status_code == 200
    p = r.json()
    assert p["mile"] == 10 and p["clamped"] is False
    back = client.get("/api/geo/locate", params={"lat": p["lat"], "lon": p["lon"]}).json()
    mine = [c for c in back if c["route_id"] == route["id"]]
    assert any(abs(c["mile"] - 10) < 0.01 for c in mine)
    # Past the end clamps to the route length.
    far = client.get("/api/geo/point", params={"route_id": route["id"], "mile": 9999}).json()
    assert far["clamped"] is True and far["mile"] == pytest.approx(route["length"])
    assert client.get("/api/geo/point", params={"route_id": 12345, "mile": 1}).status_code == 404
    assert (
        client.get("/api/geo/point", params={"route_id": route["id"], "mile": -1}).status_code
        == 422
    )


def test_route_messages_published_after_commit(Session, monkeypatch):
    sent = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: sent.append(enc))
    from rem.schemas import EventCreate, RouteUpdate
    from rem.services import events as ev_svc
    from rem.services import routes as svc

    data = (GPX_DIR / "ROUTE 44.gpx").read_bytes()
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E"))
        (route,), _ = svc.add_gpx_files(s, ev.id, [("r.gpx", data)])
        svc.update_route(s, route.id, RouteUpdate(visible=False))
        svc.delete_route(s, route.id)
    assert [m.type for m in sent if m.type.startswith("route.")] == [
        "route.upsert",
        "route.upsert",
        "route.delete",
    ]

    sent.clear()
    with Session() as s, s.begin():
        ev = ev_svc.create_event(s, EventCreate(name="E2"))
    sent.clear()
    with Session() as s:
        svc.add_gpx_files(s, ev.id, [("r.gpx", data)])
        s.rollback()
    assert sent == []
