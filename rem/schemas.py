from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rem_shared.enums import (
    CardEventKind,
    CardSource,
    CardStatus,
    CardType,
    EventStatus,
    MarkerKind,
    Precedence,
    Resolution,
    ResourceStatus,
    ResourceType,
    Role,
    TrackerSourceKind,
    Units,
)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    callsign: str
    display_name: str | None
    role: Role
    active: bool


class LoginIn(BaseModel):
    callsign: str
    password: str


class UserCreate(BaseModel):
    callsign: str
    password: str
    display_name: str | None = None
    role: Role = Role.OPERATOR


class UserUpdate(BaseModel):
    display_name: str | None = None
    role: Role | None = None
    active: bool | None = None
    password: str | None = None


class EventSettings(BaseModel):
    """Per-event tunables stored in ``events.settings_json``. Unknown keys are preserved."""

    model_config = ConfigDict(extra="allow")

    stale_tracker_min: int = Field(10, ge=1, le=1440)
    aging_requested_min: int = Field(10, ge=1, le=1440)
    aging_assigned_min: int = Field(30, ge=1, le=1440)
    portal_test_mode: bool = False  # VPS portal: per-IP rate limits off (demos)


class EventSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="allow")

    stale_tracker_min: int | None = Field(None, ge=1, le=1440)
    aging_requested_min: int | None = Field(None, ge=1, le=1440)
    aging_assigned_min: int | None = Field(None, ge=1, le=1440)
    portal_test_mode: bool | None = None


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    date: dt.date | None
    timezone: str
    status: EventStatus
    units: Units
    portal_token: str | None
    portal_open: bool
    net_control_phone: str | None
    settings: EventSettings


class EventCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    date: dt.date | None = None
    timezone: str = "UTC"
    units: Units = Units.MI
    net_control_phone: str | None = Field(None, max_length=40)
    portal_open: bool = False
    settings: EventSettingsUpdate | None = None


class EventUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    date: dt.date | None = None
    timezone: str | None = None
    units: Units | None = None
    net_control_phone: str | None = Field(None, max_length=40)
    portal_open: bool | None = None
    settings: EventSettingsUpdate | None = None


# --- routes (T07) -------------------------------------------------------------------------------


class RouteOut(BaseModel):
    id: int
    event_id: int
    name: str
    color: str
    visible: bool
    length_m: float
    length: float  # in the event's units (mi or km)
    source_filename: str | None
    geometry: list[list[float]]  # [[lat, lon], ...]


class RouteUpload(BaseModel):
    routes: list[RouteOut]
    warnings: list[str]


class RouteUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    color: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    visible: bool | None = None


class CandidateOut(BaseModel):
    route_id: int
    route_name: str
    color: str
    mile: float  # along-route distance in the event's units
    distance_m: float
    offset_m: float


class GeoPointOut(BaseModel):
    route_id: int
    lat: float
    lon: float
    mile: float  # the mile actually used (clamped to the route's length)
    distance_m: float
    clamped: bool


# --- resources & trackers (T08) -------------------------------------------------------------------


class ResourceOut(BaseModel):
    id: int
    event_id: int
    name: str
    type: ResourceType
    label: str | None
    driver_name: str | None = None  # shown to riders; operators see it with the callsign
    vehicle_desc: str | None = None
    phone: str | None
    status: ResourceStatus
    seats_total: int | None
    seats_used: int
    assigned_card_ids: list[int]
    driver_token: str | None
    last_lat: float | None
    last_lon: float | None
    last_alt_m: float | None
    last_course: float | None
    last_speed: float | None
    last_seen_at: dt.datetime | None
    last_tracker_id: int | None


class ResourceCreate(BaseModel):
    event_id: int | None = None  # defaults to the active event
    name: str = Field(min_length=1, max_length=100)
    type: ResourceType
    label: str | None = Field(None, max_length=100)
    driver_name: str | None = Field(None, max_length=100)  # e.g. "Jane D."
    vehicle_desc: str | None = Field(None, max_length=200)  # e.g. "white Ford pickup"
    phone: str | None = Field(None, max_length=40)
    status: ResourceStatus = ResourceStatus.AVAILABLE
    # Lower of people seats and bike capacity. Required when type is "sag".
    seats_total: int | None = Field(None, ge=0, le=99)


class ResourceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    type: ResourceType | None = None
    label: str | None = Field(None, max_length=100)
    driver_name: str | None = Field(None, max_length=100)
    vehicle_desc: str | None = Field(None, max_length=200)
    phone: str | None = Field(None, max_length=40)
    status: ResourceStatus | None = None
    seats_total: int | None = Field(None, ge=0, le=99)


class TrackerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_id: int
    resource_id: int | None
    source_kind: TrackerSourceKind
    identifier: str
    last_seen_at: dt.datetime | None
    last_lat: float | None
    last_lon: float | None


class TrackerCreate(BaseModel):
    source_kind: TrackerSourceKind
    identifier: str = Field(min_length=1, max_length=64)


class TrackerUpdate(BaseModel):
    resource_id: int | None  # required: a resource id to reassign, or null to unassign


# --- ingest (T09) ---------------------------------------------------------------------------------


class IngestSourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    kind: str
    enabled: bool
    config: dict = Field(validation_alias="config_json")


class IngestSourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=32)
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class IngestSourceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    kind: str | None = Field(None, min_length=1, max_length=32)
    enabled: bool | None = None
    config: dict | None = None  # replaces the whole config


class IngestKindOut(BaseModel):
    kind: str
    config_schema: dict


class IngestSourceStatus(BaseModel):
    id: int | None  # None for in-memory sources (simulator)
    name: str
    kind: str
    enabled: bool
    state: str  # running | backoff | stopped | disabled | error
    restarts: int
    last_error: str | None
    started_at: dt.datetime | None
    next_retry_at: dt.datetime | None
    connected: bool
    packets: int
    positions: int
    ignored: int
    errors: int
    last_packet_at: dt.datetime | None
    last_position_at: dt.datetime | None
    detail: str | None


class DispatcherStatus(BaseModel):
    accepted: int
    duplicates: int
    no_event: int
    invalid: int
    trackers_created: int
    failures: int


class IngestStatusOut(BaseModel):
    sources: list[IngestSourceStatus]
    dispatcher: DispatcherStatus


# --- cards (T15) ----------------------------------------------------------------------------------


class LocationIn(BaseModel):
    """A card location from any input. It *replaces* the card's whole location.

    * ``route_id`` + ``mile`` (event units) or ``route_mile_m``: the point on that route. With
      ``lat``/``lon`` too, it records an explicit choice of pass (e.g. after "Which pass?").
    * ``lat``/``lon`` alone (map click, search): the route + mile are filled when exactly one
      route pass is near; with several, the response lists ``candidates`` for the UI to ask.
    * ``marker_id``: the marker's position (unless ``lat``/``lon`` are given), resolved as above.
    * ``location_text``: free text, alone or alongside any of the above.
    An empty object clears the location.
    """

    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    route_id: int | None = None
    mile: float | None = Field(None, ge=0)
    route_mile_m: float | None = Field(None, ge=0)
    marker_id: int | None = None
    location_text: str | None = Field(None, max_length=500)


class CardCreate(BaseModel):
    event_id: int | None = None  # defaults to the active event
    type: CardType
    # A CardSubtype value, e.g. "ride.mechanical". SAG cards only; other types use description.
    subtype: str | None = Field(None, max_length=32)
    is_medical: bool = False  # forced true for ride.medical
    priority: int = Field(0, ge=-100, le=100)
    bib: str | None = Field(None, max_length=20)
    party_size: int = Field(1, ge=1, le=99)
    requester_name: str | None = Field(None, max_length=100)
    callback_phone: str | None = Field(None, max_length=40)
    source: CardSource = CardSource.RADIO
    # Free-form details on every card type, for anything the structured fields don't cover.
    description: str | None = Field(None, max_length=4000)
    location: LocationIn | None = None
    # Per-type fields (ARCHITECTURE §4 "Card types"); sending one on another type is a 422.
    recipient: str | None = Field(None, max_length=100)  # traffic "To"
    precedence: Precedence | None = None  # traffic only; defaults to routine
    requester_resource_id: int | None = None  # supply only; fills the location if none given
    requester_marker_id: int | None = None  # supply only; fills the location if none given


