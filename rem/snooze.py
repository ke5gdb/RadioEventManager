"""Background task that wakes snoozed cards (started from the app lifespan).

About once a second it runs :func:`rem.services.card_snooze.expire_due` in a worker thread. The
query uses the ``snoozed_until`` index and only takes the write lock when something is due.
"""

from __future__ import annotations

import asyncio
import logging

import anyio
from sqlalchemy.orm import Session, sessionmaker

from rem.services import card_snooze

log = logging.getLogger(__name__)

INTERVAL_S = 1.0


class SnoozeScheduler:
    def __init__(self, sessions: sessionmaker[Session], interval: float = INTERVAL_S) -> None:
        self._sessions = sessions
        self.interval = interval
        self._task: asyncio.Task | None = None
        self._failing = False

    def run_once(self) -> list[int]:
        """Wake every due card (one transaction). Returns their ids."""
        with self._sessions() as s, s.begin():
            return card_snooze.expire_due(s)

    async def _run(self) -> None:
        while True:
            try:
                await anyio.to_thread.run_sync(self.run_once)
                self._failing = False
            except Exception:  # keep the loop alive (e.g. DB not initialized yet, busy)
                if not self._failing:
                    log.exception("snooze scheduler: waking cards failed (will keep retrying)")
                self._failing = True
            await asyncio.sleep(self.interval)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="snooze-scheduler")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
