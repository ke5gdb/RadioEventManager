"""VPS side of the Pi <-> VPS sync protocol (rem_shared/sync.py) plus data purging."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from portal.models import FeedEntry, PortalEvent, RateHit, Submission, SubmissionNote
from portal.services import driver as driver_svc
from portal.services import mirror, state
from rem_shared.enums import CardStatus, EventStatus
from rem_shared.sync import (
    AckBatch,
    AckResult,
    CardStatusUpdate,
    FeedItem,
    PortalNote,
    PortalSubmission,
    StatusBatch,
    StatusResult,
    SubmissionAck,
    SubmissionsBatch,
    SyncEvent,
)


def put_event(session: Session, data: SyncEvent, now: datetime) -> PortalEvent:
    """Store the Pi's active event and make it the current one. Archived -> purge its data."""
    # A regenerated token may collide with an older event's row: free it first.
    session.execute(
        update(PortalEvent)
        .where(PortalEvent.portal_token == data.portal_token, PortalEvent.id != data.event_id)
        .values(portal_token=f"retired-{data.event_id}-{int(now.timestamp() * 1000)}")
    )
    ev = session.get(PortalEvent, data.event_id)
    if ev is None:
        ev = PortalEvent(id=data.event_id)
        session.add(ev)
    ev.name = data.name
    ev.status = data.status.value
    ev.portal_token = data.portal_token
    ev.portal_open = data.portal_open
    ev.net_control_phone = data.net_control_phone
    ev.timezone = data.timezone
    ev.units = data.units.value
    ev.test_mode = data.test_mode
    ev.routes_json = [r.model_dump() for r in data.routes]
    ev.updated_at = now
    session.execute(
        update(PortalEvent).where(PortalEvent.id != data.event_id).values(current=False)
    )
    ev.current = data.status != EventStatus.ARCHIVED
    session.flush()
    if data.status == EventStatus.ARCHIVED:
        purge_event(session, data.event_id)
        ev.portal_open = False
        ev.routes_json = []
    return ev


def purge_event(session: Session, event_id: int) -> None:
    """Drop every submission, note and feed entry of an event (ARCHITECTURE "Participant data")."""
    sub_ids = select(Submission.id).where(Submission.event_id == event_id)
    session.execute(delete(SubmissionNote).where(SubmissionNote.submission_id.in_(sub_ids)))
    session.execute(delete(FeedEntry).where(FeedEntry.event_id == event_id))
    session.execute(delete(Submission).where(Submission.event_id == event_id))
    mirror.purge_event(session, event_id)  # T32: the event's volunteer map snapshot
    driver_svc.purge_event(session, event_id)  # T33: driver feeds and queued taps


def purge_expired(session: Session, now: datetime, after: timedelta = timedelta(hours=24)) -> int:
    """Scrub request details ``after`` the card completed; keep the bare status for the status
    page. Also drops old rate-limit rows. Returns the number of submissions scrubbed."""
    cutoff = now - after
    subs = session.scalars(
        select(Submission).where(
            Submission.status == CardStatus.COMPLETE,
            Submission.purged_at.is_(None),
        )
    ).all()
    n = 0
    for sub in subs:
        done_at = sub.completed_at or sub.status_changed_at or sub.submitted_at
        if done_at > cutoff:
            continue
        for attr in (
            "bib",
            "callback_phone",
            "description",
            "lat",
            "lon",
            "accuracy_m",
            "location_text",
            "requester_name",
            "assigned_driver_name",
            "assigned_vehicle_desc",
        ):
            setattr(sub, attr, None)
        sub.purged_at = now
        session.execute(delete(SubmissionNote).where(SubmissionNote.submission_id == sub.id))
        n += 1
    session.execute(delete(RateHit).where(RateHit.at < now - timedelta(days=1)))
    return n


def _submission_out(sub: Submission) -> PortalSubmission:
    return PortalSubmission(
        submission_id=sub.id,
        event_id=sub.event_id,
        status_token=sub.status_token,
        bib=sub.bib or "",
        callback_phone=sub.callback_phone or "",
        subtype=sub.subtype,
        party_size=sub.party_size,
        description=sub.description,
        lat=sub.lat,
        lon=sub.lon,
        accuracy_m=sub.accuracy_m,
        location_text=sub.location_text,
        route_id=sub.route_id,
        route_name=sub.route_name,
        submitted_at=sub.submitted_at,
        requester_name=sub.requester_name,
        for_someone_else=bool(sub.for_someone_else),
    )