class CardUpdate(BaseModel):
    """Field edits. Only fields present in the body change. Status and assignment have their own
    endpoints. ``location`` replaces the whole location (see ``LocationIn``)."""

    type: CardType | None = None
    subtype: str | None = Field(None, max_length=32)
    is_medical: bool | None = None
    priority: int | None = Field(None, ge=-100, le=100)
    bib: str | None = Field(None, max_length=20)
    party_size: int | None = Field(None, ge=1, le=99)
    requester_name: str | None = Field(None, max_length=100)
    callback_phone: str | None = Field(None, max_length=40)
    source: CardSource | None = None
    description: str | None = Field(None, max_length=4000)
    location: LocationIn | None = None
    recipient: str | None = Field(None, max_length=100)
    precedence: Precedence | None = None
    requester_resource_id: int | None = None
    requester_marker_id: int | None = None


class CardStatusIn(BaseModel):
    status: CardStatus
    resolution: Resolution | None = None  # required when status is "complete"


class CardAssignIn(BaseModel):
    resource_id: int | None  # required: a resource id, or null to unassign


class CardNoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class CardOut(BaseModel):
    id: int
    event_id: int
    number: int
    type: CardType
    subtype: str | None
    status: CardStatus
    resolution: Resolution | None
    is_medical: bool
    priority: int
    bib: str | None
    party_size: int
    requester_name: str | None
    callback_phone: str | None
    source: CardSource
    description: str | None
    lat: float | None
    lon: float | None
    route_id: int | None
    route_name: str | None
    route_mile_m: float | None
    route_mile: float | None  # route_mile_m in the event's units
    marker_id: int | None
    location_text: str | None
    assigned_resource_id: int | None
    assigned_resource_name: str | None
    created_by: int | None
    created_at: dt.datetime
    assigned_at: dt.datetime | None
    in_route_at: dt.datetime | None
    completed_at: dt.datetime | None
    status_changed_at: dt.datetime  # last status change (or creation); drives board aging
    updated_at: dt.datetime
    portal_submission_id: str | None
    recipient: str | None = None
    precedence: Precedence | None = None
    requester_resource_id: int | None = None
    requester_marker_id: int | None = None
    snoozed_until: dt.datetime | None = None  # set while snoozed (cleared at expiry)
    snoozed_by: int | None = None
    snoozed_by_callsign: str | None = None


class CardResult(CardOut):
    """Response of every card mutation: the card plus advisories for the operator."""

    warnings: list[str] = []  # e.g. "SAG 3 over capacity: 5/4 seats"
    candidates: list[CandidateOut] = []  # several route passes near the location: ask which


class CardEventOut(BaseModel):
    id: int
    card_id: int
    at: dt.datetime
    user_id: int | None
    user_callsign: str | None
    kind: CardEventKind
    data: dict


class ActivityLogOut(BaseModel):
    id: int
    event_id: int
    at: dt.datetime
    user_id: int | None
    user_callsign: str | None
    text: str
    card_id: int | None
    resource_id: int | None
    auto: bool


# --- markers (T18) --------------------------------------------------------------------------------


class MarkerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_id: int
    kind: MarkerKind
    name: str
    lat: float
    lon: float
    notes: str | None
    created_by: int | None


class MarkerCreate(BaseModel):
    event_id: int | None = None  # defaults to the active event
    kind: MarkerKind = MarkerKind.OTHER
    name: str = Field(min_length=1, max_length=200)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    notes: str | None = Field(None, max_length=2000)


class MarkerUpdate(BaseModel):
    kind: MarkerKind | None = None
    name: str | None = Field(None, min_length=1, max_length=200)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    notes: str | None = Field(None, max_length=2000)


class PositionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    lat: float
    lon: float
    speed_mps: float | None
    reported_at: dt.datetime


# --- tiles (T19) ----------------------------------------------------------------------------------


class TilePrecacheIn(BaseModel):
    event_id: int
    min_zoom: int = Field(10, ge=0, le=18)
    max_zoom: int = Field(16, ge=0, le=18)
    buffer_km: float = Field(2.0, ge=0, le=50)

    @model_validator(mode="after")
    def _zoom_order(self) -> TilePrecacheIn:
        if self.min_zoom > self.max_zoom:
            raise ValueError("min_zoom must not exceed max_zoom")
        return self


class TileZoomCount(BaseModel):
    zoom: int
    tiles: int
    bytes: int | None = None


class TilePrecacheEstimate(BaseModel):
    event_id: int
    min_zoom: int
    max_zoom: int
    buffer_km: float
    tiles: int  # covering the area
    cached: int  # of those, already on disk
    to_fetch: int
    avg_tile_bytes: int
    est_bytes: int  # disk space the download will add (to_fetch * avg_tile_bytes)
    zooms: list[TileZoomCount]
    allowed: bool
    reason: str | None  # why starting would be refused
    max_tiles: int


class TilePrecacheStatus(BaseModel):
    state: str  # idle | running | done | cancelled | failed | interrupted
    id: str | None = None
    event_id: int | None = None
    min_zoom: int | None = None
    max_zoom: int | None = None
    buffer_km: float | None = None
    total: int = 0
    done: int = 0  # fetched + skipped + failed
    fetched: int = 0
    skipped: int = 0  # already cached
    failed: int = 0
    bytes: int = 0  # downloaded by this run
    percent: float = 0.0
    started_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    error: str | None = None
    resumable: bool = False


class TileCacheReport(BaseModel):
    path: str
    tiles: int
    bytes: int
    zooms: list[TileZoomCount]
    tile_url: str  # query string redacted (may hold an API key)
    precache_allowed: bool
    precache_blocked_reason: str | None
    upstream_online: bool | None  # None until the first upstream request
    last_upstream_error: str | None


class TileInfo(BaseModel):
    """Public: what every map needs to draw the base layer through the proxy."""

    url: str
    attribution: str  # HTML credit line required by the tile provider / data license
    max_zoom: int


class TilePurgeOut(BaseModel):
    removed_tiles: int
    removed_bytes: int


class SearchResult(BaseModel):
    """One search hit. ``mile`` is in the event's units. Coordinates may be missing (a resource
    that has not reported, a card without a location)."""

    kind: Literal["mile", "marker", "resource", "card", "place"]
    label: str
    detail: str | None = None
    lat: float | None = None
    lon: float | None = None
    route_id: int | None = None
    mile: float | None = None
    marker_id: int | None = None
    resource_id: int | None = None
    card_id: int | None = None


class SearchOut(BaseModel):
    results: list[SearchResult]
    online: bool | None  # False: Nominatim unreachable; None: places not requested


class SyncStatusOut(BaseModel):
    """Portal link status for the operator header (T22). ``off`` = no REM_PORTAL_SYNC_URL."""

    enabled: bool
    state: Literal["off", "green", "amber", "red"]
    last_contact_at: dt.datetime | None = None
    last_error: str | None = None
    last_error_at: dt.datetime | None = None
    server_time: dt.datetime


class CardSnoozeIn(BaseModel):
    """Snooze a card for ``minutes`` (presets 5/10/15/30, or any custom value) or ``until`` a
    time. Exactly one of the two."""

    minutes: int | None = Field(None, ge=1, le=24 * 60)
    until: dt.datetime | None = None

    @model_validator(mode="after")
    def _one_of(self) -> CardSnoozeIn:
        if (self.minutes is None) == (self.until is None):
            raise ValueError("give minutes or until (not both)")
        if self.until is not None and self.until.tzinfo is None:
            raise ValueError("until needs a timezone (e.g. ...Z)")
        return self
