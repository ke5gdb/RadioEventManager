"""Caching tile proxy and event-area pre-cache (T19).

``GET /tiles/{z}/{x}/{y}.png`` is served from ``TILE_CACHE_DIR/z/x/y.png``. On a miss the tile is
fetched once from ``TILE_URL`` (concurrent requests for the same tile share one upstream fetch),
stored atomically, and returned. When the upstream is unreachable and the tile is not cached, a
gray placeholder is returned with ``no-store`` so the browser retries later. After a network
error the proxy stops trying upstream for ``OFFLINE_COOLDOWN_S`` so an offline map fills with
placeholders immediately instead of waiting on a timeout per tile.

The pre-cache job downloads every tile covering the event's route bounding boxes (plus a buffer)
for a zoom range. It is rate limited, skips tiles already on disk (so re-running it resumes where
it stopped), persists its progress to ``precache_job.json`` in the cache dir, and refuses to run
against ``tile.openstreetmap.org``, whose tile usage policy forbids bulk downloading
(ARCHITECTURE §6).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import struct
import time
import uuid
import zlib
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import anyio
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import __version__
from rem.config import Settings
from rem.db import utcnow
from rem.models import Event, Route
from rem.services.errors import ServiceError

log = logging.getLogger(__name__)

MAX_ZOOM = 19
MAX_PRECACHE_ZOOM = 18
DEFAULT_TILE_BYTES = 15_000  # typical raster tile; replaced by the real average once tiles exist
OFFLINE_COOLDOWN_S = 30.0
CACHE_CONTROL_TILE = "public, max-age=86400"
CACHE_CONTROL_PLACEHOLDER = "no-store"
JOB_FILE = "precache_job.json"
MAX_LAT = 85.05112878
OSM_BLOCKED_REASON = (
    "Pre-caching is disabled because REM_TILE_URL points at tile.openstreetmap.org, whose tile "
    "usage policy forbids bulk downloading. Normal on-demand browsing still works through the "
    "cache. To pre-cache, set REM_TILE_URL to a tile provider whose terms allow offline caching "
    "(or serve your own tiles) and restart."
)

FetchKind = Literal["fetched", "missing", "error", "offline"]


# --- pure helpers ------------------------------------------------------------------------------


def _png(width: int, height: int, gray: int) -> bytes:
    """A minimal 8-bit grayscale PNG filled with one value (no imaging dependency needed)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = (b"\x00" + bytes([gray]) * width) * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


PLACEHOLDER_PNG = _png(256, 256, 0xDD)


def image_media_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_osm_tile_server(url: str) -> bool:
    """True for tile.openstreetmap.org and its {s}/a/b/c subdomains."""
    host = (urlsplit(url.replace("{s}", "a")).hostname or "").lower()
    return host == "tile.openstreetmap.org" or host.endswith(".tile.openstreetmap.org")


