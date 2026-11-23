"""HTTP JSON push source (T12).

Unlike the listening sources, this one has no connection of its own: devices ``POST`` to
``/api/ingest/position`` (see ``rem.api.ingest``) with an ``X-API-Key`` header. The key is looked
up in the ``api_keys`` of the enabled ``http`` sources; the matching source gets the stats and its
name is recorded on each position. ``run()`` only keeps the source "running" so it shows in
``/api/ingest/status``.

Accepted bodies (one object or an array of them):

* native: ``{identifier, lat, lon, alt_m?, course?, speed_mps?, timestamp?}``; ``timestamp`` is
  ISO 8601 (naive = UTC) or Unix seconds.
* OwnTracks HTTP: ``{"_type": "location", tid, lat, lon, alt?, vel? (km/h), cog?, tst?}``. The
  identifier is ``tid`` or, failing that, the whole ``topic``. Other OwnTracks ``_type``s
  are acknowledged and ignored.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import secrets
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import Field

from rem.ingest.base import Emit, IngestSource, PositionReport, SourceConfig
from rem_shared.enums import TrackerSourceKind

MAX_BATCH = 1000


class HttpPushConfig(SourceConfig):
    api_keys: list[str] = Field(default_factory=list, max_length=50)

    def model_post_init(self, _ctx: Any) -> None:
        for key in self.api_keys:
            if len(key) < 8:
                raise ValueError("api_keys must be at least 8 characters each")


class HttpPushSource(IngestSource):
    kind: ClassVar[str] = "http"
    Config: ClassVar[type[SourceConfig]] = HttpPushConfig
    config: HttpPushConfig

    async def run(self, emit: Emit) -> None:
        self.stats.connected = True
        self.stats.detail = "accepting pushes at POST /api/ingest/position"
        try:
            await asyncio.Event().wait()
        finally:
            self.stats.connected = False

    def accepts(self, key: str) -> bool:
        ok = False
        for known in self.config.api_keys:  # no early exit: constant time per key
            ok |= secrets.compare_digest(known.encode(), key.encode())
        return ok


class PayloadError(ValueError):
    """The body is not a valid position payload."""


def _num(value: Any, field: str, *, required: bool = False) -> float | None:
    if value is None:
        if required:
            raise PayloadError(f"{field} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PayloadError(f"{field} must be a number")
    return float(value)


def _timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise PayloadError("timestamp must be ISO 8601 text or Unix seconds")
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    except (ValueError, OverflowError, OSError) as e:
        raise PayloadError(f"bad timestamp: {e}") from e
    raise PayloadError("timestamp must be ISO 8601 text or Unix seconds")


def _course(value: Any) -> float | None:
    c = _num(value, "course")
    if c is None or c < 0 or c > 360:
        return None
    return 0.0 if c == 360 else c


def _report(ident: Any, lat: Any, lon: Any, *, raw: str) -> PositionReport:
    if not isinstance(ident, str) or not ident.strip():
        raise PayloadError("identifier is required")
    if len(ident.strip()) > 64:
        raise PayloadError("identifier is too long")
    return PositionReport(
        source_kind=TrackerSourceKind.HTTP,
        identifier=ident.strip(),
        lat=_num(lat, "lat", required=True),
        lon=_num(lon, "lon", required=True),
        raw=raw,
    )


def parse_item(item: Any) -> tuple[PositionReport | None, bool]:
    """One payload object -> (report or None, is_owntracks). Raises ``PayloadError``."""
    if not isinstance(item, dict):
        raise PayloadError("each position must be a JSON object")
    raw = json.dumps(item, separators=(",", ":"))[:2000]
    if "_type" in item:
        if item["_type"] != "location":
            return None, True
        ident = item.get("tid") or item.get("topic")
        rep = _report(ident, item.get("lat"), item.get("lon"), raw=raw)
        vel = _num(item.get("vel"), "vel")
        return (
            dataclasses.replace(
                rep,
                alt_m=_num(item.get("alt"), "alt"),
                course=_course(item.get("cog")),
                speed_mps=vel / 3.6 if vel is not None and vel >= 0 else None,
                reported_at=_timestamp(item.get("tst")),
            ),
            True,
        )
    rep = _report(item.get("identifier"), item.get("lat"), item.get("lon"), raw=raw)
    speed = _num(item.get("speed_mps"), "speed_mps")
    return (
        dataclasses.replace(
            rep,
            alt_m=_num(item.get("alt_m"), "alt_m"),
            course=_course(item.get("course")),
            speed_mps=speed if speed is not None and speed >= 0 else None,
            reported_at=_timestamp(item.get("timestamp")),
        ),
        False,
    )


def parse_payload(body: Any) -> tuple[list[PositionReport], bool]:
    """Whole request body -> (reports, owntracks). All-or-nothing: raises ``PayloadError``."""
    items = body if isinstance(body, list) else [body]
    if len(items) > MAX_BATCH:
        raise PayloadError(f"at most {MAX_BATCH} positions per request")
    reports: list[PositionReport] = []
    owntracks = False
    for i, item in enumerate(items):
        try:
            report, ot = parse_item(item)
        except PayloadError as e:
            raise PayloadError(f"item {i}: {e}" if isinstance(body, list) else str(e)) from e
        owntracks = owntracks or ot
        if report is not None:
            reports.append(report)
    return reports, owntracks
