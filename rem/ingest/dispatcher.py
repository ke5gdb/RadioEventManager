"""Turn ``PositionReport``s into DB rows and realtime messages (T09).

For each report, within the active event:

1. Find the tracker by (event, source_kind, identifier), auto-creating an **unassigned** tracker
   if the identifier has never been heard (so admins can map it later). No activity-log entry is
   written for it.
2. Insert a ``positions`` row (always, for history) and move the tracker's ``last_*`` fields if
   the report is newer than what the tracker shows.
3. If the tracker belongs to a resource and the report is newer than ``resource.last_seen_at``,
   move the resource's ``last_*`` fields. Across a resource's trackers the **latest packet wins**,
   so an out-of-order or delayed packet never drags a resource backwards.
4. After commit, publish ``tracker.upsert`` and (if it moved) ``resource.upsert``; the realtime bus
   coalesces the latter to 1/s per resource.

``dispatch`` is synchronous and thread-safe (a lock serializes writers); async callers should run
it in a worker thread. It is used by the supervisor and directly by push-style sources (T12).

Duplicates: one transmission is often heard more than once (direct and via a digipeater, or on
both RF and APRS-IS). A report whose (kind, identifier, lat, lon, reported_at) matches one accepted
in the last ``dedupe_window_s`` seconds is dropped. For packets without their own timestamp,
``reported_at`` is ``None`` in that key, so copies arriving seconds apart still match.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from rem import realtime
from rem.db import get_sessionmaker, utcnow
from rem.ingest.base import PositionReport
from rem.models import Event, Position, Resource, Tracker
from rem.schemas import TrackerOut
from rem.services import resources as resource_svc
from rem_shared.enums import EventStatus

log = logging.getLogger(__name__)

DEDUPE_WINDOW_S = 60.0
# A timestamp this far in the future is a bad clock (or a DHM/HMS rollover); use receive time.
MAX_FUTURE_SKEW = timedelta(minutes=5)
_DEDUPE_MAX_KEYS = 10_000


@dataclass(slots=True)
class DispatchResult:
    status: str  # "ok" | "duplicate" | "no_event" | "invalid"
    tracker_id: int | None = None
    resource_id: int | None = None
    tracker_created: bool = False
    resource_moved: bool = False


@dataclass(slots=True)
class DispatcherStats:
    accepted: int = 0
    duplicates: int = 0
    no_event: int = 0
    invalid: int = 0
    trackers_created: int = 0
    failures: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def valid_position(lat: float, lon: float) -> bool:
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    return not (lat == 0.0 and lon == 0.0)  # "no fix" placeholder many trackers send


class Dispatcher:
    def __init__(
        self,
        session_factory: sessionmaker[Session] | None = None,
        *,
        dedupe_window_s: float = DEDUPE_WINDOW_S,
        clock=time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self.dedupe_window_s = dedupe_window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: OrderedDict[tuple, float] = OrderedDict()
        self.stats = DispatcherStats()

    def _sessions(self) -> sessionmaker[Session]:
        return self._session_factory or get_sessionmaker()

    # --- dedupe ------------------------------------------------------------------------------

    def _seen_recently(self, key: tuple) -> bool:
        now = self._clock()
        cutoff = now - self.dedupe_window_s
        while self._recent:
            at = next(iter(self._recent.values()))
            if at >= cutoff and len(self._recent) <= _DEDUPE_MAX_KEYS:
                break
            self._recent.popitem(last=False)
        if key in self._recent:
            return True
        self._recent[key] = now
        return False

    # --- main entry --------------------------------------------------------------------------

    def dispatch(self, report: PositionReport, *, event_id: int | None = None) -> DispatchResult:
        """Record one report. ``event_id`` overrides the active event (tests, simulator)."""
        ident = report.identifier.strip().upper()
        if not ident or not valid_position(report.lat, report.lon):
            self.stats.invalid += 1
            return DispatchResult("invalid")
        key = (
            report.source_kind,
            ident,
            round(report.lat, 5),
            round(report.lon, 5),
            report.reported_at,
        )
        with self._lock:
            if self._seen_recently(key):
                self.stats.duplicates += 1
                return DispatchResult("duplicate")
            try:
                with self._sessions()() as session:
                    result = self._record(session, report, ident, event_id)
                    session.commit()
            except Exception:
                self._recent.pop(key, None)  # let a retry through
                self.stats.failures += 1
                raise
        if result.status == "ok":
            self.stats.accepted += 1
            self.stats.trackers_created += int(result.tracker_created)
        elif result.status == "no_event":
            self.stats.no_event += 1
        return result

    def _record(
        self, session: Session, report: PositionReport, ident: str, event_id: int | None
    ) -> DispatchResult:
        if event_id is None:
            event_id = session.scalar(
                select(Event.id).where(Event.status == EventStatus.ACTIVE).limit(1)
            )
            if event_id is None:
                return DispatchResult("no_event")

        received_at = utcnow()
        reported_at = report.reported_at
        if reported_at is None or reported_at > received_at + MAX_FUTURE_SKEW:
            reported_at = received_at

        tracker, created = self._get_or_create_tracker(session, event_id, report, ident)
        session.add(
            Position(
                event_id=event_id,
                tracker_id=tracker.id,
                resource_id=tracker.resource_id,
                lat=report.lat,
                lon=report.lon,
                alt_m=report.alt_m,
                course=report.course,
                speed_mps=report.speed_mps,
                reported_at=reported_at,
                received_at=received_at,
                source_name=report.source_name,
                raw=report.raw,
            )
        )
        if tracker.last_seen_at is None or reported_at > tracker.last_seen_at:
            tracker.last_seen_at = reported_at
            tracker.last_lat = report.lat
            tracker.last_lon = report.lon

        resource_moved = False
        resource = session.get(Resource, tracker.resource_id) if tracker.resource_id else None
        if resource is not None and (
            resource.last_seen_at is None or reported_at > resource.last_seen_at
        ):
            resource.last_lat = report.lat
            resource.last_lon = report.lon
            resource.last_alt_m = report.alt_m
            resource.last_course = report.course
            resource.last_speed = report.speed_mps
            resource.last_seen_at = reported_at
            resource.last_tracker_id = tracker.id
            resource_moved = True

        session.flush()
        realtime.publish_on_commit(
            session,
            {
                "type": "tracker.upsert",
                "event_id": event_id,
                "data": TrackerOut.model_validate(tracker),
            },
        )
        if resource_moved:
            resource_svc.publish_resource(session, resource)
        return DispatchResult(
            "ok",
            tracker_id=tracker.id,
            resource_id=resource.id if resource else None,
            tracker_created=created,
            resource_moved=resource_moved,
        )

    def _get_or_create_tracker(
        self, session: Session, event_id: int, report: PositionReport, ident: str
    ) -> tuple[Tracker, bool]:
        stmt = select(Tracker).where(
            Tracker.event_id == event_id,
            Tracker.source_kind == report.source_kind,
            Tracker.identifier == ident,
        )
        tracker = session.scalar(stmt)
        if tracker is not None:
            return tracker, False
        tracker = Tracker(event_id=event_id, source_kind=report.source_kind, identifier=ident)
        try:
            # Another process (e.g. the CLI simulator) may create it concurrently.
            with session.begin_nested():
                session.add(tracker)
                session.flush()
        except IntegrityError:
            existing = session.scalar(stmt)
            if existing is None:
                raise
            return existing, False
        # No activity-log entry: unassigned trackers aren't event activity, and with APRS-IS they
        # can be every station in range (OPEN_QUESTIONS.md Q1). Mapping one to a resource is logged.
        return tracker, True
