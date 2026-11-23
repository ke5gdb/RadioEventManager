"""Project Horus ``PAYLOAD_SUMMARY`` UDP listener (T13).

horus-gui / horusdemodlib broadcast one JSON datagram per decoded telemetry packet on UDP port
55672. Field names were checked against ``horusdemodlib/horusudp.py`` (``send_payload_summary``,
master, 2026-11-22):

    {"type": "PAYLOAD_SUMMARY", "callsign", "latitude", "longitude", "altitude",
     "speed", "heading", "time", "comment", "temp", "sats", "batt_voltage", ...}

* ``altitude`` is metres; ``latitude``/``longitude`` are decimal degrees.
* ``speed`` is km/h (binary v3: ``velocityHorizontalKilometersPerHour``) and ``-1`` when unknown.
* ``heading`` is always ``-1`` in that sender; we treat negatives as "unknown".
* ``time`` is an ``HH:MM:SS`` string (UTC, no date), so the date is taken from the receive time.
* The sender skips fixes at exactly 0,0; the dispatcher also rejects them.

Other message types (and anything that isn't JSON) are ignored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from pydantic import Field

from rem.db import utcnow
from rem.ingest.base import Emit, IngestSource, PositionReport, SourceConfig
from rem_shared.enums import TrackerSourceKind

log = logging.getLogger(__name__)

PAYLOAD_SUMMARY = "PAYLOAD_SUMMARY"
_FUTURE_SLACK = timedelta(minutes=5)


class HorusUdpConfig(SourceConfig):
    host: str = Field("0.0.0.0", min_length=1)  # all interfaces, so broadcasts are heard
    port: int = Field(55672, ge=1, le=65535)


class DatagramError(ValueError):
    """A PAYLOAD_SUMMARY we can't use (counted as an error)."""


def _time_of_day(text: Any, now: datetime) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        t = datetime.strptime(text.strip(), "%H:%M:%S").time()
    except ValueError:
        return None
    at = datetime.combine(now.date(), t, tzinfo=UTC)
    if at - now > _FUTURE_SLACK:  # packet from just before UTC midnight, received just after
        at -= timedelta(days=1)
    return at


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_datagram(data: bytes, source_name: str | None = None) -> PositionReport | None:
    """One datagram -> report. ``None`` if it isn't a PAYLOAD_SUMMARY; ``DatagramError`` if it is
    one but unusable."""
    try:
        msg = json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("type") != PAYLOAD_SUMMARY:
        return None
    callsign = msg.get("callsign")
    lat, lon = _float(msg.get("latitude")), _float(msg.get("longitude"))
    if not isinstance(callsign, str) or not callsign.strip() or lat is None or lon is None:
        raise DatagramError("PAYLOAD_SUMMARY without callsign/latitude/longitude")
    speed = _float(msg.get("speed"))
    heading = _float(msg.get("heading"))
    return PositionReport(
        source_kind=TrackerSourceKind.HORUS,
        identifier=callsign.strip(),
        lat=lat,
        lon=lon,
        alt_m=_float(msg.get("altitude")),
        course=heading if heading is not None and 0 <= heading <= 360 else None,
        speed_mps=speed / 3.6 if speed is not None and speed >= 0 else None,
        reported_at=_time_of_day(msg.get("time"), utcnow()),
        raw=data.decode("utf-8", "replace")[:2000],
        source_name=source_name,
    )


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue[bytes]) -> None:
        self.queue = queue

    def datagram_received(self, data: bytes, addr: Any) -> None:
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            pass  # a flood is shed rather than buffered


class HorusUdpSource(IngestSource):
    kind: ClassVar[str] = "horus_udp"
    Config: ClassVar[type[SourceConfig]] = HorusUdpConfig
    config: HorusUdpConfig

    async def run(self, emit: Emit) -> None:
        cfg = self.config
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):  # lets horus-gui's own listeners share the port
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind((cfg.host, cfg.port))
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1000)
        transport, _ = await loop.create_datagram_endpoint(lambda: _Protocol(queue), sock=sock)
        self.stats.connected = True
        self.stats.detail = f"listening on UDP {cfg.host}:{cfg.port}"
        try:
            while True:
                await self.handle_datagram(await queue.get(), emit)
        finally:
            transport.close()
            self.stats.connected = False

    async def handle_datagram(self, data: bytes, emit: Emit) -> None:
        self.stats.packet()
        try:
            report = parse_datagram(data, self.name)
        except DatagramError as e:
            self.stats.errors += 1
            log.debug("Horus %s: %s", self.name, e)
            return
        if report is None:
            self.stats.ignored += 1
            return
        await emit(report)
