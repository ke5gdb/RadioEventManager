from fastapi.testclient import TestClient

from rem import __version__
from rem.app import create_app


def test_health():
    r = TestClient(create_app()).get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "version": __version__}


def test_index_and_shared_vendor():
    c = TestClient(create_app())
    assert c.get("/").status_code == 200
    assert c.get("/shared/vendor/leaflet-1.9.4.js").status_code == 200
