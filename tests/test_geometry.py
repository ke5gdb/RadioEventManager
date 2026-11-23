"""Tests for rem.services.geometry (pure route math)."""

import math
import random
from pathlib import Path

import pytest

from rem.services.geometry import (
    METERS_PER_MILE,
    PASS_MERGE_GAP_M,
    GpxError,
    RouteGeom,
    cumulative_distances,
    from_units,
    haversine_m,
    load_gpx,
    locate,
    match_route_hint,
    parse_mile_query,
    point_at,
    to_units,
)

GPX_DIR = Path(__file__).parent / "fixtures" / "gpx"

# Expected lengths from TASKS.md T06 (miles, +/- 0.2).
EXPECTED_MI = {
    "32 TURNAROUND": 31.6,
    "35 SPILLWAY GRAVEL": 34.5,
    "62 EAST LOOP": 62.0,
    "8 MILE LOOP": 7.4,
    "ROUTE 44": 43.6,
}
ROUTE_IDS = {name: i for i, name in enumerate(sorted(EXPECTED_MI), start=1)}
NAMES = {i: name for name, i in ROUTE_IDS.items()}

# A vertex of "32 TURNAROUND" on its out-and-back section: passed outbound around
# 9.2 km and again on the way back around 41.9 km.
OUT_AND_BACK_32 = (33.277750000000005, -97.09452)


@pytest.fixture(scope="module")
def routes() -> dict[str, RouteGeom]:
    out: dict[str, RouteGeom] = {}
    for f in sorted(GPX_DIR.glob("*.gpx")):
        (parsed,) = load_gpx(f.read_bytes())
        out[parsed.name] = RouteGeom.from_points(ROUTE_IDS[parsed.name], parsed.points)
    return out


# --------------------------------------------------------------------------------------
# GPX loading
# --------------------------------------------------------------------------------------


def _gpx(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">'
        f"{body}</gpx>"
    ).encode()


def _trkpts(pts) -> str:
    return "".join(f'<trkpt lat="{a}" lon="{b}"/>' for a, b in pts)


def test_fixture_lengths(routes):
    assert set(routes) == set(EXPECTED_MI)  # names are whitespace-normalized
    for name, expected in EXPECTED_MI.items():
        assert to_units(routes[name].length_m, "mi") == pytest.approx(expected, abs=0.2), name


def test_load_gpx_concatenates_segments():
    data = _gpx(
        "<trk><name>Two segs</name>"
        f"<trkseg>{_trkpts([(33.0, -97.0), (33.001, -97.0)])}</trkseg>"
        f"<trkseg>{_trkpts([(33.002, -97.0), (33.003, -97.0)])}</trkseg>"
        "</trk>"
    )
    warnings: list[str] = []
    (r,) = load_gpx(data, warnings=warnings)
    assert r.name == "Two segs"
    assert r.points == [(33.0, -97.0), (33.001, -97.0), (33.002, -97.0), (33.003, -97.0)]
    assert warnings == []


def test_load_gpx_multiple_tracks_warns_and_returns_each(caplog):
    data = _gpx(
        f"<trk><name>A</name><trkseg>{_trkpts([(33.0, -97.0), (33.01, -97.0)])}</trkseg></trk>"
        f"<trk><name>B</name><trkseg>{_trkpts([(34.0, -97.0), (34.01, -97.0)])}</trkseg></trk>"
    )
    warnings: list[str] = []
    with caplog.at_level("WARNING"):
        result = load_gpx(data, warnings=warnings)
    assert [r.name for r in result] == ["A", "B"]
    assert len(warnings) == 1 and "2 tracks" in warnings[0]
    assert "2 tracks" in caplog.text


def test_load_gpx_rte_and_fallback_names():
    data = _gpx(
        "<metadata><name>My  Ride</name></metadata>"
        '<rte><rtept lat="33.0" lon="-97.0"/><rtept lat="33.0" lon="-97.0"/>'
        '<rtept lat="33.01" lon="-97.01"/></rte>'
    )
    (r,) = load_gpx(data)
    assert r.name == "My Ride"
    assert r.points == [(33.0, -97.0), (33.01, -97.01)]  # consecutive duplicate dropped


