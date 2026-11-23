"""Portal PORTAL_TEST_MODE: per-IP rate limit off, banner, dedupe kept."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from portal.app import create_app
from portal.config import Settings
from tests.test_t21_portal import SECRET, TOKEN, push_event, submit


def make(tmp_path, **kw):
    return TestClient(
        create_app(
            Settings(
                DATABASE_URL=f"sqlite:///{tmp_path / 'p.db'}",
                SYNC_SECRET=SECRET,
                PURGE_INTERVAL_S=3600,
                TRUST_PROXY_HEADERS=True,
                **kw,
            )
        )
    )


def test_test_mode_skips_rate_limit(tmp_path, caplog):
    with caplog.at_level("WARNING", logger="portal"), make(tmp_path, TEST_MODE=True) as pc:
        push_event(pc)
        for i in range(8):
            assert submit(pc, ip="10.0.0.9", bib=f"B{i}").status_code == 201
    assert "PORTAL_TEST_MODE" in caplog.text


def test_limit_still_applies_when_off(tmp_path):
    with make(tmp_path) as pc:
        push_event(pc)
        for i in range(3):
            assert submit(pc, ip="10.0.0.9", bib=f"B{i}").status_code == 201
        assert submit(pc, ip="10.0.0.9", bib="B9").status_code == 429


@pytest.mark.parametrize("on", [True, False])
def test_banner_and_info_flag(tmp_path, on):
    with make(tmp_path, TEST_MODE=on) as pc:
        push_event(pc)
        for url in (f"/e/{TOKEN}", "/s/anything"):
            assert ("TEST MODE: rate limits off" in pc.get(url).text) is on
        assert pc.get(f"/api/portal/{TOKEN}").json()["test_mode"] is on


def test_bib_dedupe_in_test_mode(tmp_path):
    with make(tmp_path, TEST_MODE=True) as pc:
        push_event(pc)
        a = submit(pc, bib="77").json()
        b = submit(pc, bib="77").json()
        assert b["deduped"] is True and b["status_token"] == a["status_token"]
