import base64
import copy
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import comma_api
from backend.app.comma_api import CommaAPIError, CommaAuthError, CommaClient, jwt_expiry
from backend.app.database import Base, init_db
from backend.app.demo import seed_demo_routes
from backend.app.metrics import METRICS_VERSION
from backend.app.models import Route
from backend.app.sync import (
    MODEL_VERSION,
    get_config_val, set_config_val, sync_routes_from_comma,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "public_route.json").read_text())
DONGLE = "5beb9b58bd12b691"


def make_jwt(exp: datetime) -> str:
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'HS256'})}.{enc({'identity': 'x', 'exp': int(exp.timestamp())})}.sig"


VALID_TOKEN = make_jwt(datetime.now(timezone.utc) + timedelta(days=60))


def route_at(start: datetime, name: str, n_segments: int = 16):
    """The fixture route, moved to `start` and renamed."""
    r = copy.deepcopy(FIXTURE["route"])
    shift = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000) - r["start_time_utc_millis"]
    for key in ("start_time_utc_millis", "end_time_utc_millis"):
        r[key] += shift
    r["segment_start_times"] = [t + shift for t in r["segment_start_times"]][:n_segments]
    r["segment_end_times"] = [t + shift for t in r["segment_end_times"]][:n_segments]
    r["segment_numbers"] = r["segment_numbers"][:n_segments]
    r["fullname"] = f"{DONGLE}|{name}"
    r.pop("start_time", None)
    return r


class FakeClient:
    """Stands in for CommaClient, serving the fixture route's files."""

    def __init__(self, routes, devices=None, auth_error=False, missing_segments=(),
                 archive=None, on_device=None, logs=None, public=None):
        """routes: what the 3-day listing shows; archive: every route comma
        still has by name; on_device: route names the device holds (None = offline)."""
        self.routes = routes
        self.archive = {r["fullname"]: r for r in (archive or [])}
        self.archive.update({r["fullname"]: r for r in routes})
        self.on_device = on_device
        self.info_lookups = []
        self._devices = devices if devices is not None else [{"dongle_id": DONGLE}]
        self.auth_error = auth_error
        self.missing_segments = set(missing_segments)
        self.windows = []
        self.files_fetched = 0
        self.logs = logs or {}      # route name -> qlogs by segment, or an exception to raise
        self.public = public or {}  # end of a public URL -> text, or an exception
        self.log_requests = []

    def __call__(self, token):  # used as client_factory
        self.token = token
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def devices(self):
        if self.auth_error:
            raise CommaAuthError("401")
        return self._devices

    def device_stats(self, dongle):
        return {"all": {"distance": 1234.5, "routes": 321, "minutes": 9999}}

    def routes_between(self, dongle, start_ms, end_ms):
        if self.auth_error:
            raise CommaAuthError("401")
        self.windows.append((start_ms, end_ms))
        return [r for r in self.routes if start_ms <= r["start_time_utc_millis"] <= end_ms]

    def route_info(self, fullname):
        self.info_lookups.append(fullname)
        r = self.archive.get(fullname)
        if r is None:
            return None
        # The per-route endpoint has ISO times and maxqlog, but no segment lists.
        if "start_time_utc_millis" not in r:  # a drive comma has no times for
            return {"fullname": fullname, "url": r["url"], "distance": r["distance"],
                    "maxqlog": None, "start_time": None, "end_time": None}
        start = datetime.fromtimestamp(r["start_time_utc_millis"] / 1000, timezone.utc)
        end = datetime.fromtimestamp(r["end_time_utc_millis"] / 1000, timezone.utc)
        return {"fullname": fullname, "url": r["url"], "distance": r["distance"],
                "maxqlog": len(r["segment_numbers"]) - 1,
                "start_time": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "end_time": end.strftime("%Y-%m-%dT%H:%M:%S")}

    def device_route_names(self, dongle):
        return self.on_device

    def route_log_urls(self, fullname):
        self.log_requests.append(fullname)
        name = fullname.split("|")[1]
        result = self.logs.get(name, [])
        if isinstance(result, Exception):
            raise result
        return [f"{name}/{i}" for i in range(len(result))]

    def log_file(self, url):
        name, i = url.split("/")
        return self.logs[name][int(i)]

    def public_text(self, url):
        for suffix, result in self.public.items():
            if url.endswith(suffix):
                if isinstance(result, Exception):
                    raise result
                return result
        return None

    def route_file(self, url, segment, name):
        self.files_fetched += 1
        if segment in self.missing_segments:
            return None
        return FIXTURE["events" if name == "events.json" else "coords"].get(str(segment))


