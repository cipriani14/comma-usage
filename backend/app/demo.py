"""
Made-up drives for working on the UI: python -m backend.app.demo

Fills DATABASE_URL with a few months of drives around an invented town. The
shapes go through the same code as real ones (trace.py).
"""
import json
import math
import random
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from sqlalchemy.orm import Session

from backend.app.metrics import METRICS_VERSION, SOURCE_EVENTS
from backend.app.models import Route
from backend.app.sync import DEMO_DONGLE_ID, MODEL_VERSION, get_config_val, set_config_val
from backend.app.timeutil import utcnow_naive
from backend.app.trace import build_trace

SMALL = "CD210 (Default)"
BIG = ("Fairy Tale Model v1.1 (November 20, 2026) via JetLink", "Impala Model (December 08, 2026) via JetLink")

# (heading in degrees, miles) legs of invented roads; "c" legs curve like a highway.
ROADS = {
    "commute": [(90, .4), (0, .7), (62, .9, "c"), (28, 6.5, "c"), (75, 5.2, "c"), (90, .8), (180, .5), (90, .3)],
    "lake": [(90, .4), (180, 1.1), (215, 3.2, "c"), (160, 4.5, "c"), (235, 5.6, "c"), (190, 2.4, "c"), (280, 1.6, "c")],
    "mountains": [(90, .4), (0, .7), (300, 9, "c"), (330, 13, "c"), (275, 11, "c"), (318, 12, "c"), (250, 6, "c"), (290, 3, "c")],
    "coast": [(90, .4), (180, 1.1), (120, 14, "c"), (165, 17, "c"), (100, 12, "c"), (150, 15, "c"), (195, 6, "c")],
    "groceries": [(90, .4), (0, .5), (90, .8), (0, .3), (90, .2)],
    "school": [(270, .3), (180, .8), (270, 1.1), (180, .4)],
    "pizza": [(90, .4), (180, 1.1), (90, 1.3), (0, .4), (90, .6), (180, .2)],
    "gym": [(270, .3), (0, 1.4), (315, .9, "c"), (0, .6), (270, .5)],
}


def _path(name: str) -> List[Tuple[float, float, float]]:
    """(east, north, miles so far) every ~100 yards; the same road is always the same."""
    rng = random.Random(name)
    x = y = total = 0.0
    points = [(x, y, total)]
    heading = float(ROADS[name][0][0])
    step = 0.06
    for leg in ROADS[name]:
        target, miles = float(leg[0]), leg[1]
        curvy = len(leg) == 3
        turn_rate = 2.2 if curvy else 45.0
        wave, phase, period = rng.uniform(8, 26), rng.uniform(0, 6), rng.uniform(1.2, 3.0)
        for i in range(max(1, round(miles / step))):
            aim = target + (wave * math.sin(phase + i * step / period * 2 * math.pi) if curvy else 0.0)
            delta = (aim - heading + 180) % 360 - 180
            heading += max(-turn_rate, min(turn_rate, delta))
            x += math.sin(math.radians(heading)) * step
            y += math.cos(math.radians(heading)) * step
            total += step
            points.append((x, y, total))
    return points


