"""
HTTP security layer for the dashboard.

- Optional HTTP Basic authentication, enabled by setting APP_PASSWORD.
- Cross-site request rejection for state-changing methods (CSRF defence).
- Security response headers, including a strict Content-Security-Policy.
"""
import base64
import binascii
import logging
import os
import secrets
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, Response

logger = logging.getLogger("comma_security")

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Paths reachable without authentication (container health checks).
PUBLIC_PATHS = {"/healthz"}

CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    # Inline style attributes are used throughout the template.
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def _auth_credentials():
    password = os.getenv("APP_PASSWORD", "")
    username = os.getenv("APP_USERNAME", "admin")
    return username, password


def auth_enabled() -> bool:
    return bool(_auth_credentials()[1])


def _check_basic_auth(header_value: str) -> bool:
    username, password = _auth_credentials()
    scheme, _, encoded = header_value.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    given_user, sep, given_pass = decoded.partition(":")
    if not sep:
        return False
    # Compare both fields in constant time; evaluate both to avoid short-circuit timing.
    user_ok = secrets.compare_digest(given_user.encode(), username.encode())
    pass_ok = secrets.compare_digest(given_pass.encode(), password.encode())
    return user_ok and pass_ok


def _is_cross_site(request: Request) -> bool:
    """True when a browser tells us the request came from another origin."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin")
    if origin:
        host = request.headers.get("host", "")
        if origin == "null" or urlsplit(origin).netloc != host:
            return True
    return False


def _with_headers(response: Response) -> Response:
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    # Always revalidate (cheap via ETag/Last-Modified), so an updated app is
    # never paired with stale cached scripts. API data is never cached.
    response.headers.setdefault("Cache-Control", "no-cache")
    return response


async def security_middleware(request: Request, call_next):
    path = request.url.path

    if path not in PUBLIC_PATHS and auth_enabled():
        if not _check_basic_auth(request.headers.get("authorization", "")):
            return _with_headers(Response(
                status_code=401,
                content="Authentication required",
                headers={"WWW-Authenticate": 'Basic realm="Comma Usage", charset="UTF-8"'},
            ))

    if request.method not in SAFE_METHODS and _is_cross_site(request):
        logger.warning("Rejected cross-site %s %s", request.method, path)
        return _with_headers(JSONResponse(
            status_code=403, content={"detail": "Cross-site request rejected"}
        ))

    response = await call_next(request)
    return _with_headers(response)
