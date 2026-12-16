from datetime import datetime, timezone


def utcnow_naive() -> datetime:
    """Current UTC time as a naive datetime (the storage format used in SQLite)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)