def redact_url(url: str) -> str:
    """Drop the query string (tile providers put API keys there) for display."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query="…" if parts.query else ""))


def user_agent(contact_url: str = "") -> str:
    ua = f"RadioEventManager/{__version__}"
    return f"{ua} (+{contact_url})" if contact_url else ua


def valid_tile(z: int, x: int, y: int, max_zoom: int = MAX_ZOOM) -> bool:
    return 0 <= z <= max_zoom and 0 <= x < 2**z and 0 <= y < 2**z


def tile_xy(lat: float, lon: float, z: int) -> tuple[int, int]:
    """Slippy-map tile containing the point (clamped to the valid Web Mercator range)."""
    n = 2**z
    lat = max(-MAX_LAT, min(MAX_LAT, lat))
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


@dataclass(frozen=True)
class BBox:
    min_lat: float
    min_lon: float
    max_lat: float
    max_lon: float

    @classmethod
    def of_points(cls, points: list[list[float]]) -> BBox:
        lats = [p[0] for p in points]
        lons = [p[1] for p in points]
        return cls(min(lats), min(lons), max(lats), max(lons))

    def buffered(self, km: float) -> BBox:
        dlat = km / 110.574
        widest = max(abs(self.min_lat), abs(self.max_lat))
        dlon = km / (111.320 * max(math.cos(math.radians(min(widest, MAX_LAT))), 1e-6))
        return BBox(
            max(self.min_lat - dlat, -MAX_LAT),
            max(self.min_lon - dlon, -180.0),
            min(self.max_lat + dlat, MAX_LAT),
            min(self.max_lon + dlon, 180.0),
        )

    def as_list(self) -> list[float]:
        return [self.min_lat, self.min_lon, self.max_lat, self.max_lon]


class TilePlan:
    """The union of tiles covering several bounding boxes over a zoom range.

    Overlapping boxes (routes sharing a start) are merged per tile column, so tiles are counted
    and yielded once each without materialising the whole set.
    """

    def __init__(self, bboxes: list[BBox], min_zoom: int, max_zoom: int) -> None:
        self.bboxes = bboxes
        self.min_zoom = min_zoom
        self.max_zoom = max_zoom

    def _rects(self, z: int) -> list[tuple[int, int, int, int]]:
        out = []
        for b in self.bboxes:
            x0, y0 = tile_xy(b.max_lat, b.min_lon, z)  # north-west corner
            x1, y1 = tile_xy(b.min_lat, b.max_lon, z)  # south-east corner
            out.append((x0, x1, y0, y1))
        return out

    def _columns(self, z: int) -> Iterator[tuple[int, list[tuple[int, int]]]]:
        rects = self._rects(z)
        if not rects:
            return
        for x in range(min(r[0] for r in rects), max(r[1] for r in rects) + 1):
            spans = sorted((r[2], r[3]) for r in rects if r[0] <= x <= r[1])
            merged: list[tuple[int, int]] = []
            for lo, hi in spans:
                if merged and lo <= merged[-1][1] + 1:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
                else:
                    merged.append((lo, hi))
            if merged:
                yield x, merged

    def count_zoom(self, z: int) -> int:
        return sum(hi - lo + 1 for _, spans in self._columns(z) for lo, hi in spans)

    def counts(self) -> dict[int, int]:
        return {z: self.count_zoom(z) for z in range(self.min_zoom, self.max_zoom + 1)}

    def total(self) -> int:
        return sum(self.counts().values())

    def __iter__(self) -> Iterator[tuple[int, int, int]]:
        for z in range(self.min_zoom, self.max_zoom + 1):
            for x, spans in self._columns(z):
                for lo, hi in spans:
                    for y in range(lo, hi + 1):
                        yield z, x, y


def event_route_bboxes(session: Session, event_id: int) -> list[BBox]:
    if session.get(Event, event_id) is None:
        raise ServiceError("Event not found", 404)
    geoms = session.scalars(select(Route.geometry_json).where(Route.event_id == event_id)).all()
    boxes = [BBox.of_points(g) for g in geoms if g]
    if not boxes:
        raise ServiceError("This event has no routes to pre-cache; upload GPX routes first", 422)
    return boxes


# --- disk cache --------------------------------------------------------------------------------

_DIGITS = re.compile(r"^\d+$")
_TILE_FILE = re.compile(r"^\d+\.png$")


def _read_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _tile_files(cache_dir: Path, zoom: int | None = None) -> Iterator[tuple[int, Path]]:
    """Every cached tile file (only our z/x/y.png layout is ever touched)."""
    if not cache_dir.is_dir():
        return
    for zdir in cache_dir.iterdir():
        if not (zdir.is_dir() and _DIGITS.match(zdir.name)):
            continue
        z = int(zdir.name)
        if zoom is not None and z != zoom:
            continue
        for xdir in zdir.iterdir():
            if not (xdir.is_dir() and _DIGITS.match(xdir.name)):
                continue
            for f in xdir.iterdir():
                if _TILE_FILE.match(f.name) and f.is_file():
                    yield z, f


def cache_usage(cache_dir: Path) -> dict[int, tuple[int, int]]:
    """{zoom: (tiles, bytes)}."""
    usage: dict[int, list[int]] = {}
    for z, f in _tile_files(cache_dir):
        with contextlib.suppress(FileNotFoundError):
            size = f.stat().st_size
            u = usage.setdefault(z, [0, 0])
            u[0] += 1
            u[1] += size
    return {z: (u[0], u[1]) for z, u in sorted(usage.items())}


def purge_cache(cache_dir: Path, zoom: int | None = None) -> tuple[int, int]:
    """Delete cached tiles (all, or one zoom). Returns (tiles, bytes) removed."""
    tiles = size = 0
    for _, f in list(_tile_files(cache_dir, zoom)):
        with contextlib.suppress(FileNotFoundError):
            size += f.stat().st_size
            f.unlink()
            tiles += 1
    if cache_dir.is_dir():
        for zdir in cache_dir.iterdir():
            if not (zdir.is_dir() and _DIGITS.match(zdir.name)):
                continue
            if zoom is None or zdir.name == str(zoom):
                for xdir in zdir.iterdir():
                    if xdir.is_dir() and _DIGITS.match(xdir.name) and not any(xdir.iterdir()):
                        xdir.rmdir()
                if not any(zdir.iterdir()):
                    zdir.rmdir()
    return tiles, size


# --- precache job ------------------------------------------------------------------------------


@dataclass
class PrecacheJob:
    event_id: int
    min_zoom: int
    max_zoom: int
    buffer_km: float
    bboxes: list[list[float]]  # already buffered
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: str = "running"  # running | done | cancelled | failed | interrupted
    total: int = 0
    done: int = 0
    fetched: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    started_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None
    error: str | None = None

    def plan(self) -> TilePlan:
        return TilePlan([BBox(*b) for b in self.bboxes], self.min_zoom, self.max_zoom)

    def to_json(self) -> dict:
        d = asdict(self)
        for k in ("started_at", "updated_at", "finished_at"):
            d[k] = d[k].isoformat() if d[k] else None
        return d

    @classmethod
    def from_json(cls, d: dict) -> PrecacheJob:
        d = dict(d)
        for k in ("started_at", "updated_at", "finished_at"):
            d[k] = datetime.fromisoformat(d[k]) if d.get(k) else None
        known = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in d.items() if k in known})


class _Abort(Exception):
    pass


class RateLimiter:
    """Spaces calls ``1/rate`` seconds apart across all workers."""

    def __init__(self, rate: float) -> None:
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        if not self.interval:
            return
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
                now = self._next
            self._next = now + self.interval


@dataclass
class FetchResult:
    kind: FetchKind
    data: bytes | None = None
    detail: str = ""


# --- service -----------------------------------------------------------------------------------


class TileService:
    """One per app (``app.state.tiles``); all methods run on the app's event loop."""

    workers = 2
    retries = 3
    retry_backoff_s = 1.0
    max_consecutive_failures = 10
    save_interval_s = 2.0

    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.tile_url = settings.TILE_URL
        self.cache_dir = Path(settings.TILE_CACHE_DIR)
        self.rate = settings.TILE_PRECACHE_RATE
        self.max_tiles = settings.TILE_PRECACHE_MAX_TILES
        self.user_agent = user_agent(settings.CONTACT_URL)
        self.attribution = settings.TILE_ATTRIBUTION
        self.transport = transport  # tests inject httpx.MockTransport before first use
        self._client: httpx.AsyncClient | None = None
        self._inflight: dict[tuple[int, int, int], asyncio.Task[FetchResult]] = {}
        self._offline_until = 0.0
        self.upstream_online: bool | None = None
        self.last_upstream_error: str | None = None
        self.job: PrecacheJob | None = self._load_job()
        self._job_task: asyncio.Task | None = None
        self._cancel_requested = False
        self._last_save = 0.0

    # upstream ------------------------------------------------------------------------------

    @property
    def precache_blocked_reason(self) -> str | None:
        return OSM_BLOCKED_REASON if is_osm_tile_server(self.tile_url) else None

    def tile_path(self, z: int, x: int, y: int) -> Path:
        return self.cache_dir / str(z) / str(x) / f"{y}.png"

    def upstream_url(self, z: int, x: int, y: int) -> str:
        return (
            self.tile_url.replace("{z}", str(z))
            .replace("{x}", str(x))
            .replace("{y}", str(y))
            .replace("{s}", "abc"[(x + y) % 3])
            .replace("{r}", "")
        )

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self.transport,
                timeout=httpx.Timeout(8.0, connect=4.0),
                headers={"User-Agent": self.user_agent},
                follow_redirects=True,
            )
        return self._client

    async def fetch(self, z: int, x: int, y: int) -> FetchResult:
        """Fetch and store one tile; concurrent callers for the same tile share one request."""
        key = (z, x, y)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_store(z, x, y))
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        return await asyncio.shield(task)

    async def _fetch_store(self, z: int, x: int, y: int) -> FetchResult:
        try:
            r = await self._http().get(self.upstream_url(z, x, y))
        except httpx.HTTPError as e:
            detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            self._offline_until = time.monotonic() + OFFLINE_COOLDOWN_S
            self.upstream_online = False
            self.last_upstream_error = detail
            return FetchResult("offline", detail=detail)
        self.upstream_online = True
        self._offline_until = 0.0
        if r.status_code == 404:
            return FetchResult("missing", detail="HTTP 404")
        if r.status_code != 200:
            self.last_upstream_error = f"HTTP {r.status_code}"
            return FetchResult("error", detail=f"HTTP {r.status_code}")
        data = r.content
        if image_media_type(data) is None:
            self.last_upstream_error = "upstream response is not an image"
            return FetchResult("error", detail="upstream response is not an image")
        try:
            await anyio.to_thread.run_sync(_write_atomic, self.tile_path(z, x, y), data)
        except OSError as e:
            log.warning("could not write tile %s/%s/%s: %s", z, x, y, e)
        return FetchResult("fetched", data=data)

    async def get_tile(self, z: int, x: int, y: int) -> tuple[bytes, str]:
        """(data, "hit" | "miss" | "placeholder"); never raises for network trouble."""
        data = await anyio.to_thread.run_sync(_read_file, self.tile_path(z, x, y))
        if data is not None:
            return data, "hit"
        if time.monotonic() < self._offline_until:
            return PLACEHOLDER_PNG, "placeholder"
        res = await self.fetch(z, x, y)
        if res.data is not None:
            return res.data, "miss"
        return PLACEHOLDER_PNG, "placeholder"

    # cache report / purge --------------------------------------------------------------------

    async def usage(self) -> dict[int, tuple[int, int]]:
        return await anyio.to_thread.run_sync(cache_usage, self.cache_dir)

    async def purge(self, zoom: int | None = None) -> tuple[int, int]:
        if self.running:
            raise ServiceError("A pre-cache job is running; cancel it before purging", 409)
        return await anyio.to_thread.run_sync(purge_cache, self.cache_dir, zoom)

    # precache --------------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._job_task is not None and not self._job_task.done()

    def _job_path(self) -> Path:
        return self.cache_dir / JOB_FILE

    def _load_job(self) -> PrecacheJob | None:
        try:
            job = PrecacheJob.from_json(json.loads(self._job_path().read_text("utf-8")))
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, KeyError) as e:
            log.warning("ignoring unreadable %s: %s", self._job_path(), e)
            return None
        if job.state == "running":  # the process stopped mid-job
            job.state = "interrupted"
        return job

    def _save_job(self, job: PrecacheJob, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < self.save_interval_s:
            return
        self._last_save = now
        job.updated_at = utcnow()
        try:
            _write_atomic(self._job_path(), json.dumps(job.to_json()).encode())
        except OSError as e:
            log.warning("could not save pre-cache progress: %s", e)

    def _check_plan(self, plan: TilePlan) -> dict[int, int]:
        if self.precache_blocked_reason:
            raise ServiceError(self.precache_blocked_reason, 409)
        counts = plan.counts()
        total = sum(counts.values())
        if total > self.max_tiles:
            raise ServiceError(
                f"That area needs {total:,} tiles, over the limit of {self.max_tiles:,} "
                "(REM_TILE_PRECACHE_MAX_TILES). Lower max_zoom or buffer_km.",
                422,
            )
        return counts

    async def estimate(
        self, bboxes: list[BBox], min_zoom: int, max_zoom: int, buffer_km: float
    ) -> dict:
        boxes = [b.buffered(buffer_km) for b in bboxes]
        plan = TilePlan(boxes, min_zoom, max_zoom)
        counts = plan.counts()
        total = sum(counts.values())
        reason = self.precache_blocked_reason
        if reason is None and total > self.max_tiles:
            reason = (
                f"{total:,} tiles is over the limit of {self.max_tiles:,} "
                "(REM_TILE_PRECACHE_MAX_TILES). Lower max_zoom or buffer_km."
            )
        cached = cached_bytes = 0
        if total <= self.max_tiles:

            def scan() -> tuple[int, int]:
                n = size = 0
                for z, x, y in plan:
                    try:
                        size += self.tile_path(z, x, y).stat().st_size
                        n += 1
                    except (FileNotFoundError, NotADirectoryError):
                        pass
                return n, size

            cached, cached_bytes = await anyio.to_thread.run_sync(scan)
        avg = round(cached_bytes / cached) if cached >= 20 else DEFAULT_TILE_BYTES
        to_fetch = total - cached
        return {
            "tiles": total,
            "cached": cached,
            "to_fetch": to_fetch,
            "avg_tile_bytes": avg,
            "est_bytes": to_fetch * avg,
            "zooms": [{"zoom": z, "tiles": n} for z, n in counts.items()],
            "allowed": reason is None,
            "reason": reason,
            "max_tiles": self.max_tiles,
        }

    def start(
        self, event_id: int, bboxes: list[BBox], min_zoom: int, max_zoom: int, buffer_km: float
    ) -> PrecacheJob:
        job = PrecacheJob(
            event_id=event_id,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            buffer_km=buffer_km,
            bboxes=[b.buffered(buffer_km).as_list() for b in bboxes],
        )
        return self._launch(job)

    def resume(self) -> PrecacheJob:
        if self.job is None:
            raise ServiceError("There is no pre-cache job to resume", 404)
        old = self.job
        job = PrecacheJob(
            event_id=old.event_id,
            min_zoom=old.min_zoom,
            max_zoom=old.max_zoom,
            buffer_km=old.buffer_km,
            bboxes=old.bboxes,
            id=old.id,
        )
        return self._launch(job)

    def _launch(self, job: PrecacheJob) -> PrecacheJob:
        if self.running:
            raise ServiceError("A pre-cache job is already running", 409)
        job.total = sum(self._check_plan(job.plan()).values())
        self.job = job
        self._cancel_requested = False
        self._save_job(job, force=True)
        self._job_task = asyncio.create_task(self._run(job), name="tile-precache")
        return job

    async def cancel(self) -> PrecacheJob:
        if not self.running or self._job_task is None:
            raise ServiceError("No pre-cache job is running", 409)
        self._cancel_requested = True
        self._job_task.cancel()
        await asyncio.gather(self._job_task, return_exceptions=True)
        assert self.job is not None
        return self.job

    async def _precache_one(self, limiter: RateLimiter, z: int, x: int, y: int) -> FetchResult:
        res = FetchResult("error")
        for attempt in range(self.retries):
            await limiter.acquire()
            res = await self.fetch(z, x, y)
            if res.kind in ("fetched", "missing"):
                return res
            if attempt + 1 < self.retries:
                await asyncio.sleep(self.retry_backoff_s * 2**attempt)
        return res

    async def _run(self, job: PrecacheJob) -> None:
        limiter = RateLimiter(self.rate)
        queue: asyncio.Queue[tuple[int, int, int] | None] = asyncio.Queue(maxsize=64)
        consecutive = 0

        async def produce() -> None:
            for tile in job.plan():
                await queue.put(tile)
            for _ in range(self.workers):
                await queue.put(None)

        async def work() -> None:
            nonlocal consecutive
            while (tile := await queue.get()) is not None:
                if self.tile_path(*tile).exists():
                    job.skipped += 1
                else:
                    res = await self._precache_one(limiter, *tile)
                    if res.kind == "fetched":
                        job.fetched += 1
                        job.bytes += len(res.data or b"")
                        consecutive = 0
                    else:
                        job.failed += 1
                        consecutive = 0 if res.kind == "missing" else consecutive + 1
                        if consecutive >= self.max_consecutive_failures:
                            raise _Abort(res.detail)
                job.done += 1
                self._save_job(job)

        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(produce())
                for _ in range(self.workers):
                    tg.create_task(work())
            job.state = "done"
        except asyncio.CancelledError:
            job.state = "cancelled" if self._cancel_requested else "interrupted"
            raise
        except ExceptionGroup as eg:
            job.state = "failed"
            abort = eg.subgroup(_Abort)
            if abort is not None:
                job.error = (
                    f"Stopped after {self.max_consecutive_failures} failed tiles in a row "
                    f"({abort.exceptions[0]}). Resume when the tile server is reachable; "
                    "tiles already downloaded are kept."
                )
            else:  # pragma: no cover - unexpected bug, keep it visible
                log.error("pre-cache job crashed", exc_info=eg)
                job.error = f"Unexpected error: {eg.exceptions[0]!r}"
        finally:
            job.finished_at = utcnow()
            self._save_job(job, force=True)

    async def aclose(self) -> None:
        if self.running and self._job_task is not None:
            self._job_task.cancel()
            await asyncio.gather(self._job_task, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()
            self._client = None
