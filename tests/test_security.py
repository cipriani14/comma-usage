import base64
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import main, sync
from backend.app.database import Base, get_db
from backend.app.main import app
from tests.test_api import override_get_db, test_engine, TestingSessionLocal

app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.setattr(main, "_last_manual_sync", 0.0)
    Base.metadata.create_all(bind=test_engine)
    yield
    Base.metadata.drop_all(bind=test_engine)


def basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


# --- Authentication -------------------------------------------------------

def test_open_when_no_password_configured():
    assert client.get("/api/settings").status_code == 200


def test_auth_required_when_password_set(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    res = client.get("/api/settings")
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"].startswith("Basic")
    assert client.get("/").status_code == 401
    assert client.get("/static/js/app.js").status_code == 401


def test_auth_accepts_correct_credentials(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert client.get("/api/settings", headers=basic("admin", "s3cret")).status_code == 200


@pytest.mark.parametrize("headers", [
    basic("admin", "wrong"),
    basic("other", "s3cret"),
    {"Authorization": "Basic not-base64!!"},
    {"Authorization": "Bearer s3cret"},
])
def test_auth_rejects_bad_credentials(monkeypatch, headers):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert client.get("/api/settings", headers=headers).status_code == 401


def test_healthz_is_public(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert client.get("/healthz").status_code == 200


# --- Cross-site requests and headers -------------------------------------

def test_cross_site_post_rejected():
    res = client.post("/api/settings", json={"sync_time": "04:00"},
                      headers={"Origin": "https://evil.example"})
    assert res.status_code == 403


def test_cross_site_fetch_metadata_rejected():
    res = client.post("/api/sync", headers={"Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403


def test_same_origin_post_allowed():
    res = client.post("/api/settings", json={"sync_time": "04:00"},
                      headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert res.status_code == 200


def test_no_wildcard_cors():
    res = client.get("/api/settings", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in res.headers


def test_security_headers_present():
    res = client.get("/")
    csp = res.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["X-Content-Type-Options"] == "nosniff"


def test_api_docs_disabled_by_default():
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_page_has_no_inline_handlers_or_cdn_scripts():
    html = client.get("/").text
    assert "onclick=" not in html and "onsubmit=" not in html
    assert "unpkg.com" not in html and "cdn.jsdelivr.net" not in html


# --- Settings validation --------------------------------------------------

@pytest.mark.parametrize("payload", [
    {"dongle_id": "<img src=x onerror=alert(1)>"},
    {"dongle_id": "../../me"},
    {"dongle_id": "abc"},
    {"sync_time": "25:00"},
    {"sync_time": "3am"},
    {"user_timezone": "Not/AZone"},
    {"comma_jwt": "abc def"},
    {"comma_jwt": "a" * 5000},
])
def test_settings_rejects_invalid_values(payload):
    assert client.post("/api/settings", json=payload).status_code == 422


def test_settings_blank_fields_leave_values_unchanged():
    client.post("/api/settings", json={"dongle_id": "ABCDEF0123456789", "sync_time": "05:30"})
    res = client.post("/api/settings", json={"dongle_id": "", "sync_time": "  ", "comma_jwt": ""})
    assert res.status_code == 200
    assert res.json()["dongle_id"] == "abcdef0123456789"
    assert res.json()["sync_time"] == "05:30"


def test_settings_never_return_token():
    client.post("/api/settings", json={"comma_jwt": "eyJhbGc.payload.sig"})
    body = client.get("/api/settings").text
    assert "eyJhbGc" not in body


# --- Sync guards ----------------------------------------------------------

@pytest.fixture
def instant_sync(monkeypatch):
    """Replace the background sync with one that finishes immediately."""
    def fake_job(lock_held=False):
        fake_job.calls.append(lock_held)
        sync.progress.running = False
        if lock_held:
            sync.sync_lock.release()
    fake_job.calls = []
    monkeypatch.setattr(main, "run_sync_job", fake_job)
    return fake_job


def _wait_unlocked():
    for _ in range(100):
        if not sync.sync_lock.locked():
            return
        time.sleep(0.01)


def test_sync_starts_in_background(instant_sync):
    res = client.post("/api/sync")
    assert res.status_code == 202
    _wait_unlocked()
    assert instant_sync.calls == [True]
    assert client.get("/api/sync/status").json()["running"] is False


def test_sync_cooldown(instant_sync):
    assert client.post("/api/sync").status_code == 202
    _wait_unlocked()
    assert client.post("/api/sync").status_code == 429


def test_new_token_resets_cooldown(instant_sync):
    assert client.post("/api/sync").status_code == 202
    _wait_unlocked()
    client.post("/api/settings", json={"comma_jwt": "new.token.value"})
    assert client.post("/api/sync").status_code == 202
    _wait_unlocked()


def test_sync_rejected_while_running(instant_sync):
    assert sync.sync_lock.acquire(blocking=False)
    try:
        assert client.post("/api/sync").status_code == 409
    finally:
        sync.sync_lock.release()


def test_sync_error_does_not_echo_exception(monkeypatch):
    from backend.app.comma_api import CommaAPIError
    db = TestingSessionLocal()
    sync.set_config_val(db, "comma_jwt", "tok")
    sync.set_config_val(db, "dongle_id", "abcdef0123456789")

    class Boom:
        def __init__(self, token): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def devices(self): return [{"dongle_id": "abcdef0123456789"}]
        def device_stats(self, d): return None
        def device_route_names(self, d): return None
        def routes_between(self, *a):
            raise httpx.ConnectError("<script>secret detail</script>")

    with pytest.raises(httpx.ConnectError):
        sync.sync_routes_from_comma(db, client_factory=Boom)
    db.rollback()
    # Unexpected errors are logged server-side; run_sync_job stores a generic message.
    monkeypatch.setattr(sync, "CommaClient", Boom)
    monkeypatch.setattr("backend.app.database.SessionLocal", TestingSessionLocal)
    sync.run_sync_job()
    msg = sync.get_config_val(db, "last_sync_message")
    db.close()
    assert "secret detail" not in msg and "<script>" not in msg


def test_settings_report_token_expiry():
    from tests.test_sync import make_jwt
    from datetime import datetime, timedelta, timezone
    token = make_jwt(datetime.now(timezone.utc) + timedelta(days=10, hours=1))
    body = client.post("/api/settings", json={"comma_jwt": token}).json()
    assert body["jwt_days_left"] == 10
    assert body["jwt_expires_at"]


def test_assets_are_versioned_and_revalidated():
    html = client.get("/").text
    assert f"/static/js/app.js?v={main.ASSET_VERSION}" in html
    assert f"/static/css/style.css?v={main.ASSET_VERSION}" in html
    res = client.get(f"/static/js/app.js?v={main.ASSET_VERSION}")
    assert res.status_code == 200
    assert res.headers["Cache-Control"] == "no-cache"


def test_sync_schedule_every_six_hours():
    assert main.sync_hours(3) == [3, 9, 15, 21]
    assert main.sync_hours(22) == [4, 10, 16, 22]
    assert client.get("/api/settings").json()["sync_hours"] == ["03:00", "09:00", "15:00", "21:00"]