def test_load_gpx_skips_degenerate_track():
    data = _gpx(
        f"<trk><name>Dot</name><trkseg>{_trkpts([(33.0, -97.0)])}</trkseg></trk>"
        f"<trk><name>Line</name><trkseg>{_trkpts([(33.0, -97.0), (33.1, -97.0)])}</trkseg></trk>"
    )
    warnings: list[str] = []
    result = load_gpx(data, warnings=warnings)
    assert [r.name for r in result] == ["Line"]
    assert any("Dot" in w for w in warnings)


def test_load_gpx_accepts_bom():
    data = b"\xef\xbb\xbf" + _gpx(
        f"<trk><name>X</name><trkseg>{_trkpts([(33.0, -97.0), (33.1, -97.0)])}</trkseg></trk>"
    )
    assert load_gpx(data)[0].name == "X"


@pytest.mark.parametrize(
    "data",
    [b"not xml at all", b"<gpx><broken", _gpx(""), _gpx('<wpt lat="33" lon="-97"/>')],
)
def test_load_gpx_rejects_unusable(data):
    with pytest.raises(GpxError):
        load_gpx(data)


# --------------------------------------------------------------------------------------
# Distances & interpolation
# --------------------------------------------------------------------------------------


def test_haversine_one_degree_latitude():
    assert haversine_m(0, 0, 1, 0) == pytest.approx(111_195, rel=1e-4)
    assert haversine_m(33.2, -97.1, 33.2, -97.1) == 0


def test_cumulative_distances():
    assert cumulative_distances([]) == []
    assert cumulative_distances([(33.0, -97.0)]) == [0.0]
    cum = cumulative_distances([(0, 0), (1, 0), (2, 0)])
    assert cum[0] == 0
    assert cum[1] == pytest.approx(111_195, rel=1e-4)
    assert cum[2] == pytest.approx(2 * cum[1])


def test_point_at_interpolates_and_clamps():
    r = RouteGeom.from_points(1, [(33.0, -97.0), (33.01, -97.0), (33.01, -97.01)])
    assert point_at(r, -50) == (33.0, -97.0)
    assert point_at(r, r.length_m + 50) == (33.01, -97.01)
    assert point_at(r, r.cum_dist_m[1]) == pytest.approx((33.01, -97.0))
    lat, lon = point_at(r, r.cum_dist_m[1] / 2)
    assert (lat, lon) == pytest.approx((33.005, -97.0))


def test_routegeom_validates():
    with pytest.raises(ValueError):
        RouteGeom(1, [(0, 0), (1, 1)], [0.0])
    with pytest.raises(ValueError):
        RouteGeom(1, [], [])


def test_units():
    assert to_units(METERS_PER_MILE, "mi") == pytest.approx(1)
    assert to_units(2500, "km") == pytest.approx(2.5)
    assert from_units(12.5, "mi") == pytest.approx(12.5 * 1609.344)
    with pytest.raises(ValueError):
        to_units(1, "furlongs")


# --------------------------------------------------------------------------------------
# locate
# --------------------------------------------------------------------------------------


def test_shared_start_returns_all_routes(routes):
    lat, lon = routes["32 TURNAROUND"].points[0]
    cands = locate(routes.values(), lat, lon)
    assert {c.route_id for c in cands} == set(ROUTE_IDS.values())
    # Every route here is a loop or out-and-back, so the start point is also near the finish.
    for r in routes.values():
        near_start = [c for c in cands if c.route_id == r.route_id and c.distance_m < 500]
        assert near_start, NAMES[r.route_id]


def test_out_and_back_returns_two_passes(routes):
    r32 = routes["32 TURNAROUND"]
    cands = [c for c in locate(routes.values(), *OUT_AND_BACK_32) if c.route_id == r32.route_id]
    assert len(cands) == 2
    out, back = sorted(c.distance_m for c in cands)
    assert out == pytest.approx(9226, abs=50)
    assert back == pytest.approx(41937, abs=50)
    assert all(c.offset_m < 15 for c in cands)


