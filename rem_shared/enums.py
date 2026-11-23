"""Enums shared by the Pi app (`rem`) and the VPS portal. Values are the stored/API strings."""

from enum import StrEnum


class EventStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    ARCHIVED = "archived"


class Units(StrEnum):
    MI = "mi"
    KM = "km"


class Role(StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"


class ResourceType(StrEnum):
    SAG = "sag"
    REST_STOP = "rest_stop"
    NET_CONTROL = "net_control"
    SWEEP = "sweep"
    MEDICAL = "medical"
    LEAD = "lead"
    CHASE = "chase"
    OTHER = "other"


class ResourceStatus(StrEnum):
    AVAILABLE = "available"
    BUSY = "busy"
    OUT_OF_SERVICE = "out_of_service"


class TrackerSourceKind(StrEnum):
    APRS = "aprs"
    HORUS = "horus"
    HTTP = "http"


class MarkerKind(StrEnum):
    REST_STOP = "rest_stop"
    WATER = "water"
    MEDICAL = "medical"
    HAZARD = "hazard"
    ISSUE = "issue"
    OTHER = "other"


class CardType(StrEnum):
    SAG = "sag"
    SUPPLY = "supply"
    TRAFFIC = "traffic"
    OTHER = "other"


class CardSubtype(StrEnum):
    RIDE_MECHANICAL = "ride.mechanical"
    RIDE_TAPPING_OUT = "ride.tapping_out"
    RIDE_MEDICAL = "ride.medical"
    RIDE_OTHER = "ride.other"
    ASSIST_AIR = "assist.air"
    ASSIST_TUBE = "assist.tube"
    ASSIST_TOOLS = "assist.tools"
    ASSIST_OTHER = "assist.other"

    @property
    def is_ride(self) -> bool:
        return self.value.startswith("ride.")


class CardStatus(StrEnum):
    REQUESTED = "requested"
    ASSIGNED = "assigned"
    IN_ROUTE = "in_route"
    COMPLETE = "complete"


class Resolution(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    DUPLICATE = "duplicate"
    NO_CONTACT = "no_contact"


class CardSource(StrEnum):
    RADIO = "radio"
    PHONE = "phone"
    PORTAL = "portal"
    MAP = "map"
    OTHER = "other"


class CardEventKind(StrEnum):
    CREATED = "created"
    STATUS = "status"
    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    NOTE = "note"
    EDITED = "edited"
    LOCATED = "located"
    SNOOZED = "snoozed"
    UNSNOOZED = "unsnoozed"
    SNOOZE_EXPIRED = "snooze_expired"


class Precedence(StrEnum):
    """Traffic card precedence, as on a radiogram. Emergency sorts to the top like medical."""

    ROUTINE = "routine"
    PRIORITY = "priority"
    EMERGENCY = "emergency"


class DriverActionKind(StrEnum):
    PICKED_UP = "picked_up"
    COMPLETE = "complete"
    NOTE = "note"
