"""Route geometry: GPX import, along-route distances, and point <-> (route, mile) lookups.

Pure module: no database, HTTP, or FastAPI code. All distances are meters; convert to the
event's display units only at the edges with :func:`to_units` / :func:`from_units`.

Event routes overlap heavily and contain out-and-back sections, so a reverse lookup
(:func:`locate`) never guesses: it returns every pass of every route near the point.
"""

from __future__ import annotations

import bisect
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

import gpxpy

from rem_shared.enums import Units

logger = logging.getLogger(__name__)

EARTH_RADIUS_M = 6_371_008.8  # mean Earth radius (IUGG)
METERS_PER_MILE = 1609.344
METERS_PER_KM = 1000.0

DEFAULT_MAX_OFFSET_M = 150.0
# Projections onto the same route whose mileage ranges are within this gap are one pass.
PASS_MERGE_GAP_M = 200.0

LatLon = tuple[float, float]


class GpxError(ValueError):
    """The uploaded file is not usable GPX (unparseable, or has no track/route with 2+ points)."""


@dataclass(frozen=True)
class ParsedRoute:
    """One track or route read from a GPX file."""

    name: str
    points: list[LatLon]


@dataclass(frozen=True)
class RouteGeom:
    """A route's geometry ready for lookups. ``cum_dist_m`` has the same length as ``points``.

    Build from a DB row with ``RouteGeom(row.id, row.geometry_json, row.cum_dist_m_json)``,
    or from raw points with :meth:`from_points`.
    """

    route_id: int
    points: Sequence[Sequence[float]]
    cum_dist_m: Sequence[float]

    def __post_init__(self) -> None:
        if len(self.points) != len(self.cum_dist_m):
            raise ValueError("points and cum_dist_m must have the same length")
        if len(self.points) < 1:
            raise ValueError("route has no points")

    @classmethod
    def from_points(cls, route_id: int, points: Sequence[Sequence[float]]) -> RouteGeom:
        return cls(route_id, points, cumulative_distances(points))

    @property
    def length_m(self) -> float:
        return float(self.cum_dist_m[-1])


class Candidate(NamedTuple):
    """One pass of one route near a point."""

    route_id: int
    distance_m: float  # along-route distance from the start
    offset_m: float  # how far the query point is from the route line


# --------------------------------------------------------------------------------------
# Units
# --------------------------------------------------------------------------------------


def _unit_factor(units: Units | str) -> float:
    u = Units(units)
    return METERS_PER_MILE if u is Units.MI else METERS_PER_KM


def to_units(meters: float, units: Units | str) -> float:
    """Meters -> event display units (mi or km)."""
    return meters / _unit_factor(units)


def from_units(value: float, units: Units | str) -> float:
    """Event display units (mi or km) -> meters."""
    return value * _unit_factor(units)


# --------------------------------------------------------------------------------------
# GPX import
# --------------------------------------------------------------------------------------


def _clean_name(name: str | None) -> str:
    return " ".join((name or "").split())


def _dedupe(points: Iterable[LatLon]) -> list[LatLon]:
    """Drop consecutive duplicate vertices (zero-length segments)."""
    out: list[LatLon] = []
    for p in points:
        if not out or out[-1] != p:
            out.append(p)
    return out


def load_gpx(data: bytes | str, *, warnings: list[str] | None = None) -> list[ParsedRoute]:
    """Parse a GPX file into routes.

    Each ``<trk>`` becomes one route (its ``<trkseg>`` elements are concatenated in order) and
    each ``<rte>`` becomes one route. Waypoints are ignored. A file holding several tracks or
    routes returns all of them and records a warning. Human-readable warnings are logged and,
    if ``warnings`` is given, appended to it so the caller can show them to the user.

    Raises :class:`GpxError` when the file can't be parsed or contains nothing usable.
    """
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Rare non-UTF-8 export; coordinates are ASCII, so only names could be garbled.
            text = data.decode("latin-1")
    else:
        text = data.lstrip("﻿")

    try:
        gpx = gpxpy.parse(text)
    except Exception as e:  # gpxpy raises GPXException, but malformed XML can surface others
        raise GpxError(f"Could not parse GPX: {e}") from e

    msgs: list[str] = []
    fallback = _clean_name(gpx.name)
    raw: list[tuple[str, list[LatLon]]] = []

    for i, trk in enumerate(gpx.tracks, start=1):
        pts = [(p.latitude, p.longitude) for seg in trk.segments for p in seg.points]
        raw.append((_clean_name(trk.name) or fallback or f"Track {i}", pts))
    for i, rte in enumerate(gpx.routes, start=1):
        pts = [(p.latitude, p.longitude) for p in rte.points]
        raw.append((_clean_name(rte.name) or fallback or f"Route {i}", pts))

    routes: list[ParsedRoute] = []
    for name, pts in raw:
        pts = _dedupe(pts)
        if len(pts) < 2:
            msgs.append(f"Skipped {name!r}: fewer than 2 distinct points")
            continue
        routes.append(ParsedRoute(name=name, points=pts))

    if not routes:
        raise GpxError("GPX file contains no track or route with at least 2 points")
    if len(raw) > 1:
        msgs.append(
            f"GPX file contains {len(raw)} tracks/routes; imported each separately: "
            + ", ".join(repr(r.name) for r in routes)
        )

    for m in msgs:
        logger.warning(m)
    if warnings is not None:
        warnings.extend(msgs)
    return routes


