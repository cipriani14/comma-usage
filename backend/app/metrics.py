"""
Compute real per-drive openpilot metrics from comma route data.

Engagement comes from each segment's events.json `state` events, using the
same rules as comma's own timeline (github.com/commaai/connect,
src/actions/cached.js `parseEvents`):
  - openpilot is engaged while `data.enabled` is true
  - the driver is overriding while engaged and `data.state` is
    "overriding" or "preEnabled"
  - a disengagement is a change from engaged to not engaged, except the
    final one when openpilot stays off for the last PARKING_GRACE_MS of the
    drive: that is the driver taking over to park, which almost every drive
    ends with, not a failure of openpilot. (connect counts it.)
  - longest_engaged_miles is the longest distance driven in one continuous
    engaged stretch (overriding included), i.e. without a disengagement.

sunnypilot can keep steering while openpilot is off, with the driver on the
pedals (MADS). `data.enabled` is false then, so those stretches come from the
drive's log (drivelog.SteeringOnly) and are counted apart, neither as
openpilot's nor as the driver's. They don't change what a disengagement is:
the driver took over the pedals.

Distance is attributed to those states using each segment's coords.json,
whose `dist` field is cumulative miles within the segment.

Terminology used in the database:
  engaged_*     time / miles with openpilot enabled (includes overriding)
  override_*    the part of engaged where the driver was overriding
  steering_*    time / miles with only sunnypilot's steering on; NULL if the log
                doesn't say, because the software can't or the log is gone
  disengaged_*  time / miles with neither (driven manually)
"""
import json
from bisect import bisect_right
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from backend.app.trace import build_trace

OVERRIDE_STATES = {"overriding", "preEnabled"}
DAY_MS = 24 * 60 * 60 * 1000
PARKING_GRACE_MS = 2 * 60 * 1000

# Bump when the rules above change: stored drives measured with an older
# version are re-measured by later syncs.
METRICS_VERSION = 5

SOURCE_EVENTS = "events"      # every segment had engagement data
SOURCE_PARTIAL = "partial"    # some segments had data (still uploading, or missing)
SOURCE_NONE = "none"          # no engagement data available
SOURCE_ESTIMATED = "estimated"  # legacy rows from the old speed-based guess


