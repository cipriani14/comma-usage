import json
from pathlib import Path

import pytest

from backend.app.metrics import compute_route_metrics, route_time_bounds

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "public_route.json").read_text())
ROUTE = FIXTURE["route"]
EVENTS = {int(k): v for k, v in FIXTURE["events"].items()}
COORDS = {int(k): v for k, v in FIXTURE["coords"].items()}
DONGLE = "5beb9b58bd12b691"


def test_real_route_metrics():
    row = compute_route_metrics(ROUTE, DONGLE, EVENTS, COORDS)
    assert row["engagement_source"] == "events"
    assert row["segment_count"] == 16 and row["segments_measured"] == 16
    assert row["duration"] == 925.0
    assert row["distance"] == pytest.approx(10.198, abs=0.001)
    # Cross-checked against a second-by-second replay of the state events.
    assert row["engaged_duration"] == 825.3
    assert row["override_duration"] == 10.8
    assert row["engagement_percentage"] == 89.2
    assert row["disengagement_count"] == 2  # the 3rd, 65 s before the end, is the driver parking
    assert row["engaged_miles"] + row["disengaged_miles"] == pytest.approx(row["distance"], abs=0.002)
    assert 0 < row["override_miles"] < row["engaged_miles"]
    assert 0 < row["longest_engaged_miles"] < row["engaged_miles"]


def test_missing_segments_marks_partial():
    events = dict(EVENTS)
    events[15] = None
    row = compute_route_metrics(ROUTE, DONGLE, events, COORDS)
    assert row["engagement_source"] == "partial"
    assert row["segments_measured"] == 15


def test_no_event_data_means_unknown_not_zero():
    row = compute_route_metrics(ROUTE, DONGLE, {}, {})
    assert row["engagement_source"] == "none"
    assert row["engagement_percentage"] is None
    assert row["engaged_miles"] is None
    assert row["distance"] > 0


def test_time_fraction_used_without_gps():
    row = compute_route_metrics(ROUTE, DONGLE, EVENTS, {})
    assert row["engaged_miles"] == pytest.approx(row["distance"] * 825.3 / 925.0, abs=0.01)


def _route(seg_ms=60_000, n=2, start=1_700_000_000_000):
    return {
        "fullname": f"{DONGLE}|test", "distance": 2.0,
        "segment_numbers": list(range(n)),
        "segment_start_times": [start + i * seg_ms for i in range(n)],
        "segment_end_times": [start + (i + 1) * seg_ms for i in range(n)],
        "start_time_utc_millis": start, "end_time_utc_millis": start + n * seg_ms,
    }


def _state(offset, enabled, state="enabled"):
    return {"type": "state", "route_offset_millis": offset,
            "data": {"enabled": enabled, "state": state if enabled else "disabled"}}


def test_disengagement_counting_and_override():
    events = {
        0: [_state(0, False), _state(10_000, True), _state(30_000, True, "overriding"),
            _state(40_000, True), _state(50_000, False)],
        1: [_state(60_000, False), _state(70_000, True)],
    }
    row = compute_route_metrics(_route(), DONGLE, events, {})
    # engaged 10-50s and 70-120s = 90s of 120s; overriding 30-40s
    assert row["engaged_duration"] == 90.0
    assert row["override_duration"] == 10.0
    assert row["disengagement_count"] == 1  # still engaged at the end: not a disengagement
    assert row["engagement_percentage"] == 75.0


def test_bad_segment_clock_is_corrected():
    r = _route()
    r["segment_start_times"] = [1_000, 61_000]  # pre-GPS clock
    r["segment_end_times"] = [61_000, r["end_time_utc_millis"]]
    start, end = route_time_bounds(r)
    assert start == r["start_time_utc_millis"] and end == r["end_time_utc_millis"]


def test_rejects_routes_without_name():
    assert compute_route_metrics({"distance": 1}, DONGLE, {}, {}) is None


def _onoff(offset_ms, enabled):
    return {"type": "state", "route_offset_millis": offset_ms,
            "data": {"enabled": enabled, "state": "enabled" if enabled else "disabled"}}


def _one_segment_route(duration_ms):
    return {"fullname": f"{DONGLE}|x", "start_time_utc_millis": 1_700_000_000_000,
            "end_time_utc_millis": 1_700_000_000_000 + duration_ms,
            "segment_numbers": [0], "segment_start_times": [1_700_000_000_000],
            "segment_end_times": [1_700_000_000_000 + duration_ms], "distance": 1.0}


def test_taking_over_to_park_is_not_a_disengagement():
    events = {0: [_onoff(0, True), _onoff(50_000, False)]}  # off 10 s before the end
    row = compute_route_metrics(_one_segment_route(60_000), DONGLE, events, {})
    assert row["disengagement_count"] == 0