# --------------------------------------------------------------------------------------
# Distances
# --------------------------------------------------------------------------------------


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def cumulative_distances(points: Sequence[Sequence[float]]) -> list[float]:
    """Along-route distance in meters at each vertex; ``[0.0, ...]``, same length as points."""
    if not points:
        return []
    out = [0.0]
    total = 0.0
    for (la1, lo1), (la2, lo2) in zip(points, points[1:], strict=False):
        total += haversine_m(la1, lo1, la2, lo2)
        out.append(total)
    return out


def point_at(route: RouteGeom, distance_m: float) -> LatLon:
    """The (lat, lon) at ``distance_m`` along the route, interpolated between vertices.

    Distances before the start or past the end clamp to the end points.
    """
    pts = route.points
    cum = route.cum_dist_m
    if distance_m <= cum[0] or len(pts) == 1:
        return (float(pts[0][0]), float(pts[0][1]))
    if distance_m >= cum[-1]:
        return (float(pts[-1][0]), float(pts[-1][1]))
    # cum[i] <= distance_m < cum[i+1]
    i = bisect.bisect_right(cum, distance_m) - 1
    seg = cum[i + 1] - cum[i]
    t = 0.0 if seg <= 0 else (distance_m - cum[i]) / seg
    (la1, lo1), (la2, lo2) = pts[i], pts[i + 1]
    return (la1 + (la2 - la1) * t, lo1 + (lo2 - lo1) * t)


# --------------------------------------------------------------------------------------
# Reverse lookup
# --------------------------------------------------------------------------------------


class _Proj(NamedTuple):
    seg: int
    distance_m: float
    offset_m: float


def _project_route(route: RouteGeom, lat: float, lon: float, max_offset_m: float) -> list[_Proj]:
    """Project the point onto every segment of the route; keep those within max_offset_m.

    Uses a local equirectangular plane centred on the query point. That plane is an affine
    map of (lat, lon), so the projection parameter ``t`` agrees exactly with the linear
    interpolation in :func:`point_at` (which makes ``point_at`` -> ``locate`` round-trip).
    """
    pts = route.points
    cum = route.cum_dist_m
    ky = math.radians(1) * EARTH_RADIUS_M
    kx = ky * math.cos(math.radians(lat))

    def xy(p: Sequence[float]) -> tuple[float, float]:
        dlon = (p[1] - lon + 180.0) % 360.0 - 180.0
        return (dlon * kx, (p[0] - lat) * ky)

    if len(pts) == 1:
        off = haversine_m(lat, lon, pts[0][0], pts[0][1])
        return [_Proj(0, 0.0, off)] if off <= max_offset_m else []

    # Generous plane-space bounding-box prefilter; the final offset is measured with haversine.
    lim = max_offset_m * 1.05 + 1.0
    out: list[_Proj] = []
    ax, ay = xy(pts[0])
    for i in range(len(pts) - 1):
        bx, by = xy(pts[i + 1])
        if not (
            (ax > lim and bx > lim)
            or (ax < -lim and bx < -lim)
            or (ay > lim and by > lim)
            or (ay < -lim and by < -lim)
        ):
            dx, dy = bx - ax, by - ay
            d2 = dx * dx + dy * dy
            t = 0.0 if d2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / d2))
            (la1, lo1), (la2, lo2) = pts[i], pts[i + 1]
            plat = la1 + (la2 - la1) * t
            plon = lo1 + (lo2 - lo1) * t
            off = haversine_m(lat, lon, plat, plon)
            if off <= max_offset_m:
                out.append(_Proj(i, cum[i] + (cum[i + 1] - cum[i]) * t, off))
        ax, ay = bx, by
    return out