def test_route_32_lies_on_route_44(routes):
    """Every sampled point of route 32 also resolves to ROUTE 44 (they overlap entirely)."""
    r32, r44 = routes["32 TURNAROUND"], routes["ROUTE 44"]
    d = 0.0
    while d <= r32.length_m:
        cands = locate([r32, r44], *point_at(r32, d))
        assert any(c.route_id == r44.route_id for c in cands), f"32 at {d:.0f} m"
        d += 500


@pytest.mark.parametrize("name", sorted(EXPECTED_MI))
def test_point_at_locate_round_trip(routes, name):
    r = routes[name]
    rng = random.Random(name)
    distances = [0.0, r.length_m] + [rng.uniform(0, r.length_m) for _ in range(200)]
    for d in distances:
        lat, lon = point_at(r, d)

        # Projection math alone (no pass merging) is exact.
        raw = locate([r], lat, lon, merge_gap_m=0)
        best = min(raw, key=lambda c: abs(c.distance_m - d))
        assert abs(best.distance_m - d) < 1.0, f"{name} at {d:.0f} m -> {best}"
        assert best.offset_m < 1.0

        # With default merging, it is still within 1 m, unless the point sits at the tip
        # of a turnaround where both legs are within PASS_MERGE_GAP_M and collapse to one.
        cands = locate([r], lat, lon)
        best = min(cands, key=lambda c: abs(c.distance_m - d))
        if abs(best.distance_m - d) >= 1.0:
            twins = [c for c in raw if 1.0 <= abs(c.distance_m - d) <= PASS_MERGE_GAP_M]
            assert twins and abs(best.distance_m - d) <= PASS_MERGE_GAP_M, (name, d, best)


def test_near_turnaround_tip_keeps_both_legs(routes):
    """~220 m before route 32's turnaround the legs are ~440 m of mileage apart: 2 passes."""
    r32 = routes["32 TURNAROUND"]
    cands = locate([r32], *point_at(r32, 25245))
    assert sorted(round(c.distance_m) for c in cands) == [25245, pytest.approx(25688, abs=5)]


def test_far_point_returns_nothing(routes):
    assert locate(routes.values(), 40.0, -105.0) == []


def test_candidates_sorted_by_offset_then_route(routes):
    lat, lon = routes["32 TURNAROUND"].points[0]
    cands = locate(routes.values(), lat, lon)
    keys = [(c.offset_m, c.route_id) for c in cands]
    assert keys == sorted(keys)


# Synthetic geometry: a straight north-south road with a vertex every ~11 m.
STEP = 0.0001  # degrees latitude, ~11.1 m
NS_ROAD = [(33.0 + i * STEP, -97.0) for i in range(271)]  # ~3 km


def test_dense_vertices_collapse_to_one_candidate():
    r = RouteGeom.from_points(7, NS_ROAD)
    cands = locate([r], 33.0 + 135 * STEP, -97.0)
    assert len(cands) == 1
    assert cands[0].distance_m == pytest.approx(r.cum_dist_m[135], abs=0.01)


def test_offset_limit_and_measurement():
    r = RouteGeom.from_points(7, NS_ROAD)
    lat = 33.015
    lon_100m = -97.0 + 100 / (111_195 * math.cos(math.radians(lat)))
    (c,) = locate([r], lat, lon_100m)
    assert c.offset_m == pytest.approx(100, abs=0.5)
    lon_200m = -97.0 + 200 / (111_195 * math.cos(math.radians(lat)))
    assert locate([r], lat, lon_200m) == []
    assert len(locate([r], lat, lon_200m, max_offset_m=250)) == 1


def test_synthetic_out_and_back():
    road = NS_ROAD + NS_ROAD[-2::-1]  # out ~3 km and back on the same road
    r = RouteGeom.from_points(9, road)
    tip = r.length_m / 2

    # 1 km from the start: passed at ~1 km and again at ~5 km.
    cands = locate([r], 33.0 + 90 * STEP, -97.0)
    assert len(cands) == 2
    assert sorted(c.distance_m for c in cands) == pytest.approx(
        [r.cum_dist_m[90], 2 * tip - r.cum_dist_m[90]], abs=0.01
    )

    # Right at the turnaround, the two passes are the same place: one candidate.
    assert len(locate([r], *NS_ROAD[-3])) == 1


