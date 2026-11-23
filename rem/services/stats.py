"""T26: post-event statistics. Pure computation over an event's cards (no FastAPI imports).

Null-timestamp rule (OPEN_QUESTIONS Q4): a card whose timestamp for either end of a duration is
null (it skipped that status) is left out of that duration only, and counted in ``left_out``.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.models import Card, Event, Resource, Route
from rem.services import events as event_svc
from rem_shared.enums import CardStatus

METERS_PER_MILE = 1609.344
MILE_BUCKET = 5
STAGES = (
    ("requested_to_assigned", "Requested to Assigned", "created_at", "assigned_at"),
    ("assigned_to_in_route", "Assigned to In Route", "assigned_at", "in_route_at"),
    ("in_route_to_complete", "In Route to Complete", "in_route_at", "completed_at"),
)


def percentile(sorted_values: list[float], p: float) -> float:
    """Nearest-rank percentile of an ascending list (non-empty)."""
    rank = max(1, math.ceil(p / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


def duration_stat(cards: list[Card], start: str, end: str) -> dict:
    values: list[float] = []
    left_out = 0
    for c in cards:
        a, b = getattr(c, start), getattr(c, end)
        if a is None or b is None:
            left_out += 1
            continue
        values.append((b - a).total_seconds())
    values.sort()
    return {
        "count": len(values),
        "left_out": left_out,
        "median_s": statistics.median(values) if values else None,
        "p90_s": percentile(values, 90) if values else None,
    }


def _tz(event: Event) -> ZoneInfo:
    try:
        return ZoneInfo(event.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def hourly_histogram(cards: list[Card], tz: ZoneInfo) -> list[dict]:
    """Requests per local clock hour, contiguous from the first to the last request."""
    counts: Counter[datetime] = Counter()
    for c in cards:
        counts[c.created_at.astimezone(tz).replace(minute=0, second=0, microsecond=0)] += 1
    if not counts:
        return []
    out = []
    # Step through UTC so DST changes can't skip or repeat an hour.
    lo = min(counts).astimezone(ZoneInfo("UTC"))
    hi = max(counts).astimezone(ZoneInfo("UTC"))
    cur = lo
    while cur <= hi:
        local = cur.astimezone(tz)
        out.append(
            {
                "hour": cur.isoformat().replace("+00:00", "Z"),
                "label": local.strftime("%a %H:00"),
                "count": counts.get(local, 0),
            }
        )
        cur += timedelta(hours=1)
    return out


def compute_stats(session: Session, event_id: int) -> dict:
    event = event_svc.get_event(session, event_id)
    cards = list(session.scalars(select(Card).where(Card.event_id == event_id)))

    by_type: dict[str, dict] = {}
    for c in cards:
        t = by_type.setdefault(c.type.value, {"type": c.type.value, "count": 0, "subtypes": {}})
        t["count"] += 1
        if c.subtype:
            t["subtypes"][c.subtype] = t["subtypes"].get(c.subtype, 0) + 1

    resolutions = Counter(c.resolution.value for c in cards if c.resolution is not None)
    open_cards = sum(1 for c in cards if c.status != CardStatus.COMPLETE)

    resources = {
        r.id: r for r in session.scalars(select(Resource).where(Resource.event_id == event_id))
    }
    per_sag: dict[int, dict] = {}
    for c in cards:
        r = resources.get(c.assigned_resource_id) if c.assigned_resource_id else None
        if r is None or r.type.value != "sag":
            continue
        row = per_sag.setdefault(
            r.id, {"resource_id": r.id, "name": r.name, "cards": 0, "riders_transported": 0}
        )
        row["cards"] += 1
        # Riders transported: completed ride cards (not cancelled/duplicate/no contact).
        if (
            (c.subtype or "").startswith("ride.")
            and c.resolution is not None
            and c.resolution.value == "completed"
        ):
            row["riders_transported"] += c.party_size

    routes = {r.id: r for r in session.scalars(select(Route).where(Route.event_id == event_id))}
    buckets: dict[tuple[int, int], int] = defaultdict(int)
    no_location = 0
    for c in cards:
        if c.route_id is None or c.route_mile_m is None or c.route_id not in routes:
            no_location += 1
            continue
        buckets[(c.route_id, int(c.route_mile_m // (MILE_BUCKET * METERS_PER_MILE)))] += 1
    by_route: list[dict] = []
    for rid in sorted(routes):
        rows = [
            {"from_mi": b * MILE_BUCKET, "to_mi": (b + 1) * MILE_BUCKET, "count": n}
            for (r, b), n in sorted(buckets.items())
            if r == rid
        ]
        if rows:
            by_route.append({"route_id": rid, "name": routes[rid].name, "buckets": rows})

    return {
        "event_id": event_id,
        "total_cards": len(cards),
        "open_cards": open_cards,
        "by_type": sorted(by_type.values(), key=lambda t: t["type"]),
        "resolutions": dict(sorted(resolutions.items())),
        "durations": {
            key: {"label": label, **duration_stat(cards, a, b)} for key, label, a, b in STAGES
        },
        "per_sag": sorted(per_sag.values(), key=lambda r: r["name"]),
        "by_route": by_route,
        "no_route_location": no_location,
        "mile_bucket_mi": MILE_BUCKET,
        "per_hour": hourly_histogram(cards, _tz(event)),
        "timezone": event.timezone,
    }
