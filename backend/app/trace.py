"""
The shape of a drive, for drawing it.

Built from the GPS samples in comma's coords.json, but stored without any
location: points are integers in a box whose longest side is SIZE, north up.
Neither where the drive was nor how large the box is can be read back.

  {"w": 1000, "h": 412,
   "p": [[x, y, state], ...],   # state from this point to the next: 0 you, 1 openpilot,
                                # 2 only sunnypilot's steering
   "k": [[x, y], ...]}          # takeovers, in order
"""
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

SIZE = 1000
MAX_POINTS = 180
MIN_SPAN_METRES = 60.0
METRES_PER_DEGREE = 111_320.0

Point = Tuple[float, float, float]  # x, y, t (ms)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _positions(coords_by_segment: Dict[int, Optional[list]]) -> List[Point]:
    """GPS samples in metres from the first one, dropping bad fixes."""
    samples = []
    for points in coords_by_segment.values():
        for p in points or []:
            if not isinstance(p, dict):
                continue
            t, lat, lng = _number(p.get("t")), _number(p.get("lat")), _number(p.get("lng"))
            if t is None or lat is None or lng is None or abs(lat) > 85 or (lat == 0 and lng == 0):
                continue
            samples.append((t, lat, lng))
    samples.sort()
    if not samples:
        return []
    _, lat0, lng0 = samples[0]
    scale = math.cos(math.radians(lat0)) * METRES_PER_DEGREE
    out: List[Point] = []
    for t, lat, lng in samples:
        x, y = ((lng - lng0 + 540) % 360 - 180) * scale, (lat0 - lat) * METRES_PER_DEGREE
        if out:
            seconds = max(1.0, t - out[-1][2] / 1000)
            if math.hypot(x - out[-1][0], y - out[-1][1]) > 100 * seconds:  # over 220 mph: a GPS jump
                continue
        out.append((x, y, t * 1000))
    return out


def _simplify(points: List[Point], tolerance: float) -> List[Point]:
    """Ramer-Douglas-Peucker, without recursion."""
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay, _), (bx, by, _) = points[a], points[b]
        dx, dy = bx - ax, by - ay
        length = dx * dx + dy * dy
        worst, at = tolerance, None
        for i in range(a + 1, b):
            px, py = points[i][0] - ax, points[i][1] - ay
            u = min(1.0, max(0.0, (px * dx + py * dy) / length)) if length else 0.0
            d = math.hypot(px - u * dx, py - u * dy)
            if d > worst:
                worst, at = d, i
        if at is not None:
            keep.add(at)
            stack += [(a, at), (at, b)]
    return [points[i] for i in sorted(keep)]


def _at(points: List[Point], t: float) -> Point:
    """The position at time t, between the samples around it."""
    if t <= points[0][2]:
        return points[0]
    for a, b in zip(points, points[1:]):
        if t <= b[2]:
            u = (t - a[2]) / (b[2] - a[2]) if b[2] > a[2] else 0.0
            return a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, t
    return points[-1]


def build_trace(coords_by_segment: Dict[int, Optional[list]], driver_at: Callable[[float], int],
                takeovers_ms: List[float]) -> Optional[Dict[str, Any]]:
    """None when there is nothing to draw: no GPS, or the car barely moved."""
    points = _positions(coords_by_segment)
    if len(points) < 2:
        return None
    left, top = min(p[0] for p in points), min(p[1] for p in points)
    width, height = max(p[0] for p in points) - left, max(p[1] for p in points) - top
    span = max(width, height)
    if span < MIN_SPAN_METRES:
        return None

    # Stretches driven by the same party; neighbours share their border point.
    runs: List[Tuple[int, List[Point]]] = []
    for a, b in zip(points, points[1:]):
        state = int(driver_at(a[2]))
        if runs and runs[-1][0] == state:
            runs[-1][1].append(b)
        else:
            runs.append((state, [a, b]))

    tolerance = span * 0.002
    while True:
        simple = [(state, _simplify(run, tolerance)) for state, run in runs]
        if sum(len(run) for _, run in simple) - len(runs) < MAX_POINTS or tolerance > span * 0.05:
            break
        tolerance *= 1.5

    def place(p: Point) -> List[int]:
        return [round((p[0] - left) / span * SIZE), round((p[1] - top) / span * SIZE)]

    path = [place(p) + [state] for state, run in simple for p in run[:-1]]
    path.append(place(points[-1]) + [runs[-1][0]])
    return {
        "w": round(width / span * SIZE), "h": round(height / span * SIZE),
        "p": path, "k": [place(_at(points, t)) for t in takeovers_ms],
    }