def fetch_feed(session: Session, after: int, now: datetime, limit: int = 100) -> SubmissionsBatch:
    """Feed items with ``seq > after`` (oldest first)."""
    rows = session.scalars(
        select(FeedEntry).where(FeedEntry.seq > after).order_by(FeedEntry.seq).limit(limit)
    ).all()
    items: list[FeedItem] = []
    for row in rows:
        if row.kind == "submission":
            sub = session.get(Submission, row.submission_id)
            if sub is not None:
                items.append(
                    FeedItem(seq=row.seq, kind="submission", submission=_submission_out(sub))
                )
        else:
            note = session.get(SubmissionNote, row.note_id) if row.note_id else None
            if note is not None:
                items.append(
                    FeedItem(
                        seq=row.seq,
                        kind="note",
                        note=PortalNote(
                            note_id=note.id,
                            submission_id=note.submission_id,
                            text=note.text,
                            at=note.at,
                        ),
                    )
                )
    # Skipped rows (purged since) still advance the cursor.
    cursor = rows[-1].seq if rows else after
    return SubmissionsBatch(
        feed_id=state.feed_id(session), cursor=cursor, items=items, server_time=now
    )


def _open_followup(session: Session, prev: Submission, new_id: str, now: datetime) -> Submission:
    """The Pi opened a new card from a repeat request (note ``new_id``) after ``prev``'s card was
    closed: add a submission row for it and point ``prev`` at it ("Repeat after close")."""
    note = session.get(SubmissionNote, new_id)
    sub = Submission(
        id=new_id,
        event_id=prev.event_id,
        status_token=secrets.token_urlsafe(18),
        bib=prev.bib,
        callback_phone=prev.callback_phone,
        subtype=prev.subtype,
        party_size=prev.party_size,
        description=note.text if note is not None else None,
        lat=prev.lat,
        lon=prev.lon,
        accuracy_m=prev.accuracy_m,
        location_text=prev.location_text,
        route_id=prev.route_id,
        route_name=prev.route_name,
        submitted_at=note.at if note is not None else now,
        status=CardStatus.REQUESTED.value,
        requester_name=prev.requester_name,
        for_someone_else=prev.for_someone_else,
    )
    session.add(sub)
    prev.followed_by = new_id
    session.flush()
    return sub


def _apply_ack(session: Session, ack: SubmissionAck, now: datetime) -> str:
    """One ack -> ``acked`` | ``unknown`` | ``mismatched`` | ``wait`` (its ``repeat_of`` isn't
    known yet; it may be created by a later ack in the same batch)."""
    sub = session.get(Submission, ack.submission_id)
    prev = session.get(Submission, ack.repeat_of) if ack.repeat_of else None
    if sub is None:
        if not ack.repeat_of:
            return "unknown"
        if prev is None:
            return "wait"
        sub = _open_followup(session, prev, ack.submission_id, now)
    elif prev is not None and prev.followed_by is None:
        prev.followed_by = sub.id
    token_bad = ack.status_token is not None and ack.status_token != sub.status_token
    card_bad = sub.card_id is not None and sub.card_id != ack.card_id
    if token_bad or card_bad:
        return "mismatched"
    sub.card_id = ack.card_id
    if ack.card_number is not None:
        sub.card_number = ack.card_number
    if sub.acked_at is None:
        sub.acked_at = now
    return "acked"


def apply_acks(session: Session, batch: AckBatch, now: datetime) -> AckResult:
    result = AckResult()
    todo = list(batch.acks)
    while todo:  # repeat acks can depend on each other (a chain): retry until no progress
        waiting: list[SubmissionAck] = []
        for ack in todo:
            outcome = _apply_ack(session, ack, now)
            if outcome == "wait":
                waiting.append(ack)
            else:
                getattr(result, outcome).append(ack.submission_id)
        if len(waiting) == len(todo):
            result.unknown.extend(a.submission_id for a in waiting)
            break
        todo = waiting
    return result


def _is_stale(sub: Submission, upd: CardStatusUpdate) -> bool:
    """Order by the Pi's per-card ``status_seq``; fall back to ``changed_at`` without one."""
    if upd.status_seq is not None:
        return sub.status_seq is not None and upd.status_seq <= sub.status_seq
    return sub.status_changed_at is not None and upd.changed_at < sub.status_changed_at


def apply_status(session: Session, batch: StatusBatch) -> StatusResult:
    result = StatusResult()
    for upd in batch.updates:
        sub = session.get(Submission, upd.submission_id)
        if sub is None:
            result.unknown.append(upd.submission_id)
            continue
        if _is_stale(sub, upd):
            result.stale.append(upd.submission_id)
            continue
        if upd.status_seq is not None:
            sub.status_seq = upd.status_seq
        if upd.card_id is not None and sub.card_id is None:
            sub.card_id = upd.card_id
        if upd.card_number is not None:
            sub.card_number = upd.card_number
        sub.status = upd.status.value
        sub.resolution = upd.resolution.value if upd.resolution else None
        sub.assigned_resource_id = upd.assigned_resource_id
        sub.assigned_resource_name = upd.assigned_resource_name
        assigned = upd.status == CardStatus.ASSIGNED  # rider-facing details only while assigned
        sub.assigned_driver_name = upd.assigned_driver_name if assigned else None
        sub.assigned_vehicle_desc = upd.assigned_vehicle_desc if assigned else None
        sub.assigned_at = upd.assigned_at
        sub.in_route_at = upd.in_route_at
        sub.completed_at = upd.completed_at
        sub.status_changed_at = upd.changed_at
        result.applied.append(upd.submission_id)
    return result