@pytest.fixture
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    set_config_val(session, "comma_jwt", VALID_TOKEN)
    set_config_val(session, "dongle_id", DONGLE)
    yield session
    session.close()


def window_start(client):
    return datetime.fromtimestamp(client.windows[-1][0] / 1000, tz=timezone.utc).replace(tzinfo=None)


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --- token handling ---------------------------------------------------------

def test_jwt_expiry_parsing():
    exp = datetime(2026, 10, 29, tzinfo=timezone.utc)
    assert jwt_expiry(make_jwt(exp)) == exp
    assert jwt_expiry("not-a-jwt") is None
    assert jwt_expiry(None) is None


def test_expired_token_is_reported_without_calling_comma(db_session):
    set_config_val(db_session, "comma_jwt", make_jwt(datetime(2026, 10, 29, tzinfo=timezone.utc)))
    client = FakeClient([])
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 0 and "expired on 2026-10-29" in msg
    assert client.windows == []
    assert get_config_val(db_session, "last_sync_status") == "error"
    assert get_config_val(db_session, "last_synced_at") is None


def test_rejected_token_recorded_as_error(db_session):
    _, msg = sync_routes_from_comma(db_session, client_factory=FakeClient([], auth_error=True))
    assert "rejected your token" in msg
    assert get_config_val(db_session, "last_sync_status") == "error"


def test_device_not_on_account_is_an_error(db_session):
    """A bad token gets an empty (public-only) route list from comma, so the
    sync must confirm the device belongs to the token's account first."""
    client = FakeClient([route_at(now(), "x")], devices=[{"dongle_id": "abcdef0123456789"}])
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 0 and "no access to device" in msg
    assert client.windows == []
    assert get_config_val(db_session, "last_sync_status") == "error"


def test_missing_token(db_session):
    set_config_val(db_session, "comma_jwt", None)
    _, msg = sync_routes_from_comma(db_session, client_factory=FakeClient([]))
    assert "No Comma JWT token" in msg


# --- syncing ---------------------------------------------------------------

def test_first_sync_stores_measured_routes(db_session):
    client = FakeClient([route_at(now() - timedelta(days=2), "a"), route_at(now() - timedelta(days=1), "b")])
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 2 and "2 new" in msg
    rows = db_session.query(Route).all()
    assert {r.engagement_source for r in rows} == {"events"}
    assert all(r.engagement_percentage == 89.2 and r.disengagement_count == 2 for r in rows)
    assert window_start(client) > now() - timedelta(days=5)
    assert get_config_val(db_session, "last_sync_status") == "ok"
    assert get_config_val(db_session, "lifetime_drives") == "321"


def legacy_row(db, name, start, source="estimated"):
    db.add(Route(route_name=f"{DONGLE}|{name}", dongle_id=DONGLE, start_time=start,
                 end_time=start + timedelta(minutes=15), distance=10, duration=900,
                 engagement_percentage=97.5, engaged_miles=9.75, disengaged_miles=0.25,
                 engagement_source=source))
    db.commit()


def test_estimated_drives_are_remeasured_by_name(db_session):
    """comma no longer lists August drives, but still serves them by name."""
    old = datetime(2026, 8, 3, 12, 0)
    legacy_row(db_session, "aug", old)
    client = FakeClient([], archive=[route_at(old, "aug")])
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    row = db_session.query(Route).one()
    assert row.engagement_source == "events"
    assert row.engagement_percentage == 89.2 and row.disengagement_count == 2
    assert row.start_time == old and row.segment_count == 16
    assert "1 updated" in msg


