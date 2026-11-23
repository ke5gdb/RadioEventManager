"""Run the configured ingest sources (T09).

Started from the app lifespan. Each ``ingest_sources`` row gets a runner. Enabled rows with a valid
config run as an asyncio task. If ``source.run()`` raises or returns, the runner waits
(exponential backoff, reset once a run has stayed up for ``stable_after_s``) and calls ``run()``
again on the same source object, so its counters accumulate.

Reports go through ``Dispatcher.dispatch`` in a worker thread. Each source's reports are handled
in order, and a slow DB slows only that source's read loop. A failing dispatch is logged and
counted; it does not crash the source.

Config changes made through the API call ``reload_threadsafe(source_id)``, which re-reads that row
and restarts (or stops) only that source.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import anyio
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from rem.db import get_sessionmaker, utcnow
from rem.ingest import registry
from rem.ingest.base import IngestSource, PositionReport
from rem.ingest.dispatcher import Dispatcher, DispatchResult
from rem.models import IngestSource as IngestSourceRow

log = logging.getLogger(__name__)

# Runner states reported by /api/ingest/status.
RUNNING = "running"
BACKOFF = "backoff"
STOPPED = "stopped"
DISABLED = "disabled"
ERROR = "error"  # bad config / unknown kind; not retried until the config changes


@dataclass(eq=False)
class Runner:
    key: int | str  # ingest_sources.id, or "mem:<name>" for attached in-memory sources
    name: str
    kind: str
    enabled: bool
    source: IngestSource | None = None
    task: asyncio.Task | None = None
    state: str = STOPPED
    restarts: int = 0
    last_error: str | None = None
    started_at: datetime | None = None
    next_retry_at: datetime | None = None

    def status(self) -> dict[str, Any]:
        stats = self.source.stats.as_dict() if self.source else {}
        return {
            "id": self.key if isinstance(self.key, int) else None,
            "name": self.name,
            "kind": self.kind,
            "enabled": self.enabled,
            "state": self.state,
            "restarts": self.restarts,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "next_retry_at": self.next_retry_at if self.state == BACKOFF else None,
            "connected": stats.get("connected", False),
            "packets": stats.get("packets", 0),
            "positions": stats.get("positions", 0),
            "ignored": stats.get("ignored", 0),
            "errors": stats.get("errors", 0),
            "last_packet_at": stats.get("last_packet_at"),
            "last_position_at": stats.get("last_position_at"),
            "detail": stats.get("detail"),
        }


def build_source(row: IngestSourceRow) -> IngestSource:
    """Instantiate the source for a config row. Raises KeyError/ValidationError on bad config."""
    cls = registry.source_class(row.kind)
    return cls(row.name, cls.Config.model_validate(row.config_json or {}))


class Supervisor:
    def __init__(
        self,
        dispatcher: Dispatcher | None = None,
        session_factory: sessionmaker[Session] | None = None,
        *,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 60.0,
        stable_after_s: float = 60.0,
    ) -> None:
        self._session_factory = session_factory
        self.dispatcher = dispatcher or Dispatcher(session_factory)
        self.backoff_initial_s = backoff_initial_s
        self.backoff_max_s = backoff_max_s
        self.stable_after_s = stable_after_s
        self.runners: dict[int | str, Runner] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reload_lock = asyncio.Lock()
        self._bg: set[asyncio.Task] = set()

    def _sessions(self) -> sessionmaker[Session]:
        return self._session_factory or get_sessionmaker()

    # --- lifecycle ---------------------------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            rows = await anyio.to_thread.run_sync(self._load_all)
        except OperationalError:
            log.warning("ingest_sources table missing (run `rem init-db`); no sources started")
            rows = []
        for row in rows:
            self._apply(row)

    async def stop(self) -> None:
        for task in list(self._bg):
            task.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await asyncio.gather(*(self._stop_runner(r) for r in list(self.runners.values())))
        self.runners.clear()
        self._loop = None

    def _load_all(self) -> list[IngestSourceRow]:
        with self._sessions()() as s:
            return list(s.scalars(select(IngestSourceRow).order_by(IngestSourceRow.id)))

    def _load_one(self, source_id: int) -> IngestSourceRow | None:
        with self._sessions()() as s:
            return s.get(IngestSourceRow, source_id)

    # --- reloads -----------------------------------------------------------------------------

    async def reload(self, source_id: int) -> None:
        """Re-read one config row and restart, stop, or remove its runner."""
        async with self._reload_lock:
            row = await anyio.to_thread.run_sync(self._load_one, source_id)
            old = self.runners.pop(source_id, None)
            if old is not None:
                await self._stop_runner(old)
            if row is not None:
                self._apply(row)

    def reload_threadsafe(self, source_id: int) -> None:
        """Schedule ``reload`` from any thread (sync API handlers). No-op if not started."""
        loop = self._loop
        if loop is None:
            return

        def _schedule() -> None:
            task = asyncio.ensure_future(self.reload(source_id))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _schedule()
        else:
            loop.call_soon_threadsafe(_schedule)

    def _apply(self, row: IngestSourceRow) -> None:
        runner = Runner(key=row.id, name=row.name, kind=row.kind, enabled=row.enabled)
        self.runners[row.id] = runner
        try:
            runner.source = build_source(row)
        except (KeyError, ValidationError) as e:
            runner.state = ERROR
            runner.last_error = f"invalid config: {e}"
            log.error("ingest source %r: %s", row.name, runner.last_error)
            return
        if not row.enabled:
            runner.state = DISABLED
            return
        self._start_runner(runner)

    # --- in-memory sources (simulator, tests) -------------------------------------------------

    def attach(self, source: IngestSource) -> Runner:
        """Run a source that isn't stored in the DB (e.g. the simulator's ``QueueSource``)."""
        key = f"mem:{source.name}"
        if key in self.runners:
            raise ValueError(f"source {source.name!r} already attached")
        runner = Runner(key=key, name=source.name, kind=source.kind, enabled=True, source=source)
        self.runners[key] = runner
        self._start_runner(runner)
        return runner

    async def detach(self, name: str) -> None:
        runner = self.runners.pop(f"mem:{name}", None)
        if runner is not None:
            await self._stop_runner(runner)

    # --- running -----------------------------------------------------------------------------

    def _start_runner(self, runner: Runner) -> None:
        runner.task = asyncio.get_running_loop().create_task(
            self._run(runner), name=f"ingest:{runner.name}"
        )

    async def _stop_runner(self, runner: Runner) -> None:
        task, runner.task = runner.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if runner.state in (RUNNING, BACKOFF):
            runner.state = STOPPED
        if runner.source is not None:
            runner.source.stats.connected = False

    async def _run(self, runner: Runner) -> None:
        assert runner.source is not None
        source = runner.source
        loop = asyncio.get_running_loop()
        delay = self.backoff_initial_s

        async def emit(report: PositionReport) -> None:
            await self._emit(runner, report)

        while True:
            runner.state = RUNNING
            runner.started_at = utcnow()
            runner.next_retry_at = None
            t0 = loop.time()
            try:
                await source.run(emit)
                runner.last_error = "source stopped unexpectedly"
                log.warning("ingest source %r returned; restarting", runner.name)
            except asyncio.CancelledError:
                runner.state = STOPPED
                raise
            except Exception as e:
                runner.last_error = f"{type(e).__name__}: {e}"
                log.exception("ingest source %r crashed", runner.name)
            source.stats.connected = False
            if loop.time() - t0 >= self.stable_after_s:
                delay = self.backoff_initial_s
            runner.restarts += 1
            runner.state = BACKOFF
            runner.next_retry_at = utcnow() + timedelta(seconds=delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.backoff_max_s)

    async def _emit(self, runner: Runner, report: PositionReport) -> None:
        assert runner.source is not None
        stats = runner.source.stats
        stats.positions += 1
        stats.last_position_at = utcnow()
        if report.source_name is None:
            report = dataclasses.replace(report, source_name=runner.name)
        try:
            await anyio.to_thread.run_sync(self.dispatcher.dispatch, report)
        except Exception:
            log.exception("ingest dispatch failed for %s from %r", report.identifier, runner.name)

    # --- push sources (HTTP) -------------------------------------------------------------------

    def find_push_runner(self, kind: str, api_key: str) -> Runner | None:
        """The running ``kind`` source whose ``api_keys`` contain ``api_key`` (T12)."""
        for runner in self.runners.values():
            src = runner.source
            if (
                runner.kind == kind
                and runner.state == RUNNING
                and src is not None
                and hasattr(src, "accepts")
                and src.accepts(api_key)
            ):
                return runner
        return None

    async def push(self, runner: Runner, reports: list[PositionReport]) -> list[DispatchResult]:
        """Dispatch reports received by a push-style source; counts them in its stats."""
        assert runner.source is not None
        stats = runner.source.stats
        stats.packets += len(reports)
        stats.last_packet_at = utcnow()

        def work() -> list[DispatchResult]:
            out = []
            for rep in reports:
                if rep.source_name is None:
                    rep = dataclasses.replace(rep, source_name=runner.name)
                out.append(self.dispatcher.dispatch(rep))
            return out

        results = await anyio.to_thread.run_sync(work)
        accepted = sum(r.status == "ok" for r in results)
        stats.positions += accepted
        if accepted:
            stats.last_position_at = utcnow()
        stats.errors += sum(r.status == "invalid" for r in results)
        return results

    # --- status ------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        def order(r: Runner) -> tuple:
            return (0, r.key, "") if isinstance(r.key, int) else (1, 0, r.key)

        return {
            "sources": [r.status() for r in sorted(self.runners.values(), key=order)],
            "dispatcher": self.dispatcher.stats.as_dict(),
        }
