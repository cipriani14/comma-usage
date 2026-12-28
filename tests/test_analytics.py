import pytest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import Route
from backend.app.analytics import build_timeline, get_analytics, range_start
from backend.app.timeutil import utcnow_naive


def drive(start, miles, engaged, takeovers, name="000|x", **more):
    return Route(route_name=name, dongle_id="000", start_time=start, end_time=start + timedelta(minutes=20),
                 distance=miles, duration=1200.0, engaged_miles=engaged, disengaged_miles=miles - engaged,
                 disengagement_count=takeovers, engagement_source="events", **more)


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
    assert summary.miles_per_disengagement == 30.5
    assert len(res.timeline) == 30 and res.timeline_unit == "day"
    assert sum(b.unknown_miles for b in res.timeline) == 30.0  # the estimate isn't passed off as measured
    assert sum(b.comma_miles for b in res.timeline) == 61.0
    assert sum(b.manual_miles for b in res.timeline) == 9.0


def test_records_cover_every_measured_drive(db_session):
    db_session.query(Route).filter(Route.engagement_source == "estimated").update({"distance": 900.0})
    old = datetime(2025, 1, 5, 12, 0)
    for i in range(2):
        db_session.add(drive(old + timedelta(hours=i), 40.0, 40.0, 0, name=f"000|old{i}", longest_engaged_miles=40.0))
    db_session.commit()
    records = {r.id: r for r in get_analytics(db_session, range_type="7d").summary.records}
    assert (records["clean_stretch"].value, records["longest_drive"].value) == (42.5, 50.0)
    assert (records["best_day"].value, records["best_day"].date) == (80.0, "2025-01-05")
    # The two old ones; the next drive had takeovers.
    assert records["clean_run"].value == 2 and records["clean_run"].route_name is None


def test_a_single_clean_drive_is_no_run(db_session):
    records = get_analytics(db_session, range_type="all").summary.records  # one drive without takeovers
    assert "clean_run" not in {r.id for r in records}


def test_previous_period_and_lifetime(db_session):
    db_session.add(drive(utcnow_naive() - timedelta(days=9), 10.0, 5.0, 2, name="000|before"))
    db_session.commit()
    summary = get_analytics(db_session, range_type="7d").summary
    assert (summary.previous.engagement_percentage, summary.previous.miles_per_disengagement) == (50.0, 2.5)
    assert summary.lifetime_engaged_miles == 66.0
    assert get_analytics(db_session, range_type="30d").summary.previous is None  # nothing to compare with
    assert get_analytics(db_session, range_type="all").summary.previous is None


def test_ranges_are_whole_local_days():
    tz = ZoneInfo("America/Denver")
    start = range_start("7d", tz).replace(tzinfo=timezone.utc).astimezone(tz)
    assert (start.hour, start.minute) == (0, 0)
    assert (datetime.now(tz).date() - start.date()).days == 6
    assert range_start("all", tz) is None


@pytest.mark.parametrize("days, unit, bars", [(6, "day", 7), (45, "day", 46), (70, "week", 11), (500, "month", 18)])
def test_timeline_has_every_period(days, unit, bars):
    last = date(2026, 6, 10)  # a Wednesday
    got_unit, got = build_timeline([], ZoneInfo("UTC"), last - timedelta(days=days), last)
    assert (got_unit, len(got)) == (unit, bars)
    assert len({b.start for b in got}) == bars
    if unit == "week":
        assert date.fromisoformat(got[0].start).weekday() == 0


def test_timeline_splits_jetlink_miles_by_local_day():
    r = drive(datetime(2026, 6, 2, 3, 0), 10.0, 8.0, 3, jetlink_engaged_share=0.75)  # June 1 in Denver
    _, bars = build_timeline([r], ZoneInfo("America/Denver"), date(2026, 5, 31), date(2026, 6, 2))
    assert [b.drives for b in bars] == [0, 1, 0]
    assert (bars[1].jetlink_miles, bars[1].comma_miles, bars[1].manual_miles, bars[1].disengagements) == (6.0, 2.0, 2.0, 3)


def test_timeline_keeps_steering_only_apart():
    r = drive(datetime(2026, 6, 2, 3, 0), 10.0, 5.0, 0)
    r.steering_miles, r.disengaged_miles = 3.0, 2.0
    _, [bar] = build_timeline([r], ZoneInfo("UTC"), date(2026, 6, 2), date(2026, 6, 2))
    assert (bar.comma_miles, bar.steering_miles, bar.manual_miles) == (5.0, 3.0, 2.0)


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
    assert res.timeline[0].start in ("2026-02-23", "2026-03-01")  # Sunday, or its week


def test_empty_range(db_session):
    db_session.query(Route).delete()
    db_session.commit()
    res = get_analytics(db_session, range_type="7d")
    assert res.summary.total_drives == 0
    assert res.summary.records == [] and res.summary.previous is None
    assert [b.drives for b in res.timeline] == [0] * 7
    assert get_analytics(db_session, range_type="all").timeline == []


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