def _collapse_passes(projs: list[_Proj], merge_gap_m: float) -> list[_Proj]:
    """Reduce per-segment projections (in segment order) to one projection per pass.

    A pass is a local minimum of offset along the route: neighbouring segments of the same
    pass report their shared vertex at a larger offset, so only the true foot survives.
    Minima within ``merge_gap_m`` of mileage of each other are then collapsed into the
    closest one. That absorbs GPS jitter on a single pass and the very tip of a turnaround,
    while the two legs of an out-and-back (far apart in mileage) stay separate.
    """
    n = len(projs)
    minima: list[_Proj] = []
    for k, p in enumerate(projs):
        prev = projs[k - 1] if k > 0 and projs[k - 1].seg == p.seg - 1 else None
        nxt = projs[k + 1] if k + 1 < n and projs[k + 1].seg == p.seg + 1 else None
        if (prev is None or p.offset_m <= prev.offset_m) and (
            nxt is None or p.offset_m <= nxt.offset_m
        ):
            minima.append(p)

    minima.sort(key=lambda p: p.distance_m)
    clusters: list[list[_Proj]] = []
    for p in minima:
        if clusters and p.distance_m - clusters[-1][-1].distance_m <= merge_gap_m:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    return [min(c, key=lambda p: p.offset_m) for c in clusters]


def locate(
    routes: Iterable[RouteGeom],
    lat: float,
    lon: float,
    max_offset_m: float = DEFAULT_MAX_OFFSET_M,
    *,
    merge_gap_m: float = PASS_MERGE_GAP_M,
) -> list[Candidate]:
    """Every pass of every route within ``max_offset_m`` of the point.

    A route that passes the point twice (out-and-back, or a loop's start and finish) yields
    one candidate per pass. Sorted by offset, then route id, then distance along the route.
    """
    out: list[Candidate] = []
    for route in routes:
        projs = _project_route(route, lat, lon, max_offset_m)
        for p in _collapse_passes(projs, merge_gap_m):
            out.append(Candidate(route.route_id, p.distance_m, p.offset_m))
    out.sort(key=lambda c: (c.offset_m, c.route_id, c.distance_m))
    return out


# --------------------------------------------------------------------------------------
# Mile queries
# --------------------------------------------------------------------------------------

_MI_WORDS = r"mi|mile|miles|mm"
_KM_WORDS = r"km|kms|kilometer|kilometers|kilometre|kilometres"
_MILE_QUERY_RE = re.compile(
    rf"""
    ^\s*
    (?P<hint>.*?)                                  # optional route hint (lazy)
    \s*
    (?:(?P<sepunit>{_MI_WORDS}|{_KM_WORDS})\.?\s*  # "mi 12.5", "km 20"
      |[@/#:,]\s*                                  # "44 @ 12.5", "44/12.5"
      |(?<=\s)|^                                   # or just whitespace / nothing
    )
    (?P<num>\d+(?:\.\d*)?|\.\d+)                   # the distance
    \s*(?P<unit>{_MI_WORDS}|{_KM_WORDS})?\.?       # optional trailing unit
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
# Words that only say "this is a route" and carry no identity on their own.
_ROUTE_WORDS = {"route", "rte", "rt", "r"}


def _unit_from_word(word: str | None) -> Units | None:
    if not word:
        return None
    return Units.KM if re.fullmatch(_KM_WORDS, word, re.IGNORECASE) else Units.MI


def parse_mile_query(query: str, units: Units | str = Units.MI) -> tuple[str | None, float] | None:
    """Parse a mile-marker query into ``(route_hint | None, distance_m)``.

    Accepts e.g. ``"12.5"``, ``"44 12.5"``, ``"ROUTE 44 mi 12.5"``, ``"44 @ 12.5"``,
    ``"mile 12.5"``, ``"12.5 km"``. The number is in the event's ``units`` unless the query
    names a unit. Returns ``None`` when the text isn't a mile query (e.g. ``"ROUTE 44"``
    alone, or a street address). The hint is returned as typed (whitespace-normalized); use
    :func:`match_route_hint` to resolve it against route names.
    """
    m = _MILE_QUERY_RE.match(query)
    if not m:
        return None
    hint = _clean_name(m.group("hint")) or None
    if hint is not None:
        tokens = _tokens(hint)
        # "ROUTE 44" alone means route 44 with no mile; "route" carries no identity.
        if not tokens or all(t in _ROUTE_WORDS for t in tokens):
            return None
    unit = _unit_from_word(m.group("unit")) or _unit_from_word(m.group("sepunit")) or Units(units)
    return (hint, from_units(float(m.group("num")), unit))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def match_route_hint(hint: str, routes: Mapping[int, str]) -> list[int]:
    """Route ids whose name matches a hint from :func:`parse_mile_query`.

    An exact (case/whitespace-insensitive) name match wins. Otherwise a route matches when
    every hint token, ignoring filler like "route", appears as a whole token in its name, so
    ``"44"`` matches ``"ROUTE 44"`` and ``"32"`` matches ``"32 TURNAROUND"``.
    """
    norm = " ".join(_tokens(hint))
    exact = [rid for rid, name in routes.items() if " ".join(_tokens(name)) == norm]
    if exact:
        return exact
    want = [t for t in _tokens(hint) if t not in _ROUTE_WORDS]
    if not want:
        return []
    return [rid for rid, name in routes.items() if set(want) <= set(_tokens(name))]
