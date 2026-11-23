"""Pi-side sync loop with the VPS field relay (T22). Protocol: ``rem_shared/sync.py``.

The Pi only makes outbound HTTPS calls (ARCHITECTURE "Pi <-> VPS"). ``SyncClient`` owns one
HTTP client, the link status shown in the operator header, and a set of **channels**. Each
channel is one direction of traffic:

* ``portal.event``       (out) ``PUT /sync/event`` on activation / change, plus a heartbeat
* ``portal.submissions`` (in)  long-poll ``GET /sync/submissions`` -> cards
* ``portal.status``      (out) ``POST /sync/ack`` + ``POST /sync/status`` for portal cards
* ``mapstate.out``       (out) ``PUT /sync/map-state`` volunteer map mirror (T32, mapstate.py)

T32 adds a map-state-out channel and T33 driver-feeds-out / driver-actions-in channels: subclass
``Channel`` and append an instance in ``default_channels``.

How a channel runs: ``SyncClient`` gives every channel its own worker task (a long-poll must not
hold up pushes), all sharing the HTTP client and link status. A worker calls
``channel.run_once(client)`` repeatedly. Its return value is the delay before the next run:
``0`` = right away, ``None`` = when woken (or after ``channel.idle_s``). A channel is woken by
``client.wake(name)`` or by any realtime bus message its ``wants(msg)`` accepts, so a change is
pushed promptly; ``min_interval_s`` coalesces bursts. An exception backs the channel off
exponentially (``backoff_initial_s`` doubling to ``backoff_max_s``, with jitter); wakes don't cut
a backoff short. A successful run resets it.

Runs only when ``REM_PORTAL_SYNC_URL`` is set (``rem.app`` lifespan).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeVar

import anyio
import httpx
from sqlalchemy.orm import Session, sessionmaker

from rem import __version__, realtime
from rem.config import Settings
from rem.db import utcnow
from rem.schemas import SyncStatusOut
from rem.services import portal_sync as svc

log = logging.getLogger(__name__)

T = TypeVar("T")

GREEN_WITHIN_S = 60.0  # last contact this recent and no error since -> green
RED_AFTER_S = 180.0  # no contact for this long (or never) -> red; in between -> amber
CONTACT_PERSIST_S = 15.0  # write the last-contact time to sync_state at most this often
DEFAULT_TIMEOUT_S = 15.0
_FATAL_STATUS = {401, 403, 503}  # bad secret / sync disabled on the VPS: won't fix itself


class SyncHTTPError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


@dataclass
class LinkState:
    """What the operator header shows (green / amber / red + last contact)."""

    last_contact_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    fatal: bool = False  # the last error was a configuration problem (bad secret, 503)

    def record_ok(self, now: datetime) -> None:
        self.last_contact_at = now
        self.fatal = False

    def record_error(self, message: str, now: datetime, *, fatal: bool = False) -> None:
        self.last_error = message
        self.last_error_at = now
        self.fatal = fatal

    def state(self, now: datetime) -> str:
        if self.last_contact_at is None:
            return "red"
        failing = self.last_error_at is not None and self.last_error_at >= self.last_contact_at
        if failing and self.fatal:
            return "red"
        age = (now - self.last_contact_at).total_seconds()
        if age <= GREEN_WITHIN_S and not failing:
            return "green"
        if age <= RED_AFTER_S:
            return "amber"
        return "red"


class Backoff:
    def __init__(self, initial: float, maximum: float, jitter: float = 0.2) -> None:
        self.initial = initial
        self.maximum = maximum
        self.jitter = jitter
        self._next = initial

    def reset(self) -> None:
        self._next = self.initial

    def next(self) -> float:
        delay = self._next
        self._next = min(self._next * 2, self.maximum)
        return delay * (1 + random.uniform(-self.jitter, self.jitter))


class Channel:
    """One direction of sync traffic. Subclass and override ``run_once`` (and ``wants``)."""

    name: str = "channel"
    idle_s: float = 30.0  # re-run this long after a ``None`` result even without a wake
    min_interval_s: float = 0.0  # at least this long between two runs (coalesces wakes)

    def wants(self, msg: dict[str, Any]) -> bool:
        """Should this realtime bus message wake the channel?"""
        return False

    def on_feed_reset(self) -> None:
        """The VPS database was rebuilt (new ``feed_id``); forget what it was sent."""

    async def run_once(self, client: SyncClient) -> float | None:
        raise NotImplementedError


def default_channels() -> list[Channel]:
    from rem.sync.driver import DriverActionsChannel, DriverFeedsChannel
    from rem.sync.mapstate import MapStateChannel
    from rem.sync.portal import EventChannel, StatusChannel, SubmissionsChannel

    return [
        EventChannel(),
        SubmissionsChannel(),
        StatusChannel(),
        MapStateChannel(),  # T32: map-state out
        DriverFeedsChannel(),  # T33: driver feeds out
        DriverActionsChannel(),  # T33: driver actions in
    ]


class SyncClient:
    def __init__(
        self,
        base_url: str,
        secret: str,
        session_factory: sessionmaker[Session],
        *,
        channels: list[Channel] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 60.0,
        listen_bus: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_factory = session_factory
        self.channels = channels if channels is not None else default_channels()
        self.backoff_initial_s = backoff_initial_s
        self.backoff_max_s = backoff_max_s
        self.listen_bus = listen_bus
        self.link = LinkState()
        self.http = httpx.AsyncClient(
            base_url=self.base_url,
            transport=transport,
            timeout=DEFAULT_TIMEOUT_S,
            headers={
                "Authorization": f"Bearer {secret}",
                "User-Agent": f"RadioEventManager/{__version__} (portal sync)",
            },
        )
        self._wakes: dict[str, asyncio.Event] = {}
        self._tasks: list[asyncio.Task] = []
        self._contact_persisted_at: datetime | None = None
        self.started = False

    @classmethod
    def from_settings(
        cls, settings: Settings, session_factory: sessionmaker[Session], **kw: Any
    ) -> SyncClient:
        return cls(settings.PORTAL_SYNC_URL, settings.PORTAL_SYNC_SECRET, session_factory, **kw)

    # --- helpers for channels ------------------------------------------------------------------

    async def db(self, fn: Callable[..., T], *args: Any) -> T:
        """Run ``fn(session, *args)`` in a worker thread, one transaction, committed."""

        def job() -> T:
            with self.session_factory() as session:
                result = fn(session, *args)
                session.commit()
                return result

        return await anyio.to_thread.run_sync(job)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """One call to the VPS. Updates the link status; raises on transport or HTTP errors.

        ``content`` + ``headers`` send a pre-encoded body instead of ``json_body`` (T32 sends
        its map-state snapshot gzipped)."""
        try:
            resp = await self.http.request(
                method,
                path,
                json=json_body,
                params=params,
                timeout=timeout if timeout is not None else DEFAULT_TIMEOUT_S,
                content=content,
                headers=headers,
            )
        except httpx.HTTPError as e:
            self.link.record_error(f"{type(e).__name__}: {e}".rstrip(": "), utcnow())
            raise
        if resp.status_code >= 400:
            try:
                detail = str(resp.json().get("detail", resp.text))
            except (ValueError, AttributeError):
                detail = resp.text[:200]
            err = SyncHTTPError(resp.status_code, detail)
            self.link.record_error(str(err), utcnow(), fatal=resp.status_code in _FATAL_STATUS)
            raise err
        now = utcnow()
        self.link.record_ok(now)
        await self._persist_contact(now)
        return resp

    async def _persist_contact(self, now: datetime) -> None:
        last = self._contact_persisted_at
        if last is not None and now - last < timedelta(seconds=CONTACT_PERSIST_S):
            return
        self._contact_persisted_at = now
        try:
            await self.db(svc.save_last_contact, now)
        except Exception:  # the link works; a busy DB must not count as a sync failure
            log.warning("could not store the portal last-contact time", exc_info=True)

    def wake(self, name: str | None = None) -> None:
        """Run channel ``name`` (or every channel) soon."""
        for ch_name, ev in self._wakes.items():
            if name is None or ch_name == name:
                ev.set()

    def feed_reset(self) -> None:
        for ch in self.channels:
            ch.on_feed_reset()
        self.wake()

    def status(self, now: datetime | None = None) -> SyncStatusOut:
        now = now or utcnow()
        return SyncStatusOut(
            enabled=True,
            state=self.link.state(now),
            last_contact_at=self.link.last_contact_at,
            last_error=self.link.last_error,
            last_error_at=self.link.last_error_at,
            server_time=now,
        )

    # --- lifecycle -----------------------------------------------------------------------------

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        try:
            self.link.last_contact_at = await self.db(svc.load_last_contact)
        except Exception:
            log.warning("could not load the portal last-contact time", exc_info=True)
        for ch in self.channels:
            self._wakes[ch.name] = asyncio.Event()
        for ch in self.channels:
            self._tasks.append(asyncio.create_task(self._run_channel(ch), name=f"sync:{ch.name}"))
        if self.listen_bus:
            self._tasks.append(asyncio.create_task(self._listen(), name="sync:bus"))
        log.info("portal sync started: %s (%s)", self.base_url, ", ".join(self._wakes))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        await self.http.aclose()
        self.started = False

    async def _run_channel(self, ch: Channel) -> None:
        loop = asyncio.get_running_loop()
        backoff = Backoff(self.backoff_initial_s, self.backoff_max_s)
        wake = self._wakes[ch.name]
        last_run: float | None = None
        failing = False
        while True:
            if last_run is not None and ch.min_interval_s > 0:
                gap = ch.min_interval_s - (loop.time() - last_run)
                if gap > 0:
                    await asyncio.sleep(gap)
            wake.clear()  # before the run, so a wake during it isn't lost
            last_run = loop.time()
            try:
                delay = await ch.run_once(self)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                pause = backoff.next()
                level = logging.DEBUG if failing else logging.WARNING
                is_net = isinstance(e, httpx.HTTPError | SyncHTTPError)
                log.log(
                    level,
                    "sync channel %s failed (%s); retrying in %.1f s",
                    ch.name,
                    e,
                    pause,
                    exc_info=not is_net,
                )
                failing = True
                await asyncio.sleep(pause)
                continue
            if failing:
                log.info("sync channel %s recovered", ch.name)
            failing = False
            backoff.reset()
            timeout = ch.idle_s if delay is None else delay
            if timeout > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout)

    async def _listen(self) -> None:
        """Wake channels on realtime bus messages they care about."""
        bus = realtime.bus  # unbound (tests without the app lifespan): simply never delivers
        while True:
            sub = bus.subscribe()
            try:
                while True:
                    text = await sub.queue.get()
                    if text is None:  # we fell behind; resubscribe and resync everything
                        break
                    try:
                        msg = json.loads(text)
                    except ValueError:
                        continue
                    for ch in self.channels:
                        try:
                            if ch.wants(msg):
                                self.wake(ch.name)
                        except Exception:
                            log.exception("sync channel %s wants() failed", ch.name)
            finally:
                bus.unsubscribe(sub)
            self.wake()
