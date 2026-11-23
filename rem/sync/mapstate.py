"""T32: volunteer map-state mirror to the VPS (``PUT /sync/map-state``, rem_shared/sync.py).

The snapshot is exactly the Pi's own ``GET /api/public/map-state`` (``build_map_state``), so both
apps serve one shape. It is pushed when something on the map changes, at most once every
``min_interval_s`` (5 s), and at least once every ``heartbeat_s`` (30 s) even when nothing changed,
which keeps ``as_of`` fresh: the VPS page warns when it is older than 60 s. A full snapshot every
time (no deltas): ~8 KB gzipped with the Turkey Roll routes and the simulator's resources.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from rem.services import events as event_svc
from rem.services import public_state
from rem.sync.client import Channel
from rem_shared.sync import MAP_STATE_HEARTBEAT_S, MAP_STATE_MIN_INTERVAL_S, MapStatePush

if TYPE_CHECKING:
    from rem.sync.client import SyncClient

MAP_STATE = "mapstate.out"

# Bus messages that can change the map (positions, seats via resource.upsert, routes, markers,
# event activation / settings).
_WAKE_PREFIXES = ("resource.", "tracker.", "marker.", "route.")


def build_map_push(session: Session) -> MapStatePush:
    """The active event's map-state (empty, with ``event_id`` None, when none is active)."""
    event = event_svc.get_active(session)
    if event is None:
        return MapStatePush(event_id=None, state=public_state.build_map_state(session))
    return MapStatePush(
        event_id=event.id, state=public_state.build_map_state(session, event_id=event.id)
    )


def content_signature(push: MapStatePush) -> str:
    """Hash of everything but ``as_of``: unchanged content is only re-sent as a heartbeat."""
    body = push.model_dump(mode="json")
    body["state"].pop("as_of", None)
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def encode_push(push: MapStatePush) -> bytes:
    return gzip.compress(push.model_dump_json().encode(), compresslevel=6)


class MapStateChannel(Channel):
    name = MAP_STATE
    min_interval_s = MAP_STATE_MIN_INTERVAL_S

    def __init__(
        self,
        *,
        heartbeat_s: float = MAP_STATE_HEARTBEAT_S,
        min_interval_s: float = MAP_STATE_MIN_INTERVAL_S,
    ) -> None:
        self.heartbeat_s = heartbeat_s
        self.idle_s = heartbeat_s
        self.min_interval_s = min_interval_s
        self._sent_sig: str | None = None
        self._sent_at: float = 0.0
        self.pushes = 0  # successful pushes (diagnostics / tests)

    def wants(self, msg: dict[str, Any]) -> bool:
        kind = str(msg.get("type") or "")
        return kind == "event.updated" or kind.startswith(_WAKE_PREFIXES)

    def on_feed_reset(self) -> None:
        self._sent_sig = None

    async def run_once(self, client: SyncClient) -> float | None:
        push = await client.db(build_map_push)
        sig = content_signature(push)
        now = asyncio.get_running_loop().time()
        since = now - self._sent_at
        if self._sent_sig == sig and since < self.heartbeat_s:
            return self.heartbeat_s - since  # nothing new: next run is the heartbeat
        await client.request(
            "PUT",
            "/sync/map-state",
            content=encode_push(push),
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        self._sent_sig, self._sent_at = sig, now
        self.pushes += 1
        return self.heartbeat_s
