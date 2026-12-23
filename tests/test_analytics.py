import pytest
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import Route
from backend.app.analytics import get_analytics

@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()

    # Insert sample routes
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    r1 = Route(
        route_name="000|2026-08-01--10-00-00",
        dongle_id="000",
        start_time=now - timedelta(days=2),
        end_time=now - timedelta(days=2) + timedelta(minutes=30),
        distance=20.0,
        duration=1800.0,
        engaged_duration=1440.0,
        engagement_percentage=80.0,
        engaged_miles=16.0,
        disengaged_miles=4.0,
        disengagement_count=2,
        engagement_source="events",
    )

    r2 = Route(
        route_name="000|2026-08-02--10-00-00",
        dongle_id="000",
        start_time=now - timedelta(days=1),
        end_time=now - timedelta(days=1) + timedelta(minutes=60),
        distance=50.0,
        duration=3600.0,
        engaged_duration=3240.0,
        engagement_percentage=90.0,
        engaged_miles=45.0,
        disengaged_miles=5.0,
        disengagement_count=0,
        longest_engaged_miles=42.5,
        engagement_source="events",
    )

    # A legacy row with a speed-based guess: counts for miles, not engagement.
    r3 = Route(
        route_name="000|2026-08-03--10-00-00",
        dongle_id="000",
        start_time=now - timedelta(hours=5),
        end_time=now - timedelta(hours=4),
        distance=30.0,
        duration=3600.0,
        engaged_duration=3500.0,
        engagement_percentage=97.0,
        engaged_miles=29.0,
        disengaged_miles=1.0,
        engagement_source="estimated",
    )

    session.add_all([r1, r2, r3])
    session.commit()
    yield session
    session.close()

def test_get_analytics(db_session):
    res = get_analytics(db_session, range_type="30d")
    summary = res.summary

    assert summary.total_drives == 3
    assert summary.total_miles == 100.0
    assert summary.measured_drives == 2
    assert summary.measured_miles == 70.0
    assert summary.engaged_miles == 61.0
    assert summary.disengaged_miles == 9.0
    # By distance: 61 / 70 = 87.1%; by time: (1440 + 3240) / 5400 = 86.7%
    assert summary.overall_engagement_percentage == 87.1
    assert summary.time_engagement_percentage == 86.7
    assert summary.total_disengagements == 2
    assert summary.disengagements_per_100_miles == round(2 / 70 * 100, 1)
    assert summary.longest_clean_drive_miles == 42.5
    assert len(res.trip_breakdown) == 3
    unmeasured = [t for t in res.trip_breakdown if not t.measured]
    assert len(unmeasured) == 1 and unmeasured[0].engagement_percentage is None


def test_achievements_use_engaged_miles_all_time(db_session):
    res = get_analytics(db_session, range_type="7d")
    badges = {b.id: b for b in res.summary.achievements}
    # 61 engaged miles measured: not yet 100 engaged miles, despite 100 total miles.
    assert badges["century_club"].unlocked is False
    assert badges["clean_streak_master"].unlocked is True


def test_heatmap_and_labels_use_user_timezone(db_session):
    from backend.app.sync import set_config_val
    db_session.query(Route).delete()
    # 2026-03-02 02:30 UTC is Sunday evening 19:30 in Denver (UTC-7).
    db_session.add(Route(route_name="000|tz", dongle_id="000",
                         start_time=datetime(2026, 3, 2, 2, 30), end_time=datetime(2026, 3, 2, 3, 0),
                         distance=5.0, duration=1800.0, engagement_source="none"))
    db_session.commit()
    set_config_val(db_session, "user_timezone", "America/Denver")
    res = get_analytics(db_session, range_type="all")
    hot = [c for c in res.summary.weekly_heatmap if c.trip_count]
    assert len(hot) == 1 and hot[0].day_name == "Sun" and hot[0].slot_index == 3
    assert res.trip_breakdown[0].time_str == "19:30"
    assert res.trip_breakdown[0].date_str == "Mar 01, 2026"


def test_empty_range(db_session):
    db_session.query(Route).delete()
    db_session.commit()
    res = get_analytics(db_session, range_type="7d")
    assert res.summary.total_drives == 0
    assert res.summary.autonomy_health_score is None
    assert res.trip_breakdown == []


def test_custom_range_end_date_is_inclusive(db_session):
    db_session.query(Route).delete()
    db_session.add(Route(route_name="000|c", dongle_id="000",
                         start_time=datetime(2026, 5, 10, 18, 0), end_time=datetime(2026, 5, 10, 19, 0),
                         distance=5.0, duration=3600.0, engagement_source="none"))
    db_session.commit()
    res = get_analytics(db_session, range_type="custom", custom_start="2026-05-10", custom_end="2026-05-10")
    assert res.summary.total_drives == 1


def test_model_stats_group_by_model_with_unknown_last():
    from backend.app.analytics import build_model_stats

    def drive(model, miles, engaged, count, source="events"):
        return Route(model_name=model, distance=miles, engaged_miles=engaged,
                     disengagement_count=count, engagement_source=source)
    stats = build_model_stats([
        drive(None, 500, 100, 1), drive("A", 10, 5, 1), drive("B", 60, 54, 2),
        drive("B", 40, 36, 1), drive("B", 100, None, None, source="none"), drive("C", 5, None, None, source="none"),
    ])
    assert [m.name for m in stats] == ["B", "A", "C", None]
    b = stats[0]
    assert (b.drives, b.total_miles, b.measured_miles) == (3, 200.0, 100.0)
    assert (b.engagement_percentage, b.disengagements_per_100_miles) == (90.0, 3.0)
    assert stats[2].engagement_percentage is None


def test_model_stats_split_jetlink_drives_over_both_models():
    from backend.app.analytics import build_model_stats
    split = Route(model_name="Mixed: Big + Small", small_model="Small", big_model="Big", distance=20.0,
                  engaged_miles=16.0, disengagement_count=10, engagement_source="events",
                  jetlink_miles_share=0.6, jetlink_engaged_share=0.75,
                  jetlink_disengagements=9, small_disengagements=1)
    plain = Route(model_name="Small", distance=12.0, engaged_miles=6.0, disengagement_count=1,
                  engagement_source="events")
    # JetLink was on but never drove.
    unused = Route(model_name="Small", small_model="Small", distance=0.0, engaged_miles=0.0, jetlink_miles_share=0.0,
                   jetlink_disengagements=0, small_disengagements=0, disengagement_count=0, engagement_source="events")
    small, big = build_model_stats([split, plain, unused])
    assert (small.name, small.drives, small.total_miles, small.disengagements) == ("Small", 3, 20.0, 2)
    assert (big.name, big.drives, big.total_miles, big.disengagements) == ("Big", 1, 12.0, 9)
    assert (big.engagement_percentage, big.disengagements_per_100_miles) == (100.0, 75.0)
    assert small.engagement_percentage == 50.0
