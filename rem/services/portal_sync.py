"""Pi side of the portal sync (T22): the database work behind the channels in ``rem/sync/``.

No HTTP and no FastAPI here; ``rem.sync`` makes the calls and runs these functions in a worker
thread, one transaction each (the caller commits).

Guarantees (TASKS T22, protocol in ``rem_shared/sync.py``):

* ``apply_batch`` imports a whole ``SubmissionsBatch`` *and* stores the new cursor in the same
  transaction, so a crash either keeps everything (cards, ``portal_links``, cursor) or nothing,
  and the VPS re-sends the batch. Items at or below the stored cursor are skipped (replays), and
  ``portal_links.remote_submission_id`` (unique) is the backstop against duplicates, e.g. after
  a ``feed_id`` change restarts the feed from 0.
* Repeat submissions (``note`` items) become card notes, deduped by ``note_id`` (kept in the
  note's ``card_events.data_json`` as ``portal_note_id``). A note whose card is already
  ``complete`` opens a new portal card instead ("repeat after close" in ``rem_shared/sync.py``):
  its link has ``remote_submission_id = note_id`` and ``repeat_of_submission_id`` set, and the
  closed card gets a timeline note carrying the ``portal_note_id``.
* Every status push carries ``portal_links.status_seq``, bumped per push attempt, which the VPS
  uses to order updates instead of the Pi's clock.
* Acks and status updates are derived from the cards themselves: a link whose
  ``last_pushed_status`` differs from the card's current status signature is pending. It is
  marked pushed only after the VPS answered, so a lost response simply re-sends (both calls are
  idempotent). ``last_pushed_status`` is NULL until the first successful ack + status push.
* Links with ``local = True`` come from the Pi's own portal (``pi_portal.py``, which creates its
  cards through ``create_portal_card`` too). They have no VPS submission and are never pushed.

``sync_state`` keys: ``portal.feed_id``, ``portal.cursor``, ``portal.event_id`` (last event
pushed), ``portal.last_contact_at``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from rem import realtime
from rem.models import Card, CardEvent, Event, Marker, PortalLink, Resource, Route, SyncState
from rem.schemas import CardCreate, LocationIn
from rem.services import cards as card_svc
from rem.services import events as event_svc
from rem.services import log as log_svc
from rem.services import routes as route_svc
from rem.services.public_state import simplify_indices
from rem_shared.enums import CardEventKind, CardSource, CardStatus, CardType, EventStatus
from rem_shared.sync import (
    MAX_BATCH,
    CardStatusUpdate,
    PortalNote,
    PortalSubmission,
    SubmissionAck,
    SubmissionsBatch,
    SyncEvent,
    SyncRoute,
)

log = logging.getLogger(__name__)

KEY_FEED_ID = "portal.feed_id"
KEY_CURSOR = "portal.cursor"
KEY_EVENT_ID = "portal.event_id"
KEY_LAST_CONTACT = "portal.last_contact_at"

PORTAL_ACTOR = "via portal"  # timeline/log wording for portal-originated notes
ROUTE_SIMPLIFY_M = 15.0  # the portal's route map only needs a coarse line


# --- sync_state -----------------------------------------------------------------------------


def get_state(session: Session, key: str) -> str | None:
    row = session.get(SyncState, key)
    return row.value if row else None


def put_state(session: Session, key: str, value: str | None) -> None:
    row = session.get(SyncState, key)
    if row is None:
        session.add(SyncState(key=key, value=value))
    else:
        row.value = value
    session.flush()


@dataclass
class FeedPosition:
    feed_id: str | None
    cursor: int


def load_feed_position(session: Session) -> FeedPosition:
    raw = get_state(session, KEY_CURSOR)
    return FeedPosition(get_state(session, KEY_FEED_ID), int(raw) if raw else 0)


def reset_feed(session: Session, feed_id: str) -> None:
    """The VPS database was rebuilt (new ``feed_id``): start its feed again from 0."""
    put_state(session, KEY_FEED_ID, feed_id)
    put_state(session, KEY_CURSOR, "0")


def save_last_contact(session: Session, at: datetime) -> None:
    put_state(session, KEY_LAST_CONTACT, at.isoformat())


def load_last_contact(session: Session) -> datetime | None:
    raw = get_state(session, KEY_LAST_CONTACT)
    return datetime.fromisoformat(raw) if raw else None


# --- PUT /sync/event ------------------------------------------------------------------------


def _sync_route(route: Route) -> SyncRoute:
    geom = route.geometry_json or []
    idx = simplify_indices(geom, ROUTE_SIMPLIFY_M)
    return SyncRoute(
        id=route.id,
        name=route.name,
        color=route.color or "#d33",
        geometry=[[round(geom[i][0], 5), round(geom[i][1], 5)] for i in idx],
    )


def build_sync_event(session: Session) -> SyncEvent | None:
    """The event the VPS should show: the active one, else the last one pushed (so that
    deactivating or archiving it reaches the VPS too). None if there is nothing to push."""
    event = event_svc.get_active(session)
    if event is None:
        last = get_state(session, KEY_EVENT_ID)
        event = session.get(Event, int(last)) if last else None
    if event is None or not event.portal_token or len(event.portal_token) < 8:
        return None
    routes = session.scalars(select(Route).where(Route.event_id == event.id).order_by(Route.id))
    return SyncEvent(
        event_id=event.id,
        name=event.name,
        status=event.status,
        portal_token=event.portal_token,
        portal_open=bool(event.portal_open) and event.status == EventStatus.ACTIVE,
        net_control_phone=event.net_control_phone,
        test_mode=bool((event.settings_json or {}).get("portal_test_mode", False)),
        timezone=event.timezone,
        units=event.units,
        routes=[_sync_route(r) for r in routes if r.visible],
    )


def remember_pushed_event(session: Session, event_id: int) -> None:
    if get_state(session, KEY_EVENT_ID) != str(event_id):
        put_state(session, KEY_EVENT_ID, str(event_id))


# --- GET /sync/submissions ------------------------------------------------------------------


class FeedItemError(Exception):
    """A feed item that can't become a card (e.g. its event isn't on this Pi)."""


@dataclass
class BatchResult:
    applied: bool = True  # False: the batch was for another feed position; nothing done
    created: list[int] = field(default_factory=list)  # new card ids (incl. ``repeats``)
    repeats: list[int] = field(default_factory=list)  # cards opened from notes on closed cards
    notes: int = 0
    duplicates: list[str] = field(default_factory=list)  # submission/note ids already here
    replayed: int = 0  # items at or below the stored cursor
    failed: list[str] = field(default_factory=list)
    cursor: int = 0


def _trim(value: str | None, n: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value[:n] or None


def _valid_point(lat: float | None, lon: float | None) -> bool:
    return lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180


def portal_location(session: Session, event: Event, sub: PortalSubmission) -> LocationIn | None:
    """Card location for a submission, with the requester's route hint applied.

    The point is located on the event's routes. If the hinted route passes the point exactly
    once, that pass is used even when other routes are also near (overlapping routes). Otherwise
    the normal rule applies (one candidate is taken, several are left for the operator), and the
    hint is kept in ``location_text``.
    """
    has_point = _valid_point(sub.lat, sub.lon)
    hint: Route | None = None
    if sub.route_id is not None:
        route = session.get(Route, sub.route_id)
        if route is not None and route.event_id == event.id:
            hint = route

    route_id: int | None = None
    mile_m: float | None = None
    if has_point and hint is not None:
        on_hint = [
            c
            for c in route_svc.locate(session, sub.lat, sub.lon, event.id)  # type: ignore[arg-type]
            if c.route_id == hint.id
        ]
        if len(on_hint) == 1:
            route_id, mile_m = hint.id, max(0.0, on_hint[0].distance_m)

    parts: list[str] = []
    if sub.location_text and sub.location_text.strip():
        parts.append(sub.location_text.strip())
    if has_point and sub.accuracy_m is not None:
        parts.append(f"GPS ±{round(sub.accuracy_m)} m")
    if route_id is None:
        hint_name = hint.name if hint is not None else sub.route_name
        if hint_name:
            parts.append(f"rider says route {hint_name}")
    text = _trim("; ".join(parts), 500)
    if not has_point and text is None:
        return None
    return LocationIn(
        lat=sub.lat if has_point else None,
        lon=sub.lon if has_point else None,
        route_id=route_id,
        route_mile_m=mile_m,
        location_text=text,
    )


def _link_for(session: Session, submission_id: str) -> PortalLink | None:
    return session.scalars(
        select(PortalLink).where(PortalLink.remote_submission_id == submission_id)
    ).first()


SOMEONE_ELSE = "someone else (no name given)"


def requester_label(name: str | None, for_someone_else: bool) -> str | None:
    """The card's ``requester_name`` for a portal request: who filled in the form (and owns the
    callback phone), which may not be the rider whose bib it is."""
    name = _trim(name, 100)
    if name is None and for_someone_else:
        return SOMEONE_ELSE
    return name


def create_portal_card(
    session: Session,
    event: Event,
    sub: PortalSubmission,
    *,
    local: bool = False,
    repeat_of_submission_id: str | None = None,
) -> Card:
    """Create a ``source=portal`` card + its ``portal_links`` row for ``sub``.

    The one path for every portal request: T22's import of VPS submissions and the Pi's own
    portal (``rem/services/pi_portal.py``, ``local=True``). The location is resolved through the
    route geometry with the requester's route hint (``portal_location``); ``create_card`` writes
    the timeline + activity log and queues the realtime messages (the board chimes for every
    portal card) to publish after commit."""
    data = CardCreate(
        event_id=event.id,
        type=CardType.SAG,
        subtype=sub.subtype.value,
        bib=_trim(sub.bib, 20),
        party_size=min(max(sub.party_size, 1), 99) if sub.subtype.is_ride else 1,
        requester_name=requester_label(sub.requester_name, sub.for_someone_else),
        callback_phone=_trim(sub.callback_phone, 40),
        source=CardSource.PORTAL,
        description=_trim(sub.description, 4000),
        location=portal_location(session, event, sub),
    )
    change = card_svc.create_card(
        session, data, None, portal_submission_id=None if local else sub.submission_id
    )
    session.add(
        PortalLink(
            event_id=event.id,
            remote_submission_id=sub.submission_id,
            status_token=sub.status_token,
            card_id=change.card.id,
            repeat_of_submission_id=repeat_of_submission_id,
            local=local,
        )
    )
    session.flush()
    return change.card


def _import_submission(session: Session, sub: PortalSubmission) -> int | None:
    """Create the card + portal link. None if this submission is already here."""
    if _link_for(session, sub.submission_id) is not None:
        return None
    event = session.get(Event, sub.event_id)
    if event is None:
        raise FeedItemError(f"event {sub.event_id} does not exist on this Pi")
    return create_portal_card(session, event, sub).id


MAX_REPEAT_CHAIN = 50  # guard against a (corrupt) cycle in repeat_of_submission_id


def _repeat_chain(session: Session, submission_id: str) -> list[PortalLink]:
    """The link of ``submission_id``, then the links of cards opened from repeat requests after
    the previous card was closed, oldest first. Empty if ``submission_id`` isn't here."""
    link = _link_for(session, submission_id)
    if link is None:
        return []
    chain = [link]
    while len(chain) < MAX_REPEAT_CHAIN:
        nxt = session.scalars(
            select(PortalLink)
            .where(PortalLink.repeat_of_submission_id == chain[-1].remote_submission_id)
            .order_by(PortalLink.id.desc())
            .limit(1)
        ).first()
        if nxt is None or nxt in chain:
            break
        chain.append(nxt)
    return chain