def test_two_routes_on_same_road_both_returned():
    a = RouteGeom.from_points(1, NS_ROAD)
    b = RouteGeom.from_points(2, NS_ROAD[100:])
    cands = locate([b, a], 33.0 + 150 * STEP, -97.0)
    assert [c.route_id for c in cands] == [1, 2]  # equal offsets, tie broken by route id
    assert cands[0].distance_m == pytest.approx(a.cum_dist_m[150], abs=0.01)
    assert cands[1].distance_m == pytest.approx(b.cum_dist_m[50], abs=0.01)


# --------------------------------------------------------------------------------------
# Mile queries
# --------------------------------------------------------------------------------------

MI = 1609.344


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("12.5", (None, 12.5 * MI)),
        ("  12.5  ", (None, 12.5 * MI)),
        (".5", (None, 0.5 * MI)),
        ("44 12.5", ("44", 12.5 * MI)),
        ("ROUTE 44 mi 12.5", ("ROUTE 44", 12.5 * MI)),
        ("route 44 mile 12.5", ("route 44", 12.5 * MI)),
        ("44 @ 12.5", ("44", 12.5 * MI)),
        ("44/12.5", ("44", 12.5 * MI)),
        ("mile 12.5", (None, 12.5 * MI)),
        ("mi 3", (None, 3 * MI)),
        ("12.5 mi", (None, 12.5 * MI)),
        ("8 mile loop 3", ("8 mile loop", 3 * MI)),
        ("62  east loop   40", ("62 east loop", 40 * MI)),
        ("20 km", (None, 20_000)),
        ("44 km 20", ("44", 20_000)),
        ("R44 12", ("R44", 12 * MI)),
    ],
)
def test_parse_mile_query(query, expected):
    hint, dist = parse_mile_query(query)
    assert hint == expected[0]
    assert dist == pytest.approx(expected[1])


def test_parse_mile_query_uses_event_units():
    assert parse_mile_query("44 12.5", "km") == ("44", pytest.approx(12_500))
    assert parse_mile_query("12.5 mi", "km") == (None, pytest.approx(12.5 * MI))


@pytest.mark.parametrize(
    "query", ["", "   ", "ROUTE 44", "route", "ROUTE44", "123 Main St", "Main & 5th", "-3", "abc"]
)
def test_parse_mile_query_rejects(query):
    assert parse_mile_query(query) is None


def test_match_route_hint():
    names = {i: n for i, n in NAMES.items()}
    by_name = ROUTE_IDS
    assert match_route_hint("44", names) == [by_name["ROUTE 44"]]
    assert match_route_hint("ROUTE 44", names) == [by_name["ROUTE 44"]]
    assert match_route_hint("route 44", names) == [by_name["ROUTE 44"]]
    assert match_route_hint("32", names) == [by_name["32 TURNAROUND"]]
    assert match_route_hint("8", names) == [by_name["8 MILE LOOP"]]
    assert match_route_hint("8 mile loop", names) == [by_name["8 MILE LOOP"]]
    assert match_route_hint("east", names) == [by_name["62 EAST LOOP"]]
    assert sorted(match_route_hint("loop", names)) == sorted(
        [by_name["62 EAST LOOP"], by_name["8 MILE LOOP"]]
    )
    assert match_route_hint("99", names) == []
    assert match_route_hint("route", names) == []


def test_mile_query_end_to_end(routes):
    """'44 12.5' -> ROUTE 44 at mile 12.5 -> point -> locate finds ROUTE 44 at 12.5 mi."""
    hint, dist = parse_mile_query("44 12.5")
    (rid,) = match_route_hint(hint, NAMES)
    r44 = routes["ROUTE 44"]
    assert rid == r44.route_id
    lat, lon = point_at(r44, dist)
    cands = [c for c in locate(routes.values(), lat, lon) if c.route_id == rid]
    assert any(abs(to_units(c.distance_m, "mi") - 12.5) < 0.001 for c in cands)