def test_disengaging_well_before_the_end_still_counts():
    events = {0: [_onoff(0, True), _onoff(100_000, False)]}  # off for the last 5 minutes
    row = compute_route_metrics(_one_segment_route(400_000), DONGLE, events, {})
    assert row["disengagement_count"] == 1


def test_disengagement_followed_by_reengaging_counts():
    events = {0: [_onoff(0, True), _onoff(50_000, False), _onoff(55_000, True)]}
    row = compute_route_metrics(_one_segment_route(60_000), DONGLE, events, {})
    assert row["disengagement_count"] == 1


def test_longest_engaged_stretch_without_gps():
    # engaged 0-100 s, off, engaged 150-400 s, of a 400 s, 4 mi drive
    events = {0: [_onoff(0, True), _onoff(100_000, False), _onoff(150_000, True)]}
    row = compute_route_metrics(_one_segment_route(400_000), DONGLE, events, {})
    row_dist = {**_one_segment_route(400_000), "distance": 4.0}
    row = compute_route_metrics(row_dist, DONGLE, events, {})
    assert row["longest_engaged_miles"] == pytest.approx(2.5)


def test_longest_engaged_stretch_from_gps():
    events = {0: [_onoff(0, True), _onoff(30_000, False), _onoff(40_000, True)]}
    coords = {0: [{"t": t, "dist": t * 0.01} for t in range(0, 61, 5)]}  # 0.6 mi
    route = {**_one_segment_route(60_000), "distance": 0.6}
    row = compute_route_metrics(route, DONGLE, events, coords)
    assert row["longest_engaged_miles"] == pytest.approx(0.3, abs=0.001)


def test_real_route_shape_matches_its_metrics():
    # The fixture has no positions: lay its distances, which restart every segment, out on a road going north.
    coords, base = {}, 0.0
    for s, points in sorted(COORDS.items()):
        coords[s] = [{**p, "lat": 40 + (base + p["dist"]) / 69.1, "lng": -105.0} for p in points]
        base += points[-1]["dist"]
    row = compute_route_metrics(ROUTE, DONGLE, EVENTS, coords)
    trace = json.loads(row["trace"])
    assert len(trace["k"]) == row["disengagement_count"]  # without the one for parking
    assert max(trace["w"], trace["h"]) == 1000
    lengths = [0.0, 0.0]
    for (x, y, state), (x2, y2, _) in zip(trace["p"], trace["p"][1:]):
        lengths[state] += ((x2 - x) ** 2 + (y2 - y) ** 2) ** 0.5
    assert lengths[1] / sum(lengths) == pytest.approx(row["engaged_miles"] / row["distance"], abs=0.02)


def test_no_shape_without_gps_or_events():
    assert compute_route_metrics(ROUTE, DONGLE, EVENTS, {})["trace"] is None


def test_steering_only_is_neither_openpilot_nor_the_driver():
    # sunnypilot: openpilot 0-20 s, only steering 20-50 s, then the driver. comma's events only show openpilot.
    events = {0: [_onoff(0, True), _onoff(20_000, False)]}
    route = {**_one_segment_route(200_000), "distance": 2.0}
    steering = [(20_000.0, 50_000.0)]
    for coords in ({}, {0: [{"t": t, "dist": t * 0.01, "lat": 40 + t * 0.01 / 69.1, "lng": -105.0} for t in range(0, 201, 5)]}):
        row = compute_route_metrics(route, DONGLE, events, coords, steering)
        assert (row["engaged_miles"], row["steering_miles"], row["disengaged_miles"]) == pytest.approx((0.2, 0.3, 1.5))
        assert (row["engaged_duration"], row["steering_duration"]) == (20.0, 30.0)
        # You took over the pedals: still a takeover, and only openpilot's own miles count between them.
        assert row["disengagement_count"] == 1 and row["longest_engaged_miles"] == pytest.approx(0.2)
    assert [state for _, _, state in json.loads(row["trace"])["p"]] == [1, 2, 0, 0]


def test_openpilot_wins_where_steering_overlaps_it():
    events = {0: [_onoff(0, True), _onoff(20_000, False), _onoff(50_000, True)]}
    row = compute_route_metrics(_one_segment_route(60_000), DONGLE, events, {}, [(19_000.0, 51_000.0)])
    assert (row["engaged_duration"], row["steering_duration"]) == (30.0, 30.0)
    assert row["disengaged_miles"] == 0.0


def test_unknown_steering_is_not_zero():
    events = {0: [_onoff(0, True)]}
    assert compute_route_metrics(_one_segment_route(60_000), DONGLE, events, {})["steering_miles"] is None
    assert compute_route_metrics(_one_segment_route(60_000), DONGLE, events, {}, [])["steering_miles"] == 0.0