def _drive(rng: random.Random, name: str, start: datetime, index: int, days_ago: int) -> Route:
    path = _path(name)
    if rng.random() < 0.5:  # the way back
        end = path[-1][2]
        path = [(x, y, end - m) for x, y, m in reversed(path)]
    miles = path[-1][2]
    mph = 26 if miles < 8 else 38 if miles < 25 else 57
    seconds = miles / mph * 3600
    jetlink = days_ago < 12
    every = (3.4 if miles < 8 else 9.0 if miles < 25 else 26.0) * (1.0 if jetlink else 1.35)

    # Engaged stretches as parts of the drive, with a takeover at the end of each.
    pos, stretches, takeovers = rng.uniform(.25, .7) / miles, [], []
    while pos < 1 - .3 / miles:
        end = pos + max(.25, rng.expovariate(1 / every)) / miles
        if end >= 1 - .3 / miles:
            stretches.append((pos, 1 - rng.uniform(.15, .3) / miles))  # parking: no takeover
            break
        stretches.append((pos, end))
        takeovers.append(end)
        pos = end + rng.uniform(.08, .5 if miles < 25 else 1.2) / miles
    # Now and then only the steering was on instead.
    steering = []
    if index % 4 == 0 and len(takeovers) > 1:
        steering.append(stretches.pop(1))
        takeovers.pop(1)

    def driver_at(t: float) -> int:
        at = t / 1000 / seconds
        return 1 if any(a <= at < b for a, b in stretches) else 2 if any(a <= at < b for a, b in steering) else 0

    coords = {0: [{"t": m / miles * seconds, "lat": 40 + y / 69, "lng": -100 + x / 52.9} for x, y, m in path]}
    trace = build_trace(coords, driver_at, [k * seconds * 1000 for k in takeovers])
    engaged = sum(b - a for a, b in stretches)
    steered = sum(b - a for a, b in steering)
    longest = max((b - a for a, b in stretches), default=0.0)
    row = Route(
        route_name=f"{DEMO_DONGLE_ID}|{index:08x}--{rng.getrandbits(40):010x}", dongle_id=DEMO_DONGLE_ID,
        start_time=start, end_time=start + timedelta(seconds=seconds),
        distance=round(miles, 2), duration=round(seconds, 1),
        engaged_duration=round(seconds * engaged, 1), override_duration=round(seconds * engaged * .04, 1),
        engagement_percentage=round(engaged * 100, 1),
        engaged_miles=round(miles * engaged, 2), override_miles=round(miles * engaged * .04, 2),
        steering_duration=round(seconds * steered, 1), steering_miles=round(miles * steered, 2),
        disengaged_miles=round(miles * (1 - engaged - steered), 2), disengagement_count=len(takeovers),
        longest_engaged_miles=round(miles * longest, 2), metrics_version=METRICS_VERSION,
        engagement_source=SOURCE_EVENTS, trace=json.dumps(trace) if trace else None,
        segment_count=int(seconds // 60) + 1, segments_measured=int(seconds // 60) + 1,
        model_name=SMALL, software="demo", model_checked=MODEL_VERSION,
    )
    if jetlink:
        big = BIG[days_ago < 5]
        joined = 0.0 if rng.random() < .5 else (takeovers[0] if takeovers else 1.0)
        spans = [[round(joined, 4), 1.0]] if joined < 1 else []
        share = sum(max(0.0, b - max(a, joined)) for a, b in stretches) / engaged if engaged else 0.0
        drivers = "".join("b" if k > joined else "w" for k in takeovers)
        row.small_model, row.big_model = SMALL, big if spans else None
        row.jetlink_share = row.jetlink_engaged_share = share
        row.jetlink_miles_share = 1 - joined
        row.jetlink_disengagements = drivers.count("b")
        row.small_disengagements = row.waiting_disengagements = drivers.count("w")
        row.jetlink_trace = json.dumps({"s": spans, "k": drivers})
        row.model_name = big if share >= .8 else SMALL if share <= .2 else f"Mixed: {big} + {SMALL}"
    return row


def seed_demo_routes(db: Session, days: int = 120) -> int:
    """Add made-up drives up to now. Does nothing if there are demo drives already."""
    if db.query(Route).filter(Route.dongle_id == DEMO_DONGLE_ID).first():
        return 0
    rng = random.Random(1337)
    now = utcnow_naive()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = []
    for ago in range(days, -1, -1):
        day = today - timedelta(days=ago)
        plans = []
        if day.weekday() < 5 and rng.random() < .8:
            plans += [("commute", 14.6), ("commute", 24.3)]  # UTC hours; mornings and evenings in the US
        elif rng.random() < .3:
            plans.append((rng.choice(["mountains", "coast"]), 16.0))
        elif rng.random() < .5:
            plans.append(("lake", 18.0))
        for name in rng.sample(["groceries", "school", "pizza", "gym"], rng.choice([0, 1, 1, 2])):
            plans.append((name, rng.uniform(17, 26)))
        for name, hour in sorted(plans, key=lambda p: p[1]):
            start = day + timedelta(hours=hour, minutes=rng.randrange(-20, 20))
            if start + timedelta(hours=2) < now:
                rows.append(_drive(rng, name, start, len(rows) + 1, ago))
        if rng.random() < .35 and day + timedelta(hours=21) < now:  # sat in the driveway
            start = day + timedelta(hours=20, minutes=rng.randrange(60))
            rows.append(Route(
                route_name=f"{DEMO_DONGLE_ID}|{len(rows) + 1:08x}--{rng.getrandbits(40):010x}",
                dongle_id=DEMO_DONGLE_ID, start_time=start, end_time=start + timedelta(minutes=2),
                distance=0.0, duration=120.0, engaged_duration=0.0, engagement_percentage=0.0, engaged_miles=0.0,
                override_miles=0.0, disengaged_miles=0.0, disengagement_count=0, longest_engaged_miles=0.0,
                metrics_version=METRICS_VERSION, engagement_source=SOURCE_EVENTS, segment_count=2,
                segments_measured=2, model_name=SMALL, software="demo", model_checked=MODEL_VERSION))
    db.add_all(rows)
    if not get_config_val(db, "dongle_id"):
        set_config_val(db, "dongle_id", DEMO_DONGLE_ID)
    db.commit()
    return len(rows)


if __name__ == "__main__":
    from backend.app.database import SessionLocal, init_db
    init_db()
    with SessionLocal() as session:
        set_config_val(session, "last_synced_at", datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
        set_config_val(session, "last_sync_status", "ok")
        print(f"Added {seed_demo_routes(session)} made-up drives")