def test_estimate_without_comma_data_becomes_unknown(db_session):
    legacy_row(db_session, "gone", datetime(2026, 8, 3, 12, 0))
    sync_routes_from_comma(db_session, client_factory=FakeClient([]))
    row = db_session.query(Route).one()
    assert row.engagement_source == "none" and row.engagement_percentage is None
    # Not looked up again.
    client = FakeClient([])
    sync_routes_from_comma(db_session, client_factory=client)
    assert client.info_lookups == []


def test_missing_drives_recovered_from_device(db_session):
    """The Oct 29 - Dec 13 gap: not listed any more, but the device knows the names."""
    gap = [route_at(datetime(2026, 11, d, 8, 0), f"gap{d}") for d in (2, 15, 30)]
    names = [r["fullname"] for r in gap] + [f"{DONGLE}|never-uploaded"]
    client = FakeClient([], archive=gap, on_device=names)
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 3 and "recovered 3 missing drives from the device" in msg
    assert db_session.query(Route).count() == 3
    # Already stored, and the never-uploaded one is remembered: no lookups next time.
    client2 = FakeClient([], archive=gap, on_device=names)
    sync_routes_from_comma(db_session, client_factory=client2)
    assert client2.info_lookups == []


def test_gap_reported_when_device_offline(db_session):
    client = FakeClient([route_at(now() - timedelta(days=1), "a")], on_device=None)
    _, msg = sync_routes_from_comma(db_session, client_factory=client)
    # FakeClient reports 321 lifetime drives; 1 is stored.
    assert "comma counts 320 more drives" in msg and "switch the car on" in msg


def test_no_recovery_hint_once_device_has_been_checked(db_session):
    """Online once: drives it didn't have are gone, so don't ask to switch the car on."""
    client = FakeClient([route_at(now() - timedelta(days=1), "a")], on_device=[])
    sync_routes_from_comma(db_session, client_factory=client)
    assert get_config_val(db_session, "device_checked_at")
    offline = FakeClient([route_at(now() - timedelta(days=1), "a")], on_device=None)
    _, msg = sync_routes_from_comma(db_session, client_factory=offline)
    assert "switch the car on" not in msg


def test_drives_measured_with_older_rules_are_remeasured(db_session):
    old = datetime(2026, 9, 9, 12, 0)
    legacy_row(db_session, "sep", old, source="events")  # metrics_version NULL
    client = FakeClient([], archive=[route_at(old, "sep")])
    _, msg = sync_routes_from_comma(db_session, client_factory=client)
    row = db_session.query(Route).one()
    assert row.disengagement_count == 2 and row.metrics_version is not None
    assert "1 updated" in msg
    client2 = FakeClient([], archive=[route_at(old, "sep")])
    sync_routes_from_comma(db_session, client_factory=client2)
    assert client2.info_lookups == []


def test_full_measurement_is_kept_when_comma_lost_some_files(db_session):
    old = datetime(2026, 9, 9, 12, 0)
    sync_routes_from_comma(db_session, client_factory=FakeClient([route_at(now() - timedelta(days=1), "sep")]))
    row = db_session.query(Route).one()
    miles, trace = row.engaged_miles, '{"w":1,"h":0,"p":[],"k":[]}'
    row.start_time, row.metrics_version, row.trace = old, 1, trace
    db_session.commit()
    sync_routes_from_comma(db_session, client_factory=FakeClient([], archive=[route_at(old, "sep")], missing_segments=[3]))
    row = db_session.query(Route).one()
    assert (row.engagement_source, row.engaged_miles, row.trace) == ("events", miles, trace)
    again = FakeClient([], archive=[route_at(old, "sep")])
    sync_routes_from_comma(db_session, client_factory=again)
    assert again.info_lookups == []


def test_outdated_drive_comma_no_longer_has_is_not_retried(db_session):
    legacy_row(db_session, "gone", datetime(2026, 9, 9, 12, 0), source="events")
    sync_routes_from_comma(db_session, client_factory=FakeClient([]))
    row = db_session.query(Route).one()
    assert row.engagement_source == "events" and row.engagement_percentage == 97.5
    client = FakeClient([])
    sync_routes_from_comma(db_session, client_factory=client)
    assert client.info_lookups == []


