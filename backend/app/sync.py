"""
Sync drives from Comma Connect into the local database.

comma keeps every drive's metadata and engagement data, but its listing
endpoint (routes_segments) only shows roughly the last 3 days. Older drives
can still be fetched one at a time by exact name, and names contain a random
part, so they cannot be guessed. Each sync therefore:

  1. lists recent drives and stores/measures new or incomplete ones;
  2. asks the device (via athena, only works while it is online) which drives
     it still holds, and fetches any the app is missing by name;
  3. re-measures stored drives that only have estimates, by name;
  4. reads each drive's driving model from its log;
  5. compares comma's lifetime drive count with what is stored, to report gaps.

Syncing at least every few hours keeps step 1 inside comma's listing window,
so steps 2 and 3 are only needed to repair the past.
"""
import json
import logging
import os
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import func, true
from sqlalchemy.orm import Session

from backend.app.comma_api import CommaAPIError, CommaAuthError, CommaClient, jwt_expiry
from backend.app.drivelog import (
    JETLINK_INDEX_URL, DriveSoftware, LogFormatError, ModelUsage, default_model_urls,
    parse_default_model, parse_jetlink_index, read_drive_software,
)
from backend.app.metrics import (
    METRICS_VERSION, SOURCE_EVENTS, SOURCE_ESTIMATED, SOURCE_NONE, SOURCE_PARTIAL,
    compute_route_metrics, segment_numbers,
)
from backend.app.models import Route, AppConfig
from backend.app.schemas import is_valid_dongle_id
from backend.app.timeutil import utcnow_naive

logger = logging.getLogger("comma_sync")

DEMO_DONGLE_ID = "0000000000000000"
# comma's listing only reaches back ~3 days; look a little further to be safe.
LOOKBACK_DAYS = int(os.getenv("SYNC_LOOKBACK_DAYS", "4"))
# Incomplete drives newer than this are measured again on each sync.
RECHECK_DAYS = 30
FILE_WORKERS = int(os.getenv("SYNC_DOWNLOAD_WORKERS", "8"))
# Upper bound of by-name lookups per sync; the rest continue next sync.
MAX_LOOKUPS_PER_SYNC = int(os.getenv("SYNC_MAX_LOOKUPS", "150"))
# Device drives comma has no data for (never uploaded); not asked about again.
UNAVAILABLE_KEY = "device_routes_unavailable"
# When the device last answered with the drives it holds. After that, drives
# comma counts but nobody has are gone from the device too.
DEVICE_CHECKED_KEY = "device_checked_at"
UNAVAILABLE_MAX = 5000

# Raised when JetLink drives should be read again (Route.model_checked).
MODEL_VERSION = 4
# A drive counts as one model's when that model drove at least this share of it.
MAIN_MODEL_SHARE = 0.8
# Logs of a drive upload over hours; after this, go by the ones that made it.
LOG_UPLOAD_DAYS = 3

# Serialises syncs so the scheduler and manual triggers never run concurrently.
sync_lock = threading.Lock()


# --- configuration helpers ---------------------------------------------------

