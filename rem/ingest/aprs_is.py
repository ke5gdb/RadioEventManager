"""APRS-IS receive source (T11).

Connects to an APRS-IS server (default ``rotate.aprs2.net:14580``), logs in receive-only
(``pass -1``) with a server-side filter, and decodes each TNC2 line with the same parser as the
KISS source. The filter is built from the active event's APRS trackers that are assigned to a
resource (``b/CALL1/CALL2``) plus, optionally, a radius (``r/lat/lon/km``) covering the event's
routes. The source re-checks the DB every ``filter_refresh_s`` and sends a new ``#filter`` line
when the result changes, so assigning a tracker takes effect without a restart.

Unassigned trackers heard through the ``r/`` filter are auto-created by the dispatcher; that is
intended (OPEN_QUESTIONS.md Q1).
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import ClassVar

import anyio
from aprslib.exceptions import ParseError, UnknownFormat
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rem import __version__
from rem.db import get_sessionmaker
from rem.ingest.aprs_parse import parse_tnc2_strict
from rem.ingest.base import Emit, IngestSource, SourceConfig
from rem.models import Event, Route, Tracker
from rem_shared.enums import EventStatus, TrackerSourceKind

log = logging.getLogger(__name__)

MAX_LINE = 4096
MAX_FILTER_CHUNK = 300  # keep each b/ filter well inside the ~512 byte APRS-IS line limit
NOTHING_FILTER = "r/0/0/0"  # matches nothing; a bare "#filter" with no terms is invalid
_EARTH_KM = 6371.0088


class AprsIsConfig(SourceConfig):
    host: str = Field("rotate.aprs2.net", min_length=1)
    port: int = Field(14580, ge=1, le=65535)
    callsign: str = Field(min_length=3, max_length=9, pattern=r"^[A-Za-z0-9-]+$")
    passcode: str = Field("-1", max_length=8)  # -1 = receive-only, no passcode needed
    # Add r/lat/lon/km covering the event's routes (this hears every station along the route).
    route_filter: bool = True
    route_buffer_km: float = Field(2.0, ge=0, le=100)
    extra_filter: str = Field("", max_length=200)  # appended verbatim, e.g. "m/50"
    filter_refresh_s: float = Field(10.0, gt=0, le=3600)
    # Servers send a "#" comment about every 20 s; silence for this long means a dead link.
    idle_timeout_s: float = Field(90.0, gt=0, le=3600)
    connect_timeout_s: float = Field(10.0, gt=0, le=120)
    reconnect_initial_s: float = Field(1.0, gt=0, le=60)
    reconnect_max_s: float = Field(60.0, gt=0, le=600)


def route_radius_filter(points: list[tuple[float, float]], buffer_km: float) -> str | None:
    """``r/lat/lon/km`` circle around the bounding box of ``points`` (None if no points)."""
    if not points:
        return None
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    lat0, lat1, lon0, lon1 = min(lats), max(lats), min(lons), max(lons)
    clat, clon = (lat0 + lat1) / 2, (lon0 + lon1) / 2
    h_km = (lat1 - lat0) * math.pi / 180 * _EARTH_KM / 2
    w_km = (lon1 - lon0) * math.pi / 180 * _EARTH_KM * math.cos(math.radians(clat)) / 2
    radius = math.hypot(h_km, w_km) + buffer_km
    return f"r/{clat:.3f}/{clon:.3f}/{max(1, math.ceil(radius))}"


def build_filter(
    callsigns: list[str],
    route_points: list[tuple[float, float]] | None = None,
    *,
    buffer_km: float = 2.0,
    extra: str = "",
) -> str:
    """Combine budlist + radius + extra into one APRS-IS filter string ('' = nothing to hear)."""
    parts: list[str] = []
    chunk: list[str] = []
    size = 2
    for call in sorted({c.strip().upper() for c in callsigns if c.strip()}):
        if chunk and size + len(call) + 1 > MAX_FILTER_CHUNK:
            parts.append("b/" + "/".join(chunk))
            chunk, size = [], 2
        chunk.append(call)
        size += len(call) + 1
    if chunk:
        parts.append("b/" + "/".join(chunk))
    if route_points:
        radius = route_radius_filter(route_points, buffer_km)
        if radius:
            parts.append(radius)
    if extra.strip():
        parts.append(extra.strip())
    return " ".join(parts)


def login_line(cfg: AprsIsConfig, filt: str) -> str:
    line = f"user {cfg.callsign.upper()} pass {cfg.passcode} vers RadioEventManager {__version__}"
    if filt:
        line += f" filter {filt}"
    return line + "\r\n"


class AprsIsSource(IngestSource):
    kind: ClassVar[str] = "aprs_is"
    Config: ClassVar[type[SourceConfig]] = AprsIsConfig
    config: AprsIsConfig

    STABLE_AFTER_S: ClassVar[float] = 30.0

    def __init__(
        self,
        name: str,
        config: SourceConfig | None = None,
        session_factory: sessionmaker[Session] | None = None,
    ) -> None:
        super().__init__(name, config)
        self._session_factory = session_factory
        self.current_filter: str | None = None

    # --- filter ------------------------------------------------------------------------------

    def _compute_filter(self) -> str:
        cfg = self.config
        factory = self._session_factory or get_sessionmaker()
        with factory() as s:
            event_id = s.scalar(select(Event.id).where(Event.status == EventStatus.ACTIVE).limit(1))
            calls: list[str] = []
            points: list[tuple[float, float]] = []
            if event_id is not None:
                calls = list(
                    s.scalars(
                        select(Tracker.identifier).where(
                            Tracker.event_id == event_id,
                            Tracker.source_kind == TrackerSourceKind.APRS,
                            Tracker.resource_id.is_not(None),
                        )
                    )
                )
                if cfg.route_filter:
                    geoms = s.scalars(select(Route.geometry_json).where(Route.event_id == event_id))
                    for geom in geoms:
                        points.extend((p[0], p[1]) for p in geom)
        return build_filter(calls, points, buffer_km=cfg.route_buffer_km, extra=cfg.extra_filter)

    async def _filter(self) -> str:
        return await anyio.to_thread.run_sync(self._compute_filter)

    # --- connection --------------------------------------------------------------------------

    async def run(self, emit: Emit) -> None:
        cfg = self.config
        delay = cfg.reconnect_initial_s
        loop = asyncio.get_running_loop()
        while True:
            where = f"{cfg.host}:{cfg.port}"
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(cfg.host, cfg.port, limit=MAX_LINE),
                    cfg.connect_timeout_s,
                )
            except (OSError, TimeoutError) as e:
                self.stats.connected = False
                self.stats.detail = f"connect to {where} failed: {e or type(e).__name__}"
                log.info("APRS-IS %s: %s; retrying in %.0fs", self.name, self.stats.detail, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, cfg.reconnect_max_s)
                continue

            t0 = loop.time()
            try:
                self.current_filter = await self._filter()
                writer.write(login_line(cfg, self.current_filter).encode("ascii", "replace"))
                await writer.drain()
                self.stats.connected = True
                self.stats.detail = f"connected to {where}"
                log.info("APRS-IS %s connected to %s", self.name, where)
                refresher = asyncio.create_task(self._refresh_loop(writer))
                try:
                    await self._read_loop(reader, emit)
                finally:
                    refresher.cancel()
                    await asyncio.gather(refresher, return_exceptions=True)
                self.stats.detail = f"{where} closed the connection"
            except TimeoutError:
                self.stats.detail = f"no data from {where} for {cfg.idle_timeout_s:g}s"
            except (OSError, ValueError) as e:  # ValueError: line over the stream limit
                self.stats.detail = f"connection to {where} lost: {e}"
            finally:
                self.stats.connected = False
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
            log.info("APRS-IS %s: %s", self.name, self.stats.detail)
            if loop.time() - t0 >= self.STABLE_AFTER_S:
                delay = cfg.reconnect_initial_s
            await asyncio.sleep(delay)
            delay = min(delay * 2, cfg.reconnect_max_s)

    async def _refresh_loop(self, writer: asyncio.StreamWriter) -> None:
        """Resend the filter when trackers/routes change; otherwise send a keepalive comment."""
        while True:
            await asyncio.sleep(self.config.filter_refresh_s)
            try:
                new = await self._filter()
            except Exception:
                log.exception("APRS-IS %s: could not rebuild filter", self.name)
                continue
            if new != self.current_filter:
                self.current_filter = new
                log.info("APRS-IS %s: filter now %r", self.name, new)
                writer.write(f"#filter {new or NOTHING_FILTER}\r\n".encode("ascii", "replace"))
            else:
                writer.write(b"#keepalive\r\n")
            await writer.drain()

    async def _read_loop(self, reader: asyncio.StreamReader, emit: Emit) -> None:
        while True:
            raw = await asyncio.wait_for(reader.readline(), self.config.idle_timeout_s)
            if not raw:
                return
            await self.handle_line(raw, emit)

    async def handle_line(self, raw: bytes, emit: Emit) -> None:
        line = raw.decode("latin-1").rstrip("\r\n")
        if not line:
            return
        if line.startswith("#"):
            if "logresp" in line:
                self.stats.detail = line.lstrip("# ").strip()
                if "verified" not in line:
                    log.warning("APRS-IS %s: login problem: %s", self.name, line)
            return  # keepalive / server banner
        self.stats.packet()
        try:
            report = parse_tnc2_strict(line, self.name)
        except UnknownFormat:
            self.stats.ignored += 1
            return
        except ParseError as e:
            self.stats.errors += 1
            log.debug("APRS-IS %s: undecodable line (%s): %r", self.name, e, line)
            return
        if report is None:
            self.stats.ignored += 1
            return
        await emit(report)