def _note_seen(session: Session, note_id: str, card_ids: list[int]) -> bool:
    """``portal_note_id`` dedupe: a note already added to (or opened as a card from) the chain."""
    if _link_for(session, note_id) is not None:
        return True
    entries = session.scalars(
        select(CardEvent).where(
            CardEvent.card_id.in_(card_ids), CardEvent.kind == CardEventKind.NOTE
        )
    ).all()
    return any((e.data_json or {}).get("portal_note_id") == note_id for e in entries)


def _note_on_card(session: Session, card_id: int, text: str, extra: dict) -> None:
    """A portal-attributed timeline note whose ``data_json`` also carries ``extra``."""
    card_svc.add_note(session, card_id, text, None, actor=PORTAL_ACTOR)
    newest = session.scalars(
        select(CardEvent)
        .where(CardEvent.card_id == card_id, CardEvent.kind == CardEventKind.NOTE)
        .order_by(CardEvent.id.desc())
        .limit(1)
    ).one()
    newest.data_json = {**(newest.data_json or {}), **extra}
    session.flush()


def _carried_location(session: Session, card: Card) -> LocationIn | None:
    """The closed card's location, as a LocationIn for the repeat card."""
    has_point = _valid_point(card.lat, card.lon)
    route_id = card.route_id if card.route_mile_m is not None else None
    if route_id is not None and session.get(Route, route_id) is None:
        route_id = None
    marker_id = card.marker_id
    if marker_id is not None and session.get(Marker, marker_id) is None:
        marker_id = None
    if not has_point and route_id is None and marker_id is None and not card.location_text:
        return None
    return LocationIn(
        lat=card.lat if has_point else None,
        lon=card.lon if has_point else None,
        route_id=route_id,
        route_mile_m=card.route_mile_m if route_id is not None else None,
        marker_id=marker_id,
        location_text=_trim(card.location_text, 500),
    )


