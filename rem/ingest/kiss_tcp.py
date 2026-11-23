"""Direwolf (or any KISS-over-TCP TNC) receive source (T10).

Connects to ``host:port`` (Direwolf's default KISS port is 8001), splits the byte stream into
KISS frames, decodes each data frame as AX.25/APRS, and emits station positions. The connection
is receive-only: nothing is ever written to the TNC. Connection failures and drops are routine
(Direwolf restarted, radio unplugged), so the source reconnects itself with exponential backoff
instead of crashing to the supervisor.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from dataclasses import dataclass
from typing import ClassVar

from aprslib.exceptions import ParseError, UnknownFormat
from pydantic import Field

from rem.ingest.aprs_parse import Ax25Error, parse_ax25
from rem.ingest.base import Emit, IngestSource, SourceConfig

log = logging.getLogger(__name__)

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD
CMD_DATA = 0x00
MAX_FRAME = 2048  # AX.25 frames are ~330 bytes max; anything bigger is garbage


@dataclass(slots=True, frozen=True)
class KissFrame:
    port: int
    command: int
    data: bytes


class KissDecoder:
    """Incremental KISS de-framer: ``feed()`` bytes, get back complete frames.

    Bytes before the first FEND are discarded (we may connect mid-frame). Empty frames
    (back-to-back FENDs) are skipped. A frame with an invalid or dangling escape is dropped.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._escape = False
        self._bad = False

    def feed(self, chunk: bytes) -> list[KissFrame]:
        frames: list[KissFrame] = []
        for b in chunk:
            if b == FEND:
                if self._in_frame and self._buf and not (self._bad or self._escape):
                    frames.append(self._finish())
                self._reset()
                self._in_frame = True
                continue
            if not self._in_frame or self._bad:
                continue
            if self._escape:
                self._escape = False
                if b == TFEND:
                    self._buf.append(FEND)
                elif b == TFESC:
                    self._buf.append(FESC)
                else:
                    self._bad = True
            elif b == FESC:
                self._escape = True
            else:
                self._buf.append(b)
            if len(self._buf) > MAX_FRAME:
                self._bad = True
        return frames

    def _reset(self) -> None:
        self._buf.clear()
        self._escape = False
        self._bad = False

    def _finish(self) -> KissFrame:
        type_byte = self._buf[0]
        return KissFrame(port=type_byte >> 4, command=type_byte & 0x0F, data=bytes(self._buf[1:]))


def kiss_encode(data: bytes, port: int = 0, command: int = CMD_DATA) -> bytes:
    """Build one KISS frame (used by tests and handy for tools)."""
    out = bytearray([FEND, ((port & 0x0F) << 4) | (command & 0x0F)])
    for b in data:
        if b == FEND:
            out += bytes([FESC, TFEND])
        elif b == FESC:
            out += bytes([FESC, TFESC])
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


class KissTcpConfig(SourceConfig):
    host: str = Field("127.0.0.1", min_length=1)
    port: int = Field(8001, ge=1, le=65535)
    # KISS port numbers to accept (multi-radio Direwolf); empty = all.
    kiss_ports: list[int] = Field(default_factory=list)
    connect_timeout_s: float = Field(10.0, gt=0, le=120)
    reconnect_initial_s: float = Field(1.0, gt=0, le=60)
    reconnect_max_s: float = Field(30.0, gt=0, le=600)


class KissTcpSource(IngestSource):
    kind: ClassVar[str] = "kiss_tcp"
    Config: ClassVar[type[SourceConfig]] = KissTcpConfig
    config: KissTcpConfig

    # A connection that stays up this long resets the reconnect backoff.
    STABLE_AFTER_S: ClassVar[float] = 30.0

    async def run(self, emit: Emit) -> None:
        cfg = self.config
        delay = cfg.reconnect_initial_s
        loop = asyncio.get_running_loop()
        while True:
            where = f"{cfg.host}:{cfg.port}"
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(cfg.host, cfg.port), cfg.connect_timeout_s
                )
            except (OSError, TimeoutError) as e:
                self.stats.connected = False
                self.stats.detail = f"connect to {where} failed: {e or type(e).__name__}"
                log.info("KISS %s: %s; retrying in %.0fs", self.name, self.stats.detail, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, cfg.reconnect_max_s)
                continue

            _enable_keepalive(writer)
            self.stats.connected = True
            self.stats.detail = f"connected to {where}"
            log.info("KISS %s connected to %s", self.name, where)
            t0 = loop.time()
            try:
                await self._read_loop(reader, emit)
                self.stats.detail = f"{where} closed the connection"
            except (OSError, asyncio.IncompleteReadError) as e:
                self.stats.detail = f"connection to {where} lost: {e}"
            finally:
                self.stats.connected = False
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
            log.info("KISS %s: %s", self.name, self.stats.detail)
            if loop.time() - t0 >= self.STABLE_AFTER_S:
                delay = cfg.reconnect_initial_s
            await asyncio.sleep(delay)
            delay = min(delay * 2, cfg.reconnect_max_s)

    async def _read_loop(self, reader: asyncio.StreamReader, emit: Emit) -> None:
        decoder = KissDecoder()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                return
            for frame in decoder.feed(chunk):
                await self.handle_frame(frame, emit)

    async def handle_frame(self, frame: KissFrame, emit: Emit) -> None:
        if frame.command != CMD_DATA:
            return  # TNC parameter/echo frames, not received packets
        if self.config.kiss_ports and frame.port not in self.config.kiss_ports:
            return
        self.stats.packet()
        try:
            report = parse_ax25(frame.data, self.name)
        except UnknownFormat:
            self.stats.ignored += 1
            return
        except (Ax25Error, ParseError) as e:
            self.stats.errors += 1
            log.debug("KISS %s: undecodable frame (%s): %r", self.name, e, frame.data)
            return
        if report is None:
            self.stats.ignored += 1
            return
        await emit(report)


def _enable_keepalive(writer: asyncio.StreamWriter) -> None:
    """Let the OS notice a peer that vanished without closing (e.g. a Pi on Wi-Fi)."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass
