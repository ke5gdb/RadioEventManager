"""Admin links, QR codes and printable pages (T23).

Driver tokens are secrets, so everything here is staff-only (admin or operator) and
``Cache-Control: no-store``.
"""

from __future__ import annotations

from html import escape
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import auth
from rem.config import get_settings
from rem.db import get_db
from rem.models import Event, Resource, User
from rem.services import events as ev_svc
from rem.services import links as svc
from rem_shared.enums import ResourceType, Role

router = APIRouter(tags=["links"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _event(db: Session, event_id: int | None) -> Event:
    ev = db.get(Event, event_id) if event_id is not None else ev_svc.get_active(db)
    if ev is None:
        raise HTTPException(404, "Event not found")
    return ev


def _bases(request: Request) -> tuple[str | None, str]:
    return svc.vps_base(get_settings().PORTAL_SYNC_URL), svc.pi_base(str(request.base_url))


def _sags(db: Session, event_id: int) -> list[Resource]:
    return list(
        db.scalars(
            select(Resource)
            .where(Resource.event_id == event_id, Resource.type == ResourceType.SAG)
            .order_by(Resource.name, Resource.id)
        )
    )


@router.get("/api/links")
def get_links(request: Request, _: Staff, db: DB, event_id: int | None = None):
    ev = _event(db, event_id)
    vps, pi = _bases(request)
    return JSONResponse(
        {
            "event_id": ev.id,
            "relay": vps is not None,
            "portal_open": ev.portal_open,
            "portal_url": svc.portal_url(vps, ev.portal_token),
            "portal_pi_url": svc.pi_portal_url(pi, ev.portal_token),
            "volunteer": svc.volunteer_urls(vps, pi),
            "drivers": [
                {
                    "resource_id": r.id,
                    "name": r.name,
                    "seats_total": r.seats_total,
                    "url": svc.driver_url(vps, pi, r.driver_token),
                }
                for r in _sags(db, ev.id)
            ],
        },
        headers=NO_STORE,
    )


def _svg(url: str | None) -> Response:
    if not url:
        raise HTTPException(404, "No link available")
    return Response(svc.qr_svg(url), media_type="image/svg+xml", headers=NO_STORE)


@router.get("/api/links/portal/qr.svg")
def portal_qr(request: Request, _: Staff, db: DB, event_id: int | None = None):
    ev = _event(db, event_id)
    return _svg(svc.portal_url(_bases(request)[0], ev.portal_token))


@router.get("/api/links/portal/pi/qr.svg")
def portal_pi_qr(request: Request, _: Staff, db: DB, event_id: int | None = None):
    ev = _event(db, event_id)
    return _svg(svc.pi_portal_url(_bases(request)[1], ev.portal_token))


@router.get("/api/links/volunteer/{which}/qr.svg")
def volunteer_qr(which: Literal["vps", "pi"], request: Request, _: Staff):
    return _svg(svc.volunteer_urls(*_bases(request))[which])


@router.get("/api/links/driver/{resource_id}/qr.svg")
def driver_qr(resource_id: int, request: Request, _: Staff, db: DB):
    r = db.get(Resource, resource_id)
    if r is None:
        raise HTTPException(404, "Resource not found")
    return _svg(svc.driver_url(*_bases(request), r.driver_token))


# --- printable pages ------------------------------------------------------------------------

_CSS = """
body{font-family:system-ui,sans-serif;margin:1.5rem;color:#000;background:#fff}
.card{border:2px dashed #888;border-radius:8px;padding:1rem;margin:0 1rem 1rem 0;
text-align:center;break-inside:avoid;page-break-inside:avoid;display:inline-block;
width:18rem;vertical-align:top}
.card svg{width:14rem;height:14rem}
.card h2{margin:.2rem 0}.url{font-size:.7rem;word-break:break-all;color:#333}
.sheet{max-width:40rem}
.noprint{margin-bottom:1rem}
@media print{.noprint{display:none}body{margin:.5cm}}
"""


def _page(title: str, body: str) -> HTMLResponse:
    html = (
        f"<!doctype html><html lang=en><head><meta charset=utf-8><title>{escape(title)}</title>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta name=referrer content=no-referrer><style>{_CSS}</style></head><body>"
        f"<p class=noprint><button onclick='window.print()'>Print</button></p>{body}</body></html>"
    )
    return HTMLResponse(html, headers=NO_STORE)


def _qr_block(url: str) -> str:
    return f"{svc.qr_svg(url)}<div class=url>{escape(url)}</div>"


@router.get("/print/portal", include_in_schema=False)
def print_portal(request: Request, _: Staff, db: DB, event_id: int | None = None):
    """Bib-card insert: the SAG portal QR, repeated for cutting. The public (VPS) URL is the QR
    when the relay is configured, with the Pi's local Wi-Fi URL as a small extra line; without
    the relay the Pi URL is the QR."""
    ev = _event(db, event_id)
    vps, pi = _bases(request)
    url = svc.portal_url(vps, ev.portal_token)
    pi_url = svc.pi_portal_url(pi, ev.portal_token)
    if not pi_url:
        raise HTTPException(404, "This event has no portal token")
    if url:
        qr = f"{_qr_block(url)}<div class=url>On the event Wi-Fi: {escape(pi_url)}</div>"
    else:
        qr = f"{_qr_block(pi_url)}<div class=url>Works on the event Wi-Fi</div>"
    card = (
        "<div class=card><h2>Need a SAG ride?</h2><p>Scan to request help</p>"
        f"{qr}<p>{escape(ev.name)}</p></div>"
    )
    return _page(f"SAG portal QR - {ev.name}", card * 8)


@router.get("/print/volunteer", include_in_schema=False)
def print_volunteer(request: Request, _: Staff, db: DB, event_id: int | None = None):
    ev = _event(db, event_id)
    urls = svc.volunteer_urls(*_bases(request))
    parts = [f"<div class=sheet><h1>Volunteer briefing: {escape(ev.name)}</h1>"]
    parts.append("<p>Scan to see riders and SAG vehicles on the live map.</p>")
    if urls["vps"]:
        parts.append(
            f"<div class=card><h2>From anywhere (internet)</h2>{_qr_block(urls['vps'])}</div>"
        )
    parts.append(
        f"<div class=card><h2>On the event network (LAN)</h2>{_qr_block(urls['pi'])}</div>"
    )
    if ev.net_control_phone:
        parts.append(f"<p>Questions? Call us: {escape(ev.net_control_phone)}</p>")
    parts.append("</div>")
    return _page(f"Volunteer briefing - {ev.name}", "".join(parts))


def _driver_card(request: Request, r: Resource) -> str | None:
    url = svc.driver_url(*_bases(request), r.driver_token)
    if not url:
        return None
    seats = f"{r.seats_total} seats" if r.seats_total is not None else ""
    # Operators keep the callsign/label next to the driver's name: "Jane D. (KE5ABC-3)".
    who = " ".join(p for p in (r.driver_name, f"({r.label})" if r.label else None) if p)
    extra = "".join(f"<p>{escape(t)}</p>" for t in (who, r.vehicle_desc) if t)
    return f"<div class=card><h2>{escape(r.name)}</h2>{extra}<p>{seats}</p>{_qr_block(url)}</div>"


@router.get("/print/drivers", include_in_schema=False)
def print_drivers(request: Request, _: Staff, db: DB, event_id: int | None = None):
    ev = _event(db, event_id)
    cards = [c for r in _sags(db, ev.id) if (c := _driver_card(request, r))]
    body = "".join(cards) or "<p>No SAG has an active driver link.</p>"
    return _page(f"Driver cards - {ev.name}", body)


@router.get("/print/driver/{resource_id}", include_in_schema=False)
def print_driver(resource_id: int, request: Request, _: Staff, db: DB):
    r = db.get(Resource, resource_id)
    card = _driver_card(request, r) if r else None
    if r is None or not card:
        raise HTTPException(404, "No active driver link")
    return _page(f"Driver card - {r.name}", card)
