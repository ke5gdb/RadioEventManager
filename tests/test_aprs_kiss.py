"""APRS parsing and the KISS TCP source (T10).

``fixtures/kiss/frames.json`` holds KISS frames (hex) built from the TNC2 strings next to them by
a standalone AX.25 encoder, i.e. what Direwolf would send on its KISS port for those packets.
"""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rem.ingest import aprs_parse
from rem.ingest.aprs_parse import Ax25Error, decode_ax25, parse_ax25, parse_tnc2
from rem.ingest.kiss_tcp import (
    FEND,
    FESC,
    KissDecoder,
    KissTcpConfig,
    KissTcpSource,
    kiss_encode,
)
from rem_shared.enums import TrackerSourceKind

FIXTURES = json.loads((Path(__file__).parent / "fixtures/kiss/frames.json").read_text())


def frame(name: str) -> bytes:
    """AX.25 payload of a fixture frame (via the KISS decoder)."""
    frames = KissDecoder().feed(bytes.fromhex(FIXTURES[name]["kiss_hex"]))
    assert len(frames) == 1 and frames[0].port == 0 and frames[0].command == 0
    return frames[0].data


# --- AX.25 -> TNC2 -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [k for k, v in FIXTURES.items() if v["tnc2"]])
def test_ax25_to_tnc2_round_trip(name):
    assert decode_ax25(frame(name)).tnc2() == FIXTURES[name]["tnc2"]


def test_ax25_header_details():
    ax = decode_ax25(frame("uncompressed"))
    assert (str(ax.source), str(ax.dest)) == ("N0CALL-3", "APRS")
    assert [(str(a), a.h_bit) for a in ax.path] == [("WIDE1-1", True), ("WIDE2-1", True)]
    # Only the last repeated digipeater gets the '*'.
    assert ax.tnc2_header() == "N0CALL-3>APRS,WIDE1-1,WIDE2-1*"


@pytest.mark.parametrize(
    "mutate,msg",
    [
        (lambda f: f[:10], "truncated"),
        (lambda f: f[:14], "control"),
        (lambda f: f[:14] + b"\x3f\xf0" + f[16:], "not a UI frame"),
        (lambda f: f[:14] + b"\x03\xcf" + f[16:], "not APRS"),
        (lambda f: bytes([ord("a") << 1]) + f[1:], "invalid callsign"),
        (lambda f: f[:6] + bytes([f[6] | 1]) + f[7:], "missing source"),
    ],
)
def test_ax25_rejects_bad_frames(mutate, msg):
    with pytest.raises(Ax25Error, match=msg):
        decode_ax25(mutate(frame("ssid0")))


# --- positions --------------------------------------------------------------------------------


def test_uncompressed():
    r = parse_ax25(frame("uncompressed"), "rf")
    assert r.source_kind == TrackerSourceKind.APRS and r.identifier == "N0CALL-3"
    assert r.lat == pytest.approx(49 + 3.5 / 60) and r.lon == pytest.approx(-(72 + 1.75 / 60))
    assert (r.alt_m, r.course, r.speed_mps, r.reported_at) == (None, None, None, None)
    assert r.raw == FIXTURES["uncompressed"]["tnc2"] and r.source_name == "rf"


def test_uncompressed_with_timestamp_course_speed_altitude():
    r = parse_ax25(frame("uncompressed_ts_csp_alt"))
    assert r.identifier == "W1XYZ-3"
    assert r.course == 88 and r.speed_mps == pytest.approx(36 * 1852 / 3600)
    assert r.alt_m == pytest.approx(1234 * 0.3048)
    # HMS timestamp: right time of day, never more than a few minutes in the future.
    assert r.reported_at.tzinfo is not None
    assert (r.reported_at.hour, r.reported_at.minute, r.reported_at.second) == (23, 45, 17)
    assert r.reported_at <= datetime.now(UTC) + timedelta(minutes=5)


def test_compressed():
    r = parse_ax25(frame("compressed"))
    assert r.identifier == "N0CALL-9"
    assert r.lat == pytest.approx(49.5) and r.lon == pytest.approx(-72.75, abs=1e-5)
    assert r.course == 88 and r.speed_mps == pytest.approx(36.2 * 1852 / 3600, rel=0.01)


def test_mic_e():
    r = parse_ax25(frame("mic_e"))
    assert r.identifier == "KE5ABC-7"
    assert r.lat == pytest.approx(35 + 4.12 / 60) and r.lon == pytest.approx(-(97 + 31.45 / 60))
    assert r.course == 251 and r.speed_mps == pytest.approx(25 * 1852 / 3600)


def test_ssid_zero_has_no_suffix():
    assert parse_ax25(frame("ssid0")).identifier == "KE5ABC"
    # Also when a TNC2 line (APRS-IS) spells it out.
    assert parse_tnc2("ke5abc-0>APRS:!3504.12N/09731.45W>").identifier == "KE5ABC"


@pytest.mark.parametrize("name", ["status", "message", "object"])
def test_non_positions_are_not_reports(name):
    assert parse_ax25(frame(name)) is None


def test_tnc2_lenient_and_course_rules():
    assert parse_tnc2("garbage") is None
    assert parse_tnc2("N0CALL>APRS:T#005,1,2,3,4,5,00000000") is None
    # Course 000 = unknown; 360 = north.
    assert parse_tnc2("N0CALL>APRS:!4903.50N/07201.75W>000/010").course is None
    assert parse_tnc2("N0CALL>APRS:!4903.50N/07201.75W>360/010").course == 0


