import re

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
    assert sum(b["drives"] for b in data["timeline"]) == 1


def test_routes_can_be_searched_sorted_and_paged():
    db = TestingSessionLocal()
    start = datetime.now(timezone.utc).replace(tzinfo=None)
    for i, (miles, takeovers, model) in enumerate([(5.0, 1, "CD210"), (50.0, 0, "Fairy Tale via JetLink"),
                                                   (20.0, 7, "100%_Model"), (0.02, 0, None), (9.0, None, "CD210")]):
        db.add(Route(route_name=f"000|{i}", dongle_id="000", start_time=start - timedelta(days=i * 5),
                     end_time=start, distance=miles, duration=60.0, disengagement_count=takeovers, model_name=model,
                     trace='{"w":1,"h":0,"p":[[0,0,1],[1,0,1]],"k":[]}' if i == 0 else None))
    db.commit()
    db.close()

    def names(**params):
        res = client.get("/api/routes", params=params)
        assert res.status_code == 200
        return [r["route_name"][-1] for r in res.json()]
    assert names() == ["0", "1", "2", "3", "4"]
    assert names(range_type="7d") == ["0", "1"]
    assert names(parked=False, sort="longest") == ["1", "2", "4", "0"]
    assert names(sort="takeovers", limit=2) == ["2", "0"]
    assert names(limit=2, offset=2) == ["2", "3"]
    assert names(q="jetlink") == ["1"]
    assert names(q="%_") == ["2"]  # not wildcards
    assert names(route_name="000|3") == ["3"]
    assert client.get("/api/routes", params={"sort": "nope"}).status_code == 422
    assert client.get("/api/routes").json()[0]["trace"]["p"][1] == [1, 0, 1]


def test_page_only_loads_its_own_files():
    html = client.get("/").text
    urls = re.findall(r'(?:src|href)="(/[^"]+)"', html)
    assert len(urls) >= 5
    for url in urls:
        assert client.get(url).status_code == 200, url
    assert not re.findall(r'(?:src|<link[^>]*href)="https?:', html)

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
