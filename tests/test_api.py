import pytest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.models import Route, AppConfig
from backend.app.main import app

test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()

app.dependency_overrides[get_db] = override_get_db

@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=test_engine)
    yield
    Base.metadata.drop_all(bind=test_engine)

client = TestClient(app)

def test_analytics_endpoint():
    # Insert sample route directly for API testing
    db = TestingSessionLocal()
    r = Route(
        route_name="000|2026-08-01--10-00-00",
        dongle_id="000",
        start_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1),
        end_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1) + timedelta(minutes=30),
        distance=25.0,
        duration=1800.0,
        engaged_duration=1620.0,
        engagement_percentage=90.0,
        engaged_miles=22.5,
        disengaged_miles=2.5
    )
    db.add(r)
    db.commit()
    db.close()

    res = client.get("/api/analytics?range_type=30d")
    assert res.status_code == 200
    data = res.json()
    assert "summary" in data
    assert data["summary"]["total_drives"] == 1
    assert data["summary"]["total_miles"] == 25.0
    assert len(data["trip_breakdown"]) == 1

def test_settings_endpoint():
    res = client.get("/api/settings")
    assert res.status_code == 200
    assert "comma_jwt_set" in res.json()
    assert "user_timezone" in res.json()

    update_res = client.post("/api/settings", json={
        "comma_jwt": "test_token_123",
        "dongle_id": "abcdef0123456789",
        "user_timezone": "America/Denver"
    })
    assert update_res.status_code == 200
    assert update_res.json()["comma_jwt_set"] is True
    assert update_res.json()["dongle_id"] == "abcdef0123456789"
    assert update_res.json()["user_timezone"] == "America/Denver"