def _num(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _iso_ms(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000


def segment_numbers(route: Dict[str, Any]) -> List[int]:
    """Segments of a route: listed explicitly, or 0..maxqlog."""
    segs = [int(s) for s in (route.get("segment_numbers") or []) if _num(s) is not None]
    if not segs and _num(route.get("maxqlog")) is not None:
        segs = list(range(int(_num(route["maxqlog"])) + 1))
    return segs


def route_time_bounds(route: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    """Start/end of a route in epoch ms, mirroring comma connect's correction logic."""
    seg_starts = route.get("segment_start_times") or []
    seg_ends = route.get("segment_end_times") or []
    utc_start = _num(route.get("start_time_utc_millis"))
    utc_end = _num(route.get("end_time_utc_millis"))

    start = _num(seg_starts[0]) if seg_starts else None
    end = _num(seg_ends[-1]) if seg_ends else None
    if start is None or end is None:
        start, end = utc_start, utc_end
    elif utc_start is not None and utc_end is not None:
        # Fix routes whose first segment carries a bad clock (pre-GPS time).
        if abs(utc_start - start) > DAY_MS and abs(utc_end - end) < 10_000:
            start, end = utc_start, utc_end

    # The per-route endpoint (v1/route/<name>/) only has ISO strings, in UTC.
    if start is None:
        start = _iso_ms(route.get("start_time"))
    if end is None:
        end = _iso_ms(route.get("end_time"))
    if end is None and start is not None:
        end = start
    return (int(start), int(end)) if start is not None else (None, None)


def _state_timeline(events: List[Dict[str, Any]]) -> Tuple[List[int], List[Tuple[bool, bool]]]:
    """Sorted change points: offsets (ms) and (engaged, overriding) from each point on."""
    states = []
    for ev in events:
        if not isinstance(ev, dict) or ev.get("type") != "state":
            continue
        data = ev.get("data") or {}
        offset = _num(ev.get("route_offset_millis"))
        if offset is None or not isinstance(data, dict):
            continue
        engaged = bool(data.get("enabled"))
        overriding = engaged and data.get("state") in OVERRIDE_STATES
        states.append((offset, _num(ev.get("time")) or 0.0, engaged, overriding))
    states.sort(key=lambda s: (s[0], s[1]))
    offsets = [int(s[0]) for s in states]
    values = [(s[2], s[3]) for s in states]
    return offsets, values


def _state_at(offsets: List[int], values: List[Tuple[bool, bool]], t_ms: float) -> Tuple[bool, bool]:
    i = bisect_right(offsets, t_ms) - 1
    return values[i] if i >= 0 else (False, False)


def _overlap(stretches: List[Tuple[float, float]], start: float, end: float) -> float:
    return sum(max(0.0, min(b, end) - max(a, start)) for a, b in stretches)


def compute_route_metrics(
    route: Dict[str, Any],
    dongle_id: str,
    events_by_segment: Dict[int, Optional[list]],
    coords_by_segment: Dict[int, Optional[list]],
    steering_only: Optional[List[Tuple[float, float]]] = None,
) -> Optional[Dict[str, Any]]:
    """Turn a routes_segments entry plus its segment files into a Route row dict.
    steering_only: sorted stretches (ms since the start), None if not known."""
    name = route.get("fullname")
    if not isinstance(name, str) or "|" not in name:
        return None
    start_ms, end_ms = route_time_bounds(route)
    if start_ms is None:
        return None

    duration_ms = max(0, end_ms - start_ms)
    distance = _num(route.get("distance"))
    if distance is None:
        distance = _num(route.get("length")) or 0.0
    distance = max(0.0, distance)

    segments = segment_numbers(route)
    with_events = [s for s in segments if events_by_segment.get(s) is not None]

    if not with_events:
        source = SOURCE_NONE
    elif len(with_events) == len(segments):
        source = SOURCE_EVENTS
    else:
        source = SOURCE_PARTIAL

    row: Dict[str, Any] = {
        "route_name": name,
        "dongle_id": dongle_id,
        "start_time": datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).replace(tzinfo=None),
        "end_time": datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).replace(tzinfo=None),
        "distance": round(distance, 3),
        "duration": round(duration_ms / 1000.0, 1),
        "segment_count": len(segments),
        "segments_measured": len(with_events),
        "engagement_source": source,
        "engaged_duration": None,
        "override_duration": None,
        "engagement_percentage": None,
        "engaged_miles": None,
        "override_miles": None,
        "steering_duration": None,
        "steering_miles": None,
        "disengaged_miles": None,
        "disengagement_count": None,
        "longest_engaged_miles": None,
        "trace": None,
        "metrics_version": METRICS_VERSION,
    }
    if source == SOURCE_NONE:
        return row

    all_events: list = []
    for s in with_events:
        all_events.extend(events_by_segment[s] or [])
    offsets, values = _state_timeline(all_events)
    steering = steering_only or []
    steering_starts = [a for a, _ in steering]

    def driver_at(t_ms: float) -> int:
        """As in trace.py: 0 the driver, 1 openpilot, 2 only steering."""
        if _state_at(offsets, values, t_ms)[0]:
            return 1
        i = bisect_right(steering_starts, t_ms) - 1
        return 2 if i >= 0 and t_ms < steering[i][1] else 0

    # --- time in each state ---
    engaged_ms = override_ms = steering_ms = 0.0
    takeovers: List[float] = []
    prev_engaged = False
    run_start, longest_run_ms = None, 0.0
    cursor, state = 0.0, (False, False)
    for off, val in zip(offsets, values):
        off = min(max(off, 0), duration_ms)
        span = off - cursor
        if state[0]:
            engaged_ms += span
        else:
            steering_ms += _overlap(steering, cursor, off)
        if state[1]:
            override_ms += span
        if prev_engaged and not val[0]:
            takeovers.append(off)
            longest_run_ms = max(longest_run_ms, off - run_start)
        elif val[0] and not prev_engaged:
            run_start = off
        prev_engaged = val[0]
        cursor, state = off, val
    if takeovers and not state[0] and duration_ms - takeovers[-1] <= PARKING_GRACE_MS:
        takeovers.pop()  # taking over to park
    if state[0] and run_start is not None:
        longest_run_ms = max(longest_run_ms, duration_ms - run_start)
    tail = max(0.0, duration_ms - cursor)
    engaged_ms += tail if state[0] else 0.0
    steering_ms += 0.0 if state[0] else _overlap(steering, cursor, duration_ms)
    override_ms += tail if state[1] else 0.0

    # --- distance in each state, from GPS samples ---
    gps_total = gps_engaged = gps_override = gps_steering = 0.0
    gps_run = gps_longest_run = 0.0
    for s in segments:
        points = coords_by_segment.get(s)
        if not points:
            continue
        pts = sorted(
            (p for p in points if isinstance(p, dict)
             and _num(p.get("t")) is not None and _num(p.get("dist")) is not None),
            key=lambda p: float(p["t"]),
        )
        for a, b in zip(pts, pts[1:]):
            delta = float(b["dist"]) - float(a["dist"])
            if delta <= 0:
                continue
            eng, ovr = _state_at(offsets, values, float(a["t"]) * 1000.0)
            gps_run = gps_run + delta if eng else 0.0
            gps_longest_run = max(gps_longest_run, gps_run)
            gps_total += delta
            gps_engaged += delta if eng else 0.0
            gps_override += delta if ovr else 0.0
            gps_steering += delta if driver_at(float(a["t"]) * 1000.0) == 2 else 0.0

    if gps_total > 0:
        engaged_frac, override_frac = gps_engaged / gps_total, gps_override / gps_total
        steering_frac = gps_steering / gps_total
    elif duration_ms > 0:
        engaged_frac, override_frac = engaged_ms / duration_ms, override_ms / duration_ms
        steering_frac = steering_ms / duration_ms
    else:
        engaged_frac = override_frac = steering_frac = 0.0

    trace = build_trace(coords_by_segment, driver_at, takeovers)
    engaged_miles, steering_miles = distance * engaged_frac, distance * steering_frac
    if gps_total > 0:
        longest_miles = distance * gps_longest_run / gps_total
    else:
        longest_miles = distance * longest_run_ms / duration_ms if duration_ms else 0.0
    row.update({
        "engaged_duration": round(engaged_ms / 1000.0, 1),
        "override_duration": round(override_ms / 1000.0, 1),
        "engagement_percentage": round(min(100.0, engaged_ms / duration_ms * 100.0), 1) if duration_ms else 0.0,
        "engaged_miles": round(engaged_miles, 3),
        "override_miles": round(distance * override_frac, 3),
        "steering_duration": None if steering_only is None else round(steering_ms / 1000.0, 1),
        "steering_miles": None if steering_only is None else round(steering_miles, 3),
        "disengaged_miles": round(max(0.0, distance - engaged_miles - steering_miles), 3),
        "disengagement_count": len(takeovers),
        "longest_engaged_miles": round(min(longest_miles, engaged_miles), 3),
        "trace": json.dumps(trace, separators=(",", ":")) if trace else None,
    })
    return row