def get_config_val(db: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    cfg = db.query(AppConfig).filter(AppConfig.key == key).first()
    if cfg and cfg.value:
        return cfg.value
    # Fallback to env
    return os.getenv(key.upper(), default)


def set_config_val(db: Session, key: str, value: Optional[str]):
    cfg = db.query(AppConfig).filter(AppConfig.key == key).first()
    if not cfg:
        cfg = AppConfig(key=key, value=value)
        db.add(cfg)
    else:
        cfg.value = value
    db.commit()


# --- progress reporting --------------------------------------------------------

@dataclass
class SyncProgress:
    running: bool = False
    phase: str = "idle"
    routes_total: int = 0
    routes_done: int = 0
    started_at: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


progress = SyncProgress()


@dataclass
class SyncResult:
    ok: bool
    message: str
    added: int = 0
    updated: int = 0
    errors: List[str] = field(default_factory=list)


def _record_result(db: Session, result: SyncResult):
    now = utcnow_naive().isoformat()
    set_config_val(db, "last_sync_attempt_at", now)
    set_config_val(db, "last_sync_status", "ok" if result.ok else "error")
    set_config_val(db, "last_sync_message", result.message)
    if result.ok:
        set_config_val(db, "last_synced_at", now)


# --- helpers -------------------------------------------------------------------

def _account_dongles(client: CommaClient) -> List[str]:
    """Dongle IDs on the token's account. Also proves the token is valid:
    routes_segments answers 200 with only public routes for a bad token."""
    dongles = []
    for device in client.devices():
        dongle = device.get("dongle_id")
        if isinstance(dongle, str) and is_valid_dongle_id(dongle):
            dongles.append(dongle.lower())
    return dongles


def _store_device_stats(db: Session, stats: Optional[Dict[str, Any]]):
    if not stats:
        return
    for period, prefix in (("all", "lifetime"), ("week", "week")):
        data = stats.get(period)
        if not isinstance(data, dict):
            continue
        try:
            set_config_val(db, f"{prefix}_miles", str(round(float(data.get("distance", 0.0)), 2)))
            set_config_val(db, f"{prefix}_drives", str(int(data.get("routes", 0))))
            set_config_val(db, f"{prefix}_minutes", str(float(data.get("minutes", 0.0))))
        except (TypeError, ValueError):
            continue


def _needs_measuring(existing: Optional[Route], route: Dict[str, Any]) -> bool:
    if existing is None or existing.engagement_source != SOURCE_EVENTS:
        return True
    if (existing.metrics_version or 0) < METRICS_VERSION:
        return True
    return existing.segment_count != len(segment_numbers(route))


def _measure(client: CommaClient, pool: ThreadPoolExecutor, route: Dict[str, Any],
             dongle_id: str) -> Optional[Dict[str, Any]]:
    url = route.get("url")
    segments = segment_numbers(route)
    jobs = {
        (s, kind): pool.submit(client.route_file, url, s, f"{kind}.json")
        for s in segments for kind in ("events", "coords")
    }
    events = {s: jobs[(s, "events")].result() for s in segments}
    coords = {s: jobs[(s, "coords")].result() for s in segments}
    return compute_route_metrics(route, dongle_id, events, coords)


def _load_unavailable(db: Session) -> set:
    try:
        return set(json.loads(get_config_val(db, UNAVAILABLE_KEY) or "[]"))
    except (ValueError, TypeError):
        return set()


def _save_unavailable(db: Session, names: set):
    set_config_val(db, UNAVAILABLE_KEY, json.dumps(sorted(names)[-UNAVAILABLE_MAX:]))


class _Writer:
    """Stores measured rows, keeping count of what was added or updated."""

    def __init__(self, db: Session):
        self.db = db
        self.added = 0
        self.updated = 0

    def save(self, row: Dict[str, Any], existing: Optional[Route]):
        if existing is None:
            existing = self.db.query(Route).filter(Route.route_name == row["route_name"]).first()
        if existing is None:
            self.db.add(Route(**row))
            self.added += 1
        else:
            for key, value in row.items():
                setattr(existing, key, value)
            self.updated += 1
        self.db.commit()


# --- the sync itself -----------------------------------------------------------

def sync_routes_from_comma(
    db: Session,
    client_factory: Optional[Callable[[str], CommaClient]] = None,
) -> Tuple[int, str]:
    """Run one sync. Returns (routes added or updated, message) and records the outcome."""
    result = _run_sync(db, client_factory or CommaClient)
    _record_result(db, result)
    if result.ok:
        logger.info("Sync finished: %s", result.message)
    else:
        logger.warning("Sync failed: %s", result.message)
    return result.added + result.updated, result.message


def _run_sync(db: Session, client_factory: Callable[[str], CommaClient]) -> SyncResult:
    token = get_config_val(db, "comma_jwt")
    if not token:
        return SyncResult(False, "No Comma JWT token configured. Add your token in Settings.")

    expiry = jwt_expiry(token)
    if expiry and expiry <= datetime.now(timezone.utc):
        return SyncResult(False, f"Your Comma token expired on {expiry:%Y-%m-%d}. "
                                 "Create a new one at jwt.comma.ai and save it in Settings.")

    now = utcnow_naive()
    progress.phase = "connecting"
    writer = _Writer(db)
    notes: List[str] = []
    try:
        with client_factory(token) as client, \
                ThreadPoolExecutor(max_workers=max(1, FILE_WORKERS)) as pool:
            account_dongles = _account_dongles(client)
            dongle_id = get_config_val(db, "dongle_id")
            if not is_valid_dongle_id(dongle_id) or dongle_id == DEMO_DONGLE_ID:
                if not account_dongles:
                    return SyncResult(False, "No device found on this Comma account. "
                                             "Check your token or enter your Dongle ID in Settings.")
                dongle_id = account_dongles[0]
                set_config_val(db, "dongle_id", dongle_id)
                logger.info("Auto-discovered dongle ID")
            dongle_id = dongle_id.lower()
            if dongle_id not in account_dongles:
                return SyncResult(False, f"This token's comma account has no access to device {dongle_id}. "
                                         "Check the Dongle ID in Settings, or clear it to auto-detect.")

            _store_device_stats(db, client.device_stats(dongle_id))

            # 1. Recent drives from the listing.
            progress.phase = "listing drives"
            newest = db.query(func.max(Route.start_time)).filter(Route.dongle_id == dongle_id).scalar()
            start = min(newest, now) - timedelta(days=LOOKBACK_DAYS) if newest else now - timedelta(days=LOOKBACK_DAYS)
            listed = client.routes_between(
                dongle_id,
                int(start.replace(tzinfo=timezone.utc).timestamp() * 1000),
                int((now + timedelta(hours=1)).replace(tzinfo=timezone.utc).timestamp() * 1000),
            )
            names = [r["fullname"] for r in listed]
            stored = {r.route_name: r for r in db.query(Route).filter(Route.route_name.in_(names))} if names else {}
            todo: List[Tuple[Dict[str, Any], Optional[Route]]] = [
                (r, stored.get(r["fullname"])) for r in listed
                if _needs_measuring(stored.get(r["fullname"]), r)
            ]

            # 2. Drives the device still holds that the app is missing.
            progress.phase = "checking device"
            unavailable = _load_unavailable(db)
            on_device = client.device_route_names(dongle_id)
            to_lookup: List[Tuple[str, Optional[Route]]] = []
            if on_device is None:
                device_online = False
            else:
                device_online = True
                set_config_val(db, DEVICE_CHECKED_KEY, now.isoformat())
                have = {n for (n,) in db.query(Route.route_name).filter(Route.dongle_id == dongle_id)}
                have.update(names)
                to_lookup += [(n, None) for n in on_device if n not in have and n not in unavailable]

            # 3. Stored drives with estimated or incomplete engagement, or
            #    measured with older rules (metrics.METRICS_VERSION).
            measured = Route.engagement_source.in_([SOURCE_EVENTS, SOURCE_PARTIAL])
            outdated = Route.metrics_version.is_(None) | (Route.metrics_version < METRICS_VERSION)
            stale = db.query(Route).filter(
                Route.dongle_id == dongle_id,
                ~Route.route_name.in_(names) if names else true(),
                (Route.engagement_source == SOURCE_ESTIMATED)
                | ((Route.engagement_source == SOURCE_PARTIAL)
                   & (Route.start_time >= now - timedelta(days=RECHECK_DAYS)))
                | (measured & outdated),
            ).order_by(Route.start_time.desc()).all()
            to_lookup += [(r.route_name, r) for r in stale]
            deferred = max(0, len(to_lookup) - MAX_LOOKUPS_PER_SYNC)
            to_lookup = to_lookup[:MAX_LOOKUPS_PER_SYNC]

            progress.phase = "measuring drives"
            progress.routes_total = len(todo) + len(to_lookup)
            progress.routes_done = 0
            todo.sort(key=lambda t: t[0].get("start_time_utc_millis") or 0)

            for route, existing in todo:
                _measure_and_save(client, pool, route, existing, dongle_id, writer)
                progress.routes_done += 1

            recovered = 0
            for name, existing in to_lookup:
                try:
                    info = client.route_info(name)
                except ValueError:  # not a valid comma route name
                    info = None
                if info is not None and _measure_and_save(client, pool, info, existing, dongle_id, writer):
                    recovered += existing is None
                else:  # comma doesn't have it, or has nothing measurable
                    if existing is None:
                        unavailable.add(name)
                    elif existing.engagement_source == SOURCE_ESTIMATED:
                        # comma has nothing to measure: drop the old guess.
                        for key in ("engaged_duration", "override_duration", "engagement_percentage",
                                    "engaged_miles", "override_miles", "disengaged_miles",
                                    "disengagement_count"):
                            setattr(existing, key, None)
                        existing.engagement_source = SOURCE_NONE
                        db.commit()
                    elif (existing.metrics_version or 0) < METRICS_VERSION:
                        # Can't re-measure: keep the old numbers, stop retrying.
                        existing.metrics_version = METRICS_VERSION
                        db.commit()
                progress.routes_done += 1
            _save_unavailable(db, unavailable)

            if recovered:
                notes.append(f"recovered {recovered} missing drive{'s' if recovered != 1 else ''} from the device")
            if deferred:
                notes.append(f"{deferred} more drives will be processed on the next sync")

            # 4. The driving model of each drive, from its log.
            progress.phase = "reading models"
            waiting = _read_models(db, client, pool, dongle_id, now)
            if waiting:
                notes.append(f"{waiting} more drives will have their model read on the next sync")

            missing = _missing_count(db, dongle_id)
            if missing and not device_online and not get_config_val(db, DEVICE_CHECKED_KEY):
                notes.append(
                    f"comma counts {missing} more drive{'s' if missing != 1 else ''} than are stored here; "
                    "to recover them, switch the car on and sync while the device is online"
                )
    except CommaAuthError:
        db.rollback()
        when = f" (it expires {expiry:%Y-%m-%d})" if expiry else ""
        return SyncResult(False, "Comma rejected your token" + when + ". It may have expired or "
                                 "been revoked: create a new one at jwt.comma.ai, or check the Dongle ID.")
    except CommaAPIError as e:
        db.rollback()
        return SyncResult(False, f"Could not reach Comma: {e}. Will retry at the next sync.")
    finally:
        progress.phase = "idle"

    if writer.added or writer.updated:
        msg = f"Successfully synced: {writer.added} new, {writer.updated} updated drives"
    else:
        msg = "Successfully synced: no new drives"
    msg += ("; " + "; ".join(notes) if notes else "") + "."
    return SyncResult(True, msg, added=writer.added, updated=writer.updated)


def _measure_and_save(client: CommaClient, pool: ThreadPoolExecutor, route: Dict[str, Any],
                      existing: Optional[Route], dongle_id: str, writer: _Writer) -> bool:
    try:
        row = _measure(client, pool, route, dongle_id)
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning("Skipping malformed route %s: %s", route.get("fullname"), e)
        return False
    if not row:
        logger.info("Nothing to measure for %s (no start time)", route.get("fullname"))
        return False
    writer.save(row, existing)
    return True


def _default_model(client: CommaClient, software: DriveSoftware) -> str:
    """Name of the model a build uses when none is picked on the device."""
    for url in default_model_urls(software):
        source = client.public_text(url)
        name = parse_default_model(source) if source else None
        if name:
            return name
    # The build doesn't name it. Models can change between builds, so say which.
    return f"Default ({_software_label(software)})"


def _software_label(software: DriveSoftware) -> str:
    return " ".join(p for p in (software.branch, software.commit[:7]) if p) or "unknown build"


@dataclass
class _DriveLogs:
    software: Optional[DriveSoftware] = None
    usage: Optional[ModelUsage] = None  # only for drives with JetLink on
    segments: int = 0                   # logs uploaded so far
    unreadable: bool = False


def _fetch_drive_logs(client: CommaClient, name: str) -> _DriveLogs:
    """Raises CommaAPIError when it is worth trying again."""
    out = _DriveLogs()
    try:
        urls = client.route_log_urls(name)
        out.segments = len(urls)
        raw = client.log_file(urls[0]) if urls else None
        if raw is None:
            return out
        out.software = read_drive_software(raw)
    except ValueError as e:  # LogFormatError, or not a valid comma route name
        logger.warning("Could not read the model of a drive: %s", e)
        out.unreadable = True
        return out
    if out.software.jetlink:
        # The big model joins and leaves during a drive, so every segment counts.
        out.usage = ModelUsage()
        for i, url in enumerate(urls):
            if i:
                raw = client.log_file(url)
            try:
                if raw is None:
                    out.usage.skip_log()
                else:
                    out.usage.add_log(raw)
            except LogFormatError as e:
                logger.warning("Skipping an unreadable log segment: %s", e)
                out.usage.skip_log()
        out.usage.finish()
    return out


class _ModelNames:
    """Names of the models in use, looking up public files at most once per sync."""

    def __init__(self, client: CommaClient):
        self.client = client
        self._cache: Dict[str, Any] = {}

    def _once(self, key: str, lookup: Callable[[], Any]) -> Any:
        if key not in self._cache:
            try:
                self._cache[key] = lookup()
            except CommaAPIError as e:
                self._cache[key] = e
        if isinstance(self._cache[key], CommaAPIError):
            raise self._cache[key]
        return self._cache[key]

    def small(self, software: DriveSoftware) -> str:
        return software.model or self._once(
            software.commit, lambda: _default_model(self.client, software))

    def big(self, software: DriveSoftware) -> str:
        # What JetLink had built is what runs, even while a newer pick is being prepared.
        sha = software.big_model_sha
        name = None
        if sha:
            name = self._once(JETLINK_INDEX_URL, lambda: parse_jetlink_index(
                self.client.public_text(JETLINK_INDEX_URL) or "")).get(sha)
        # An unlisted file isn't necessarily the pick, so don't borrow its name.
        name = name or (f"Unlisted model {sha[:7]}" if sha else software.big_model or "Default big model")
        return f"{name} via JetLink"

    def label(self, software: DriveSoftware, big_share: Optional[float]) -> str:
        if not big_share or big_share <= 1 - MAIN_MODEL_SHARE:
            return self.small(software)
        if big_share >= MAIN_MODEL_SHARE:
            return self.big(software)
        return f"Mixed: {self.big(software)} + {self.small(software)}"


def _store_split(route: Route, usage: ModelUsage):
    """How a JetLink drive divides over its two models."""
    big, small = usage.big, usage.small
    miles, engaged = big.distance + small.distance, big.engaged_distance + small.engaged_distance
    route.jetlink_miles_share = big.distance / miles if miles else None
    route.jetlink_engaged_share = big.engaged_distance / engaged if engaged else None
    route.jetlink_disengagements = big.disengagements
    route.small_disengagements = small.disengagements
    route.waiting_disengagements = usage.waiting_disengagements


def _read_models(db: Session, client: CommaClient, pool: ThreadPoolExecutor,
                 dongle_id: str, now: datetime) -> int:
    """Fill in the model of drives that don't have one yet, newest first.
    Returns how many are left for the next sync."""
    query = db.query(Route).filter(
        Route.dongle_id == dongle_id,
        Route.model_checked.is_(None)
        | (Route.jetlink_share.is_not(None) & (Route.model_checked < MODEL_VERSION)))
    total = query.count()
    routes = query.order_by(Route.start_time.desc()).limit(MAX_LOOKUPS_PER_SYNC).all()
    progress.routes_total += len(routes)
    names = _ModelNames(client)
    jobs = [pool.submit(_fetch_drive_logs, client, r.route_name) for r in routes]

    for route, job in zip(routes, jobs):
        try:
            logs = job.result()
            if logs.software is None:
                # Logs of recent drives may still be uploading; older ones won't appear.
                settled = logs.unreadable or route.start_time < now - timedelta(days=RECHECK_DAYS)
            else:
                share = logs.usage.big_share if logs.usage else None
                route.software = _software_label(logs.software)
                route.jetlink_share = share
                route.model_name = names.label(logs.software, share)
                if logs.usage:
                    route.small_model = names.small(logs.software)
                    route.big_model = names.big(logs.software) if logs.usage.big_frames else None
                    _store_split(route, logs.usage)
                settled = (not logs.software.jetlink
                           or logs.segments >= (route.segment_count or 0)
                           or route.start_time < now - timedelta(days=LOG_UPLOAD_DAYS))
            if settled:
                route.model_checked = MODEL_VERSION
        except CommaAPIError as e:
            logger.warning("Could not read the model of a drive this time: %s", e)
        db.commit()
        progress.routes_done += 1
    return total - len(routes)


def _missing_count(db: Session, dongle_id: str) -> int:
    """Drives comma counts for the device that aren't stored here (approximate)."""
    try:
        lifetime = int(get_config_val(db, "lifetime_drives") or 0)
    except ValueError:
        return 0
    stored = db.query(func.count(Route.id)).filter(Route.dongle_id == dongle_id).scalar() or 0
    return max(0, lifetime - stored)


def run_sync_job(lock_held: bool = False) -> Optional[Tuple[int, str]]:
    """
    Run a sync in its own DB session, unless one is already running.
    With lock_held=True the caller has already acquired sync_lock for us.
    """
    from backend.app.database import SessionLocal
    if not lock_held and not sync_lock.acquire(blocking=False):
        logger.info("Skipping sync: another sync is already running.")
        return None
    progress.running = True
    progress.started_at = utcnow_naive().isoformat()
    progress.routes_total = progress.routes_done = 0
    db = SessionLocal()
    try:
        return sync_routes_from_comma(db)
    except Exception:
        logger.exception("Unexpected error during sync")
        try:
            db.rollback()
            _record_result(db, SyncResult(False, "Sync failed with an internal error. See the server logs."))
        except Exception:
            logger.exception("Could not record sync failure")
        return None
    finally:
        try:
            from backend.app.notify import check_and_notify
            check_and_notify(db)
        except Exception:
            logger.exception("Could not send notification")
        db.close()
        progress.running = False
        sync_lock.release()


# --- demo data (development only) ------------------------------------------------

def seed_demo_routes(db: Session, count: int = 35) -> int:
    """
    Populate a demo dataset for local testing. Deterministic, so calling it
    repeatedly is idempotent.
    """
    base_anchor = datetime(2026, 8, 1, 12, 0, 0)
    added_count = 0
    rng = random.Random(1337)

    for i in range(count):
        trip_date = base_anchor - timedelta(hours=i * 20)
        trip_type = rng.choices(["highway", "suburban", "city"], weights=[0.45, 0.35, 0.20])[0]
        if trip_type == "highway":
            distance = rng.uniform(25.0, 85.0)
            duration_sec = (distance / rng.uniform(55.0, 72.0)) * 3600
            eng_pct = rng.uniform(88.0, 98.5)
        elif trip_type == "suburban":
            distance = rng.uniform(8.0, 24.0)
            duration_sec = (distance / rng.uniform(32.0, 48.0)) * 3600
            eng_pct = rng.uniform(58.0, 84.0)
        else:
            distance = rng.uniform(2.5, 7.5)
            duration_sec = (distance / rng.uniform(18.0, 28.0)) * 3600
            eng_pct = rng.uniform(25.0, 62.0)

        route_name = f"{DEMO_DONGLE_ID}|{trip_date:%Y-%m-%d--%H-%M-%S}"
        if db.query(Route).filter(Route.route_name == route_name).first():
            continue
        engaged_miles = distance * eng_pct / 100.0
        db.add(Route(
            route_name=route_name,
            dongle_id=DEMO_DONGLE_ID,
            start_time=trip_date,
            end_time=trip_date + timedelta(seconds=duration_sec),
            distance=round(distance, 2),
            duration=round(duration_sec, 1),
            engaged_duration=round(duration_sec * eng_pct / 100.0, 1),
            override_duration=0.0,
            engagement_percentage=round(eng_pct, 1),
            engaged_miles=round(engaged_miles, 2),
            override_miles=0.0,
            disengaged_miles=round(distance - engaged_miles, 2),
            disengagement_count=0 if eng_pct >= 95 else max(1, int((distance - engaged_miles) / 3.5)),
            longest_engaged_miles=round(engaged_miles * (1.0 if eng_pct >= 95 else 0.5), 2),
            metrics_version=METRICS_VERSION,
            engagement_source=SOURCE_EVENTS,
            model_name="CD210 (Default)" if i >= 15 else "Demo Model",
            software="demo",
            model_checked=MODEL_VERSION,
            segment_count=int(duration_sec // 60) + 1,
            segments_measured=int(duration_sec // 60) + 1,
        ))
        added_count += 1

    if not get_config_val(db, "dongle_id"):
        set_config_val(db, "dongle_id", DEMO_DONGLE_ID)
    db.commit()
    return added_count
