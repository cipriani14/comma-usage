import logging
import os

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base

logger = logging.getLogger("comma_db")

SQLALCHEMY_DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./comma_usage.db")
IS_SQLITE = SQLALCHEMY_DATABASE_URL.startswith("sqlite")

# SQLite needs check_same_thread=False for multi-thread FastAPI handlers, and a
# busy timeout so the scheduler and web requests don't trip over each other.
connect_args = {"check_same_thread": False, "timeout": 30} if IS_SQLITE else {}

engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args=connect_args)

if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        if ":memory:" not in SQLALCHEMY_DATABASE_URL:
            cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Columns added after the first release: (table, column, SQL type).
_MIGRATIONS = [
    ("routes", "disengagement_count", "INTEGER"),
    # Rows written by older versions hold speed-based guesses, not measurements.
    ("routes", "engagement_source", "VARCHAR NOT NULL DEFAULT 'estimated'"),
    ("routes", "segment_count", "INTEGER"),
    ("routes", "segments_measured", "INTEGER"),
    ("routes", "updated_at", "DATETIME"),
    ("routes", "metrics_version", "INTEGER"),
    ("routes", "longest_engaged_miles", "FLOAT"),
    ("routes", "model_name", "VARCHAR"),
    ("routes", "software", "VARCHAR"),
    ("routes", "model_checked", "INTEGER"),
    ("routes", "jetlink_share", "FLOAT"),
    ("routes", "small_model", "VARCHAR"),
    ("routes", "big_model", "VARCHAR"),
    ("routes", "jetlink_miles_share", "FLOAT"),
    ("routes", "jetlink_engaged_share", "FLOAT"),
    ("routes", "jetlink_disengagements", "INTEGER"),
    ("routes", "small_disengagements", "INTEGER"),
    ("routes", "waiting_disengagements", "INTEGER"),
    ("routes", "trace", "TEXT"),
    ("routes", "jetlink_trace", "TEXT"),
    ("routes", "steering_duration", "FLOAT"),
    ("routes", "steering_miles", "FLOAT"),
]


def init_db(bind=None):
    """Create tables and add any columns missing from an older database."""
    from backend.app import models  # noqa: F401  (registers the tables)
    bind = bind or engine
    Base.metadata.create_all(bind=bind)
    inspector = inspect(bind)
    with bind.begin() as conn:
        for table, column, ddl in _MIGRATIONS:
            existing = {c["name"] for c in inspector.get_columns(table)}
            if column not in existing:
                logger.info("Migrating database: adding %s.%s", table, column)
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
