from sqlalchemy import Column, Integer, String, Float, DateTime, Text
from backend.app.database import Base
from backend.app.timeutil import utcnow_naive


class Route(Base):
    __tablename__ = "routes"

    id = Column(Integer, primary_key=True, index=True)
    route_name = Column(String, unique=True, index=True, nullable=False)
    dongle_id = Column(String, index=True, nullable=False)
    start_time = Column(DateTime, index=True, nullable=False)  # naive UTC
    end_time = Column(DateTime, nullable=False)                # naive UTC
    distance = Column(Float, default=0.0)        # miles
    duration = Column(Float, default=0.0)        # seconds

    # Engagement metrics (see backend/app/metrics.py). NULL means unknown.
    engaged_duration = Column(Float, nullable=True)       # s with openpilot enabled (incl. overriding)
    override_duration = Column(Float, nullable=True)      # s of that spent overriding
    engagement_percentage = Column(Float, nullable=True)  # engaged_duration / duration * 100
    engaged_miles = Column(Float, nullable=True)          # miles with openpilot enabled (incl. overriding)
    override_miles = Column(Float, nullable=True)         # miles of that spent overriding
    steering_duration = Column(Float, nullable=True)      # s with only sunnypilot's steering on; NULL if unknown
    steering_miles = Column(Float, nullable=True)         # miles of that
    disengaged_miles = Column(Float, nullable=True)       # miles driven with neither
    disengagement_count = Column(Integer, nullable=True)  # engaged -> disengaged transitions

    # Where the engagement numbers came from: events | partial | none | estimated
    engagement_source = Column(String, nullable=False, default="none")
    segment_count = Column(Integer, nullable=True)
    segments_measured = Column(Integer, nullable=True)
    longest_engaged_miles = Column(Float, nullable=True)  # longest stretch without disengaging
    trace = Column(Text, nullable=True)                   # JSON, see trace.py
    metrics_version = Column(Integer, nullable=True)      # metrics.METRICS_VERSION used

    # From the drive's log (see backend/app/drivelog.py).
    model_name = Column(String, nullable=True)      # driving model; NULL means unknown
    software = Column(String, nullable=True)        # branch and short commit
    jetlink_share = Column(Float, nullable=True)    # 0-1 driven by JetLink's big model; NULL with JetLink off
    # The two models of a JetLink drive, and how they split it. Shares are 0-1 of
    # the drive's (engaged) miles while JetLink's model was in charge; NULL if unknown.
    small_model = Column(String, nullable=True)
    big_model = Column(String, nullable=True)
    jetlink_miles_share = Column(Float, nullable=True)
    jetlink_engaged_share = Column(Float, nullable=True)
    jetlink_disengagements = Column(Integer, nullable=True)
    small_disengagements = Column(Integer, nullable=True)
    waiting_disengagements = Column(Integer, nullable=True)  # of small_*: JetLink was waiting to take over
    jetlink_trace = Column(Text, nullable=True)      # JSON, see drivelog.ModelUsage.trace
    model_checked = Column(Integer, nullable=True)  # sync.MODEL_VERSION once settled; else tried on the next sync

    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)


class AppConfig(Base):
    __tablename__ = "app_config"

    key = Column(String, primary_key=True, index=True)
    value = Column(String, nullable=True)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)
