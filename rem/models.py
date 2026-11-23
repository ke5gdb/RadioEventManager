from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from rem.db import UTCDateTime, utcnow
from rem_shared.enums import (
    CardEventKind,
    CardSource,
    CardStatus,
    CardType,
    DriverActionKind,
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


def _enum(cls: type[StrEnum]) -> Enum:
    """Store enums as plain strings (portable, easy to migrate)."""
    return Enum(
        cls,
        native_enum=False,
        create_constraint=False,
        length=32,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class Base(DeclarativeBase):
    pass


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    date: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    status: Mapped[EventStatus] = mapped_column(_enum(EventStatus), default=EventStatus.DRAFT)
    units: Mapped[Units] = mapped_column(_enum(Units), default=Units.MI)
    portal_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    portal_open: Mapped[bool] = mapped_column(Boolean, default=False)
    net_control_phone: Mapped[str | None] = mapped_column(String(40))
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Counter backing the per-event card number sequence (see services/cards.py).
    next_card_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class Route(Base):
    __tablename__ = "routes"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    color: Mapped[str] = mapped_column(String(16), default="#3388ff")
    visible: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    geometry_json: Mapped[list[list[float]]] = mapped_column(JSON)  # [[lat, lon], ...]
    cum_dist_m_json: Mapped[list[float]] = mapped_column(JSON)  # same length as geometry
    length_m: Mapped[float] = mapped_column(Float, default=0.0)
    source_filename: Mapped[str | None] = mapped_column(String(255))


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    callsign: Mapped[str] = mapped_column(String(20), unique=True)  # stored uppercase
    display_name: Mapped[str | None] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role), default=Role.OPERATOR)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Resource(Base):
    __tablename__ = "resources"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    type: Mapped[ResourceType] = mapped_column(_enum(ResourceType))
    label: Mapped[str | None] = mapped_column(String(100))
    # What riders see (portal status page, driver view): "Jane D.", "white Ford pickup".
    # Operators see them alongside name/label. Never in the public map-state.
    driver_name: Mapped[str | None] = mapped_column(String(100))
    vehicle_desc: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[ResourceStatus] = mapped_column(
        _enum(ResourceStatus), default=ResourceStatus.AVAILABLE
    )
    # SAG capacity = min(people seats, bike capacity). Required for type=sag (enforced in API).
    seats_total: Mapped[int | None] = mapped_column(Integer)
    driver_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    last_lat: Mapped[float | None] = mapped_column(Float)
    last_lon: Mapped[float | None] = mapped_column(Float)
    last_alt_m: Mapped[float | None] = mapped_column(Float)
    last_course: Mapped[float | None] = mapped_column(Float)
    last_speed: Mapped[float | None] = mapped_column(Float)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_tracker_id: Mapped[int | None] = mapped_column(
        ForeignKey("trackers.id", ondelete="SET NULL", use_alter=True, name="fk_resources_tracker")
    )

    trackers: Mapped[list[Tracker]] = relationship(
        back_populates="resource", foreign_keys="Tracker.resource_id"
    )


