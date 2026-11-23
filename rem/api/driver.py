"""SAG driver view (T24): the driver page and its public JSON API.

No login: the secret driver token in the URL is the credential (ARCHITECTURE "Driver view"). The
same shapes (``rem_shared.public``) are served by the VPS relay (T33).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from rem.api._util import run
from rem.db import get_db
from rem.services import driver_actions as svc
from rem_shared.public import DriverActionIn, DriverActionResult, DriverFeed

DRIVER_PAGE = (
    Path(__file__).resolve().parents[2] / "rem_shared" / "static" / "driver" / "index.html"
)
# The token is in the URL: never cache it or leak it to linked sites (e.g. "Open in Maps").
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

router = APIRouter(tags=["driver"])
DB = Annotated[Session, Depends(get_db)]


@router.get("/d/{driver_token}", include_in_schema=False)
def driver_page(driver_token: str) -> FileResponse:
    """The shared driver page; it reads the token from its own URL."""
    return FileResponse(DRIVER_PAGE, headers=_PRIVATE)


@router.get("/api/driver/{driver_token}", response_model=DriverFeed)
def driver_feed(driver_token: str, db: DB, response: Response):
    """The resource, its seats, its open cards, and recent action results."""
    response.headers.update(_PRIVATE)
    return run(svc.driver_feed, db, driver_token)


@router.post("/api/driver/{driver_token}/actions", response_model=DriverActionResult)
def driver_action(driver_token: str, body: DriverActionIn, db: DB, response: Response):
    """Apply a driver tap. Idempotent on ``action_id``; a rejection is a 200 with
    ``status: "rejected"`` and a ``reason``."""
    response.headers.update(_PRIVATE)
    return run(svc.apply_action, db, driver_token, body)