def test_estimated_drive_comma_cannot_measure_becomes_unknown(db_session):
    """comma has the drive but nothing measurable (no start time): don't retry forever."""
    old = datetime(2026, 8, 23, 9, 0)
    legacy_row(db_session, "empty", old)
    info = route_at(old, "empty")
    for key in ("start_time_utc_millis", "end_time_utc_millis", "segment_start_times",
                "segment_end_times"):
        info.pop(key)
    sync_routes_from_comma(db_session, client_factory=FakeClient([], archive=[info]))
    row = db_session.query(Route).one()
    assert row.engagement_source == "none"
    client = FakeClient([], archive=[info])
    sync_routes_from_comma(db_session, client_factory=client)
    assert client.info_lookups == []


def test_lookups_capped_per_sync(db_session, monkeypatch):
    from backend.app import sync as sync_mod
    monkeypatch.setattr(sync_mod, "MAX_LOOKUPS_PER_SYNC", 2)
    for i in range(5):
        legacy_row(db_session, f"old{i}", datetime(2026, 8, 1 + i, 12, 0))
    client = FakeClient([])
    _, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert len(client.info_lookups) == 2 and "3 more drives will be processed" in msg


def test_complete_routes_are_not_refetched(db_session):
    client = FakeClient([route_at(now() - timedelta(days=1), "a")])
    sync_routes_from_comma(db_session, client_factory=client)
    fetched = client.files_fetched
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 0 and "no new drives" in msg
    assert client.files_fetched == fetched


def test_partial_route_is_measured_again_later(db_session):
    route = route_at(now() - timedelta(hours=3), "uploading")
    sync_routes_from_comma(db_session, client_factory=FakeClient([route], missing_segments={14, 15}))
    row = db_session.query(Route).one()
    assert row.engagement_source == "partial"

    added, msg = sync_routes_from_comma(db_session, client_factory=FakeClient([route]))
    db_session.refresh(row)
    assert added == 1 and "1 updated" in msg
    assert row.engagement_source == "events"


def test_route_info_times_are_parsed():
    from backend.app.metrics import route_time_bounds
    start, end = route_time_bounds({"start_time": "2026-02-25T17:30:30", "end_time": "2026-02-25T17:45:55"})
    assert end - start == 925_000


def test_route_gaining_segments_is_updated(db_session):
    start = now() - timedelta(hours=2)
    sync_routes_from_comma(db_session, client_factory=FakeClient([route_at(start, "r", n_segments=8)]))
    sync_routes_from_comma(db_session, client_factory=FakeClient([route_at(start, "r", n_segments=16)]))
    assert db_session.query(Route).one().segment_count == 16


def test_dongle_discovery_ignores_invalid_ids(db_session):
    set_config_val(db_session, "dongle_id", None)
    client = FakeClient([], devices=[{"dongle_id": "../../evil"}, {"dongle_id": DONGLE.upper()}])
    sync_routes_from_comma(db_session, client_factory=client)
    assert get_config_val(db_session, "dongle_id") == DONGLE


def test_no_valid_device(db_session):
    set_config_val(db_session, "dongle_id", None)
    _, msg = sync_routes_from_comma(db_session, client_factory=FakeClient([], devices=[{"dongle_id": "<x>"}]))
    assert "No device found" in msg


# --- Comma API client ------------------------------------------------------

def test_routes_between_splits_full_pages(monkeypatch):
    monkeypatch.setattr(comma_api, "ROUTES_PAGE_LIMIT", 3)
    all_routes = [{"fullname": f"{DONGLE}|r{i}", "t": i * 3_600_000} for i in range(10)]
    calls = []

    def fake_segments(self, dongle, start, end, limit=3):
        calls.append((start, end))
        inside = [r for r in all_routes if start <= r["t"] <= end]
        return inside[-limit:]  # newest first page, like a paged API

    monkeypatch.setattr(CommaClient, "routes_segments", fake_segments)
    with CommaClient("tok") as c:
        got = c.routes_between(DONGLE, 0, 10 * 3_600_000)
    assert sorted(r["fullname"] for r in got) == sorted(r["fullname"] for r in all_routes)
    assert len(calls) > 1


