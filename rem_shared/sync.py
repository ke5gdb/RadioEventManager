"""Pi <-> VPS sync protocol schemas (VPS side built in T21, Pi client in T22).

Every call goes **from the Pi to the VPS** (ARCHITECTURE "Pi <-> VPS"); the VPS never connects to
the Pi. Each call carries ``Authorization: Bearer <secret>`` (``PORTAL_SYNC_SECRET`` on the VPS,
``REM_PORTAL_SYNC_SECRET`` on the Pi). A VPS with no secret configured answers 503.

    PUT  /sync/event                              SyncEvent       -> SyncOk
    GET  /sync/submissions?after=<cursor>&wait=25                 -> SubmissionsBatch (long-poll)
    POST /sync/ack                                AckBatch        -> AckResult
    POST /sync/status                             StatusBatch     -> StatusResult
    PUT  /sync/map-state                          MapStatePush    -> SyncOk  (T32, may be gzipped)

Semantics the Pi client can rely on:

- ``PUT /sync/event`` makes the pushed event the VPS's *current* event (any other event stops
  accepting submissions). Pushing it with ``status = archived`` purges every submission, note and
  status of that event from the VPS (ARCHITECTURE "Participant data").
- ``GET /sync/submissions`` returns feed items with ``seq > after`` in ``seq`` order. With no items
  it waits up to ``wait`` seconds (max ``MAX_WAIT_S``) for one. ``cursor`` is the value to pass as
  ``after`` next time. Items are never re-sent for a cursor already passed, so the Pi must store
  the cursor in the same transaction that creates the cards. ``submission_id`` is a random string,
  unique forever, so it is safe as ``portal_links.remote_submission_id``. ``feed_id`` identifies the
  VPS database; if it changes (VPS DB rebuilt) the Pi restarts from ``after=0`` and relies on
  ``submission_id`` uniqueness to skip anything it already has.
- A ``note`` item is a repeat submission for a bib that already has an open request (bib dedupe):
  the Pi adds ``note.text`` to the card made from ``note.submission_id``. Its submission item always
  has a lower ``seq``. ``note_id`` is unique, for the Pi's own dedupe.
- **Repeat after close.** The VPS decides bib dedupe from its own copy of the status, which can lag
  behind the Pi. If the card a note belongs to is already ``complete`` on the Pi, the Pi opens a
  NEW ``source=portal`` card from it instead (same bib, phone, request type, party size and
  location; the note text as description). Its portal link uses ``note_id`` as its
  ``submission_id``, and its first ack carries ``repeat_of`` = the submission whose card was closed
  (the newest one in the chain if several repeats happened). On that ack the VPS creates a
  follow-on submission row with id ``note_id`` (details copied from ``repeat_of``, a fresh
  ``status_token``) and links the ``repeat_of`` row to it, so the requester's status page (which
  still uses the original ``status_token``) shows the new card, and later repeats for the bib
  dedupe onto it. Status updates for the new card use ``note_id`` as ``submission_id``. A VPS
  that predates this reports such acks and updates as ``unknown`` (the status page then stays on
  the closed card).
- ``POST /sync/ack`` records ``submission_id -> card_id`` (and card number). It is idempotent:
  re-acking with the same card id is a no-op, acks may arrive in any order, and an ack whose
  ``card_id``/``status_token`` contradicts an earlier one is reported in ``mismatched`` and ignored.
  An ack with ``repeat_of`` whose ``repeat_of`` submission is unknown is reported in ``unknown``.
- ``POST /sync/status`` carries the latest state of portal-originated cards. Updates are ordered by
  ``status_seq``, a per-card number the Pi increases on every push (it does not depend on the Pi's
  clock): an update whose ``status_seq`` is lower than or equal to the stored one is ignored and
  reported in ``stale``, so replays and out-of-order batches are harmless. ``changed_at`` is for
  display only. Backward compatibility: when the update or the stored state has no ``status_seq``
  (an older Pi), the old rule applies: an update whose ``changed_at`` is older than the stored one
  is ``stale``. ``assigned_resource_id`` lets the status page find that SAG in the map-state
  mirror (T32).
- **Driver details** (additive, optional). While a card is ``assigned``, its update also carries
  ``assigned_driver_name`` / ``assigned_vehicle_desc`` (the resource's ``driver_name`` /
  ``vehicle_desc``, e.g. "Jane D." / "white Ford pickup") so the rider's status page can say
  "SAG 3 · driver Jane D. · white Ford pickup". They are None in every other status, and the Pi
  re-pushes when they change during ``assigned``. The VPS stores them on the submission row and
  purges them with the other card details (24 h after complete, and on archive). They are never
  part of the map-state mirror. An old Pi omits them (None); an old VPS ignores them.
- **Requester** (additive, optional). ``PortalSubmission.requester_name`` /
  ``for_someone_else``: who filled in the form, which may not be the rider whose ``bib`` it is
  (the callback phone is the requester's). Bib dedupe stays per rider bib. Purged like the phone.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from rem_shared.enums import CardStatus, CardSubtype, EventStatus, Resolution, Units
from rem_shared.public import DriverActionIn, DriverActionResult, DriverFeed, MapState

SYNC_PROTOCOL_VERSION = 1
MAX_WAIT_S = 30  # longest long-poll the VPS will hold open
MAX_BATCH = 500  # most items/acks/updates in one call


# --- PUT /sync/event ------------------------------------------------------------------------------


class SyncRoute(BaseModel):
    id: int  # the Pi's route id (sent back as the submission's route hint)
    name: str
    color: str = "#d33"
    geometry: list[list[float]] = []  # simplified [[lat, lon], ...] for the portal's map


class SyncEvent(BaseModel):
    event_id: int  # the Pi's event id
    name: str
    status: EventStatus
    portal_token: str = Field(min_length=8, max_length=64)
    portal_open: bool = False
    net_control_phone: str | None = None
    timezone: str = "UTC"
    units: Units = Units.MI
    test_mode: bool = False  # additive: portal skips per-IP rate limits for this event
    routes: list[SyncRoute] = []


class SyncOk(BaseModel):
    ok: bool = True
    server_time: datetime
    protocol: int = SYNC_PROTOCOL_VERSION


# --- GET /sync/submissions ------------------------------------------------------------------------


class PortalSubmission(BaseModel):
    submission_id: str
    event_id: int
    status_token: str
    bib: str
    callback_phone: str
    subtype: CardSubtype
    party_size: int = 1  # riders needing a ride; always 1 for assist.* requests
    description: str | None = None
    lat: float | None = None
    lon: float | None = None
    accuracy_m: float | None = (
        None  # browser geolocation accuracy; None if the pin was placed by hand
    )
    location_text: str | None = None
    route_id: int | None = None  # "which route are you riding?" hint (a SyncRoute.id)
    route_name: str | None = None
    submitted_at: datetime
    # Additive: who filled in the form (may differ from the rider ``bib``). Old VPS: None/False.
    requester_name: str | None = None
    for_someone_else: bool = False


class PortalNote(BaseModel):
    note_id: str
    submission_id: str
    text: str
    at: datetime


FeedItemKind = Literal["submission", "note"]


class FeedItem(BaseModel):
    seq: int
    kind: FeedItemKind
    submission: PortalSubmission | None = None  # set when kind == "submission"
    note: PortalNote | None = None  # set when kind == "note"


class SubmissionsBatch(BaseModel):
    feed_id: str
    cursor: int
    items: list[FeedItem] = []
    server_time: datetime


# --- POST /sync/ack -------------------------------------------------------------------------------


class SubmissionAck(BaseModel):
    submission_id: str
    card_id: int
    card_number: int | None = None
    status_token: str | None = None  # optional cross-check against the VPS's token
    # Additive: set when the card was opened from a repeat request (``submission_id`` is then the
    # note's ``note_id``) after the card of ``repeat_of`` was closed. See "Repeat after close".
    repeat_of: str | None = None


class AckBatch(BaseModel):
    acks: list[SubmissionAck] = Field(default=[], max_length=MAX_BATCH)


class AckResult(BaseModel):
    acked: list[str] = []
    unknown: list[str] = []
    mismatched: list[str] = []


# --- POST /sync/status ----------------------------------------------------------------------------


class CardStatusUpdate(BaseModel):
    submission_id: str
    card_id: int | None = None
    card_number: int | None = None
    status: CardStatus
    resolution: Resolution | None = None
    assigned_resource_id: int | None = None
    assigned_resource_name: str | None = None
    assigned_at: datetime | None = None
    in_route_at: datetime | None = None
    completed_at: datetime | None = None
    changed_at: datetime  # Pi time of this state; display only (ordering key if no status_seq)
    # Additive: per-card push counter, strictly increasing; the VPS's ordering key. None = old Pi.
    status_seq: int | None = Field(default=None, ge=0)
    # Additive, rider-facing details of the assigned SAG (see "Driver details" above). Sent only
    # while the card is ``assigned``; None otherwise or from an old Pi.
    assigned_driver_name: str | None = Field(default=None, max_length=100)
    assigned_vehicle_desc: str | None = Field(default=None, max_length=200)


class StatusBatch(BaseModel):
    updates: list[CardStatusUpdate] = Field(default=[], max_length=MAX_BATCH)


class StatusResult(BaseModel):
    applied: list[str] = []
    stale: list[str] = []
    unknown: list[str] = []


# --- PUT /sync/map-state (T32) --------------------------------------------------------------------
# The volunteer map mirror. The Pi pushes its full ``GET /api/public/map-state`` snapshot when
# something changes (at most every ``MAP_STATE_MIN_INTERVAL_S``) and at least every
# ``MAP_STATE_HEARTBEAT_S`` so ``state.as_of`` stays fresh; the VPS keeps only the latest one and
# serves ``state`` unchanged at its own ``GET /api/public/map-state``. A full snapshot is ~8-10 KB
# gzipped with the Turkey Roll routes, so there are no deltas. The body may be sent with
# ``Content-Encoding: gzip``. ``event_id`` is the Pi's event (None = no active event: the VPS map
# is empty). A snapshot for an event the VPS knows as archived is dropped, not stored.

MAP_STATE_MIN_INTERVAL_S = 5.0
MAP_STATE_HEARTBEAT_S = 30.0
MAP_STATE_MAX_BYTES = 4_000_000  # decompressed body limit on the VPS


class MapStatePush(BaseModel):
    event_id: int | None = None
    state: MapState


# --- driver relay (T33) ---------------------------------------------------------------------------
#
#   PUT  /sync/driver/feeds                  DriverFeedsPush   -> DriverFeedsResult
#   GET  /sync/driver/actions?wait=25                          -> DriverActionsBatch (long-poll)
#   POST /sync/driver/acks                   DriverActionAcks  -> DriverAcksResult
#
# - Driver link tokens never travel in sync calls: the Pi sends ``driver_token_hash(token)`` and
#   the VPS looks a page's token up by its hash, so the VPS database holds no usable link.
# - ``PUT /sync/driver/feeds``: ``tokens`` is the COMPLETE list of currently valid links. The VPS
#   drops every stored feed (and its queued actions) not listed, so a revoked link 404s after the
#   next push. ``feeds`` holds new or changed feeds only; each replaces the stored one entirely,
#   which is how a completed or reassigned card leaves the VPS. Every listed feed is current as of
#   ``as_of`` (Pi time), which the VPS serves as the feed's ``as_of``. ``missing`` lists tokens the
#   VPS has no feed for (e.g. its database was rebuilt): the Pi sends those in full next time.
# - ``GET /sync/driver/actions``: every queued (not yet acked) action, oldest first. With none it
#   waits up to ``wait`` seconds. There is no cursor: an action is re-sent until it is acked, and
#   the Pi applies by ``action_id`` idempotently, so a lost ack is harmless.
# - ``POST /sync/driver/acks``: the Pi's result per action (``applied`` / ``rejected`` + reason),
#   shown to the driver page in its feed's ``actions``. Re-acking is a no-op; unknown ids (purged
#   meanwhile) are reported and ignored.


def driver_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class DriverFeedEntry(BaseModel):
    token_hash: str = Field(min_length=64, max_length=64)
    event_id: int
    feed: DriverFeed


class DriverFeedsPush(BaseModel):
    as_of: datetime
    tokens: list[str] = Field(default=[], max_length=MAX_BATCH)  # every valid link's hash
    feeds: list[DriverFeedEntry] = Field(default=[], max_length=MAX_BATCH)  # new or changed


class DriverFeedsResult(BaseModel):
    stored: int = 0
    removed: int = 0
    missing: list[str] = []


class RelayedDriverAction(BaseModel):
    seq: int
    token_hash: str
    action: DriverActionIn
    received_at: datetime  # VPS time the driver page posted it


class DriverActionsBatch(BaseModel):
    items: list[RelayedDriverAction] = []
    server_time: datetime


class DriverActionAcks(BaseModel):
    results: list[DriverActionResult] = Field(default=[], max_length=MAX_BATCH)


class DriverAcksResult(BaseModel):
    recorded: list[str] = []
    unknown: list[str] = []
