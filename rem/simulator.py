"""Demo data and a fake-rider simulator (T14).

``setup_demo`` creates demo resources (4 SAGs with two APRS trackers and 3-4 seats each, a sweep,
a lead) and imports the bundled Turkey Roll GPX routes if the event has none. ``Simulator`` then
walks each resource's trackers along random routes at 15-25 mph and feeds positions through an
in-memory ``QueueSource``, so they take the same path as real packets (dispatcher, DB, realtime).
Optionally it drops a random SAG/assist card every N minutes.

Run it with ``rem simulate --event ID`` (see README).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from rem.db import get_sessionmaker
from rem.ingest.base import PositionReport, QueueSource
from rem.models import Resource, Route, Tracker
from rem.schemas import CardCreate, LocationIn
from rem.services import cards as card_svc
from rem.services import routes as route_svc
from rem.services.geometry import RouteGeom, point_at
from rem_shared.enums import (
    CardSource,
    CardType,
    ResourceType,
    TrackerSourceKind,
)

log = logging.getLogger(__name__)

DEMO_GPX_DIR = Path(__file__).parent / "demo" / "gpx"
MPH = 0.44704
DEMO_PREFIX = "SIM"

# (name, type, seats, tracker count)
DEMO_RESOURCES: list[tuple[str, ResourceType, int | None, int]] = [
    ("SAG 1", ResourceType.SAG, 4, 2),
    ("SAG 2", ResourceType.SAG, 3, 2),
    ("SAG 3", ResourceType.SAG, 4, 2),
    ("SAG 4", ResourceType.SAG, 3, 2),
    ("Sweep", ResourceType.SWEEP, None, 1),
    ("Lead", ResourceType.LEAD, None, 1),
]
# Sample rider-facing driver names and vehicles for the demo SAGs (name -> (driver, vehicle)).
DEMO_DRIVERS: dict[str, tuple[str, str]] = {
    "SAG 1": ("Jane D.", "white Ford pickup"),
    "SAG 2": ("Marco R.", "silver Honda minivan"),
    "SAG 3": ("Priya S.", "blue Toyota Tacoma"),
    "SAG 4": ("Bob K.", "red Chevy Suburban"),
}

# (type, subtype, description, is_medical)
CARD_TEMPLATES = [
    (CardType.SAG, "ride.mechanical", "Flat tire, no spare", False),
    (CardType.SAG, "ride.tapping_out", "Rider is done for the day", False),
    (CardType.SAG, "ride.medical", "Rider dizzy, sitting on the shoulder", True),
    (CardType.SAG, "ride.other", "Lost, needs a ride back", False),
]


def setup_demo(session: Session, event_id: int) -> list[tuple[str, list[str]]]:
    """Create demo resources/trackers/routes in ``event_id`` (idempotent).

    Returns ``[(resource name, [tracker identifiers])]`` for the demo resources."""
    if session.scalar(select(Route.id).where(Route.event_id == event_id).limit(1)) is None:
        files = [(p.name, p.read_bytes()) for p in sorted(DEMO_GPX_DIR.glob("*.gpx"))]
        route_svc.add_gpx_files(session, event_id, files)
    out: list[tuple[str, list[str]]] = []
    for n, (name, rtype, seats, trackers) in enumerate(DEMO_RESOURCES, start=1):
        res = session.scalar(
            select(Resource).where(Resource.event_id == event_id, Resource.name == name)
        )
        if res is None:
            res = Resource(event_id=event_id, name=name, type=rtype, seats_total=seats)
            session.add(res)
            session.flush()
        if name in DEMO_DRIVERS and res.driver_name is None and res.vehicle_desc is None:
            res.driver_name, res.vehicle_desc = DEMO_DRIVERS[name]
        idents = []
        for t in range(1, trackers + 1):
            ident = f"{DEMO_PREFIX}{n}-{t}"
            idents.append(ident)
            exists = session.scalar(
                select(Tracker).where(
                    Tracker.event_id == event_id,
                    Tracker.source_kind == TrackerSourceKind.APRS,
                    Tracker.identifier == ident,
                )
            )
            if exists is None:
                session.add(
                    Tracker(
                        event_id=event_id,
                        resource_id=res.id,
                        source_kind=TrackerSourceKind.APRS,
                        identifier=ident,
                    )
                )
        out.append((name, idents))
    session.flush()
    return out


def bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


@dataclass
class Rider:
    """One simulated vehicle: position along a route, bouncing between its ends."""

    name: str
    identifiers: list[str]
    route: RouteGeom
    dist_m: float
    speed_mps: float
    direction: int = 1

    def step(self, seconds: float) -> tuple[float, float, float]:
        """Advance and return (lat, lon, course)."""
        before = point_at(self.route, self.dist_m)
        self.dist_m += self.direction * self.speed_mps * seconds
        if self.dist_m >= self.route.length_m:
            self.dist_m, self.direction = self.route.length_m, -1
        elif self.dist_m <= 0:
            self.dist_m, self.direction = 0.0, 1
        after = point_at(self.route, self.dist_m)
        course = bearing(*before, *after) if before != after else 0.0
        return after[0], after[1], course


@dataclass
class SimConfig:
    event_id: int
    interval_s: float = 5.0  # real seconds between position reports
    speedup: float = 1.0  # simulated seconds travelled per real second
    card_every_min: float | None = None
    seed: int | None = None


@dataclass
class Simulator:
    config: SimConfig
    session_factory: sessionmaker[Session] | None = None
    source: QueueSource = field(default_factory=lambda: QueueSource("simulator"))
    riders: list[Rider] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.config.seed)

    def _sessions(self) -> sessionmaker[Session]:
        return self.session_factory or get_sessionmaker()

    def prepare(self) -> None:
        """Create demo data and build the riders. Blocking (DB); call before ``run``."""
        with self._sessions()() as s, s.begin():
            demo = setup_demo(s, self.config.event_id)
            routes = [
                RouteGeom(r.id, r.geometry_json, r.cum_dist_m_json)
                for r in s.scalars(select(Route).where(Route.event_id == self.config.event_id))
            ]
        routes = [r for r in routes if r.length_m > 100]
        if not routes:
            raise RuntimeError("the event has no routes to simulate on")
        self.riders = []
        for name, idents in demo:
            route = self.rng.choice(routes)
            self.riders.append(
                Rider(
                    name,
                    idents,
                    route,
                    dist_m=self.rng.uniform(0, route.length_m),
                    speed_mps=self.rng.uniform(15, 25) * MPH,
                    direction=self.rng.choice((1, -1)),
                )
            )

    def tick(self) -> list[PositionReport]:
        """Advance every rider by one interval and queue (and return) their reports."""
        cfg = self.config
        reports = []
        for rider in self.riders:
            lat, lon, course = rider.step(cfg.interval_s * cfg.speedup)
            for i, ident in enumerate(rider.identifiers):
                # A second tracker in the same vehicle sits a few metres off.
                jitter = i * 0.00003
                reports.append(
                    PositionReport(
                        source_kind=TrackerSourceKind.APRS,
                        identifier=ident,
                        lat=lat + jitter,
                        lon=lon - jitter,
                        course=course,
                        speed_mps=rider.speed_mps,
                    )
                )
        for rep in reports:
            self.source.put(rep)
        return reports

    def add_random_card(self) -> int | None:
        """Create one random SAG card on the route near a rider, through the cards service (so it
        is validated, logged and published to the board live). Returns its number."""
        if not self.riders:
            return None
        rider = self.rng.choice(self.riders)
        lat, lon = point_at(rider.route, rider.dist_m)
        ctype, subtype, desc, medical = self.rng.choice(CARD_TEMPLATES)
        data = CardCreate(
            event_id=self.config.event_id,
            type=ctype,
            subtype=subtype,
            is_medical=medical,
            bib=str(self.rng.randint(100, 999)),
            party_size=1,
            source=CardSource.RADIO,
            description=f"[sim] {desc}",
            location=LocationIn(
                lat=lat, lon=lon, route_id=rider.route.route_id, route_mile_m=rider.dist_m
            ),
        )
        with self._sessions()() as s, s.begin():
            change = card_svc.create_card(s, data, None, actor="simulator")
            return change.card.number

    async def drive(self) -> None:
        """Emit reports forever (run as a task next to the attached ``source``)."""
        cfg = self.config
        loop = asyncio.get_running_loop()
        next_card = loop.time() + cfg.card_every_min * 60 if cfg.card_every_min else float("inf")
        while True:
            self.tick()
            if loop.time() >= next_card:
                number = await asyncio.to_thread(self.add_random_card)
                log.info("simulator: added card #%s", number)
                next_card = loop.time() + (cfg.card_every_min or 0) * 60
            await asyncio.sleep(cfg.interval_s)
