"""The SAG request portal's public JSON API, implemented by BOTH apps.

The shared pages in ``rem_shared/static/portal/`` (request form + status page) talk only to these
shapes, at relative paths both apps serve:

* ``GET  /e/{portal_token}``                  request form (HTML)
* ``GET  /api/portal/{portal_token}``         ``PortalInfo``
* ``POST /api/portal/{portal_token}/requests`` ``PortalRequestIn`` -> ``SubmitOut`` (201)
* ``GET  /s/{status_token}``                  status page (HTML)
* ``GET  /api/portal/status/{status_token}``  ``PortalStatusOut``

The VPS (``portal/``) serves them through the relay; the Pi (``rem/api/pi_portal.py``) serves them
on its LAN. Also here: the request choices, the bib-dedupe note text and the status-page stage
logic, so both apps word and stage things identically. No ETA, ever (ARCHITECTURE).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from rem_shared.enums import CardStatus, CardSubtype, Resolution

# The two-level "nature of request" from REQUIREMENTS.md (OPEN_QUESTIONS Q2 table).
REQUEST_CHOICES: list[tuple[str, str, list[tuple[CardSubtype, str]]]] = [
    (
        "ride",
        "I need a ride",
        [
            (CardSubtype.RIDE_MECHANICAL, "Mechanical issue"),
            (CardSubtype.RIDE_TAPPING_OUT, "I'm tapping out"),
            (CardSubtype.RIDE_MEDICAL, "Medical issue (cramps, dehydration, road rash)"),
            (CardSubtype.RIDE_OTHER, "Other"),
        ],
    ),
    (
        "assist",
        "I need mechanical assistance",
        [
            (CardSubtype.ASSIST_AIR, "Air"),
            (CardSubtype.ASSIST_TUBE, "Tube"),
            (CardSubtype.ASSIST_TOOLS, "Tools"),
            (CardSubtype.ASSIST_OTHER, "Other"),
        ],
    ),
]
_GROUP_LABEL = {group: label for group, label, _ in REQUEST_CHOICES}
_SUBTYPE_LABEL = {st: label for _, _, opts in REQUEST_CHOICES for st, label in opts}


def request_label(subtype: str) -> str:
    """'I need a ride: Mechanical issue'."""
    try:
        st = CardSubtype(subtype)
    except ValueError:
        return subtype
    group = "ride" if st.is_ride else "assist"
    return f"{_GROUP_LABEL[group]}: {_SUBTYPE_LABEL[st]}"


_BIB_RE = re.compile(r"^[A-Z0-9][A-Z0-9 -]{0,15}$")
_PHONE_RE = re.compile(r"^\+?[0-9().\-\s]+$")


def normalize_bib(raw: str) -> str:
    return " ".join(raw.split()).upper()


class PortalRequestIn(BaseModel):
    # `bib` is always the rider who needs help; `callback_phone` (and the optional
    # `requester_name`) is whoever fills in the form, who may be asking for someone else.
    bib: str = Field(min_length=1, max_length=32)
    callback_phone: str = Field(min_length=7, max_length=40)
    requester_name: str | None = Field(default=None, max_length=100)
    for_someone_else: bool = False  # display/wording only; dedupe stays per rider bib
    subtype: CardSubtype
    party_size: int = Field(default=1, ge=1, le=10)
    description: str | None = Field(default=None, max_length=1000)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0, le=100_000)
    location_text: str | None = Field(default=None, max_length=300)
    route_id: int | None = None

    @field_validator("bib")
    @classmethod
    def _bib(cls, v: str) -> str:
        v = normalize_bib(v)
        if not _BIB_RE.match(v):
            raise ValueError("bib number: letters, digits and dashes only (max 16)")
        return v

    @field_validator("callback_phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        v = " ".join(v.split())
        digits = sum(c.isdigit() for c in v)
        if not _PHONE_RE.match(v) or not 7 <= digits <= 15:
            raise ValueError("enter a phone number we can call back")
        return v

    @field_validator("description", "location_text", "requester_name")
    @classmethod
    def _blank_to_none(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None

    @model_validator(mode="after")
    def _location(self) -> PortalRequestIn:
        if (self.lat is None) != (self.lon is None):
            raise ValueError("lat and lon go together")
        if self.lat is None and not self.location_text:
            raise ValueError(
                "tell us where you are: allow location, tap the map, or describe the spot"
            )
        if not self.subtype.is_ride:
            self.party_size = 1  # an assist request occupies no seat
        return self


class SubmitOut(BaseModel):
    status_token: str
    status_url: str
    deduped: bool = False  # True: added as a note to this bib's open request


class ChoiceOption(BaseModel):
    value: str
    label: str


class ChoiceGroup(BaseModel):
    group: str
    label: str
    options: list[ChoiceOption]


def choice_groups() -> list[ChoiceGroup]:
    return [
        ChoiceGroup(
            group=group,
            label=label,
            options=[ChoiceOption(value=st.value, label=lbl) for st, lbl in opts],
        )
        for group, label, opts in REQUEST_CHOICES
    ]


class PortalRouteOut(BaseModel):
    id: int
    name: str
    color: str = "#d33"
    geometry: list[list[float]] = []


class PortalInfo(BaseModel):
    open: bool
    event_name: str | None = None
    net_control_phone: str | None = None
    units: str = "mi"
    routes: list[PortalRouteOut] = []
    choices: list[ChoiceGroup] = []
    test_mode: bool = False  # rate limits are off


Stage = Literal["received", "assigned", "picked_up", "complete", "cancelled"]


class StatusStep(BaseModel):
    key: str  # received | assigned | picked_up | done
    label: str
    done: bool
    at: datetime | None = None  # None if not reached, or skipped (OPEN_QUESTIONS Q4)


class SagPosition(BaseModel):
    lat: float
    lon: float
    last_seen_at: datetime | None = None
    # Only while the fix is fresh and moving (as on the public map); never an ETA.
    course: float | None = None
    speed_mps: float | None = None


class PortalStatusOut(BaseModel):
    event_name: str
    net_control_phone: str | None = None
    timezone: str = "UTC"
    card_number: int | None = None
    bib: str | None = None
    request_label: str
    is_ride: bool = True
    party_size: int = 1
    stage: Stage
    stage_label: str
    resolution: str | None = None
    steps: list[StatusStep]
    submitted_at: datetime
    sag_name: str | None = None
    # Rider-facing details of the assigned SAG, only while the stage is "assigned" (no callsign).
    sag_driver_name: str | None = None
    sag_vehicle: str | None = None
    # The request form of this request's event ("/e/{portal_token}"), for "Request another SAG";
    # None once that event no longer takes requests here.
    request_url: str | None = None
    # Only while the stage is "assigned" (ARCHITECTURE "Portal feedback"); never an ETA.
    requester: list[float] | None = None  # [lat, lon] the requester submitted
    sag: SagPosition | None = None
    details_purged: bool = False
    server_time: datetime


# --- bib dedupe note ----------------------------------------------------------------------------


def _fmt_coord(v: float) -> str:
    return f"{v:.5f}"


def repeat_note_text(data: PortalRequestIn, route_name: str | None) -> str:
    """The note a repeat request from a bib with an open request becomes."""
    parts = [f"Repeat portal request (bib {data.bib}): {request_label(data.subtype)}"]
    if data.subtype.is_ride:
        parts[0] += f", {data.party_size} rider{'s' if data.party_size != 1 else ''}"
    if data.requester_name:
        parts.append(f"Requested by {data.requester_name}")
    parts.append(f"Phone {data.callback_phone}")
    if data.lat is not None and data.lon is not None:
        loc = f"Location {_fmt_coord(data.lat)}, {_fmt_coord(data.lon)}"
        if data.accuracy_m is not None:
            loc += f" (±{round(data.accuracy_m)} m)"
        parts.append(loc)
    if data.location_text:
        parts.append(f'Location described as "{data.location_text}"')
    if route_name:
        parts.append(f"Route {route_name}")
    if data.description:
        parts.append(f'Details: "{data.description}"')
    return ". ".join(parts) + "."


# --- status page --------------------------------------------------------------------------------

_FINAL_LABEL = {
    Resolution.COMPLETED: "Complete",
    Resolution.CANCELLED: "Cancelled",
    Resolution.DUPLICATE: "Closed (duplicate request)",
    Resolution.NO_CONTACT: "Closed (we couldn't reach you)",
}
_ORDER = [CardStatus.REQUESTED, CardStatus.ASSIGNED, CardStatus.IN_ROUTE, CardStatus.COMPLETE]


def build_status(
    *,
    event_name: str,
    net_control_phone: str | None,
    timezone: str,
    card_number: int | None,
    bib: str | None,
    subtype: str,
    party_size: int,
    status: CardStatus | str,
    resolution: Resolution | str | None,
    submitted_at: datetime,
    assigned_at: datetime | None,
    in_route_at: datetime | None,
    completed_at: datetime | None,
    sag_name: str | None,
    requester_lat: float | None,
    requester_lon: float | None,
    sag: SagPosition | None,
    now: datetime,
    details_purged: bool = False,
    sag_driver_name: str | None = None,
    sag_vehicle: str | None = None,
    request_url: str | None = None,
) -> PortalStatusOut:
    """The status page's view of one request. ``sag`` is the assigned SAG's live position; it
    and the requester's pin are shown only while the stage is "assigned"."""
    status = CardStatus(status)
    resolution = Resolution(resolution) if resolution else None
    try:
        is_ride = CardSubtype(subtype).is_ride
    except ValueError:
        is_ride = True
    reached = _ORDER.index(status)

    stage: Stage
    if status == CardStatus.COMPLETE:
        final = _FINAL_LABEL.get(resolution or Resolution.COMPLETED, "Complete")
        stage = "complete" if resolution in (None, Resolution.COMPLETED) else "cancelled"
    else:
        final = "Complete"
        stage = {
            CardStatus.REQUESTED: "received",
            CardStatus.ASSIGNED: "assigned",
            CardStatus.IN_ROUTE: "picked_up",
        }[status]  # type: ignore[assignment]
    pickup_label = "Picked up" if is_ride else "Help arrived"
    steps = [
        StatusStep(key="received", label="Received", done=True, at=submitted_at),
        StatusStep(key="assigned", label="SAG assigned", done=reached >= 1, at=assigned_at),
        StatusStep(key="picked_up", label=pickup_label, done=reached >= 2, at=in_route_at),
        StatusStep(key="done", label=final, done=reached >= 3, at=completed_at),
    ]
    for step in steps:
        if not step.done:
            step.at = None
    stage_label = {
        "received": "Received, waiting for a SAG",
        "assigned": "SAG assigned",
        "picked_up": pickup_label,
    }.get(stage, final)

    requester = None
    if status != CardStatus.ASSIGNED:
        sag = None
    elif requester_lat is not None and requester_lon is not None:
        requester = [requester_lat, requester_lon]

    return PortalStatusOut(
        event_name=event_name,
        net_control_phone=net_control_phone,
        timezone=timezone,
        card_number=card_number,
        bib=bib,
        request_label=request_label(subtype),
        is_ride=is_ride,
        party_size=party_size,
        stage=stage,
        stage_label=stage_label,
        resolution=resolution.value if resolution else None,
        steps=steps,
        submitted_at=submitted_at,
        sag_name=sag_name if reached >= 1 else None,
        sag_driver_name=sag_driver_name if status == CardStatus.ASSIGNED else None,
        sag_vehicle=sag_vehicle if status == CardStatus.ASSIGNED else None,
        request_url=request_url,
        requester=requester,
        sag=sag,
        details_purged=details_purged,
        server_time=now,
    )