def test_token_never_sent_to_file_storage():
    with CommaClient("secret-token") as c:
        assert c._api.headers["Authorization"] == "JWT secret-token"
        assert "Authorization" not in c._files.headers


def test_route_file_rejects_non_https():
    with CommaClient("tok") as c:
        assert c.route_file("http://example.com/x", 0, "events.json") is None
        assert c.route_file("file:///etc/passwd", 0, "events.json") is None


def test_api_retries_then_raises_auth_error(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    responses = iter([httpx.Response(503), httpx.Response(401)])
    transport = httpx.MockTransport(lambda req: next(responses))
    c = CommaClient("tok")
    c._api = httpx.Client(base_url=comma_api.API_BASE, transport=transport)
    with pytest.raises(CommaAuthError):
        c.routes_segments(DONGLE, 0, 1)


def test_invalid_dongle_never_reaches_url():
    with CommaClient("tok") as c:
        with pytest.raises(ValueError):
            c.routes_segments("../../me", 0, 1)
        with pytest.raises(ValueError):
            c.route_info("../../me|x")


def test_device_route_names_parsing():
    files = ["0000010a--a51155e496--0/qlog.zst", "0000010a--a51155e496--1/rlog.zst",
             "0000010b--ffeeddccbb--0/", "2026-08-03--12-00-00--4/qlog.bz2", "boot/x", "junk"]
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"result": files}))
    c = CommaClient("tok")
    c._api = httpx.Client(base_url=comma_api.API_BASE, transport=transport)
    assert c.device_route_names(DONGLE) == [
        f"{DONGLE}|0000010a--a51155e496", f"{DONGLE}|0000010b--ffeeddccbb",
        f"{DONGLE}|2026-08-03--12-00-00"]


def test_device_offline_returns_none():
    transport = httpx.MockTransport(lambda req: httpx.Response(404, json={"error": "Device not registered"}))
    c = CommaClient("tok")
    c._api = httpx.Client(base_url=comma_api.API_BASE, transport=transport)
    assert c.device_route_names(DONGLE) is None


# --- driving models --------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"
PICKED_LOG = (FIXTURES / "bluepilot_picked_model.qlog.zst").read_bytes()
DEFAULT_LOG = (FIXTURES / "bluepilot_default_model.qlog.zst").read_bytes()


def models_of(db):
    db.expire_all()
    return {r.route_name.split("|")[1]: (r.model_name, r.model_checked) for r in db.query(Route)}


def test_models_are_read_once_from_logs(db_session):
    client = FakeClient([route_at(now() - timedelta(days=1), "a"), route_at(now() - timedelta(hours=5), "b")],
                        logs={"a": [PICKED_LOG], "b": [DEFAULT_LOG]},
                        public={"/models/model_name.py": 'DEFAULT_MODEL = "CD210"'})
    _, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert "Successfully" in msg
    assert models_of(db_session) == {"a": ("Test Model (November 05, 2026)", MODEL_VERSION), "b": ("CD210 (Default)", MODEL_VERSION)}
    assert db_session.query(Route).first().software == "bp-7.1 e2032cf"
    client.log_requests.clear()
    sync_routes_from_comma(db_session, client_factory=client)
    assert client.log_requests == []


def test_unnamed_default_model_is_labelled_by_build(db_session):
    client = FakeClient([route_at(now() - timedelta(days=1), "a")], logs={"a": [DEFAULT_LOG]})
    sync_routes_from_comma(db_session, client_factory=client)
    assert models_of(db_session)["a"] == ("Default (bp-7.1 e2032cf)", MODEL_VERSION)


def test_model_failures_never_fail_the_sync(db_session):
    client = FakeClient([route_at(now() - timedelta(hours=h), n) for h, n in ((9, "a"), (6, "b"), (3, "c"), (1, "d"))],
                        logs={"a": CommaAPIError("down"), "b": [b"junk"], "d": [DEFAULT_LOG]},
                        public={"/models/model_name.py": CommaAPIError("down")})
    added, msg = sync_routes_from_comma(db_session, client_factory=client)
    assert added == 4 and "Successfully" in msg
    # Unreachable (a, d) and not yet uploaded (c) are retried; unreadable (b) is not.
    assert models_of(db_session) == {"a": (None, None), "b": (None, MODEL_VERSION), "c": (None, None), "d": (None, None)}


