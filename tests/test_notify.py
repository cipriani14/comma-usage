from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend.app import notify
from backend.app.sync import set_config_val
from tests.test_sync import make_jwt, db_session  # noqa: F401  (fixture)


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200)
    monkeypatch.setattr(notify.httpx, "post", fake_post)
    return calls


def test_disabled_without_url(monkeypatch, sent, db_session):
    monkeypatch.delenv("NOTIFY_URL", raising=False)
    set_config_val(db_session, "last_sync_status", "error")
    notify.check_and_notify(db_session)
    assert sent == []


def test_expiring_token_alert_sent_once_per_day(monkeypatch, sent, db_session):
    monkeypatch.setenv("NOTIFY_URL", "https://ntfy.sh/topic")
    set_config_val(db_session, "comma_jwt", make_jwt(datetime.now(timezone.utc) + timedelta(days=3, hours=1)))
    notify.check_and_notify(db_session)
    notify.check_and_notify(db_session)
    assert len(sent) == 1
    assert b"expires in 3 days" in sent[0][1]["content"]


def test_recent_single_failure_does_not_alert(monkeypatch, sent, db_session):
    from backend.app.timeutil import utcnow_naive
    monkeypatch.setenv("NOTIFY_URL", "https://ntfy.sh/topic")
    set_config_val(db_session, "last_sync_status", "error")
    set_config_val(db_session, "last_synced_at", (utcnow_naive() - timedelta(hours=7)).isoformat())
    notify.check_and_notify(db_session)
    assert sent == []


def test_sync_error_alert_formats(monkeypatch, sent, db_session):
    set_config_val(db_session, "last_sync_status", "error")
    set_config_val(db_session, "last_sync_message", "Comma rejected your token")
    monkeypatch.setenv("NOTIFY_URL", "https://discord.com/api/webhooks/1/abc")
    notify.check_and_notify(db_session)
    content = sent[0][1]["json"]["content"]
    assert "Comma rejected your token" in content and "No successful drive sync" in content


def test_generic_webhook_json(monkeypatch, sent):
    monkeypatch.setenv("NOTIFY_URL", "https://example.com/hook")
    assert notify.send("hello")
    assert sent[0][1]["json"] == {"title": "Comma Usage", "message": "hello"}


def test_non_http_url_ignored(monkeypatch, sent):
    monkeypatch.setenv("NOTIFY_URL", "file:///etc/passwd")
    assert notify.send("x") is False and sent == []
