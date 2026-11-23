"""In-process realtime pub/sub and the `/ws` WebSocket endpoint (ARCHITECTURE §5).

Publishing
----------
Service code is synchronous and usually runs in FastAPI's threadpool (or an ingest thread), so
``publish(msg)`` is thread-safe: it encodes the message in the caller's thread (snapshotting the
data and surfacing encoding errors to the caller) and hands it to the event loop with
``call_soon_threadsafe``. Called on the loop thread, it dispatches immediately.

Prefer ``publish_on_commit(session, msg)`` in services: the message is held on the session and
sent only if the transaction commits, and dropped on rollback. (Messages queued inside a
SAVEPOINT that is rolled back are *not* dropped; don't publish from inside ``begin_nested``.)

A message is a mapping ``{"type": str, "event_id": int | None, "data": ...}``. ``data`` may hold
Pydantic models, datetimes, enums, etc.; it's encoded with pydantic, so UTC datetimes come out as
ISO-8601 with ``Z``.

Delivery rules
--------------
* Messages whose ``event_id`` is the active event are delivered. So are messages with no
  ``event_id`` and all ``event.*`` messages, so clients learn about activation changes.
  Everything else is dropped. Call ``set_active_event()`` when the active event changes (T05).
* ``resource.upsert`` is coalesced per (event, resource id) to at most one per
  ``coalesce_interval`` (1 s). The first one goes out immediately; later ones inside the window
  collapse into one trailing message carrying the latest data.
* Each socket has a bounded queue. A client that falls too far behind is disconnected with code
  1013 so it reconnects and resyncs, rather than letting memory grow.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic_core import to_jsonable_python
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from rem.db import get_sessionmaker, utcnow

log = logging.getLogger(__name__)

COALESCE_TYPES = frozenset({"resource.upsert"})
COALESCE_INTERVAL_S = 1.0
QUEUE_SIZE = 500
# How often an idle socket re-checks that its user is still active / its session still valid.
REVALIDATE_INTERVAL_S = 60.0

WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_TRY_AGAIN = 1013
WS_CLOSE_POLICY = 1008


@dataclass(slots=True)
class Encoded:
    type: str
    event_id: int | None
    key: tuple | None  # coalescing key, or None
    text: str


def encode(msg: Mapping[str, Any]) -> Encoded:
    data = to_jsonable_python(dict(msg))
    mtype = data.get("type")
    if not isinstance(mtype, str) or not mtype:
        raise ValueError("realtime message needs a string 'type'")
    event_id = data.get("event_id")
    key = None
    payload = data.get("data")
    if mtype in COALESCE_TYPES and isinstance(payload, dict) and "id" in payload:
        key = (mtype, event_id, payload["id"])
    return Encoded(mtype, event_id, key, json.dumps(data, separators=(",", ":")))


@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue[str | None] = field(default_factory=lambda: asyncio.Queue(QUEUE_SIZE))
    overflowed: bool = False


class Bus:
    def __init__(
        self, coalesce_interval: float = COALESCE_INTERVAL_S, queue_size: int = QUEUE_SIZE
    ) -> None:
        self.coalesce_interval = coalesce_interval
        self.queue_size = queue_size
        self.active_event_id: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: set[Subscriber] = set()
        self._last_sent: dict[tuple, float] = {}
        self._pending: dict[tuple, Encoded] = {}
        self._timers: dict[tuple, asyncio.TimerHandle] = {}

    # --- lifecycle (loop thread) -------------------------------------------------------------

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def unbind(self) -> None:
        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        self._pending.clear()
        self._last_sent.clear()
        self._subs.clear()
        self._loop = None

    def subscribe(self) -> Subscriber:
        sub = Subscriber(asyncio.Queue(self.queue_size))
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        self._subs.discard(sub)

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    # --- thread-safe entry points ------------------------------------------------------------

    def publish(self, msg: Mapping[str, Any]) -> None:
        self.publish_encoded(encode(msg))

    def publish_encoded(self, enc: Encoded) -> None:
        self._call(self._dispatch, enc)

    def set_active_event(self, event_id: int | None) -> None:
        """Change which event's messages are delivered. Ordered with respect to publish()."""
        if self._loop is None:
            self.active_event_id = event_id
        else:
            self._call(setattr, self, "active_event_id", event_id)

    def _call(self, fn, *args) -> None:
        loop = self._loop
        if loop is None:
            log.debug("realtime bus not bound to a loop; dropping call")
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            fn(*args)
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # loop closed during shutdown
            log.debug("realtime loop closed; dropping call")

    # --- dispatch (loop thread) --------------------------------------------------------------

    def _passes(self, enc: Encoded) -> bool:
        if enc.event_id is None or enc.type.startswith("event."):
            return True
        return enc.event_id == self.active_event_id

    def _dispatch(self, enc: Encoded) -> None:
        if not self._passes(enc):
            return
        key = enc.key
        if key is None:
            self._fanout(enc)
            return
        assert self._loop is not None
        now = self._loop.time()
        last = self._last_sent.get(key)
        if key not in self._pending and (last is None or now - last >= self.coalesce_interval):
            self._last_sent[key] = now
            self._fanout(enc)
            return
        self._pending[key] = enc  # newest wins
        if key not in self._timers:
            when = (last if last is not None else now) + self.coalesce_interval
            self._timers[key] = self._loop.call_at(when, self._flush, key)

    def _flush(self, key: tuple) -> None:
        self._timers.pop(key, None)
        enc = self._pending.pop(key, None)
        if enc is None or self._loop is None:
            return
        self._last_sent[key] = self._loop.time()
        if self._passes(enc):
            self._fanout(enc)

    def _fanout(self, enc: Encoded) -> None:
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait(enc.text)
            except asyncio.QueueFull:
                self._drop_slow(sub)

    def _drop_slow(self, sub: Subscriber) -> None:
        sub.overflowed = True
        self._subs.discard(sub)
        while not sub.queue.empty():
            sub.queue.get_nowait()
        sub.queue.put_nowait(None)  # sentinel: sender closes the socket