class Tracker(Base):
    __tablename__ = "trackers"
    __table_args__ = (
        UniqueConstraint("event_id", "source_kind", "identifier", name="uq_tracker_identity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    resource_id: Mapped[int | None] = mapped_column(
        ForeignKey("resources.id", ondelete="SET NULL"), index=True
    )
    source_kind: Mapped[TrackerSourceKind] = mapped_column(_enum(TrackerSourceKind))
    identifier: Mapped[str] = mapped_column(String(64))
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_lat: Mapped[float | None] = mapped_column(Float)
    last_lon: Mapped[float | None] = mapped_column(Float)

    resource: Mapped[Resource | None] = relationship(
        back_populates="trackers", foreign_keys=[resource_id]
    )


class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (Index("ix_positions_tracker_reported", "tracker_id", "reported_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    tracker_id: Mapped[int] = mapped_column(ForeignKey("trackers.id", ondelete="CASCADE"))
    resource_id: Mapped[int | None] = mapped_column(
        ForeignKey("resources.id", ondelete="SET NULL"), index=True
    )
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    alt_m: Mapped[float | None] = mapped_column(Float)
    course: Mapped[float | None] = mapped_column(Float)
    speed_mps: Mapped[float | None] = mapped_column(Float)
    reported_at: Mapped[datetime] = mapped_column(UTCDateTime)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    source_name: Mapped[str | None] = mapped_column(String(100))
    raw: Mapped[str | None] = mapped_column(Text)


class Marker(Base):
    __tablename__ = "markers"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    kind: Mapped[MarkerKind] = mapped_column(_enum(MarkerKind), default=MarkerKind.OTHER)
    name: Mapped[str] = mapped_column(String(200))
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Card(Base):
    __tablename__ = "cards"
    __table_args__ = (UniqueConstraint("event_id", "number", name="uq_card_event_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer)  # per-event sequence, shown as "#14"
    type: Mapped[CardType] = mapped_column(_enum(CardType))
    subtype: Mapped[str | None] = mapped_column(String(32))  # e.g. "ride.mechanical"
    status: Mapped[CardStatus] = mapped_column(_enum(CardStatus), default=CardStatus.REQUESTED)
    resolution: Mapped[Resolution | None] = mapped_column(_enum(Resolution))
    is_medical: Mapped[bool] = mapped_column(Boolean, default=False)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    bib: Mapped[str | None] = mapped_column(String(20))
    party_size: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    requester_name: Mapped[str | None] = mapped_column(String(100))
    callback_phone: Mapped[str | None] = mapped_column(String(40))
    source: Mapped[CardSource] = mapped_column(_enum(CardSource), default=CardSource.RADIO)
    description: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    route_id: Mapped[int | None] = mapped_column(ForeignKey("routes.id", ondelete="SET NULL"))
    route_mile_m: Mapped[float | None] = mapped_column(Float)
    marker_id: Mapped[int | None] = mapped_column(ForeignKey("markers.id", ondelete="SET NULL"))
    location_text: Mapped[str | None] = mapped_column(String(500))
    assigned_resource_id: Mapped[int | None] = mapped_column(
        ForeignKey("resources.id", ondelete="SET NULL"), index=True
    )
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    assigned_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    in_route_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Last status change (creation counts). Drives "age" and aging colours on the board (T15).
    status_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    portal_submission_id: Mapped[str | None] = mapped_column(String(64))
    # Per-type fields (ARCHITECTURE §4 "Card types"). Traffic: recipient ("To") + precedence;
    # requester_name holds Traffic "From" / Supply "Requester". Supply may link its requester to a
    # resource or marker (separate from marker_id, which is where the card *is*).
    recipient: Mapped[str | None] = mapped_column(String(100))
    precedence: Mapped[Precedence | None] = mapped_column(_enum(Precedence))
    requester_resource_id: Mapped[int | None] = mapped_column(
        ForeignKey("resources.id", ondelete="SET NULL")
    )
    requester_marker_id: Mapped[int | None] = mapped_column(
        ForeignKey("markers.id", ondelete="SET NULL")
    )
    # Snooze: hidden-ish on the board until this time (UTC); cleared at expiry or status change.
    snoozed_until: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    snoozed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    events: Mapped[list[CardEvent]] = relationship(
        back_populates="card", order_by="CardEvent.id", cascade="all, delete-orphan"
    )


class CardEvent(Base):
    __tablename__ = "card_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("cards.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[CardEventKind] = mapped_column(_enum(CardEventKind))
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    card: Mapped[Card] = relationship(back_populates="events")


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(Text)
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"))
    resource_id: Mapped[int | None] = mapped_column(ForeignKey("resources.id", ondelete="SET NULL"))
    auto: Mapped[bool] = mapped_column(Boolean, default=True)


class PortalLink(Base):
    __tablename__ = "portal_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    remote_submission_id: Mapped[str] = mapped_column(String(64), unique=True)
    status_token: Mapped[str] = mapped_column(String(64))
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"))
    last_pushed_status: Mapped[str | None] = mapped_column(String(32))
    # Per-card ordering key for POST /sync/status (bumped on every push; the VPS orders by it
    # instead of the Pi's clock). See rem_shared/sync.py.
    status_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Set when this card was opened from a repeat request (a portal note) that arrived after the
    # card of that submission was already complete; ``remote_submission_id`` is then the note id.
    repeat_of_submission_id: Mapped[str | None] = mapped_column(String(64))
    # A request made on the Pi's own SAG portal (rem/services/pi_portal.py). It has no VPS
    # submission: ``remote_submission_id`` is a Pi-generated "pi-..." id, and the status channel
    # never pushes it to the VPS.
    local: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class DriverAction(Base):
    __tablename__ = "driver_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    action_id: Mapped[str] = mapped_column(String(64), unique=True)  # client-generated uuid
    resource_id: Mapped[int] = mapped_column(ForeignKey("resources.id", ondelete="CASCADE"))
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"))
    kind: Mapped[DriverActionKind] = mapped_column(_enum(DriverActionKind))
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    applied: Mapped[bool] = mapped_column(Boolean, default=False)
    reject_reason: Mapped[str | None] = mapped_column(String(255))


class SyncState(Base):
    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class IngestSource(Base):
    """A configured position-ingest source (T09). Global, not per event: packets are attributed to
    whichever event is active when they arrive. ``kind`` is a key of ``rem.ingest.registry``."""

    __tablename__ = "ingest_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    kind: Mapped[str] = mapped_column(String(32))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class GeocodeCache(Base):
    """Cached Nominatim answers (T20), keyed by the normalized query and search area."""

    __tablename__ = "geocode_cache"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(400), unique=True)
    results_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
