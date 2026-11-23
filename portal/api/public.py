"""Public SAG portal JSON API (no auth; the portal token in the URL gates submissions)."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from portal.api.deps import DbDep, NotifierDep, SettingsDep, client_ip
from portal.db import utcnow
from portal.schemas import PortalInfo, PortalRequestIn, PortalStatusOut, SubmitOut
from portal.services import mirror, requests, state

router = APIRouter(prefix="/api/portal", tags=["portal"])


def _call(phone: str | None) -> str:
    # Riders see this: plain language, no "net control".
    return f"call us at {phone}" if phone else "call the event support line"


@router.get("/{portal_token}", response_model=PortalInfo)
def portal_info(portal_token: str, db: DbDep, settings: SettingsDep) -> PortalInfo:
    info = requests.portal_info(db, portal_token, settings.FALLBACK_PHONE)
    event = requests.event_by_token(db, portal_token)
    info.test_mode = requests.effective_test_mode(settings, event)
    return info


@router.post("/{portal_token}/requests", response_model=SubmitOut, status_code=201)
def submit(
    portal_token: str,
    body: PortalRequestIn,
    db: DbDep,
    settings: SettingsDep,
    notifier: NotifierDep,
    ip: Annotated[str, Depends(client_ip)],
):
    try:
        with requests.submit_lock:
            test_mode = requests.effective_test_mode(
                settings, requests.event_by_token(db, portal_token)
            )
            result = requests.submit_request(
                db,
                portal_token,
                body,
                state.ip_hash(db, ip),
                utcnow(),
                rate_count=None if test_mode else settings.RATE_LIMIT_COUNT,
                rate_window=timedelta(minutes=settings.RATE_LIMIT_WINDOW_MIN),
                fallback_phone=settings.FALLBACK_PHONE,
            )
            db.commit()
    except requests.PortalClosed as e:
        raise HTTPException(403, f"The request portal is not open. Please {_call(e.phone)}.") from e
    except requests.RateLimited as e:
        return JSONResponse(
            {
                "detail": "Too many requests from this device. Please wait a few minutes or "
                f"{_call(e.phone)}."
            },
            status_code=429,
            headers={"Retry-After": str(settings.RATE_LIMIT_WINDOW_MIN * 60)},
        )
    notifier.notify()
    return SubmitOut(
        status_token=result.status_token,
        status_url=f"/s/{result.status_token}",
        deduped=result.deduped,
    )


@router.get("/status/{status_token}", response_model=PortalStatusOut)
def status(status_token: str, db: DbDep, response: Response) -> PortalStatusOut:
    response.headers["Cache-Control"] = "no-store"  # live position and stage: never cached
    out = requests.status_view(db, status_token, mirror.sag_position, utcnow())
    if out is None:
        raise HTTPException(404, "request not found")
    return out
