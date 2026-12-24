import hashlib
import os
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Depends, Query, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session
from apscheduler.schedulers.background import BackgroundScheduler

from backend.app.comma_api import jwt_expiry
from backend.app.database import SessionLocal, get_db, init_db
from backend.app.metrics import SOURCE_ESTIMATED
from backend.app.models import Route
from backend.app.schemas import (
    RouteOut, AnalyticsResponse, SettingsOut, SettingsUpdate, SyncProgressOut
)
from backend.app.sync import (
    get_config_val, set_config_val, sync_lock, progress, run_sync_job, _missing_count, DEVICE_CHECKED_KEY
)
from backend.app.analytics import PARKED_MILES, user_tz, get_analytics, range_start
from backend.app.security import security_middleware, auth_enabled
from backend.app.timeutil import utcnow_naive

APP_VERSION = "2.0.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("comma_app")
# httpx logs every request at INFO, which buries the sync summary under
# hundreds of per-segment file downloads.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

init_db()

scheduler = BackgroundScheduler()

# Minimum seconds between manual syncs, to avoid hammering the Comma API.
SYNC_COOLDOWN_SECONDS = int(os.getenv("SYNC_COOLDOWN_SECONDS", "30"))
_last_manual_sync = 0.0
_manual_sync_guard = threading.Lock()


def scheduled_daily_sync():
    logger.info("Running scheduled Comma drive sync")
    run_sync_job()


# comma only lists the last ~3 days of drives, so sync several times a day.
SYNC_INTERVAL_HOURS = int(os.getenv("SYNC_INTERVAL_HOURS", "6"))
if SYNC_INTERVAL_HOURS not in (1, 2, 3, 4, 6, 8, 12, 24):
    SYNC_INTERVAL_HOURS = 6


