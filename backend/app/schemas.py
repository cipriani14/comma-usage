import json
import re
from datetime import datetime
from typing import List, Optional, Dict, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import BaseModel, ConfigDict, field_validator

# comma dongle IDs are 16 hexadecimal characters.
DONGLE_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
SYNC_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
JWT_RE = re.compile(r"^[A-Za-z0-9_\-.=]+$")


def is_valid_dongle_id(value: Optional[str]) -> bool:
    return bool(value) and bool(DONGLE_ID_RE.match(value))

class RouteBase(BaseModel):
    route_name: str
    dongle_id: str
    start_time: datetime
    end_time: datetime
    distance: float
    duration: float
    # Engagement fields are null when comma had no data for the drive.
    engaged_duration: Optional[float] = None
    override_duration: Optional[float] = None
    engagement_percentage: Optional[float] = None
    engaged_miles: Optional[float] = None
    override_miles: Optional[float] = None
    steering_duration: Optional[float] = None  # only sunnypilot's steering on; null if unknown
    steering_miles: Optional[float] = None
    disengaged_miles: Optional[float] = None
    disengagement_count: Optional[int] = None
    engagement_source: str = "none"
    model_name: Optional[str] = None
    software: Optional[str] = None
    jetlink_share: Optional[float] = None
    # Disengagements while JetLink's model / the on-device one drove. waiting_* are
    # those of the on-device model while JetLink was waiting to take over.
    jetlink_disengagements: Optional[int] = None
    small_disengagements: Optional[int] = None
    waiting_disengagements: Optional[int] = None
    small_model: Optional[str] = None
    big_model: Optional[str] = None
    jetlink_engaged_share: Optional[float] = None
    longest_engaged_miles: Optional[float] = None
    trace: Optional[Dict[str, Any]] = None          # see trace.py
    jetlink_trace: Optional[Dict[str, Any]] = None  # see drivelog.ModelUsage.trace

    @field_validator("trace", "jetlink_trace", mode="before")
    @classmethod
    def _from_json(cls, v):
        return json.loads(v) if isinstance(v, str) else v

class RouteOut(RouteBase):
    id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

class TripCategoryStats(BaseModel):
    name: str
    count: int
    total_miles: float
    engaged_miles: float
    engagement_percentage: float
    measured_count: int = 0
    miles_per_disengagement: Optional[float] = None

class ModelStats(BaseModel):
    name: Optional[str]  # null groups the drives whose model is unknown
    drives: int
    total_miles: float
    measured_drives: int
    measured_miles: float
    engaged_miles: float = 0.0
    miles_per_disengagement: Optional[float] = None
    engagement_percentage: Optional[float] = None
    disengagements: Optional[int] = None
    disengagements_per_100_miles: Optional[float] = None

class Record(BaseModel):
    """A personal best: clean_stretch | longest_drive | best_day (miles), clean_run (drives)"""
    id: str
    value: float
    date: str
    route_name: Optional[str] = None

class PreviousPeriod(BaseModel):
    measured_miles: float
    engagement_percentage: float
    miles_per_disengagement: Optional[float] = None

class PeriodBar(BaseModel):
    """Miles of a day, week or month by who drove."""
    start: str
    drives: int = 0
    jetlink_miles: float = 0.0
    comma_miles: float = 0.0    # openpilot with the on-device model
    steering_miles: float = 0.0  # only sunnypilot's steering
    manual_miles: float = 0.0
    unknown_miles: float = 0.0  # no engagement data
    disengagements: int = 0

class HeatmapCell(BaseModel):
    day_index: int      # 0=Mon, 6=Sun
    day_name: str       # Mon, Tue, etc.
    slot_index: int     # 0=Night(0-6), 1=Morning(6-12), 2=Afternoon(12-18), 3=Evening(18-24)
    slot_name: str
    trip_count: int
    miles: float
    intensity: float    # 0.0 to 1.0 for CSS color mapping

