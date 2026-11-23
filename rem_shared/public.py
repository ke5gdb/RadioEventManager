"""Public JSON API shapes implemented by BOTH apps (ARCHITECTURE §4 "Public JSON API shapes").

Map-state (T31 / T32) deliberately has no field that could carry card, bib or phone data.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from rem_shared.enums import DriverActionKind


class MapEvent(BaseModel):
    name: str
    units: str
    timezone: str
    stale_tracker_min: int = 10


class MapRoute(BaseModel):
    id: int
    name: str
    color: str
    visible: bool = True
    length_m: float
    geometry: list[list[float]]  # simplified [[lat, lon], ...]
    cum_dist_m: list[float]  # distance along the ORIGINAL route at each kept point


class MapMarker(BaseModel):
    id: int
    kind: str
    name: str
    lat: float
    lon: float
    notes: str | None = None


class MapResource(BaseModel):
    id: int
    name: str
    type: str
    label: str | None = None
    lat: float | None = None
    lon: float | None = None
    last_seen_at: datetime | None = None
    stale: bool = False
    seats_total: int | None = None
    seats_used: int = 0
    # Direction of travel from the last fix; null when stale or not reported.
    course: int | None = None
    speed_mps: float | None = None


class MapTracker(BaseModel):
    identifier: str
    source_kind: str
    resource_name: str | None = None
    last_seen_at: datetime | None = None
    lat: float | None = None
    lon: float | None = None


class MapState(BaseModel):
    as_of: datetime
    event: MapEvent | None = None
    routes: list[MapRoute] = []
    markers: list[MapMarker] = []
    resources: list[MapResource] = []
    trackers: list[MapTracker] = []
    # Added by the VPS only (its own clock, so a wrong Pi clock can't skew the stale banner).
    received_at: datetime | None = None
    server_now: datetime | None = None


# --- driver view (T24 on the Pi, T33 relayed through the VPS) ------------------------------------
# GET /api/driver/{driver_token} -> DriverFeed; POST /api/driver/{driver_token}/actions takes
# DriverActionIn and returns DriverActionResult. Only the token's own resource and its open cards.

DriverActionStatus = Literal["queued", "applied", "rejected"]


class DriverEvent(BaseModel):
    name: str
    units: str
    timezone: str
    net_control_phone: str | None = None


class DriverResource(BaseModel):
    id: int
    name: str
    type: str
    label: str | None = None
    seats_total: int | None = None
    seats_used: int = 0
    # Additive: the crew's own name and vehicle (driver view header). Never in MapResource.
    driver_name: str | None = None
    vehicle_desc: str | None = None


class DriverNote(BaseModel):
    at: datetime
    text: str
    by: str | None = None  # operator callsign, or e.g. "via driver link (SAG 3)"


class DriverCard(BaseModel):
    id: int
    number: int
    type: str
    subtype: str | None = None
    status: str  # assigned | in_route
    is_medical: bool = False
    bib: str | None = None
    party_size: int = 1
    callback_phone: str | None = None
    description: str | None = None
    lat: float | None = None
    lon: float | None = None
    location_text: str | None = None
    route_name: str | None = None
    route_mile: float | None = None  # in the event's units
    marker_name: str | None = None
    notes: list[DriverNote] = []
    # Traffic / supply cards (ARCHITECTURE §4 "Card types"); None on SAG cards.
    recipient: str | None = None  # traffic "To"
    requester_name: str | None = None  # traffic "From" / supply "Requester"
    precedence: str | None = None  # traffic: routine | priority | emergency


class DriverActionIn(BaseModel):
    action_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    card_id: int
    kind: DriverActionKind
    note: str | None = Field(default=None, max_length=2000)


class DriverActionResult(BaseModel):
    action_id: str
    card_id: int | None = None
    kind: str
    status: DriverActionStatus
    reason: str | None = None  # why it was rejected
    at: datetime | None = None  # when the Pi received it


class DriverFeed(BaseModel):
    as_of: datetime
    event: DriverEvent
    resource: DriverResource
    cards: list[DriverCard] = []
    actions: list[DriverActionResult] = []  # recent results, newest first
