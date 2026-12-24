import json
import math

import pytest

from backend.app.trace import MAX_POINTS, SIZE, build_trace


def gps(points, start=0, step=1.0, lat=40.0, lng=-105.0):
    """Points given in metres east and north."""
    k = 111_320.0
    return [{"t": start + i * step, "lat": lat + y / k, "lng": lng + x / (k * math.cos(math.radians(lat)))}
            for i, (x, y) in enumerate(points)]


STRAIGHT = [(i * 20, 0) for i in range(101)]  # 2 km east in 100 s


def test_shape_states_and_takeovers():
    trace = build_trace({0: gps(STRAIGHT)}, lambda t: 25_000 <= t < 75_000, [75_000])
    assert (trace["w"], trace["h"]) == (SIZE, 0)
    assert trace["p"] == [[0, 0, 0], [250, 0, 1], [750, 0, 0], [1000, 0, 0]]
    assert trace["k"] == [[750, 0]]


def test_north_is_up():
    trace = build_trace({0: gps([(0, i * 20) for i in range(20)])}, lambda t: False, [])
    assert trace["p"][0][:2] == [0, SIZE] and trace["p"][-1][:2] == [0, 0]


def test_location_and_size_are_not_stored():
    wiggle = [(i * 20, 200 * math.sin(i / 9)) for i in range(101)]
    here = build_trace({0: gps(wiggle)}, lambda t: True, [50_000])
    there = build_trace({0: gps([(x * 3, y * 3) for x, y in wiggle], lat=-33.0, lng=151.0)}, lambda t: True, [50_000])
    assert here == there
    assert set(here) == {"w", "h", "p", "k"}
    assert all(isinstance(v, int) for p in here["p"] for v in p)


def test_parked_or_without_gps():
    assert build_trace({}, lambda t: True, []) is None
    assert build_trace({0: None, 1: []}, lambda t: True, []) is None
    assert build_trace({0: gps([(i % 3, 0) for i in range(60)])}, lambda t: True, []) is None


def test_bad_fixes_are_dropped():
    points = gps(STRAIGHT)
    clean = build_trace({0: points}, lambda t: True, [])
    bad = [{"t": 10.5, "lat": 0, "lng": 0}, {"t": 20.5, "lat": 41.0, "lng": -100.0}, {"t": 30.5, "lat": None, "lng": 1},
           {"t": 31.5, "lat": float("nan"), "lng": 1}, {"t": "x"}, "junk", None]
    assert build_trace({0: points[:50], 2: bad, 1: points[50:]}, lambda t: True, []) == clean


def test_long_winding_drives_stay_small():
    points = [(i * 25, 900 * math.sin(i / 11) + 400 * math.sin(i / 3)) for i in range(4 * 3600)]
    trace = build_trace({0: gps(points)}, lambda t: t // 60_000 % 9 > 0, [])
    engaged_changes = sum(a[2] != b[2] for a, b in zip(trace["p"], trace["p"][1:]))
    assert len(trace["p"]) <= MAX_POINTS + 2 * engaged_changes + 2
    assert len(json.dumps(trace)) < 10_000


@pytest.mark.parametrize("t", [-5_000, 500_000])
def test_takeovers_outside_the_gps_track_stay_on_it(t):
    trace = build_trace({0: gps(STRAIGHT)}, lambda _: True, [t])
    assert trace["k"][0] in ([0, 0], [1000, 0])
