"""Wakes long-polling ``GET /sync/submissions`` requests when a new feed item is committed."""

from __future__ import annotations

import asyncio


class FeedNotifier:
    """Generation-style wakeup: take a ``token()`` *before* checking the DB, then ``wait(token)``.
    A notify that lands between the check and the wait is not lost (the token is already set)."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None

    def _bind(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._event is None:
            self._loop = loop
            self._event = asyncio.Event()
        return self._event

    def token(self) -> asyncio.Event:
        """Call from the event loop."""
        return self._bind()

    async def wait(self, token: asyncio.Event, timeout: float) -> bool:
        try:
            await asyncio.wait_for(token.wait(), timeout)
            return True
        except TimeoutError:
            return False

    def notify(self) -> None:
        """Thread-safe; call after the commit that added feed items."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._fire)
        except RuntimeError:  # loop shut down meanwhile
            pass

    def _fire(self) -> None:
        ev = self._event
        self._event = asyncio.Event()
        if ev is not None:
            ev.set()
