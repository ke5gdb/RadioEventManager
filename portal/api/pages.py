"""HTML pages of the field relay: SAG request form, status page, 'portal not open' page.

The pages themselves are shared with the Pi's own portal (``rem_shared/static/portal/``).
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from portal.api.deps import DbDep, SettingsDep
from portal.config import Settings
from portal.services import requests
from rem_shared import portal_pages
from rem_shared.portal_pages import TEST_BANNER, closed_page

__all__ = ["TEST_BANNER", "closed_page", "render", "router"]

router = APIRouter(include_in_schema=False)


def render(name: str, settings: Settings, test_mode: bool = False) -> str:
    """A static page with the tile source filled in (maplayers.js reads the rem-tile-* metas)."""
    return portal_pages.render(
        name,
        test_mode=test_mode,
        tile_url=settings.TILE_URL,
        tile_attribution=settings.TILE_ATTRIBUTION,
    )


@router.get("/", response_class=HTMLResponse)
def index() -> str:
    return closed_page(None, None).replace(
        "The SAG request portal is not open", "Use the link or QR code on your bib card"
    )


@router.get("/e/{portal_token}", response_class=HTMLResponse)
def request_form(portal_token: str, db: DbDep, settings: SettingsDep) -> str:
    event = requests.event_by_token(db, portal_token)
    if not requests.is_open(event):
        phone = requests.contact_phone(db, event, settings.FALLBACK_PHONE)
        return closed_page(event.name if event else None, phone)
    return render("request.html", settings, requests.effective_test_mode(settings, event))


@router.get("/s/{status_token}", response_class=HTMLResponse)
def status_page(status_token: str, db: DbDep, settings: SettingsDep) -> str:
    cur = requests.current_event(db)
    return render("status.html", settings, requests.effective_test_mode(settings, cur))