bus = Bus()


def publish(msg: Mapping[str, Any]) -> None:
    """Publish a realtime message. Thread-safe; call only after the change is committed."""
    bus.publish(msg)


def set_active_event(event_id: int | None) -> None:
    bus.set_active_event(event_id)


# --- publish after commit ------------------------------------------------------------------

_PENDING_KEY = "rem_realtime_pending"


def publish_on_commit(session: Session, msg: Mapping[str, Any]) -> None:
    """Queue ``msg`` to publish once ``session``'s transaction commits (dropped on rollback)."""
    session.info.setdefault(_PENDING_KEY, []).append(encode(msg))


def pending_mark(session: Session) -> int:
    """How many messages are queued on ``session`` (pass to ``discard_pending_since``)."""
    return len(session.info.get(_PENDING_KEY, ()))


def discard_pending_since(session: Session, mark: int) -> None:
    """Drop messages queued after ``mark``, e.g. after rolling back a SAVEPOINT (T22)."""
    pending = session.info.get(_PENDING_KEY)
    if pending is not None:
        del pending[mark:]


@sa_event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    for enc in session.info.pop(_PENDING_KEY, None) or ():
        bus.publish_encoded(enc)


@sa_event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)


def load_active_event_id() -> int | None:
    from rem.models import Event
    from rem_shared.enums import EventStatus

    try:
        with get_sessionmaker()() as s:
            return s.scalar(select(Event.id).where(Event.status == EventStatus.ACTIVE).limit(1))
    except OperationalError:
        log.warning("database not initialized (run `rem init-db`); no active event")
        return None


# --- WebSocket endpoint ----------------------------------------------------------------------

router = APIRouter()


def _origin_ok(ws: WebSocket) -> bool:
    """Reject cross-origin browser handshakes (cookie auth is otherwise hijackable)."""
    origin = ws.headers.get("origin")
    if not origin:
        return True  # non-browser client
    return urlsplit(origin).netloc.lower() == ws.headers.get("host", "").lower()


def _lookup_user(token: str | None) -> dict | None:
    from rem.auth import user_from_token

    with get_sessionmaker()() as db:
        user = user_from_token(db, token)
        if user is None:
            return None
        return {"id": user.id, "callsign": user.callsign, "role": user.role.value}


@router.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    from rem.auth import COOKIE_NAME

    if not _origin_ok(websocket):
        await websocket.close(code=WS_CLOSE_POLICY)  # before accept, so the handshake gets a 403
        return
    token = websocket.cookies.get(COOKIE_NAME)
    user = await anyio.to_thread.run_sync(_lookup_user, token)
    await websocket.accept()
    if user is None:
        # Accept-then-close so the browser sees 4401 and can redirect to /login.
        await websocket.close(code=WS_CLOSE_UNAUTHORIZED, reason="not authenticated")
        return

    sub = bus.subscribe()
    try:
        hello = {
            "type": "hello",
            "data": {
                "server_time": utcnow(),
                "user": user,
                "active_event_id": bus.active_event_id,
            },
        }
        await websocket.send_text(encode(hello).text)
        sender = asyncio.create_task(_sender(websocket, sub, token))
        receiver = asyncio.create_task(_receiver(websocket))
        done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in (*done, *pending):
            try:
                await t
            except (asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                pass
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unsubscribe(sub)


async def _receiver(websocket: WebSocket) -> None:
    # Clients don't send mutations over the socket; we only read to notice disconnects.
    while True:
        msg = await websocket.receive()
        if msg["type"] == "websocket.disconnect":
            return


async def _sender(websocket: WebSocket, sub: Subscriber, token: str | None) -> None:
    while True:
        try:
            text = await asyncio.wait_for(sub.queue.get(), REVALIDATE_INTERVAL_S)
        except TimeoutError:
            if await anyio.to_thread.run_sync(_lookup_user, token) is None:
                await websocket.close(code=WS_CLOSE_UNAUTHORIZED, reason="session ended")
                return
            continue
        if text is None:
            await websocket.close(code=WS_CLOSE_TRY_AGAIN, reason="client too slow; resync")
            return
        await websocket.send_text(text)
