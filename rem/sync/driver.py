"""The T33 driver relay channels for ``rem.sync.client.SyncClient``.

* ``driver.feeds``   (out) ``PUT /sync/driver/feeds``: the list of valid driver links plus every
  feed that changed since it was last sent; a small heartbeat keeps the VPS's ``as_of`` fresh.
* ``driver.actions`` (in)  long-poll ``GET /sync/driver/actions``, apply each tap in order through
  the T24 service, ``POST /sync/driver/acks`` with the results.

Protocol: ``rem_shared/sync.py`` ("driver relay").
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from typing import TYPE_CHECKING, Any

from rem.db import utcnow
from rem.services import driver_relay as relay
from rem.sync.client import Channel
from rem_shared.public import DriverActionResult
from rem_shared.sync import (
    MAX_BATCH,
    MAX_WAIT_S,
    DriverActionAcks,
    DriverActionsBatch,
    DriverFeedEntry,
    DriverFeedsPush,
    DriverFeedsResult,
)

if TYPE_CHECKING:
    from rem.sync.client import SyncClient

log = logging.getLogger(__name__)

FEEDS = "driver.feeds"
ACTIONS = "driver.actions"

# Bus messages that can change some driver feed (cards, notes, seats, links, event config).
_FEED_MESSAGES = {
    "card.upsert",
    "card.timeline",
    "resource.upsert",
    "resource.delete",
    "event.updated",
}


def _signature(entry: relay.LinkFeed) -> str:
    body = entry.feed.model_dump_json(exclude={"as_of"})
    return hashlib.sha256(f"{entry.event_id}:{body}".encode()).hexdigest()


class DriverFeedsChannel(Channel):
    """Push changed driver feeds and the complete list of valid links."""

    name = FEEDS
    heartbeat_s = 30.0  # re-confirm unchanged feeds this often (the driver page's "as of")
    idle_s = heartbeat_s
    min_interval_s = 2.0  # coalesce bursts of card changes
    max_feeds_per_push = 50

    def __init__(self) -> None:
        self._sent: dict[str, str] = {}  # token hash -> signature of the feed the VPS has
        self._sent_at: float | None = None  # loop time of the last successful push

    def wants(self, msg: dict[str, Any]) -> bool:
        return msg.get("type") in _FEED_MESSAGES

    def on_feed_reset(self) -> None:
        self._sent.clear()
        self._sent_at = None

    async def run_once(self, client: SyncClient) -> float | None:
        entries = await client.db(relay.build_feeds)
        now = asyncio.get_running_loop().time()
        sigs = {e.token_hash: _signature(e) for e in entries}
        changed = [e for e in entries if self._sent.get(e.token_hash) != sigs[e.token_hash]]
        gone = self._sent.keys() - sigs.keys()
        fresh = self._sent_at is not None and now - self._sent_at < self.heartbeat_s
        if not changed and not gone and fresh:
            return None
        batch = changed[: self.max_feeds_per_push]
        body = DriverFeedsPush(
            as_of=utcnow(),
            tokens=list(sigs),
            feeds=[
                DriverFeedEntry(token_hash=e.token_hash, event_id=e.event_id, feed=e.feed)
                for e in batch
            ],
        )
        resp = await client.request(
            "PUT", "/sync/driver/feeds", json_body=body.model_dump(mode="json")
        )
        res = DriverFeedsResult.model_validate(resp.json())
        self._sent = {h: s for h, s in self._sent.items() if h in sigs}
        for e in batch:
            self._sent[e.token_hash] = sigs[e.token_hash]
        for h in res.missing:
            self._sent.pop(h, None)
        self._sent_at = now
        if res.stored or res.removed:
            log.debug(
                "driver relay: %d feed(s) stored, %d link(s) removed", res.stored, res.removed
            )
        if res.missing or len(changed) > len(batch):
            return 0.0
        return None


class DriverActionsChannel(Channel):
    """Long-poll the VPS for queued driver taps, apply them in order, and ack the results."""

    name = ACTIONS
    idle_s = 1.0  # pause after a poll the server answered at once with nothing

    def __init__(self, wait_s: float = 25.0) -> None:
        self.wait_s = min(wait_s, MAX_WAIT_S)

    async def run_once(self, client: SyncClient) -> float | None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        resp = await client.request(
            "GET",
            "/sync/driver/actions",
            params={"wait": self.wait_s, "limit": 100},
            timeout=self.wait_s + 15,
        )
        batch = DriverActionsBatch.model_validate(resp.json())
        if not batch.items:
            if loop.time() - started < min(1.0, self.wait_s / 2):
                return self.idle_s  # the server didn't hold the poll; don't spin
            return 0.0
        results: list[DriverActionResult] = []
        try:
            # In queue order, one transaction each: "Picked up" lands before "Complete", and a
            # failure leaves the rest queued on the VPS for the next poll (re-applying is a no-op).
            for item in sorted(batch.items, key=lambda i: i.seq):
                results.append(await client.db(relay.apply_relayed, item))
        except BaseException:
            if results:
                client.wake(FEEDS)
                with contextlib.suppress(Exception):
                    await self._ack(client, results)
            raise
        client.wake(FEEDS)  # show the new card states to the driver soon
        await self._ack(client, results)
        applied = sum(r.status == "applied" for r in results)
        log.info("driver relay: %d tap(s) applied, %d rejected", applied, len(results) - applied)
        return 0.0

    async def _ack(self, client: SyncClient, results: list[DriverActionResult]) -> None:
        for i in range(0, len(results), MAX_BATCH):
            body = DriverActionAcks(results=results[i : i + MAX_BATCH])
            await client.request(
                "POST", "/sync/driver/acks", json_body=body.model_dump(mode="json")
            )