def sync_hours(hour: int) -> List[int]:
    return sorted({(hour + k * SYNC_INTERVAL_HOURS) % 24 for k in range(24 // SYNC_INTERVAL_HOURS)})


def update_scheduler_job(sync_time_str: str = "03:00", tz_str: str = "UTC"):
    try:
        hour, minute = (int(p) for p in sync_time_str.split(":"))
    except (ValueError, AttributeError):
        hour, minute = 3, 0
    try:
        tz = ZoneInfo(tz_str)
    except Exception:
        tz, tz_str = ZoneInfo("UTC"), "UTC"

    hours = sync_hours(hour)
    scheduler.add_job(
        scheduled_daily_sync, "cron", hour=",".join(map(str, hours)), minute=minute, timezone=tz,
        id="daily_comma_sync", replace_existing=True,
        # Still run (once) if the server was busy or briefly down at sync time.
        misfire_grace_time=SYNC_INTERVAL_HOURS * 3600 // 2, coalesce=True,
    )
    logger.info("Syncs scheduled at %s (minute %02d) %s.",
                ", ".join(f"{h:02d}:{minute:02d}" for h in hours), minute, tz_str)


def _catch_up_if_stale():
    """Sync at startup if the last successful sync is older than the sync interval."""
    db = SessionLocal()
    try:
        if not get_config_val(db, "comma_jwt"):
            return
        last = get_config_val(db, "last_synced_at")
    finally:
        db.close()
    try:
        stale = not last or utcnow_naive() - datetime.fromisoformat(last) > timedelta(hours=SYNC_INTERVAL_HOURS)
    except ValueError:
        stale = True
    if stale:
        logger.info("Last successful sync is older than %sh; starting a catch-up sync.", SYNC_INTERVAL_HOURS)
        threading.Thread(target=run_sync_job, name="catch-up-sync", daemon=True).start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        db = SessionLocal()
        sync_time_val = get_config_val(db, "sync_time", "03:00")
        tz_val = get_config_val(db, "user_timezone", "UTC")
        db.close()
        scheduler.start()
        update_scheduler_job(sync_time_val, tz_val)
        if os.getenv("SYNC_ON_STARTUP", "1") == "1":
            _catch_up_if_stale()
    except Exception:
        logger.exception("Failed to start scheduler")

    if not auth_enabled():
        logger.warning(
            "APP_PASSWORD is not set: the dashboard and settings API are open to anyone "
            "who can reach this port. Set APP_PASSWORD to require a login."
        )

    yield

    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title="Comma Connect Drive Metrics Tracker",
    description="Analytics and tracking for Comma openpilot drive usage",
    version=APP_VERSION,
    lifespan=lifespan,
    # Interactive API docs are off unless explicitly enabled.
    docs_url="/docs" if os.getenv("ENABLE_API_DOCS") == "1" else None,
    redoc_url=None,
    openapi_url="/openapi.json" if os.getenv("ENABLE_API_DOCS") == "1" else None,
)

# No CORS middleware: the frontend is served from the same origin, so
# cross-origin access is intentionally not allowed.
app.middleware("http")(security_middleware)
app.add_middleware(GZipMiddleware, minimum_size=1024)

base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
templates_dir = os.path.join(base_dir, "frontend", "templates")
static_dir = os.path.join(base_dir, "frontend", "static")

if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

templates = Jinja2Templates(directory=templates_dir)


def _asset_version() -> str:
    """Short hash of the static files, appended to asset URLs so browsers
    fetch new copies after an update instead of reusing cached old ones."""
    digest = hashlib.sha256(APP_VERSION.encode())
    for root, _dirs, files in sorted(os.walk(static_dir)):
        for name in sorted(files):
            with open(os.path.join(root, name), "rb") as fh:
                digest.update(fh.read())
    return digest.hexdigest()[:12]


ASSET_VERSION = _asset_version() if os.path.exists(static_dir) else APP_VERSION


@app.get("/")
def read_root(request: Request):
    return templates.TemplateResponse(
        request, "index.html", {"app_version": APP_VERSION, "asset_version": ASSET_VERSION}
    )


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


def _progress_out(db: Session) -> SyncProgressOut:
    return SyncProgressOut(
        **progress.as_dict(),
        last_sync_status=get_config_val(db, "last_sync_status"),
        last_sync_message=get_config_val(db, "last_sync_message"),
        last_sync_attempt_at=get_config_val(db, "last_sync_attempt_at"),
    )


@app.post("/api/sync", response_model=SyncProgressOut, status_code=202)
def trigger_sync(db: Session = Depends(get_db)):
    """Start a sync in the background; poll /api/sync/status for progress."""
    global _last_manual_sync

    with _manual_sync_guard:
        now = time.monotonic()
        if _last_manual_sync and now - _last_manual_sync < SYNC_COOLDOWN_SECONDS:
            wait = int(SYNC_COOLDOWN_SECONDS - (now - _last_manual_sync)) + 1
            raise HTTPException(status_code=429, detail=f"Please wait {wait}s before syncing again.")
        if not sync_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="A sync is already in progress.")
        # The worker thread now owns the lock and releases it when done.
        _last_manual_sync = now
        progress.running = True  # visible immediately to the first status poll
        progress.phase = "starting"
        try:
            threading.Thread(
                target=run_sync_job,
                kwargs={"lock_held": True},
                name="manual-sync", daemon=True,
            ).start()
        except Exception:
            progress.running = False
            sync_lock.release()
            raise
    return _progress_out(db)


@app.get("/api/sync/status", response_model=SyncProgressOut)
def sync_status(db: Session = Depends(get_db)):
    return _progress_out(db)


@app.get("/api/analytics", response_model=AnalyticsResponse)
def fetch_analytics(
    range_type: str = Query("30d", pattern="^(7d|30d|all|custom)$"),
    start_date: Optional[str] = Query(None, max_length=32),
    end_date: Optional[str] = Query(None, max_length=32),
    db: Session = Depends(get_db)
):
    return get_analytics(db, range_type=range_type, custom_start=start_date, custom_end=end_date)


@app.get("/api/routes", response_model=List[RouteOut])
def list_routes(
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    range_type: str = Query("all", pattern="^(7d|30d|all)$"),
    q: str = Query("", max_length=80, description="part of the route or model name"),
    parked: bool = Query(True, description="include drives that went nowhere"),
    sort: str = Query("recent", pattern="^(recent|longest|takeovers)$"),
    route_name: Optional[str] = Query(None, max_length=80),
    db: Session = Depends(get_db)
):
    query = db.query(Route)
    start = range_start(range_type, user_tz(db))
    if start:
        query = query.filter(Route.start_time >= start)
    if route_name:
        query = query.filter(Route.route_name == route_name)
    if q.strip():
        query = query.filter(Route.route_name.icontains(q.strip(), autoescape=True)
                             | Route.model_name.icontains(q.strip(), autoescape=True))
    if not parked:
        query = query.filter(Route.distance >= PARKED_MILES)
    if sort == "longest":
        query = query.order_by(Route.distance.desc())
    elif sort == "takeovers":
        query = query.order_by(func.coalesce(Route.disengagement_count, 0).desc())
    return query.order_by(Route.start_time.desc()).offset(offset).limit(limit).all()


def _schedule_for(sync_time: str):
    try:
        hour, minute = sync_time.split(":")
        return [(h, minute) for h in sync_hours(int(hour))]
    except (ValueError, AttributeError):
        return [(h, "00") for h in sync_hours(3)]


def _float_or_none(value: Optional[str]) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


@app.get("/api/settings", response_model=SettingsOut)
def get_settings(db: Session = Depends(get_db)):
    jwt_val = get_config_val(db, "comma_jwt")
    expiry = jwt_expiry(jwt_val)
    days_left = None
    if expiry:
        days_left = (expiry - datetime.now(timezone.utc)).days
    oldest, newest, total = db.query(
        func.min(Route.start_time), func.max(Route.start_time), func.count(Route.id)
    ).one()
    lifetime_drives = _float_or_none(get_config_val(db, "lifetime_drives"))

    return SettingsOut(
        comma_jwt_set=bool(jwt_val and jwt_val.strip()),
        jwt_expires_at=expiry.isoformat() if expiry else None,
        jwt_days_left=days_left,
        dongle_id=get_config_val(db, "dongle_id"),
        sync_time=get_config_val(db, "sync_time", "03:00"),
        user_timezone=get_config_val(db, "user_timezone", "UTC"),
        last_synced_at=get_config_val(db, "last_synced_at"),
        last_sync_attempt_at=get_config_val(db, "last_sync_attempt_at"),
        last_sync_status=get_config_val(db, "last_sync_status"),
        last_sync_message=get_config_val(db, "last_sync_message"),
        total_routes_synced=total or 0,
        oldest_route_at=oldest.isoformat() if oldest else None,
        newest_route_at=newest.isoformat() if newest else None,
        estimated_routes=db.query(Route).filter(Route.engagement_source == SOURCE_ESTIMATED).count(),
        missing_drives=_missing_count(db, get_config_val(db, "dongle_id") or ""),
        device_checked_at=get_config_val(db, DEVICE_CHECKED_KEY),
        sync_hours=[f"{h:02d}:{m}" for h, m in _schedule_for(get_config_val(db, "sync_time", "03:00"))],
        comma_lifetime_miles=_float_or_none(get_config_val(db, "lifetime_miles")),
        comma_lifetime_drives=int(lifetime_drives) if lifetime_drives is not None else None,
    )


@app.post("/api/settings", response_model=SettingsOut)
def update_settings(payload: SettingsUpdate, db: Session = Depends(get_db)):
    # Values are validated and normalised by SettingsUpdate; None means unchanged.
    for key in ("comma_jwt", "dongle_id", "sync_time", "user_timezone"):
        value = getattr(payload, key)
        if value is not None:
            set_config_val(db, key, value)
    if payload.comma_jwt is not None:
        # A new token deserves a fresh status rather than the old token's error,
        # and an immediate sync even if one ran moments ago.
        global _last_manual_sync
        set_config_val(db, "last_sync_status", None)
        set_config_val(db, "last_sync_message", None)
        _last_manual_sync = 0.0

    update_scheduler_job(get_config_val(db, "sync_time", "03:00"),
                         get_config_val(db, "user_timezone", "UTC"))
    return get_settings(db)