def test_hms_timestamp_rollover(monkeypatch):
    # Sent at 23:59:50 UTC, parsed at 00:00:10 the next day: belongs to yesterday.
    now = datetime(2026, 11, 23, 0, 0, 10, tzinfo=UTC)
    monkeypatch.setattr(aprs_parse, "utcnow", lambda: now)
    parsed = {
        "raw_timestamp": "235950h",
        "timestamp": int(datetime(2026, 11, 23, 23, 59, 50, tzinfo=UTC).timestamp()),
    }
    assert aprs_parse._timestamp(parsed) == datetime(2026, 11, 22, 23, 59, 50, tzinfo=UTC)
    # Local-time timestamps are not trusted.
    assert aprs_parse._timestamp({"raw_timestamp": "092345/", "timestamp": 1}) is None


# --- KISS framing ------------------------------------------------------------------------------


def test_kiss_escaped_bytes():
    fx = FIXTURES["escaped_status"]
    raw = bytes.fromhex(fx["kiss_hex"])
    payload = bytes.fromhex(fx["ax25_hex"])
    assert FEND in payload and FESC in payload
    assert raw.count(FEND) == 2  # only the delimiters; the payload's FEND is escaped
    frames = KissDecoder().feed(raw)
    assert [f.data for f in frames] == [payload]
    assert kiss_encode(payload) == raw
    assert decode_ax25(payload).info == b">esc \xc0 and \xdb end"


def test_kiss_split_chunks_garbage_and_ports():
    a, b = frame("uncompressed"), frame("mic_e")
    stream = b"junk-before-first-fend" + kiss_encode(a) + kiss_encode(b, port=2)
    stream += bytes([FEND, FEND, FEND])  # empty frames
    stream += bytes([FEND, 0x00, 0x41, FESC, 0x41, FEND])  # bad escape: dropped
    stream += bytes([FEND, 0x00, 0x41, FESC, FEND])  # dangling escape: dropped
    stream += kiss_encode(b"\x01\x02", command=6)  # TNC command frame
    dec = KissDecoder()
    got = []
    for i in range(0, len(stream), 3):  # byte stream split at awkward places
        got += dec.feed(stream[i : i + 3])
    assert [(f.port, f.command, f.data) for f in got] == [
        (0, 0, a),
        (2, 0, b),
        (0, 6, b"\x01\x02"),
    ]


def test_kiss_back_to_back_frames_share_fend():
    a, b = frame("ssid0"), frame("compressed")
    stream = kiss_encode(a) + kiss_encode(b)[1:]  # one FEND between frames
    assert [f.data for f in KissDecoder().feed(stream)] == [a, b]


# --- KISS TCP source end to end ----------------------------------------------------------------


async def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


async def test_kiss_tcp_source_counts_and_reconnects():
    """A fake Direwolf sends some frames, drops the connection, and is reconnected to."""
    connections = []
    payloads = [
        kiss_encode(frame("uncompressed")),
        kiss_encode(frame("status")),
        kiss_encode(b"\x00\x01garbage"),
        kiss_encode(frame("mic_e"), port=1),
    ]

    async def handle(reader, writer):
        connections.append(writer)
        if len(connections) == 1:
            for p in payloads:
                writer.write(p)
            await writer.drain()
            writer.close()  # Direwolf restarts
        else:
            writer.write(kiss_encode(frame("compressed")))
            await writer.drain()
            await reader.read()  # hold open until the client goes away
            writer.close()  # (server.wait_closed() waits for every connection on 3.12+)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    cfg = KissTcpConfig(port=port, reconnect_initial_s=0.01, reconnect_max_s=0.05)
    src = KissTcpSource("rf", cfg)
    got = []

    async def emit(report):
        got.append(report)

    task = asyncio.create_task(src.run(emit))
    try:
        await wait_for(lambda: len(got) == 3)
        assert [r.identifier for r in got] == ["N0CALL-3", "KE5ABC-7", "N0CALL-9"]
        assert all(r.source_name == "rf" for r in got)
        assert len(connections) == 2
        await wait_for(lambda: src.stats.connected)
        s = src.stats
        assert (s.packets, s.ignored, s.errors) == (5, 1, 1)
        assert s.last_packet_at is not None and "connected" in s.detail
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()
    assert not src.stats.connected


async def test_kiss_tcp_port_filter_and_connect_failure():
    # Nothing listening: the source keeps retrying, reports why, and doesn't raise.
    probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = probe.sockets[0].getsockname()[1]
    probe.close()
    await probe.wait_closed()
    src = KissTcpSource("rf", KissTcpConfig(port=port, reconnect_initial_s=0.01))
    task = asyncio.create_task(src.run(lambda r: asyncio.sleep(0)))
    try:
        await wait_for(lambda: src.stats.detail and "failed" in src.stats.detail)
        assert not task.done() and not src.stats.connected
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    src = KissTcpSource("rf", KissTcpConfig(kiss_ports=[1]))
    got = []

    async def emit(report):
        got.append(report)

    for f in KissDecoder().feed(
        kiss_encode(frame("ssid0"), port=0) + kiss_encode(frame("mic_e"), port=1)
    ):
        await src.handle_frame(f, emit)
    assert [r.identifier for r in got] == ["KE5ABC-7"] and src.stats.packets == 1
