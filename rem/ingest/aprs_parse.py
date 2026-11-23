"""APRS decoding (T10): AX.25 UI frame (a KISS payload) -> TNC2 text -> ``aprslib`` -> report.

``parse_tnc2`` is shared with the APRS-IS source (T11), which receives TNC2 lines directly.

Only station positions are turned into reports: uncompressed, compressed and Mic-E. Objects and
items are ignored, because their position belongs to the thing named in the packet, not to the
station that sent it. Third-party (``}``) packets are ignored too.

Identifier = source callsign with SSID (``W1XYZ-3``); SSID 0 is written without a suffix.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import aprslib
from aprslib.exceptions import ParseError, UnknownFormat

from rem.db import utcnow
from rem.ingest.base import PositionReport
from rem_shared.enums import TrackerSourceKind

log = logging.getLogger(__name__)

POSITION_FORMATS = frozenset({"uncompressed", "compressed", "mic-e"})
AX25_CONTROL_UI = 0x03
AX25_PID_NO_L3 = 0xF0
_MAX_ADDRESSES = 10  # dest + source + 8 digipeaters
_HMS_ROLLOVER_SLACK = timedelta(minutes=5)
_CALL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ")


class Ax25Error(ValueError):
    """The frame is not a well-formed AX.25 UI frame carrying APRS."""


@dataclass(slots=True, frozen=True)
class Ax25Address:
    call: str
    ssid: int
    h_bit: bool  # "has been repeated" on digipeater addresses

    def __str__(self) -> str:
        return self.call if self.ssid == 0 else f"{self.call}-{self.ssid}"


@dataclass(slots=True, frozen=True)
class Ax25Frame:
    dest: Ax25Address
    source: Ax25Address
    path: tuple[Ax25Address, ...]
    info: bytes

    def tnc2_header(self) -> str:
        parts = [str(self.dest)]
        # TNC2 monitor convention: '*' after the last digipeater that has repeated the frame.
        last_used = max((i for i, a in enumerate(self.path) if a.h_bit), default=-1)
        for i, a in enumerate(self.path):
            parts.append(f"{a}*" if i == last_used else str(a))
        return f"{self.source}>{','.join(parts)}"

    def tnc2(self) -> str:
        return f"{self.tnc2_header()}:{decode_info(self.info)}"


def decode_info(info: bytes) -> str:
    try:
        return info.decode("utf-8")
    except UnicodeDecodeError:
        return info.decode("latin-1")  # never fails; keeps byte values 1:1


def _decode_address(chunk: bytes) -> Ax25Address:
    chars = []
    for b in chunk[:6]:
        if b & 0x01:
            raise Ax25Error("address extension bit set inside callsign")
        c = chr(b >> 1)
        if c not in _CALL_CHARS:
            raise Ax25Error(f"invalid callsign character {c!r}")
        chars.append(c)
    call = "".join(chars).rstrip()
    if not call or " " in call:
        raise Ax25Error("empty or malformed callsign")
    return Ax25Address(call=call, ssid=(chunk[6] >> 1) & 0x0F, h_bit=bool(chunk[6] & 0x80))


def decode_ax25(frame: bytes) -> Ax25Frame:
    """Decode an AX.25 frame (no flags/FCS, as delivered by KISS)."""
    addrs: list[Ax25Address] = []
    i = 0
    while True:
        if i + 7 > len(frame):
            raise Ax25Error("truncated address field")
        addrs.append(_decode_address(frame[i : i + 7]))
        last = frame[i + 6] & 0x01
        i += 7
        if last:
            break
        if len(addrs) >= _MAX_ADDRESSES:
            raise Ax25Error("too many addresses")
    if len(addrs) < 2:
        raise Ax25Error("missing source address")
    if i + 2 > len(frame):
        raise Ax25Error("missing control/PID")
    control, pid = frame[i], frame[i + 1]
    if control & ~0x10 != AX25_CONTROL_UI:  # ignore the poll/final bit
        raise Ax25Error(f"not a UI frame (control 0x{control:02x})")
    if pid != AX25_PID_NO_L3:
        raise Ax25Error(f"not APRS (PID 0x{pid:02x})")
    return Ax25Frame(dest=addrs[0], source=addrs[1], path=tuple(addrs[2:]), info=frame[i + 2 :])


def normalize_callsign(call: str) -> str:
    call = call.strip().upper()
    return call[:-2] if call.endswith("-0") else call


def _timestamp(parsed: dict) -> datetime | None:
    """Packet timestamp, only for the UTC forms (``z`` DHM, ``h`` HMS). Local-time (``/``)
    timestamps can't be placed without knowing the sender's zone, so use receive time."""
    raw = str(parsed.get("raw_timestamp") or "")
    ts = parsed.get("timestamp")
    if not ts or not raw.endswith(("z", "h")):
        return None
    at = datetime.fromtimestamp(int(ts), UTC)
    # aprslib puts HMS times on today's date; one sent just before midnight UTC and parsed just
    # after lands a day ahead. (Other bad times are clamped by the dispatcher.)
    if raw.endswith("h") and at - utcnow() > _HMS_ROLLOVER_SLACK:
        at -= timedelta(days=1)
    return at


def _course(value) -> float | None:
    # APRS course 0 means "unknown"; 360 means due north.
    if value is None:
        return None
    course = float(value)
    if course <= 0 or course > 360:
        return None
    return 0.0 if course == 360 else course


def report_from_parsed(parsed: dict, *, raw: str, source_name: str | None) -> PositionReport | None:
    """Map an ``aprslib.parse`` result to a report, or None if it's not a station position."""
    if parsed.get("format") not in POSITION_FORMATS:
        return None
    lat, lon = parsed.get("latitude"), parsed.get("longitude")
    if lat is None or lon is None:
        return None
    speed_kmh = parsed.get("speed")
    alt = parsed.get("altitude")
    return PositionReport(
        source_kind=TrackerSourceKind.APRS,
        identifier=normalize_callsign(parsed["from"]),
        lat=float(lat),
        lon=float(lon),
        alt_m=float(alt) if alt is not None else None,
        course=_course(parsed.get("course")),
        speed_mps=float(speed_kmh) / 3.6 if speed_kmh is not None else None,
        reported_at=_timestamp(parsed),
        raw=raw,
        source_name=source_name,
    )


def parse_tnc2(line: str | bytes, source_name: str | None = None) -> PositionReport | None:
    """Parse one TNC2-format packet. Returns None for non-position or unparseable packets
    (use ``parse_tnc2_strict`` to tell those apart)."""
    try:
        return parse_tnc2_strict(line, source_name)
    except (ParseError, UnknownFormat):
        return None


def parse_tnc2_strict(line: str | bytes, source_name: str | None = None) -> PositionReport | None:
    """Like ``parse_tnc2`` but lets ``aprslib`` errors propagate, so callers can count them.
    ``UnknownFormat`` = valid packet of a type aprslib doesn't decode (not a position)."""
    if isinstance(line, bytes):
        line = decode_info(line)
    line = line.rstrip("\r\n")
    parsed = aprslib.parse(line)
    return report_from_parsed(parsed, raw=line, source_name=source_name)


def parse_ax25(frame: bytes, source_name: str | None = None) -> PositionReport | None:
    """AX.25 UI frame -> report (None if not a position). Raises ``Ax25Error`` for bad frames
    and ``ParseError`` for undecodable APRS."""
    ax = decode_ax25(frame)
    return parse_tnc2_strict(ax.tnc2(), source_name)