class AnalyticsSummary(BaseModel):
    total_drives: int
    total_miles: float
    total_duration_hours: float

    # Engagement figures only cover drives with real engagement data.
    measured_drives: int = 0
    measured_miles: float = 0.0
    engaged_miles: float
    override_miles: float = 0.0
    steering_miles: float = 0.0  # only sunnypilot's steering on; in neither of the others
    disengaged_miles: float
    overall_engagement_percentage: float   # by distance
    time_engagement_percentage: float = 0.0  # by time
    avg_engagement_percentage: float       # mean of per-drive percentages

    total_disengagements: int = 0
    disengagements_per_100_miles: float = 0.0
    longest_clean_drive_miles: float = 0.0
    miles_per_disengagement: Optional[float] = None  # engaged miles; null without any
    jetlink_miles: float = 0.0  # part of engaged_miles
    parked_drives: int = 0      # under analytics.PARKED_MILES
    previous: Optional[PreviousPeriod] = None

    categories: Dict[str, TripCategoryStats] = {}
    models: List[ModelStats] = []
    weekly_heatmap: List[HeatmapCell] = []
    # Over every stored drive, whatever the range:
    records: List[Record] = []
    lifetime_engaged_miles: float = 0.0

    timezone: str = "UTC"
    start_date: Optional[str] = None
    end_date: Optional[str] = None

class AnalyticsResponse(BaseModel):
    summary: AnalyticsSummary
    timeline_unit: str = "day"  # day | week | month
    timeline: List[PeriodBar] = []

class SettingsUpdate(BaseModel):
    comma_jwt: Optional[str] = None
    dongle_id: Optional[str] = None
    sync_time: Optional[str] = None
    user_timezone: Optional[str] = None

    @field_validator("comma_jwt", "dongle_id", "sync_time", "user_timezone", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        # Empty fields mean "leave unchanged".
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("comma_jwt")
    @classmethod
    def _check_jwt(cls, v):
        if v is not None and (len(v) > 4096 or not JWT_RE.match(v)):
            raise ValueError("Token contains invalid characters or is too long")
        return v

    @field_validator("dongle_id")
    @classmethod
    def _check_dongle(cls, v):
        if v is not None and not is_valid_dongle_id(v):
            raise ValueError("Dongle ID must be 16 hexadecimal characters")
        return v.lower() if v else v

    @field_validator("sync_time")
    @classmethod
    def _check_sync_time(cls, v):
        if v is not None and not SYNC_TIME_RE.match(v):
            raise ValueError("Sync time must be in 24-hour HH:MM format")
        return v

    @field_validator("user_timezone")
    @classmethod
    def _check_tz(cls, v):
        if v is None:
            return v
        if len(v) > 64:
            raise ValueError("Unknown timezone")
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown timezone")
        return v

class SettingsOut(BaseModel):
    comma_jwt_set: bool
    jwt_expires_at: Optional[str] = None
    jwt_days_left: Optional[int] = None
    dongle_id: Optional[str] = None
    sync_time: str = "03:00"
    user_timezone: str = "UTC"
    last_synced_at: Optional[str] = None
    last_sync_attempt_at: Optional[str] = None
    last_sync_status: Optional[str] = None
    last_sync_message: Optional[str] = None
    total_routes_synced: int = 0
    oldest_route_at: Optional[str] = None
    newest_route_at: Optional[str] = None
    estimated_routes: int = 0
    missing_drives: int = 0
    device_checked_at: Optional[str] = None
    sync_hours: List[str] = []
    comma_lifetime_miles: Optional[float] = None
    comma_lifetime_drives: Optional[int] = None

class SyncProgressOut(BaseModel):
    running: bool
    phase: str
    routes_total: int
    routes_done: int
    started_at: Optional[str] = None
    last_sync_status: Optional[str] = None
    last_sync_message: Optional[str] = None
    last_sync_attempt_at: Optional[str] = None
