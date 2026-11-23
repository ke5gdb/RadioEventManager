"""Shareable links and QR codes (T23): URL derivation and server-side SVG QR generation.

No FastAPI imports. The VPS base URL comes from ``REM_PORTAL_SYNC_URL``; when it is unset only
Pi URLs exist.
"""

from __future__ import annotations

import io
from urllib.parse import urlsplit

import segno


def vps_base(sync_url: str) -> str | None:
    """Scheme + host of the portal VPS, or None when sync is not configured / unusable."""
    sync_url = (sync_url or "").strip()
    if not sync_url:
        return None
    parts = urlsplit(sync_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def pi_base(request_base_url: str) -> str:
    return request_base_url.rstrip("/")


def portal_url(vps: str | None, portal_token: str | None) -> str | None:
    if not vps or not portal_token:
        return None
    return f"{vps}/e/{portal_token}"


def pi_portal_url(pi: str, portal_token: str | None) -> str | None:
    """The Pi's own SAG portal (local Wi-Fi/LAN), always available while the event is active."""
    if not portal_token:
        return None
    return f"{pi}/e/{portal_token}"


def volunteer_urls(vps: str | None, pi: str) -> dict[str, str | None]:
    return {"vps": f"{vps}/map" if vps else None, "pi": f"{pi}/volunteer"}


def driver_url(vps: str | None, pi: str, driver_token: str | None) -> str | None:
    """VPS URL when the relay is configured, otherwise the Pi URL; None if revoked."""
    if not driver_token:
        return None
    return f"{vps or pi}/d/{driver_token}"


def qr_svg(url: str) -> str:
    """A self-contained SVG QR code (no XML declaration, so it can be inlined in HTML too)."""
    buf = io.BytesIO()
    segno.make(url, error="m").save(
        buf, kind="svg", scale=8, border=2, xmldecl=False, svgns=True, nl=False
    )
    return buf.getvalue().decode("utf-8")