def test_old_drives_are_backfilled_or_given_up_on(db_session):
    old = now() - timedelta(days=90)
    legacy_row(db_session, "kept", old, source="none")
    legacy_row(db_session, "gone", old, source="none")
    sync_routes_from_comma(db_session, client_factory=FakeClient([], logs={"kept": [PICKED_LOG]}))
    assert models_of(db_session) == {"kept": ("Test Model (November 05, 2026)", MODEL_VERSION), "gone": (None, MODEL_VERSION)}


JOINING_LOG = (FIXTURES / "bluepilot_jetlink_joining.qlog.zst").read_bytes()  # engaged: 30 small, 50 big
RUNNING_LOG = (FIXTURES / "bluepilot_jetlink_running.qlog.zst").read_bytes()  # engaged: 120 big
BIG_SHA = "be6030a8b0c6a5a0d8b77675c6f1bd652ccfc32c818fbb914b2bc4a8799345b7"
JETLINK_PUBLIC = {"/models/model_name.py": 'DEFAULT_MODEL = "CD210"',
                  "/index/v1.json": json.dumps({"models": [{"oid": BIG_SHA, "name": "Fairy Tale"}]})}


def jetlink_sync(db, logs, start=None, public=JETLINK_PUBLIC, segments=2):
    client = FakeClient([route_at(start or now() - timedelta(hours=5), "j", n_segments=segments)],
                        logs={"j": logs}, public=public)
    _, msg = sync_routes_from_comma(db, client_factory=client)
    assert "Successfully" in msg
    db.expire_all()
    return db.query(Route).one()


def test_jetlink_drive_is_named_after_the_big_model_that_ran(db_session):
    r = jetlink_sync(db_session, [JOINING_LOG, RUNNING_LOG])
    # The built model, not the newer pick that wasn't ready.
    assert r.model_name == "Fairy Tale via JetLink"
    assert r.jetlink_share == pytest.approx(170 / 200)
    assert r.model_checked == MODEL_VERSION


def test_jetlink_drive_with_both_models_is_mixed(db_session):
    r = jetlink_sync(db_session, [JOINING_LOG], segments=1)
    assert r.model_name == "Mixed: Fairy Tale via JetLink + CD210 (Default)"
    assert r.jetlink_share == pytest.approx(50 / 80)


def test_jetlink_drive_is_split_over_its_models(db_session):
    logs = [(FIXTURES / f"bluepilot_jetlink_split_{i}.qlog.zst").read_bytes() for i in range(2)]
    r = jetlink_sync(db_session, logs)
    assert (r.big_model, r.small_model) == ("Fairy Tale via JetLink", "CD210 (Default)")
    assert (r.jetlink_disengagements, r.small_disengagements, r.waiting_disengagements) == (2, 1, 1)
    assert r.jetlink_engaged_share == pytest.approx(2400 / 3300, abs=0.01)
    assert 0 < r.jetlink_miles_share < 1
    assert json.loads(r.jetlink_trace)["k"] == "wbb"


def test_jetlink_drive_is_read_again_until_all_logs_are_uploaded(db_session):
    r = jetlink_sync(db_session, [JOINING_LOG])
    assert r.model_name.startswith("Mixed") and r.model_checked is None
    r = jetlink_sync(db_session, [JOINING_LOG, RUNNING_LOG], start=r.start_time)
    assert r.model_name == "Fairy Tale via JetLink" and r.model_checked == MODEL_VERSION


def test_jetlink_drives_measured_by_older_versions_are_read_again(db_session):
    r = jetlink_sync(db_session, [RUNNING_LOG, RUNNING_LOG])
    start = r.start_time
    r.model_name, r.jetlink_share, r.model_checked = "CD210 (Default)", 0.0, 2  # as 1.2.0 stored it
    db_session.commit()
    r = jetlink_sync(db_session, [RUNNING_LOG, RUNNING_LOG], start=start)
    assert (r.model_name, r.jetlink_share) == ("Fairy Tale via JetLink", 1.0)


