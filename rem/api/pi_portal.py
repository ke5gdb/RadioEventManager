"""The Pi's own SAG request portal (pages + public JSON API), for riders on the Pi's LAN.

Same paths and shapes as the VPS portal (``rem_shared/portal.py``), so the shared pages in
``rem_shared/static/portal/`` work unchanged here. No login: the token in the URL is the access
control. Logic lives in ``rem/services/pi_portal.py``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from rem.db import get_db, utcnow
from rem.services import events as event_svc
from rem.services import pi_portal as svc
from rem_shared.portal import PortalInfo, PortalRequestIn, PortalStatusOut, SubmitOut
from rem_shared.portal_pages import closed_page, render

router = APIRouter(tags=["portal"])
DB = Annotated[Session, Depends(get_db)]
# The status token is in the URL: don't cache it or leak it to linked sites.
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _limiter(request: Request) -> svc.RateLimiter:
    limiter = getattr(request.app.state, "pi_portal_limiter", None)
    if limiter is None:
        limiter = request.app.state.pi_portal_limiter = svc.RateLimiter()
    return limiter


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _call(phone: str | None) -> str:
    # Riders see this: plain language, no "net control".
    return f"call us at {phone}" if phone else "call the event support line"


# --- pages -----------------------------------------------------------------------------------
# tile_url is left empty: maplayers.js then uses this Pi's caching tile proxy.


@router.get("/e/{portal_token}", response_class=HTMLResponse, include_in_schema=False)
def request_form(portal_token: str, db: DB) -> HTMLResponse:
    event = svc.event_by_token(db, portal_token)
    if not svc.is_open(event):
        return HTMLResponse(
            closed_page(event.name if event else None, svc.contact_phone(db, event))
        )
    return HTMLResponse(render("request.html", test_mode=svc.is_test_mode(event)))


@router.get("/s/{status_token}", response_class=HTMLResponse, include_in_schema=False)
def status_page(status_token: str, db: DB) -> HTMLResponse:
    test_mode = svc.is_test_mode(event_svc.get_active(db))
    return HTMLResponse(render("status.html", test_mode=test_mode), headers=_PRIVATE)


# --- JSON API --------------------------------------------------------------------------------


@router.get("/api/portal/{portal_token}", response_model=PortalInfo)
def portal_info(portal_token: str, db: DB) -> PortalInfo:
    return svc.portal_info(db, portal_token)


@router.post("/api/portal/{portal_token}/requests", response_model=SubmitOut, status_code=201)
def submit(portal_token: str, body: PortalRequestIn, request: Request, db: DB):
    try:
        with svc.submit_lock:
            result = svc.submit_request(
                db, portal_token, body, _client_key(request), utcnow(), _limiter(request)
            )
            db.commit()  # publishes card.upsert (board chime), timeline and log.append
    except svc.PortalClosed as e:
        db.rollback()
        raise HTTPException(403, f"The request portal is not open. Please {_call(e.phone)}.") from e
    except svc.RateLimited as e:
        db.rollback()
        return JSONResponse(
            {
                "detail": "Too many requests from this device. Please wait a few minutes or "
                f"{_call(e.phone)}."
            },
            status_code=429,
            headers={"Retry-After": str(int(svc.RATE_LIMIT_WINDOW.total_seconds()))},
        )
    return SubmitOut(
        status_token=result.status_token,
        status_url=f"/s/{result.status_token}",
        deduped=result.deduped,
    )


@router.get("/api/portal/status/{status_token}", response_model=PortalStatusOut)
def status(status_token: str, db: DB, response: Response) -> PortalStatusOut:
    response.headers.update(_PRIVATE)
    out = svc.status_view(db, status_token, utcnow())
    if out is None:
        raise HTTPException(404, "request not found")
    return out
