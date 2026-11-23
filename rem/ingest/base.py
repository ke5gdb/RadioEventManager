"""Core ingest types: ``PositionReport`` and the ``IngestSource`` ABC.

A source is a long-running coroutine (``run(emit)``) that turns some feed (a TNC, APRS-IS, a UDP
socket, ...) into ``PositionReport`` objects and ``await emit(report)``s each one. The supervisor
(``rem.ingest.supervisor``) runs it, restarts it with backoff if it crashes, and hands each report
to the dispatcher. Sources should handle their own routine reconnects and keep ``stats`` current;
an exception escaping ``run`` counts as a crash.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from rem.db import utcnow
from rem_shared.enums import TrackerSourceKind


@dataclass(slots=True, frozen=True)
class PositionReport:
    source_kind: TrackerSourceKind
    identifier: str  # e.g. "W1XYZ-3"; normalized to upper case by the dispatcher
    lat: float
    lon: float
    alt_m: float | None = None
    course: float | None = None  # degrees true, 0-359
    speed_mps: float | None = None
    # When the position was valid, if the source said so. None = no timestamp in the packet; the
    # dispatcher uses the receive time.
    reported_at: datetime | None = None
    raw: str | None = None
    source_name: str | None = None


Emit = Callable[[PositionReport], Awaitable[None]]


@dataclass(slots=True)
class SourceStats:
    """Counters a source keeps for ``GET /api/ingest/status``. ``positions`` is counted by the
    supervisor's emit wrapper; sources count the rest."""

    connected: bool = False
    packets: int = 0  # everything received (frames, lines, datagrams), position or not
    positions: int = 0  # position reports emitted
    ignored: int = 0  # well-formed but not a position (status, message, telemetry, ...)
    errors: int = 0  # undecodable input
    last_packet_at: datetime | None = None
    last_position_at: datetime | None = None
    detail: str | None = None  # free text, e.g. "connected to 127.0.0.1:8001"

    def packet(self) -> None:
        self.packets += 1
        self.last_packet_at = utcnow()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SourceConfig(BaseModel):
    """Base for each source kind's ``config_json`` schema (unknown keys are rejected)."""

    model_config = ConfigDict(extra="forbid")


class IngestSource(ABC):
    kind: ClassVar[str]  # registry key, e.g. "kiss_tcp"
    Config: ClassVar[type[SourceConfig]] = SourceConfig

    def __init__(self, name: str, config: SourceConfig | None = None) -> None:
        self._name = name
        self.config = config if config is not None else self.Config()
        self.stats = SourceStats()

    @property
    def name(self) -> str:
        return self._name

    @abstractmethod
    async def run(self, emit: Emit) -> None:
        """Run until cancelled. Returning or raising is treated as the source stopping."""


class QueueSource(IngestSource):
    """In-memory source fed by ``put()`` (used by tests and the simulator, T14)."""

    kind: ClassVar[str] = "memory"

    def __init__(self, name: str = "memory", config: SourceConfig | None = None) -> None:
        super().__init__(name, config)
        self.queue: asyncio.Queue[PositionReport] = asyncio.Queue()

    def put(self, report: PositionReport) -> None:
        self.queue.put_nowait(report)

    async def run(self, emit: Emit) -> None:
        self.stats.connected = True
        try:
            while True:
                report = await self.queue.get()
                self.stats.packet()
                await emit(report)
        finally:
            self.stats.connected = False