def _open_repeat_card(
    session: Session, root: PortalLink, prev: PortalLink, prev_card: Card, note: PortalNote
) -> int:
    """A repeat request arrived after ``prev_card`` was completed: open a new portal card."""
    data = CardCreate(
        event_id=prev_card.event_id,
        type=prev_card.type,
        subtype=prev_card.subtype,
        is_medical=prev_card.is_medical,
        bib=prev_card.bib,
        party_size=prev_card.party_size,
        requester_name=prev_card.requester_name,
        callback_phone=prev_card.callback_phone,
        source=CardSource.PORTAL,
        description=_trim(note.text, 4000),
        location=_carried_location(session, prev_card),
    )
    change = card_svc.create_card(session, data, None, portal_submission_id=note.note_id)
    card = change.card
    session.add(
        PortalLink(
            event_id=prev_card.event_id,
            remote_submission_id=note.note_id,
            status_token=root.status_token,  # the token the requester's status page uses
            card_id=card.id,
            repeat_of_submission_id=prev.remote_submission_id,
        )
    )
    session.flush()
    note_repeat(session, prev_card, card, {"portal_note_id": note.note_id})
    return card.id


def note_repeat(session: Session, prev_card: Card, card: Card, prev_extra: dict) -> None:
    """Cross-reference a card opened from a repeat request with the closed card it follows."""
    _note_on_card(
        session,
        card.id,
        f"Repeat request after #{prev_card.number} was closed.",
        {"repeat_of_card_id": prev_card.id},
    )
    _note_on_card(
        session,
        prev_card.id,
        f"Repeat request after this card was closed; opened as #{card.number}.",
        {**prev_extra, "repeat_card_id": card.id},
    )


