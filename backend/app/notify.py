"""
Optional push notifications for problems that need attention (token about to
expire, sync failing). Configure NOTIFY_URL with one of:
  - an ntfy topic URL, e.g. https://ntfy.sh/my-secret-topic (plain-text body)
  - a Discord webhook URL (https://discord.com/api/webhooks/...)
  - a Slack incoming webhook URL (https://hooks.slack.com/...)
  - any other URL: receives a JSON body {"title": ..., "message": ...}
Each distinct alert is sent at most once per day.
"""
import logging
import os
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from backend.app.comma_api import jwt_expiry

logger = logging.getLogger("comma_notify")

TITLE = "Comma Usage"
TOKEN_WARNING_DAYS = int(os.getenv("NOTIFY_TOKEN_DAYS", "14"))
# comma only lists ~3 days of drives: alert well before anything is missed.
STALE_SYNC_HOURS = int(os.getenv("NOTIFY_STALE_HOURS", "36"))


def _url() -> Optional[str]:
    url = os.getenv("NOTIFY_URL", "").strip()
    return url if urlsplit(url).scheme in ("http", "https") else None


def send(message: str) -> bool:
    url = _url()
    if not url:
        return False
    host = urlsplit(url).netloc.lower()
    try:
        if host.endswith("discord.com") or host.endswith("discordapp.com"):
            resp = httpx.post(url, json={"content": f"**{TITLE}**: {message}"}, timeout=10)
        elif host == "hooks.slack.com":
            resp = httpx.post(url, json={"text": f"*{TITLE}*: {message}"}, timeout=10)
        elif "ntfy" in host:
            resp = httpx.post(url, content=message.encode(), headers={"Title": TITLE}, timeout=10)
        else:
            resp = httpx.post(url, json={"title": TITLE, "message": message}, timeout=10)
        if resp.status_code >= 400:
            logger.warning("Notification failed: HTTP %s", resp.status_code)
            return False
        return True
    except httpx.HTTPError as e:
        logger.warning("Notification failed: %s", type(e).__name__)
        return False


def _once_per_day(db: Session, key: str, message: str) -> None:
    from backend.app.sync import get_config_val, set_config_val
    today = datetime.now(timezone.utc).date().isoformat()
    stamp = f"{today}|{key}"
    if get_config_val(db, "last_notification") == stamp:
        return
    if send(message):
        set_config_val(db, "last_notification", stamp)


def check_and_notify(db: Session) -> None:
    """Send an alert if the token is expiring or the last sync failed."""
    if not _url():
        return
    from backend.app.sync import get_config_val

    token = get_config_val(db, "comma_jwt")
    expiry = jwt_expiry(token)
    if expiry:
        days = (expiry - datetime.now(timezone.utc)).days
        if days < 0:
            _once_per_day(db, "token-expired",
                          f"Your comma token expired on {expiry:%Y-%m-%d}. Drives are not being synced: "
                          "create a new token at jwt.comma.ai and save it in Settings.")
            return
        if days <= TOKEN_WARNING_DAYS:
            _once_per_day(db, "token-expiring",
                          f"Your comma token expires in {days} day{'s' if days != 1 else ''} "
                          f"({expiry:%Y-%m-%d}). Create a new one at jwt.comma.ai to avoid a gap.")
            return

    if get_config_val(db, "last_sync_status") == "error":
        last_ok = get_config_val(db, "last_synced_at")
        try:
            hours = (datetime.now(timezone.utc).replace(tzinfo=None)
                     - datetime.fromisoformat(last_ok)).total_seconds() / 3600 if last_ok else None
        except ValueError:
            hours = None
        if hours is None or hours >= STALE_SYNC_HOURS:
            since = f" for {int(hours)} hours" if hours is not None else ""
            _once_per_day(db, "sync-stale",
                          f"No successful drive sync{since}. comma only lists the last ~3 days of "
                          f"drives, so fix this soon: {get_config_val(db, 'last_sync_message') or 'unknown error'}")
