"""The T22 portal channels for ``rem.sync.client.SyncClient`` (protocol: ``rem_shared/sync.py``)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import TYPE_CHECKING, Any

from rem.services import portal_sync as svc
from rem.sync.client import Channel
from rem_shared.sync import (
    MAX_BATCH,
    MAX_WAIT_S,
    AckBatch,
    AckResult,
    StatusBatch,
    StatusResult,
    SubmissionsBatch,
)

if TYPE_CHECKING:
    from rem.sync.client import SyncClient

log = logging.getLogger(__name__)

EVENT = "portal.event"
SUBMISSIONS = "portal.submissions"
STATUS = "portal.status"


class EventChannel(Channel):
    """``PUT /sync/event`` whenever the pushed config changes, and every ``heartbeat_s``."""

    name = EVENT
    heartbeat_s = 300.0
    idle_s = heartbeat_s

    def __init__(self) -> None:
        self._sent_sig: str | None = None
        self._sent_at: float = 0.0

    def wants(self, msg: dict[str, Any]) -> bool:
        return msg.get("type") in ("event.updated", "route.upsert", "route.delete")

    def on_feed_reset(self) -> None:
        self._sent_sig = None

    async def run_once(self, client: SyncClient) -> float | None:
        body = await client.db(svc.build_sync_event)
        if body is None:
            return None
        payload = body.model_dump(mode="json")
        sig = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        now = asyncio.get_running_loop().time()
        if sig == self._sent_sig and now - self._sent_at < self.heartbeat_s:
            return None
        await client.request("PUT", "/sync/event", json_body=payload)
        self._sent_sig, self._sent_at = sig, now
        await client.db(svc.remember_pushed_event, body.event_id)
        return None


class SubmissionsChannel(Channel):
    """Long-poll the submissions feed; every batch is imported with its cursor atomically."""

    name = SUBMISSIONS
    idle_s = 1.0  # pause after a poll the server answered at once with nothing

    def __init__(self, wait_s: float = 25.0) -> None:
        self.wait_s = min(wait_s, MAX_WAIT_S)

    async def run_once(self, client: SyncClient) -> float | None:
        pos = await client.db(svc.load_feed_position)
        loop = asyncio.get_running_loop()
        started = loop.time()
        resp = await client.request(
            "GET",
            "/sync/submissions",
            params={"after": pos.cursor, "wait": self.wait_s, "limit": 100},
            timeout=self.wait_s + 15,
        )
        batch = SubmissionsBatch.model_validate(resp.json())
        if pos.feed_id is not None and batch.feed_id != pos.feed_id:
            log.warning(
                "portal feed_id changed (%s -> %s): VPS database rebuilt; restarting its feed",
                pos.feed_id,
                batch.feed_id,
            )
            await client.db(svc.reset_feed, batch.feed_id)
            client.feed_reset()
            return 0.0
        if batch.items or batch.cursor != pos.cursor or pos.feed_id is None:
            result = await client.db(svc.apply_batch, batch, pos.cursor)
            if result.created or result.notes:
                log.info(
                    "portal: %d new card(s), %d note(s); cursor %d",
                    len(result.created),
                    result.notes,
                    result.cursor,
                )
            if result.created:
                client.wake(STATUS)  # ack them now
        if not batch.items and loop.time() - started < min(1.0, self.wait_s / 2):
            return self.idle_s  # the server didn't hold the poll; don't spin
        return 0.0


class StatusChannel(Channel):
    """Acks new portal cards and pushes status changes of every portal card."""

    name = STATUS
    idle_s = 30.0  # safety net in case a wake was missed
    min_interval_s = 0.5

    def wants(self, msg: dict[str, Any]) -> bool:
        if msg.get("type") != "card.upsert":
            return False
        data = msg.get("data") or {}
        return data.get("source") == "portal" or bool(data.get("portal_submission_id"))

    async def run_once(self, client: SyncClient) -> float | None:
        pending = await client.db(svc.pending_pushes)
        if not pending:
            return None
        acks = [p.ack for p in pending if p.ack is not None]
        if acks:
            resp = await client.request(
                "POST", "/sync/ack", json_body=AckBatch(acks=acks).model_dump(mode="json")
            )
            ack_res = AckResult.model_validate(resp.json())
            if ack_res.mismatched:
                log.warning("portal ack mismatched for %s", ", ".join(ack_res.mismatched))
            if ack_res.unknown:
                log.info("portal doesn't know submissions %s", ", ".join(ack_res.unknown))
        batch = StatusBatch(updates=[p.update for p in pending])
        resp = await client.request("POST", "/sync/status", json_body=batch.model_dump(mode="json"))
        res = StatusResult.model_validate(resp.json())
        if res.stale:
            log.info("portal kept newer status for %s", ", ".join(res.stale))
        await client.db(svc.mark_pushed, [(p.link_id, p.signature) for p in pending])
        return 0.0 if len(pending) >= MAX_BATCH else None
