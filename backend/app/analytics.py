from datetime import date, datetime, timedelta, timezone
from typing import Optional, List
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.app.metrics import SOURCE_EVENTS
from backend.app.models import Route
from backend.app.timeutil import utcnow_naive
from backend.app.schemas import (
    AnalyticsSummary, AnalyticsResponse,
    PeriodBar, PreviousPeriod, Record, TripCategoryStats, ModelStats, HeatmapCell
)

# The clean streak is the longest distance driven engaged without a
# disengagement (metrics.compute_route_metrics: longest_engaged_miles).

# Shorter "drives" are the device being on while the car is parked or shuffled around.
PARKED_MILES = 0.1

CATEGORIES = [
    ("city", "City Errands (<10 mi)", 0.0, 10.0),
    ("commute", "Regional Commutes (10-40 mi)", 10.0, 40.0),
    ("highway", "Highway Trips (>40 mi)", 40.0, float("inf")),
]


def _measured(r: Route) -> bool:
    return r.engagement_source == SOURCE_EVENTS and r.engaged_miles is not None


def user_tz(db: Session) -> ZoneInfo:
    from backend.app.sync import get_config_val
    try:
        return ZoneInfo(get_config_val(db, "user_timezone", "UTC") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def range_start(range_type: str, tz: ZoneInfo) -> Optional[datetime]:
    """Start (naive UTC) of "7d" or "30d": whole local days, today included."""
    days = {"7d": 7, "30d": 30}.get(range_type)
    if days is None:
        return None
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return (today - timedelta(days=days - 1)).astimezone(timezone.utc).replace(tzinfo=None)


def _per_takeover(engaged_miles: float, takeovers: int) -> Optional[float]:
    return round(engaged_miles / takeovers, 1) if takeovers else None


def _jetlink_miles(r: Route) -> float:
    """Engaged miles driven by JetLink's model."""
    return (r.engaged_miles or 0.0) * (r.jetlink_engaged_share or 0.0)


def _local(dt: datetime, tz: ZoneInfo) -> datetime:
    return dt.replace(tzinfo=timezone.utc).astimezone(tz)


def _parse_bound(value: Optional[str], tz: ZoneInfo, end: bool) -> Optional[datetime]:
    """Parse a custom range bound; a date-only end includes that whole day."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if end and len(value) <= 10:
        dt = dt + timedelta(days=1) - timedelta(microseconds=1)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def get_analytics(
    db: Session,
    range_type: str = "30d",
    custom_start: Optional[str] = None,
    custom_end: Optional[str] = None
) -> AnalyticsResponse:
    tz = user_tz(db)
    start_dt, end_dt = range_start(range_type, tz), None
    if range_type == "custom":
        start_dt = _parse_bound(custom_start, tz, end=False)
        end_dt = _parse_bound(custom_end, tz, end=True)

    query = db.query(Route)
    if start_dt:
        query = query.filter(Route.start_time >= start_dt)
    if end_dt:
        query = query.filter(Route.start_time <= end_dt)
    routes: List[Route] = query.order_by(Route.start_time.asc()).all()
    measured = [r for r in routes if _measured(r)]

    total_miles = sum(r.distance or 0.0 for r in routes)
    total_duration = sum(r.duration or 0.0 for r in routes)

    m_miles = sum(r.distance or 0.0 for r in measured)
    m_duration = sum(r.duration or 0.0 for r in measured)
    engaged_miles = sum(r.engaged_miles or 0.0 for r in measured)
    override_miles = sum(r.override_miles or 0.0 for r in measured)
    steering_miles = sum(r.steering_miles or 0.0 for r in measured)
    disengaged_miles = sum(r.disengaged_miles or 0.0 for r in measured)
    engaged_sec = sum(r.engaged_duration or 0.0 for r in measured)
    disengagements = sum(r.disengagement_count or 0 for r in measured)

    overall_pct = engaged_miles / m_miles * 100.0 if m_miles > 0 else 0.0
    time_pct = engaged_sec / m_duration * 100.0 if m_duration > 0 else 0.0
    avg_pct = (sum(r.engagement_percentage or 0.0 for r in measured) / len(measured)) if measured else 0.0
    per_100 = disengagements / m_miles * 100.0 if m_miles > 0 else 0.0

    longest_clean = max((r.longest_engaged_miles or 0.0 for r in measured), default=0.0)

    summary = AnalyticsSummary(
        total_drives=len(routes),
        total_miles=round(total_miles, 2),
        total_duration_hours=round(total_duration / 3600.0, 1),
        measured_drives=len(measured),
        measured_miles=round(m_miles, 2),
        engaged_miles=round(engaged_miles, 2),
        override_miles=round(override_miles, 2),
        steering_miles=round(steering_miles, 2),
        disengaged_miles=round(disengaged_miles, 2),
        overall_engagement_percentage=round(overall_pct, 1),
        time_engagement_percentage=round(time_pct, 1),
        avg_engagement_percentage=round(avg_pct, 1),
        total_disengagements=disengagements,
        disengagements_per_100_miles=round(per_100, 1),
        longest_clean_drive_miles=round(longest_clean, 1),
        miles_per_disengagement=_per_takeover(engaged_miles, disengagements),
        jetlink_miles=round(sum(_jetlink_miles(r) for r in measured), 2),
        parked_drives=sum((r.distance or 0.0) < PARKED_MILES for r in routes),
        previous=build_previous(db, start_dt) if range_type in ("7d", "30d") else None,
        categories=build_categories(routes),
        models=build_model_stats(routes),
        weekly_heatmap=build_weekly_heatmap(routes, tz),
        records=build_records(db, tz),
        lifetime_engaged_miles=round(db.query(func.sum(Route.engaged_miles)).filter(
            Route.engagement_source == SOURCE_EVENTS).scalar() or 0.0, 1),
        timezone=str(tz.key),
        start_date=_local(routes[0].start_time, tz).strftime("%Y-%m-%d") if routes else (
            _local(start_dt, tz).strftime("%Y-%m-%d") if start_dt else None),
        end_date=_local(routes[-1].start_time, tz).strftime("%Y-%m-%d") if routes else (
            _local(end_dt, tz).strftime("%Y-%m-%d") if end_dt else None),
    )

    first = _local(start_dt or routes[0].start_time, tz).date() if start_dt or routes else None
    last = _local(end_dt, tz).date() if end_dt else datetime.now(tz).date()
    unit, bars = build_timeline(routes, tz, first, last)
    return AnalyticsResponse(summary=summary, timeline_unit=unit, timeline=bars)


def build_previous(db: Session, start: datetime) -> Optional[PreviousPeriod]:
    """The same number of days before `start`, to compare with."""
    length = utcnow_naive() - start
    rows = [r for r in db.query(Route).filter(Route.start_time >= start - length, Route.start_time < start)
            if _measured(r)]
    miles = sum(r.distance or 0.0 for r in rows)
    if miles < 1:
        return None
    engaged = sum(r.engaged_miles or 0.0 for r in rows)
    return PreviousPeriod(
        measured_miles=round(miles, 1),
        engagement_percentage=round(engaged / miles * 100.0, 1),
        miles_per_disengagement=_per_takeover(engaged, sum(r.disengagement_count or 0 for r in rows)),
    )


def build_timeline(routes: List[Route], tz: ZoneInfo, first: Optional[date], last: date) -> tuple:
    """Miles by who drove, per day, week (from Monday) or month, without skipping empty ones."""
    if first is None:
        return "day", []
    days = (last - first).days
    unit = "day" if days <= 45 else "week" if days <= 400 else "month"

    def bucket(d: date) -> date:
        return d if unit == "day" else d - timedelta(days=d.weekday()) if unit == "week" else d.replace(day=1)

    bars = {}
    d = bucket(first)
    while d <= last:
        bars[d] = PeriodBar(start=d.isoformat())
        d = bucket(d + timedelta(days={"day": 1, "week": 7, "month": 32}[unit]))
    for r in routes:
        bar = bars.setdefault(bucket(_local(r.start_time, tz).date()),
                              PeriodBar(start=bucket(_local(r.start_time, tz).date()).isoformat()))
        bar.drives += 1
        if _measured(r):
            jetlink = _jetlink_miles(r)
            bar.jetlink_miles += jetlink
            bar.comma_miles += (r.engaged_miles or 0.0) - jetlink
            bar.steering_miles += r.steering_miles or 0.0
            bar.manual_miles += r.disengaged_miles or 0.0
            bar.disengagements += r.disengagement_count or 0
        else:
            bar.unknown_miles += r.distance or 0.0
    out = [bars[k] for k in sorted(bars)]
    for bar in out:
        for key in ("jetlink_miles", "comma_miles", "steering_miles", "manual_miles", "unknown_miles"):
            setattr(bar, key, round(getattr(bar, key), 2))
    return unit, out


def build_categories(routes: List[Route]) -> dict:
    out = {}
    for key, name, lo, hi in CATEGORIES:
        in_cat = [r for r in routes if lo <= (r.distance or 0.0) < hi]
        measured = [r for r in in_cat if _measured(r)]
        m_miles = sum(r.distance or 0.0 for r in measured)
        eng = sum(r.engaged_miles or 0.0 for r in measured)
        out[key] = TripCategoryStats(
            name=name,
            count=len(in_cat),
            total_miles=round(sum(r.distance or 0.0 for r in in_cat), 1),
            engaged_miles=round(eng, 1),
            engagement_percentage=round(eng / m_miles * 100.0, 1) if m_miles > 0 else 0.0,
            measured_count=len(measured),
            miles_per_disengagement=_per_takeover(eng, sum(r.disengagement_count or 0 for r in measured)),
        )
    return out


def _model_parts(r: Route) -> List[tuple]:
    """(model, share of miles, share of engaged miles, disengagements) for each
    model that drove. JetLink drives are divided over their two models."""
    count = r.disengagement_count or 0
    if r.jetlink_miles_share is None or not r.small_model:
        return [(r.model_name, 1.0, 1.0, count)]
    if not r.big_model:
        return [(r.small_model, 1.0, 1.0, count)]
    big, engaged = r.jetlink_miles_share, r.jetlink_engaged_share or 0.0
    parts = [(r.big_model, big, engaged, r.jetlink_disengagements or 0),
             (r.small_model, 1.0 - big, 1.0 - engaged, r.small_disengagements or 0)]
    return [p for p in parts if p[1] > 0 or p[3] > 0]


def build_model_stats(routes: List[Route]) -> List[ModelStats]:
    """Per driving model, most driven first; drives without a known model last.
    A drive that used two models counts as a drive of both."""
    groups = {}
    for r in routes:
        for name, *part in _model_parts(r):
            groups.setdefault(name, []).append((r, *part))
    out = []
    for name, parts in groups.items():
        measured = [p for p in parts if _measured(p[0])]
        m_miles = sum((r.distance or 0.0) * share for r, share, _, _ in measured)
        disengagements = sum(count for _, _, _, count in measured)
        engaged_miles = sum((r.engaged_miles or 0.0) * engaged for r, _, engaged, _ in measured)
        has_data = m_miles > 0
        out.append(ModelStats(
            name=name,
            drives=len(parts),
            total_miles=round(sum((r.distance or 0.0) * share for r, share, _, _ in parts), 1),
            measured_drives=len(measured),
            measured_miles=round(m_miles, 1),
            engaged_miles=round(engaged_miles, 1),
            engagement_percentage=round(min(100.0, engaged_miles / m_miles * 100.0), 1) if has_data else None,
            miles_per_disengagement=_per_takeover(engaged_miles, disengagements),
            disengagements=disengagements if has_data else None,
            disengagements_per_100_miles=round(disengagements / m_miles * 100.0, 1) if has_data else None,
        ))
    return sorted(out, key=lambda m: (m.name is None, -m.total_miles))


def build_weekly_heatmap(routes: List[Route], tz: ZoneInfo = ZoneInfo("UTC")) -> List[HeatmapCell]:
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    slots = ["Night (00-06)", "Morning (06-12)", "Afternoon (12-18)", "Evening (18-24)"]
    matrix = {(d, s): {"count": 0, "miles": 0.0} for d in range(7) for s in range(4)}

    for r in routes:
        local = _local(r.start_time, tz)
        cell = matrix[(local.weekday(), local.hour // 6)]
        cell["count"] += 1
        cell["miles"] += r.distance or 0.0
    max_miles = max((c["miles"] for c in matrix.values()), default=0.0)

    return [
        HeatmapCell(
            day_index=d, day_name=days[d], slot_index=s, slot_name=slots[s],
            trip_count=matrix[(d, s)]["count"],
            miles=round(matrix[(d, s)]["miles"], 1),
            intensity=round(matrix[(d, s)]["miles"] / max_miles, 2) if max_miles > 0 else 0.0,
        )
        for d in range(7) for s in range(4)
    ]


def build_records(db: Session, tz: ZoneInfo) -> List[Record]:
    """Personal bests over every measured drive, not just the selected range."""
    routes = [r for r in db.query(Route).filter(Route.engagement_source == SOURCE_EVENTS)
              .order_by(Route.start_time) if _measured(r)]
    if not routes:
        return []

    def record(kind: str, value: float, r: Route, linked: bool = True) -> Record:
        return Record(id=kind, value=round(value, 1), date=_local(r.start_time, tz).date().isoformat(),
                      route_name=r.route_name if linked else None)

    out = []
    clean = max(routes, key=lambda r: r.longest_engaged_miles or 0.0)
    if clean.longest_engaged_miles:
        out.append(record("clean_stretch", clean.longest_engaged_miles, clean))
    longest = max(routes, key=lambda r: r.distance or 0.0)
    if longest.distance:
        out.append(record("longest_drive", longest.distance, longest))

    by_day = {}
    for r in routes:
        by_day.setdefault(_local(r.start_time, tz).date(), []).append(r)
    day = max(by_day.values(), key=lambda rs: sum(r.engaged_miles or 0.0 for r in rs))
    miles = sum(r.engaged_miles or 0.0 for r in day)
    if miles:
        out.append(record("best_day", miles, day[0], linked=False))

    # Drives in a row without a takeover; hops around the block don't count.
    best, best_end, run = 0, None, 0
    for r in routes:
        if (r.distance or 0.0) < 1 or not r.engaged_miles:
            continue
        run = 0 if r.disengagement_count else run + 1
        if run > best:
            best, best_end = run, r
    if best > 1:
        out.append(record("clean_run", best, best_end, linked=False))
    return out
