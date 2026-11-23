"""Portal (VPS) tables. Disposable copies of Pi data plus queued inbound items."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from portal.db import UTCDateTime, utcnow


class Base(DeclarativeBase):
    pass


class PortalEvent(Base):
    """An event pushed by the Pi (``PUT /sync/event``). At most one row has ``current = True``."""

    __tablename__ = "portal_events"

    id: Mapped[int] = mapped_column(primary_key=True)  # the Pi's event id
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16))  # rem_shared.enums.EventStatus
    portal_token: Mapped[str] = mapped_column(String(64), unique=True)
    portal_open: Mapped[bool] = mapped_column(Boolean, default=False)
    current: Mapped[bool] = mapped_column(Boolean, default=False)
    net_control_phone: Mapped[str | None] = mapped_column(String(40))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    units: Mapped[str] = mapped_column(String(4), default="mi")
    test_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    routes_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Submission(Base):
    """One portal request. Status fields mirror the Pi card (``POST /sync/status``)."""

    __tablename__ = "submissions"
    __table_args__ = (Index("ix_submissions_event_bib", "event_id", "bib"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # random; = submission_id
    event_id: Mapped[int] = mapped_column(ForeignKey("portal_events.id", ondelete="CASCADE"))
    status_token: Mapped[str] = mapped_column(String(64), unique=True)
    bib: Mapped[str | None] = mapped_column(String(16))  # normalized; None once purged
    callback_phone: Mapped[str | None] = mapped_column(String(40))
    subtype: Mapped[str] = mapped_column(String(32))
    party_size: Mapped[int] = mapped_column(Integer, default=1)
    description: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    accuracy_m: Mapped[float | None] = mapped_column(Float)
    location_text: Mapped[str | None] = mapped_column(String(300))
    route_id: Mapped[int | None] = mapped_column(Integer)
    route_name: Mapped[str | None] = mapped_column(String(200))
    submitted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    # Mirrored from the Pi.
    card_id: Mapped[int | None] = mapped_column(Integer)
    card_number: Mapped[int | None] = mapped_column(Integer)
    acked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(16), default="requested")  # CardStatus
    resolution: Mapped[str | None] = mapped_column(String(16))
    assigned_resource_id: Mapped[int | None] = mapped_column(Integer)
    assigned_resource_name: Mapped[str | None] = mapped_column(String(200))
    assigned_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    in_route_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # Pi's changed_at
    status_seq: Mapped[int | None] = mapped_column(Integer)  # Pi's per-card ordering key
    purged_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The submission opened on the Pi from a repeat request after this one's card was closed
    # (rem_shared/sync.py "Repeat after close"); the status page follows it.
    followed_by: Mapped[str | None] = mapped_column(String(64))
    # Who filled in the form (may not be the rider of ``bib``); None once purged.
    requester_name: Mapped[str | None] = mapped_column(String(100))
    for_someone_else: Mapped[bool] = mapped_column(Boolean, default=False)
    # Rider-facing details of the assigned SAG, mirrored while "assigned"; None once purged.
    assigned_driver_name: Mapped[str | None] = mapped_column(String(100))
    assigned_vehicle_desc: Mapped[str | None] = mapped_column(String(200))


class SubmissionNote(Base):
    """A repeat submission for a bib whose request is still open (bib dedupe)."""

    __tablename__ = "submission_notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # random; = note_id
    submission_id: Mapped[str] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class FeedEntry(Base):
    """The ordered inbound feed the Pi long-polls (``seq`` is the cursor)."""

    __tablename__ = "feed"
    # AUTOINCREMENT: never reuse a seq after the newest rows are purged (event archive), or the
    # Pi's cursor would skip the next event's first submissions (T22).
    __table_args__ = {"sqlite_autoincrement": True}

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # submission | note
    submission_id: Mapped[str] = mapped_column(String(64))
    note_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class RateHit(Base):
    """One accepted submission from a client (salted IP hash), for the per-IP rate limit."""

    __tablename__ = "rate_hits"
    __table_args__ = (Index("ix_rate_hits_ip_at", "ip_hash", "at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ip_hash: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PortalState(Base):
    """Key/value state: ``feed_id``, ``last_pi_contact_at``."""

    __tablename__ = "portal_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class MapSnapshot(Base):
    """The latest volunteer map-state the Pi pushed (T32, ``PUT /sync/map-state``). One row."""

    __tablename__ = "map_snapshot"

    id: Mapped[int] = mapped_column(primary_key=True)  # always 1: only the latest is kept
    event_id: Mapped[int | None] = mapped_column(Integer)  # the Pi's event id; None = no event
    as_of: Mapped[datetime] = mapped_column(UTCDateTime)  # the Pi's as_of (staleness)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    state_json: Mapped[str] = mapped_column(Text)  # rem_shared.public.MapState, served as-is


class RelayDriverFeed(Base):
    """The latest driver feed the Pi pushed for one driver link (T33). Keyed by the token's
    sha256 (``rem_shared.sync.driver_token_hash``); the raw token is never stored."""

    __tablename__ = "driver_feeds"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[int] = mapped_column(Integer, index=True)
    resource_id: Mapped[int] = mapped_column(Integer)
    feed_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # DriverFeed
    as_of: Mapped[datetime] = mapped_column(UTCDateTime)  # Pi time the feed was last confirmed
    confirmed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)  # VPS time


class RelayDriverAction(Base):
    """A driver tap queued on the VPS for the Pi (T33). ``status`` is ``queued`` until the Pi
    acks it with ``applied`` / ``rejected``."""

    __tablename__ = "driver_relay_actions"
    __table_args__ = (
        Index("ix_driver_relay_actions_status_seq", "status", "seq"),
        {"sqlite_autoincrement": True},
    )

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action_id: Mapped[str] = mapped_column(String(64), unique=True)
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    event_id: Mapped[int] = mapped_column(Integer, index=True)
    card_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))  # rem_shared.enums.DriverActionKind
    note: Mapped[str | None] = mapped_column(Text)  # dropped once the Pi has it
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(16), default="queued")  # DriverActionStatus
    reason: Mapped[str | None] = mapped_column(String(255))
    result_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # Pi's received_at
    acked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