def _import_note(session: Session, note: PortalNote) -> tuple[bool, int | None]:
    """Import a bib-dedupe repeat. Returns ``(imported, new_card_id)``.

    Normally the note is added to the card the VPS attached it to (or to the newest card opened
    from repeats of it). If that card is already complete on the Pi (the VPS's copy of the status
    lagged behind), a new portal card is opened instead (``new_card_id``). ``(False, None)``: this
    note is already here (``portal_note_id`` dedupe)."""
    chain = _repeat_chain(session, note.submission_id)
    with_card = [lk for lk in chain if lk.card_id is not None]
    if not with_card:
        raise FeedItemError(f"no card for portal submission {note.submission_id}")
    if _note_seen(session, note.note_id, [lk.card_id for lk in with_card]):  # type: ignore[misc]
        return False, None
    tip = with_card[-1]
    card = session.get(Card, tip.card_id)
    assert card is not None
    if card.status == CardStatus.COMPLETE:
        return True, _open_repeat_card(session, chain[0], tip, card, note)
    _note_on_card(session, card.id, note.text, {"portal_note_id": note.note_id})
    return True, None


def _record_failure(session: Session, item_desc: str, event_id: int | None, err: Exception) -> None:
    """Keep a failed item visible to operators: it has already left the VPS feed."""
    log.error("portal item %s could not be imported: %s", item_desc, err)
    eid = event_id
    if eid is None or session.get(Event, eid) is None:
        active = event_svc.get_active(session)
        eid = active.id if active else None
    if eid is None:
        return
    try:
        with session.begin_nested():
            log_svc.add_log(
                session, eid, f"Portal request could not be added as a card ({item_desc}): {err}"
            )
    except Exception:  # pragma: no cover - logging must never break the import
        log.exception("could not log the failed portal item")


