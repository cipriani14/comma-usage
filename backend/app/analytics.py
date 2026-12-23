from datetime import datetime, timedelta, timezone
from typing import Optional, List
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from backend.app.metrics import SOURCE_EVENTS
from backend.app.models import Route
from backend.app.timeutil import utcnow_naive
from backend.app.schemas import (
    AnalyticsSummary, ChartDataPoint, AnalyticsResponse,
    TripCategoryStats, ModelStats, AchievementBadge, HeatmapCell
)

# The clean streak is the longest distance driven engaged without a
# disengagement (metrics.compute_route_metrics: longest_engaged_miles).

CATEGORIES = [
    ("city", "City Errands (<10 mi)", 0.0, 10.0),
    ("commute", "Regional Commutes (10-40 mi)", 10.0, 40.0),
    ("highway", "Highway Trips (>40 mi)", 40.0, float("inf")),
]


def _measured(r: Route) -> bool:
    return r.engagement_source == SOURCE_EVENTS and r.engaged_miles is not None


def _user_tz(db: Session) -> ZoneInfo:
    from backend.app.sync import get_config_val
    try:
        return ZoneInfo(get_config_val(db, "user_timezone", "UTC") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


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
    tz = _user_tz(db)
    now = utcnow_naive()
    start_dt = end_dt = None
    if range_type == "7d":
        start_dt = now - timedelta(days=7)
    elif range_type == "30d":
        start_dt = now - timedelta(days=30)
    elif range_type == "custom":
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
    disengaged_miles = sum(r.disengaged_miles or 0.0 for r in measured)
    engaged_sec = sum(r.engaged_duration or 0.0 for r in measured)
    disengagements = sum(r.disengagement_count or 0 for r in measured)

    overall_pct = engaged_miles / m_miles * 100.0 if m_miles > 0 else 0.0
    time_pct = engaged_sec / m_duration * 100.0 if m_duration > 0 else 0.0
    avg_pct = (sum(r.engagement_percentage or 0.0 for r in measured) / len(measured)) if measured else 0.0
    per_100 = disengagements / m_miles * 100.0 if m_miles > 0 else 0.0

    longest_clean = max((r.longest_engaged_miles or 0.0 for r in measured), default=0.0)

    health = None
    if measured:
        health = int(min(100, max(0, round(overall_pct * 0.75 + max(0.0, 100.0 - per_100 * 8.0) * 0.25))))

    summary = AnalyticsSummary(
        total_drives=len(routes),
        total_miles=round(total_miles, 2),
        total_duration_hours=round(total_duration / 3600.0, 1),
        measured_drives=len(measured),
        measured_miles=round(m_miles, 2),
        engaged_miles=round(engaged_miles, 2),
        override_miles=round(override_miles, 2),
        disengaged_miles=round(disengaged_miles, 2),
        overall_engagement_percentage=round(overall_pct, 1),
        time_engagement_percentage=round(time_pct, 1),
        avg_engagement_percentage=round(avg_pct, 1),
        total_disengagements=disengagements,
        disengagements_per_100_miles=round(per_100, 1),
        longest_clean_drive_miles=round(longest_clean, 1),
        autonomy_health_score=health,
        categories=build_categories(routes),
        models=build_model_stats(routes),
        weekly_heatmap=build_weekly_heatmap(routes, tz),
        achievements=build_achievements_all_time(db),
        timezone=str(tz.key),
        start_date=_local(routes[0].start_time, tz).strftime("%Y-%m-%d") if routes else (
            _local(start_dt, tz).strftime("%Y-%m-%d") if start_dt else None),
        end_date=_local(routes[-1].start_time, tz).strftime("%Y-%m-%d") if routes else (
            _local(end_dt, tz).strftime("%Y-%m-%d") if end_dt else None),
    )

    trip_breakdown = []
    for r in routes:
        local = _local(r.start_time, tz)
        is_measured = _measured(r)
        trip_breakdown.append(ChartDataPoint(
            route_name=r.route_name,
            date_str=local.strftime("%b %d, %Y"),
            time_str=local.strftime("%H:%M"),
            distance=round(r.distance or 0.0, 2),
            duration_minutes=round((r.duration or 0.0) / 60.0, 1),
            engagement_percentage=round(r.engagement_percentage, 1) if is_measured else None,
            engaged_miles=round(r.engaged_miles, 2) if is_measured else None,
            override_miles=round(r.override_miles or 0.0, 2) if is_measured else None,
            disengaged_miles=round(r.disengaged_miles, 2) if is_measured else None,
            measured=is_measured,
        ))

    return AnalyticsResponse(summary=summary, trip_breakdown=trip_breakdown)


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
        has_data = m_miles > 0
        out.append(ModelStats(
            name=name,
            drives=len(parts),
            total_miles=round(sum((r.distance or 0.0) * share for r, share, _, _ in parts), 1),
            measured_drives=len(measured),
            measured_miles=round(m_miles, 1),
            engagement_percentage=round(min(100.0, sum(
                (r.engaged_miles or 0.0) * engaged for r, _, engaged, _ in measured) / m_miles * 100.0), 1)
            if has_data else None,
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


def build_achievements_all_time(db: Session) -> List[AchievementBadge]:
    """Badges are based on all measured history, not the selected range."""
    routes = db.query(Route).filter(Route.engagement_source == SOURCE_EVENTS).all()
    measured = [r for r in routes if _measured(r)]
    m_miles = sum(r.distance or 0.0 for r in measured)
    engaged = sum(r.engaged_miles or 0.0 for r in measured)
    pct = engaged / m_miles * 100.0 if m_miles > 0 else 0.0
    clean = max((r.longest_engaged_miles or 0.0 for r in measured), default=0.0)
    total_drives = db.query(Route).count()
    return build_achievements(total_drives, engaged, pct, clean)


def build_achievements(
    total_drives: int,
    engaged_miles: float,
    overall_eng_pct: float,
    longest_clean_drive: float
) -> List[AchievementBadge]:
    return [
        AchievementBadge(
            id="hands_free_pioneer",
            title="Hands-Free Pioneer",
            description="Sync your comma device and record your first openpilot trips",
            icon="zap",
            unlocked=total_drives >= 1,
            progress_text=f"{total_drives}/1 trip"
        ),
        AchievementBadge(
            id="century_club",
            title="Century Club",
            description="Drive 100+ miles with openpilot engaged",
            icon="award",
            unlocked=engaged_miles >= 100.0,
            progress_text=f"{round(engaged_miles, 1)}/100 mi"
        ),
        AchievementBadge(
            id="highway_cruiser",
            title="Highway Cruiser",
            description="Achieve 90%+ overall engagement across all measured trips",
            icon="shield-check",
            unlocked=overall_eng_pct >= 90.0,
            progress_text=f"{round(overall_eng_pct, 1)}%/90%"
        ),
        AchievementBadge(
            id="clean_streak_master",
            title="Clean Streak Master",
            description="Complete a 25+ mile drive with no disengagements",
            icon="sparkles",
            unlocked=longest_clean_drive >= 25.0,
            progress_text=f"{round(longest_clean_drive, 1)}/25 mi"
        ),
        AchievementBadge(
            id="road_trip_legend",
            title="Road Trip Legend",
            description="Accumulate 500+ miles with openpilot engaged",
            icon="navigation",
            unlocked=engaged_miles >= 500.0,
            progress_text=f"{round(engaged_miles, 1)}/500 mi"
        ),
    ]
