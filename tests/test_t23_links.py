"""T23: links, QR codes and printable pages."""

import pytest

from rem.config import get_settings
from rem.services import links as svc
from rem_shared.enums import Role


def login(client, callsign):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": "password1"})
    assert r.status_code == 200


@pytest.fixture
def world(client, make_user):
    make_user("ADMIN1", role=Role.ADMIN)
    login(client, "ADMIN1")
    ev = client.post("/api/events", json={"name": "Turkey Roll"}).json()
    client.post(f"/api/events/{ev['id']}/activate")
    sag = client.post(
        "/api/resources", json={"name": "SAG 1", "type": "sag", "seats_total": 4}
    ).json()
    client.post(f"/api/resources/{sag['id']}/driver-link")
    return ev, sag


def is_svg(r):
    return (
        r.status_code == 200
        and r.headers["content-type"].startswith("image/svg+xml")
        and "<svg" in r.text
    )


def test_url_derivation():
    assert svc.vps_base("") is None
    assert svc.vps_base("garbage") is None
    assert svc.vps_base("https://portal.example.org/api/sync/") == "https://portal.example.org"
    pi = svc.pi_base("http://rem.local:8000/")
    assert pi == "http://rem.local:8000"
    assert svc.driver_url(None, pi, "tok") == "http://rem.local:8000/d/tok"
    assert svc.driver_url("https://p.org", pi, "tok") == "https://p.org/d/tok"
    assert svc.driver_url("https://p.org", pi, None) is None
    assert svc.portal_url(None, "t") is None
    assert svc.portal_url("https://p.org", "t") == "https://p.org/e/t"
    assert svc.volunteer_urls(None, pi) == {"vps": None, "pi": f"{pi}/volunteer"}


def test_links_without_sync_url(client, world, monkeypatch):
    monkeypatch.delenv("REM_PORTAL_SYNC_URL", raising=False)
    get_settings.cache_clear()
    data = client.get("/api/links").json()
    assert data["relay"] is False and data["portal_url"] is None
    assert data["volunteer"]["vps"] is None
    assert "/d/" in data["drivers"][0]["url"] and "testserver" in data["drivers"][0]["url"]
    assert client.get("/api/links/portal/qr.svg").status_code == 404
    # Without the relay the bib-card page uses the Pi's own (local Wi-Fi) portal.
    r = client.get("/print/portal")
    assert r.status_code == 200 and "http://testserver/e/" in r.text
    assert is_svg(client.get("/api/links/volunteer/pi/qr.svg"))
    assert client.get("/api/links/volunteer/vps/qr.svg").status_code == 404


def test_links_with_sync_url(client, world, monkeypatch):
    ev, sag = world
    monkeypatch.setenv("REM_PORTAL_SYNC_URL", "https://portal.example.org/x")
    get_settings.cache_clear()
    data = client.get("/api/links").json()
    assert data["relay"] is True
    assert data["portal_url"].startswith("https://portal.example.org/e/")
    assert data["volunteer"]["vps"] == "https://portal.example.org/map"
    assert data["drivers"][0]["url"].startswith("https://portal.example.org/d/")
    assert is_svg(client.get("/api/links/portal/qr.svg"))
    assert is_svg(client.get("/api/links/volunteer/vps/qr.svg"))
    r = client.get("/print/portal")
    assert r.status_code == 200 and "<svg" in r.text


def test_driver_qr_and_print_pages(client, world):
    ev, sag = world
    r = client.get(f"/api/links/driver/{sag['id']}/qr.svg")
    assert is_svg(r) and r.headers["cache-control"] == "no-store"
    for path in ("/print/drivers", f"/print/driver/{sag['id']}", "/print/volunteer"):
        p = client.get(path)
        assert p.status_code == 200 and p.headers["cache-control"] == "no-store"
    assert "SAG 1" in client.get("/print/drivers").text
    assert "4 seats" in client.get("/print/drivers").text


def test_revoked_driver_link_has_no_qr(client, world):
    ev, sag = world
    client.delete(f"/api/resources/{sag['id']}/driver-link")
    assert client.get(f"/api/links/driver/{sag['id']}/qr.svg").status_code == 404
    assert client.get(f"/print/driver/{sag['id']}").status_code == 404
    assert "SAG 1" not in client.get("/print/drivers").text
    assert client.get("/api/links").json()["drivers"][0]["url"] is None


def test_requires_auth(client, world):
    ev, sag = world
    client.post("/api/auth/logout")
    for path in (
        "/api/links",
        "/api/links/portal/qr.svg",
        "/api/links/volunteer/pi/qr.svg",
        f"/api/links/driver/{sag['id']}/qr.svg",
        "/print/portal",
        "/print/volunteer",
        "/print/drivers",
        f"/print/driver/{sag['id']}",
    ):
        assert client.get(path).status_code == 401, path


def test_operator_allowed(client, world, make_user):
    ev, sag = world
    client.post("/api/auth/logout")
    make_user("OP1", role=Role.OPERATOR)
    login(client, "OP1")
    assert is_svg(client.get(f"/api/links/driver/{sag['id']}/qr.svg"))
