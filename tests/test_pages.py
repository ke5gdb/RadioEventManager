"""T16-T18: the operator pages and their assets are served."""

import pytest

PAGES = {"/board": "board", "/map": "map", "/ops": "ops"}


@pytest.mark.parametrize("path,name", PAGES.items())
def test_operator_pages(client, path, name):
    r = client.get(path)
    assert r.status_code == 200
    assert f'data-page="{name}"' in r.text
    # Everything the page needs comes from this server (no CDN).
    assert "http://" not in r.text and "https://" not in r.text


def test_page_modules_and_shared_layers_are_served(client):
    for url in (
        "/static/js/pages.js",
        "/static/js/board.js",
        "/static/js/map.js",
        "/static/js/mapmenu.js",
        "/static/js/search.js",
        "/static/js/cardmodal.js",
        "/static/css/app.css",
        "/shared/js/maplayers.js",
        "/shared/vendor/sortable-1.15.7.min.js",
    ):
        assert client.get(url).status_code == 200, url


def test_maplayers_is_operator_agnostic(client):
    """The shared module is reused by the volunteer map (T31): no operator-only imports or APIs."""
    src = client.get("/shared/js/maplayers.js").text
    assert "/static/" not in src and "/api/" not in src
    assert "bib" not in src and "callback_phone" not in src
