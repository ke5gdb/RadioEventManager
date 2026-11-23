"""Driver relay on the VPS (T33). Protocol: ``rem_shared/sync.py`` ("driver relay").

The Pi pushes each driver link's feed plus the complete list of valid links; drivers' taps are
queued here, long-polled by the Pi, applied there, and the result is recorded back here so the
driver page shows applied / rejected. The VPS keeps only what a driver currently needs
(ARCHITECTURE "Participant data"):

* a pushed feed replaces the stored one entirely, so a completed or reassigned card is gone with
  the Pi's next push; an applied "Complete" removes the card at once, without waiting for it;
* a link missing from the pushed list (revoked, regenerated, event archived) is dropped together
  with its queued actions, and the page gets 404;
* archiving the event drops all of its driver data (``purge_event``);
* a feed the Pi hasn't confirmed for ``PURGE_AFTER_HOURS`` loses its cards (``purge_stale``).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from portal.models import RelayDriverAction, RelayDriverFeed
from rem_shared.enums import DriverActionKind
from rem_shared.public import DriverActionIn, DriverActionResult, DriverFeed
from rem_shared.sync import (
    MAX_BATCH,
    DriverAcksResult,
    DriverActionAcks,
    DriverActionsBatch,
    DriverFeedsPush,
    DriverFeedsResult,
    RelayedDriverAction,
    driver_token_hash,
)

MAX_QUEUED_PER_LINK = 100  # a stuck Pi or a misbehaving page can't grow the queue forever
RECENT_ACTIONS = 50  # as many results as the Pi's own feed carries
QUEUED = "queued"


class DriverRelayError(Exception):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _not_found() -> DriverRelayError:
    return DriverRelayError("Driver link not found or revoked", 404)


def _feed_row(session: Session, token: str) -> RelayDriverFeed:
    row = session.get(RelayDriverFeed, driver_token_hash(token)) if token else None
    if row is None:
        raise _not_found()
    return row


def _result(row: RelayDriverAction) -> DriverActionResult:
    return DriverActionResult(
        action_id=row.action_id,
        card_id=row.card_id,
        kind=row.kind,
        status=row.status,
        reason=row.reason,
        at=row.result_at or row.received_at,
    )


def _drop_links(session: Session, hashes: list[str]) -> int:
    if not hashes:
        return 0
    session.execute(delete(RelayDriverAction).where(RelayDriverAction.token_hash.in_(hashes)))
    return session.execute(
        delete(RelayDriverFeed).where(RelayDriverFeed.token_hash.in_(hashes))
    ).rowcount


# --- Pi -> VPS: feeds -------------------------------------------------------------------------


def put_feeds(session: Session, data: DriverFeedsPush, now: datetime) -> DriverFeedsResult:
    valid = set(data.tokens)
    result = DriverFeedsResult()
    stored = session.scalars(select(RelayDriverFeed)).all()
    by_hash = {row.token_hash: row for row in stored}
    result.removed = _drop_links(session, [h for h in by_hash if h not in valid])
    for h in [h for h in by_hash if h not in valid]:
        del by_hash[h]

    for entry in data.feeds:
        if entry.token_hash not in valid:
            continue  # not a valid link (a push must list every feed it sends)
        row = by_hash.get(entry.token_hash)
        if row is None:
            row = RelayDriverFeed(token_hash=entry.token_hash)
            session.add(row)
            by_hash[entry.token_hash] = row
        row.event_id = entry.event_id
        row.resource_id = entry.feed.resource.id
        row.feed_json = entry.feed.model_dump(mode="json")
        result.stored += 1
    for h, row in by_hash.items():
        if h in valid:
            row.as_of = data.as_of
            row.confirmed_at = now
    result.missing = sorted(valid - by_hash.keys())
    session.flush()
    return result


def purge_event(session: Session, event_id: int) -> None:
    """Drop every driver feed and queued action of an event (archive)."""
    session.execute(delete(RelayDriverAction).where(RelayDriverAction.event_id == event_id))
    session.execute(delete(RelayDriverFeed).where(RelayDriverFeed.event_id == event_id))


def purge_stale(session: Session, now: datetime, after: timedelta) -> int:
    """Clear the cards of feeds the Pi hasn't confirmed for ``after`` and drop old answered
    actions. Returns the number of feeds cleared."""
    cutoff = now - after
    n = 0
    for row in session.scalars(
        select(RelayDriverFeed).where(RelayDriverFeed.confirmed_at < cutoff)
    ):
        if row.feed_json.get("cards"):
            row.feed_json = {**row.feed_json, "cards": []}
            n += 1
    session.execute(
        delete(RelayDriverAction).where(
            RelayDriverAction.status != QUEUED, RelayDriverAction.received_at < cutoff
        )
    )
    return n


# --- driver page ------------------------------------------------------------------------------


def driver_feed(session: Session, token: str) -> DriverFeed:
    """The latest pushed feed, with this VPS's own records of the link's taps on top (queued ones,
    and results the Pi acked before its next feed push)."""
    row = _feed_row(session, token)
    feed = DriverFeed.model_validate(row.feed_json)
    feed.as_of = row.as_of
    local = session.scalars(
        select(RelayDriverAction)
        .where(RelayDriverAction.token_hash == row.token_hash)
        .order_by(RelayDriverAction.seq.desc())
        .limit(RECENT_ACTIONS)
    ).all()
    mine = [_result(a) for a in local]
    seen = {a.action_id for a in mine}
    feed.actions = (mine + [a for a in feed.actions if a.action_id not in seen])[:RECENT_ACTIONS]
    return feed


def queue_action(
    session: Session, token: str, data: DriverActionIn, now: datetime
) -> tuple[DriverActionResult, bool]:
    """Queue a tap for the Pi. Returns ``(result, new)``; a replayed ``action_id`` returns its
    current state (``queued``, or the Pi's answer) and queues nothing."""
    row = _feed_row(session, token)
    kind = DriverActionKind(data.kind)
    note = (data.note or "").strip() or None
    if kind == DriverActionKind.NOTE and not note:
        raise DriverRelayError("Note text is required", 422)
    existing = _existing(session, row.token_hash, data.action_id)
    if existing is not None:
        return existing, False
    queued = session.scalar(
        select(func.count())
        .select_from(RelayDriverAction)
        .where(RelayDriverAction.token_hash == row.token_hash, RelayDriverAction.status == QUEUED)
    )
    if (queued or 0) >= MAX_QUEUED_PER_LINK:
        raise DriverRelayError("Too many taps waiting to be sent; try again shortly", 429)
    action = RelayDriverAction(
        action_id=data.action_id,
        token_hash=row.token_hash,
        event_id=row.event_id,
        card_id=data.card_id,
        kind=kind.value,
        note=note,
        received_at=now,
        status=QUEUED,
    )
    token_hash = row.token_hash
    session.add(action)
    try:
        session.flush()
    except IntegrityError:  # the same tap raced in twice (this is the transaction's only write)
        session.rollback()
        existing = _existing(session, token_hash, data.action_id)
        if existing is None:
            raise
        return existing, False
    return _result(action), True


def _existing(session: Session, token_hash: str, action_id: str) -> DriverActionResult | None:
    row = session.scalar(select(RelayDriverAction).where(RelayDriverAction.action_id == action_id))
    if row is None:
        return None
    if row.token_hash != token_hash:
        raise DriverRelayError("action_id was already used by another driver link", 409)
    return _result(row)


# --- VPS -> Pi: actions -----------------------------------------------------------------------


def pending_actions(session: Session, now: datetime, limit: int = 100) -> DriverActionsBatch:
    rows = session.scalars(
        select(RelayDriverAction)
        .where(RelayDriverAction.status == QUEUED)
        .order_by(RelayDriverAction.seq)
        .limit(min(limit, MAX_BATCH))
    ).all()
    return DriverActionsBatch(
        items=[
            RelayedDriverAction(
                seq=r.seq,
                token_hash=r.token_hash,
                action=DriverActionIn(
                    action_id=r.action_id,
                    card_id=r.card_id,
                    kind=DriverActionKind(r.kind),
                    note=r.note,
                ),
                received_at=r.received_at,
            )
            for r in rows
        ],
        server_time=now,
    )


def apply_acks(session: Session, data: DriverActionAcks, now: datetime) -> DriverAcksResult:
    out = DriverAcksResult()
    for res in data.results:
        row = session.scalar(
            select(RelayDriverAction).where(RelayDriverAction.action_id == res.action_id)
        )
        if row is None:
            out.unknown.append(res.action_id)
            continue
        out.recorded.append(res.action_id)
        if row.status != QUEUED:
            continue  # already answered; the Pi's result for an action id never changes
        if res.status == QUEUED:
            continue
        row.status = res.status
        row.reason = res.reason
        row.result_at = res.at
        row.acked_at = now
        row.note = None  # the Pi has it now; don't keep free text here
        if res.status == "applied":
            _reflect_applied(session, row)
    session.flush()
    return out


def _reflect_applied(session: Session, action: RelayDriverAction) -> None:
    """Show an applied tap in the stored feed before the Pi's next push, and take a completed
    card's details off the VPS right away."""
    feed = session.get(RelayDriverFeed, action.token_hash)
    if feed is None or action.kind == DriverActionKind.NOTE:
        return
    cards = list(feed.feed_json.get("cards") or [])
    if action.kind == DriverActionKind.COMPLETE:
        cards = [c for c in cards if c.get("id") != action.card_id]
    else:
        cards = [{**c, "status": "in_route"} if c.get("id") == action.card_id else c for c in cards]
    feed.feed_json = {**feed.feed_json, "cards": cards}