STEERING_LOGS = [(FIXTURES / f"sunnypilot_steering_only_{i}.qlog.zst").read_bytes() for i in range(2)]


class ManualClient(FakeClient):
    """comma's events say openpilot was off for the whole drive."""

    def route_file(self, url, segment, name):
        if name == "events.json":
            return [{"type": "state", "route_offset_millis": segment * 60_000, "data": {"enabled": False, "state": "disabled"}}]
        return None


def test_steering_only_miles_are_not_the_drivers(db_session):
    start = now() - timedelta(hours=5)
    client = ManualClient([route_at(start, "s", n_segments=2)], logs={"s": STEERING_LOGS})
    sync_routes_from_comma(db_session, client_factory=client)
    r = db_session.query(Route).one()
    assert r.engaged_miles == 0 and r.steering_duration == pytest.approx(55, abs=0.3)
    assert r.steering_miles + r.disengaged_miles == pytest.approx(r.distance, abs=0.002)
    assert r.metrics_version == METRICS_VERSION
    assert client.log_requests == [r.route_name]  # measuring and naming the model share one read


@pytest.mark.parametrize("first", [CommaAPIError("down"), STEERING_LOGS[:1]])
def test_steering_only_is_measured_again_when_logs_were_not_there_yet(db_session, first):
    route = route_at(now() - timedelta(hours=5), "s", n_segments=2)
    sync_routes_from_comma(db_session, client_factory=ManualClient([route], logs={"s": first}))
    assert db_session.query(Route).one().metrics_version < METRICS_VERSION
    sync_routes_from_comma(db_session, client_factory=ManualClient([route], logs={"s": STEERING_LOGS}))
    db_session.expire_all()
    r = db_session.query(Route).one()
    assert r.metrics_version == METRICS_VERSION and r.steering_duration == pytest.approx(55, abs=0.3)


def test_jetlink_index_down_is_retried_and_unlisted_models_are_not_guessed(db_session):
    down = {**JETLINK_PUBLIC, "/index/v1.json": CommaAPIError("down")}
    r = jetlink_sync(db_session, [RUNNING_LOG, RUNNING_LOG], public=down)
    assert (r.model_name, r.model_checked) == (None, None)
    r = jetlink_sync(db_session, [RUNNING_LOG, RUNNING_LOG], start=r.start_time,
                     public={"/index/v1.json": '{"models": []}'})
    assert r.model_name == "Unlisted model be6030a via JetLink"


# --- database --------------------------------------------------------------

def test_migration_adds_columns_and_marks_old_rows_estimated():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(text("""CREATE TABLE routes (id INTEGER PRIMARY KEY, route_name VARCHAR UNIQUE NOT NULL,
            dongle_id VARCHAR NOT NULL, start_time DATETIME NOT NULL, end_time DATETIME NOT NULL,
            distance FLOAT, duration FLOAT, engaged_duration FLOAT, override_duration FLOAT,
            engagement_percentage FLOAT, engaged_miles FLOAT, override_miles FLOAT,
            disengaged_miles FLOAT, created_at DATETIME)"""))
        conn.execute(text("""INSERT INTO routes (route_name, dongle_id, start_time, end_time, distance)
            VALUES ('a|b', 'a', '2026-01-01 00:00:00', '2026-01-01 00:10:00', 5.0)"""))
    init_db(engine)
    init_db(engine)  # idempotent
    with engine.connect() as conn:
        row = conn.execute(text("SELECT engagement_source, disengagement_count, model_name FROM routes")).one()
    assert row == ("estimated", None, None)


def test_seed_demo_routes_idempotency(db_session):
    added = seed_demo_routes(db_session, days=10)
    assert added > 10
    assert seed_demo_routes(db_session, days=10) == 0
    assert db_session.query(Route).count() == added


def test_app_config_helpers(db_session):
    set_config_val(db_session, "test_key", "test_value")
    assert get_config_val(db_session, "test_key") == "test_value"
