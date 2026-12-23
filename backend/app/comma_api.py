"""
Minimal Comma Connect API client.

Endpoints are the ones used by comma's own web app (github.com/commaai/connect):
  GET v1/me/devices/                                 -> devices on the account
  GET v1.1/devices/{dongle}/stats                    -> lifetime / weekly totals
  GET v1/devices/{dongle}/routes_segments?start&end&limit
                                                     -> routes in a time window (ms);
                                                        only lists about the last 3 days
  GET v1/route/{dongle|name}/                        -> one route by name, any age
  GET v1/route/{dongle|name}/files                   -> signed links to a route's logs
  POST athena.comma.ai/{dongle} listDataDirectory    -> files on the device (online only)
  {route.url}/{segment}/events.json                  -> openpilot state changes
  {route.url}/{segment}/coords.json                  -> per-second GPS samples
"""
import base64
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit

import httpx

from backend.app.schemas import is_valid_dongle_id

logger = logging.getLogger("comma_api")

API_BASE = "https://api.commadotai.com"
ATHENA_BASE = "https://athena.comma.ai"
# Never more than this many routes per window; bigger windows are split.
ROUTES_PAGE_LIMIT = 100
MIN_WINDOW_MS = 60 * 60 * 1000  # 1 hour


class CommaAuthError(Exception):
    """The token was rejected (expired, revoked, or no access to the device)."""


class CommaAPIError(Exception):
    """Any other failure talking to the Comma API."""


def jwt_expiry(token: Optional[str]) -> Optional[datetime]:
    """Read the `exp` claim of a JWT without verifying it (display only)."""
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        exp = claims.get("exp")
        if isinstance(exp, (int, float)):
            return datetime.fromtimestamp(exp, tz=timezone.utc)
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def _device(dongle_id: str) -> str:
    if not is_valid_dongle_id(dongle_id):
        raise ValueError("Invalid dongle ID")
    return quote(dongle_id, safe="")