def _describe(sub: PortalSubmission) -> str:
    return f"bib {sub.bib}, phone {sub.callback_phone}, {sub.subtype.value}"


def _lock_cursor(session: Session) -> FeedPosition:
    """Take the SQLite write lock first (no-op UPDATE), then read the committed position."""
    session.execute(
        update(SyncState)
        .where(SyncState.key == KEY_CURSOR)
        .values(value=SyncState.value)
        .execution_options(synchronize_session=False)
    )
    return load_feed_position(session)


def apply_batch(session: Session, batch: SubmissionsBatch, after: int) -> BatchResult:
    """Import ``batch`` (fetched with ``after``) and advance the cursor, in one transaction.

    The caller has already handled a ``feed_id`` change (``reset_feed``). If the stored
    position no longer matches what the batch was fetched for, nothing is done.
    """
    pos = _lock_cursor(session)
    result = BatchResult(cursor=pos.cursor)
    if pos.feed_id is not None and pos.feed_id != batch.feed_id:
        result.applied = False
        return result
    if pos.cursor != after:
        log.info("portal batch fetched after %s but cursor is now %s", after, pos.cursor)
    for item in sorted(batch.items, key=lambda i: i.seq):
        if item.seq <= pos.cursor:
            result.replayed += 1
            continue
        mark = realtime.pending_mark(session)
        try:
            with session.begin_nested():
                if item.kind == "submission" and item.submission is not None:
                    card_id = _import_submission(session, item.submission)
                    if card_id is None:
                        result.duplicates.append(item.submission.submission_id)
                    else:
                        result.created.append(card_id)
                elif item.kind == "note" and item.note is not None:
                    imported, new_card = _import_note(session, item.note)
                    if new_card is not None:
                        result.created.append(new_card)
                        result.repeats.append(new_card)
                    elif imported:
                        result.notes += 1
                    else:
                        result.duplicates.append(item.note.note_id)
        except Exception as err:  # one bad item must not block the feed forever
            realtime.discard_pending_since(session, mark)
            if item.submission is not None:
                ident = item.submission.submission_id
                desc, eid = _describe(item.submission), item.submission.event_id
            else:
                ident = item.note.note_id if item.note else f"seq {item.seq}"
                desc = f"repeat request: {item.note.text}" if item.note else f"seq {item.seq}"
                eid = None
            result.failed.append(ident)
            _record_failure(session, desc, eid, err)
    result.cursor = max(pos.cursor, batch.cursor)
    put_state(session, KEY_FEED_ID, batch.feed_id)
    put_state(session, KEY_CURSOR, str(result.cursor))
    return result


# --- POST /sync/ack + /sync/status ----------------------------------------------------------


def status_signature(card: Card, driver: tuple[str | None, str | None] = (None, None)) -> str:
    """What the status page shows, compactly; a change means "push again". ``driver`` is the
    assigned resource's (driver_name, vehicle_desc); it counts only while ``assigned`` (and
    leaves the signature as before when both are empty)."""
    res = card.resolution.value if card.resolution else ""
    rid = card.assigned_resource_id if card.assigned_resource_id is not None else ""
    sig = f"{card.status.value}|{res}|{rid}"
    if card.status == CardStatus.ASSIGNED and any(driver):
        sig += f"|{driver[0] or ''}|{driver[1] or ''}"
    return sig


