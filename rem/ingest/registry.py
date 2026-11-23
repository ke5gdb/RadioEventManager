"""Source kinds that can be configured in ``ingest_sources.kind``.

Each entry is a lazy import path to an ``IngestSource`` subclass whose ``Config`` model validates
``config_json``. Later tasks add their kinds here (T11 ``aprs_is``, T12 ``http``,
T13 ``horus_udp``).
"""

from __future__ import annotations

from importlib import import_module

from rem.ingest.base import IngestSource

KINDS: dict[str, str] = {
    "kiss_tcp": "rem.ingest.kiss_tcp:KissTcpSource",
    "aprs_is": "rem.ingest.aprs_is:AprsIsSource",
    "http": "rem.ingest.http_push:HttpPushSource",
    "horus_udp": "rem.ingest.horus_udp:HorusUdpSource",
}


def known_kinds() -> list[str]:
    return sorted(KINDS)


def source_class(kind: str) -> type[IngestSource]:
    try:
        path = KINDS[kind]
    except KeyError:
        raise KeyError(f"unknown ingest source kind {kind!r}") from None
    module, _, attr = path.partition(":")
    return getattr(import_module(module), attr)
