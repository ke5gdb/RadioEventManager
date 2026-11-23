"""T27: the admin page and its modules are served; the admin UI's trackers default is honoured."""

import re

JS = [
    "admin",
    "admin_ui",
    "admin_events",
    "admin_routes",
    "admin_resources",
    "admin_ingest",
    "admin_users",
    "admin_tiles",
]


def test_admin_page_and_modules(client):
    r = client.get("/admin")
    assert r.status_code == 200
    assert 'data-page="admin"' in r.text
    assert "http://" not in r.text and "https://" not in r.text
    for name in JS:
        assert client.get(f"/static/js/{name}.js").status_code == 200, name
    assert "/admin" in client.get("/static/js/shell.js").text


def test_admin_modules_import_only_served_files(client):
    for name in JS:
        src = client.get(f"/static/js/{name}.js").text
        for url in re.findall(r"from '([^']+)'", src):
            assert client.get(url).status_code == 200, (name, url)


def test_trackers_default_filter_is_assigned_only(client):
    src = client.get("/static/js/admin_resources.js").text
    assert "/api/trackers?unassigned=false" in src