def _driver_details(
    session: Session, resource_ids: set[int]
) -> dict[int, tuple[str, str | None, str | None]]:
    """resource id -> (name, driver_name, vehicle_desc)."""
    if not resource_ids:
        return {}
    rows = session.execute(
        select(Resource.id, Resource.name, Resource.driver_name, Resource.vehicle_desc).where(
            Resource.id.in_(resource_ids)
        )
    ).all()
    return {rid: (name, driver, vehicle) for rid, name, driver, vehicle in rows}


@dataclass
class PendingPush:
    link_id: int
    submission_id: str
    signature: str
    ack: SubmissionAck | None  # set until the first push succeeded
    update: CardStatusUpdate


def pending_pushes(session: Session, limit: int = MAX_BATCH) -> list[PendingPush]:
    """Portal links whose card changed since the last successful push (oldest change first).

    Bumps each returned link's ``status_seq`` (the caller commits before sending)."""
    rows = session.execute(
        select(PortalLink, Card)
        .join(Card, PortalLink.card_id == Card.id)
        .where(PortalLink.local.is_(False))  # Pi-portal requests have no VPS submission
        .order_by(Card.updated_at)
    ).all()
    details = _driver_details(
        session, {c.assigned_resource_id for _, c in rows if c.assigned_resource_id is not None}
    )

    def driver_of(card: Card) -> tuple[str | None, str | None]:
        d = details.get(card.assigned_resource_id) if card.assigned_resource_id else None
        return (d[1], d[2]) if d is not None else (None, None)

    pending = [
        (link, card)
        for link, card in rows
        if link.last_pushed_status != status_signature(card, driver_of(card))
    ]
    pending = pending[:limit]
    names = {rid: d[0] for rid, d in details.items()}
    out: list[PendingPush] = []
    for link, card in pending:
        rid = card.assigned_resource_id
        driver_name, vehicle = (
            driver_of(card) if card.status == CardStatus.ASSIGNED else (None, None)
        )
        # A new number for every push attempt (committed before the request goes out), so a
        # later push always outranks an earlier one at the VPS, whatever the Pi's clock says.
        link.status_seq = (link.status_seq or 0) + 1
        repeat = link.repeat_of_submission_id
        out.append(
            PendingPush(
                link_id=link.id,
                submission_id=link.remote_submission_id,
                signature=status_signature(card, driver_of(card)),
                ack=(
                    SubmissionAck(
                        submission_id=link.remote_submission_id,
                        card_id=card.id,
                        card_number=card.number,
                        # A repeat card's VPS row gets its own token; nothing to cross-check.
                        status_token=None if repeat else link.status_token,
                        repeat_of=repeat,
                    )
                    if link.last_pushed_status is None
                    else None
                ),
                update=CardStatusUpdate(
                    submission_id=link.remote_submission_id,
                    card_id=card.id,
                    card_number=card.number,
                    status=card.status,
                    resolution=card.resolution,
                    assigned_resource_id=rid,
                    assigned_resource_name=names.get(rid) if rid is not None else None,
                    assigned_at=card.assigned_at,
                    in_route_at=card.in_route_at,
                    completed_at=card.completed_at,
                    changed_at=card.updated_at or card.status_changed_at or card.created_at,
                    status_seq=link.status_seq,
                    assigned_driver_name=_trim(driver_name, 100),
                    assigned_vehicle_desc=_trim(vehicle, 200),
                ),
            )
        )
    session.flush()
    return out


def mark_pushed(session: Session, pushed: list[tuple[int, str]]) -> None:
    """Record ``(link_id, signature)`` pairs the VPS has answered for."""
    for link_id, signature in pushed:
        link = session.get(PortalLink, link_id)
        if link is not None:
            link.last_pushed_status = signature
    session.flush()