class CommaClient:
    def __init__(self, token: str, timeout: float = 20.0, retries: int = 3):
        self._retries = retries
        # API requests carry the token...
        self._api = httpx.Client(
            base_url=API_BASE,
            timeout=timeout,
            headers={"Authorization": f"JWT {token}"},
        )
        # ...route data files do not: they live on comma's blob storage.
        self._files = httpx.Client(timeout=timeout)

    def close(self):
        self._api.close()
        self._files.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- low level -----------------------------------------------------------

    def _request(self, client: httpx.Client, url: str, params=None) -> httpx.Response:
        delay = 1.0
        for attempt in range(self._retries + 1):
            try:
                resp = client.get(url, params=params)
            except httpx.TransportError as e:
                if attempt == self._retries:
                    raise CommaAPIError(f"Network error contacting Comma ({type(e).__name__})") from e
            else:
                if resp.status_code not in (429, 500, 502, 503, 504) or attempt == self._retries:
                    return resp
            time.sleep(delay)
            delay *= 2
        raise CommaAPIError("Comma API request failed")  # pragma: no cover

    def _api_get(self, path: str, params=None) -> Any:
        resp = self._request(self._api, path, params)
        if resp.status_code in (401, 403):
            raise CommaAuthError(f"Comma API rejected the token (HTTP {resp.status_code})")
        if resp.status_code != 200:
            raise CommaAPIError(f"Comma API returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise CommaAPIError("Comma API returned invalid JSON") from e

    # -- endpoints -----------------------------------------------------------

    def devices(self) -> List[Dict[str, Any]]:
        data = self._api_get("/v1/me/devices/")
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    def device_stats(self, dongle_id: str) -> Optional[Dict[str, Any]]:
        try:
            data = self._api_get(f"/v1.1/devices/{_device(dongle_id)}/stats")
        except CommaAPIError:
            return None
        return data if isinstance(data, dict) else None

    def routes_segments(self, dongle_id: str, start_ms: int, end_ms: int,
                        limit: int = ROUTES_PAGE_LIMIT) -> List[Dict[str, Any]]:
        data = self._api_get(
            f"/v1/devices/{_device(dongle_id)}/routes_segments",
            params={"start": int(start_ms), "end": int(end_ms), "limit": int(limit)},
        )
        if not isinstance(data, list):
            raise CommaAPIError("Unexpected routes response from Comma API")
        return [r for r in data if isinstance(r, dict)]

    def routes_between(self, dongle_id: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
        """All routes in [start_ms, end_ms], splitting windows that hit the page limit."""
        found: Dict[str, Dict[str, Any]] = {}
        stack = [(int(start_ms), int(end_ms))]
        while stack:
            lo, hi = stack.pop()
            batch = self.routes_segments(dongle_id, lo, hi)
            if len(batch) >= ROUTES_PAGE_LIMIT and hi - lo > MIN_WINDOW_MS:
                mid = (lo + hi) // 2
                stack.extend([(lo, mid), (mid + 1, hi)])
                continue
            for r in batch:
                name = r.get("fullname")
                if isinstance(name, str):
                    found[name] = r
        return list(found.values())

    def route_info(self, fullname: str) -> Optional[Dict[str, Any]]:
        """Metadata for one route by name. None if comma doesn't have it."""
        dongle, sep, _ = fullname.partition("|")
        if not sep or not is_valid_dongle_id(dongle):
            raise ValueError("Invalid route name")
        resp = self._request(self._api, f"/v1/route/{quote(fullname, safe='')}/")
        if resp.status_code in (401, 403):
            raise CommaAuthError(f"Comma API rejected the token (HTTP {resp.status_code})")
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("fullname") == fullname else None

    def route_log_urls(self, fullname: str) -> List[str]:
        """
        Signed links to a route's uploaded qlogs, in segment order. Empty if
        comma has none; raises CommaAPIError if it could not be asked this time.
        """
        dongle, sep, _ = fullname.partition("|")
        if not sep or not is_valid_dongle_id(dongle):
            raise ValueError("Invalid route name")
        resp = self._request(self._api, f"/v1/route/{quote(fullname, safe='')}/files")
        if resp.status_code == 404:
            return []
        if resp.status_code != 200:
            raise CommaAPIError(f"Comma API returned HTTP {resp.status_code}")
        try:
            qlogs = resp.json().get("qlogs")
        except (ValueError, AttributeError) as e:
            raise CommaAPIError("Unexpected files response from Comma API") from e
        return [u for u in qlogs if isinstance(u, str) and urlsplit(u).scheme == "https"] \
            if isinstance(qlogs, list) else []

    def log_file(self, url: str) -> Optional[bytes]:
        """A compressed log, fetched without the token. None if it does not exist."""
        resp = self._request(self._files, url)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CommaAPIError(f"Comma's log storage returned HTTP {resp.status_code}")
        return resp.content

    def public_text(self, url: str) -> Optional[str]:
        """A public text file, fetched without the token. None if it does not exist."""
        resp = self._request(self._files, url)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise CommaAPIError(f"HTTP {resp.status_code} from {urlsplit(url).netloc}")
        return resp.text

    def device_route_names(self, dongle_id: str) -> Optional[List[str]]:
        """
        Full names of the routes still stored on the device, via athena.
        Returns None when the device is offline (the usual case with the car off).
        """
        try:
            resp = self._api.post(
                f"{ATHENA_BASE}/{_device(dongle_id)}",
                json={"method": "listDataDirectory", "params": {"prefix": ""},
                      "jsonrpc": "2.0", "id": 0},
                timeout=30.0,
            )
        except httpx.TransportError:
            return None
        if resp.status_code in (401, 403):
            raise CommaAuthError(f"Comma API rejected the token (HTTP {resp.status_code})")
        try:
            files = resp.json().get("result") if resp.status_code == 200 else None
        except (ValueError, AttributeError):
            return None
        if not isinstance(files, list):
            return None
        names = set()
        for path in files:
            # e.g. "0000010a--a51155e496--3/qlog.zst" -> route "0000010a--a51155e496"
            if not isinstance(path, str) or "/" not in path:
                continue
            segment_dir = path.split("/", 1)[0]
            route, sep, seg = segment_dir.rpartition("--")
            if sep and seg.isdigit() and route and "|" not in route:
                names.add(f"{dongle_id}|{route}")
        return sorted(names)

    def route_file(self, route_url: str, segment: int, name: str) -> Optional[list]:
        """Fetch a per-segment JSON file. Returns None if it is not available."""
        parts = urlsplit(route_url or "")
        if parts.scheme != "https" or not parts.netloc:
            return None
        try:
            resp = self._request(self._files, f"{route_url.rstrip('/')}/{int(segment)}/{name}")
        except CommaAPIError:
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, list) else None
