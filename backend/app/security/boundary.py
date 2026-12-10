"""Pure-ASGI request boundary.

The application used four ``@app.middleware("http")`` handlers. Starlette's
``BaseHTTPMiddleware`` buffers and re-emits streaming responses, which breaks
WebDAV Range requests: when a client closes after a 206 response, uvicorn's
final Content-Length check raises inside the middleware task, after the
endpoint has already returned. Keeping these policies as plain ASGI
middleware means the response body is passed through untouched.
"""
from __future__ import annotations

import logging
from http.cookies import CookieError, SimpleCookie
from typing import Any

from starlette.responses import JSONResponse

from app.config import Settings
from app.security.auth import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, AuthService

log = logging.getLogger("tgcopy.http")


def _cookies(scope: dict[str, Any]) -> SimpleCookie[str]:
    jar: SimpleCookie[str] = SimpleCookie()
    header = ""
    for key, value in scope.get("headers", []):
        if key.lower() == b"cookie":
            header = value.decode("latin-1")
            break
    if not header:
        return jar
    try:
        jar.load(header)
    except CookieError:
        # A malformed Cookie header must not turn into a 500 on every request.
        log.warning("ignoring malformed Cookie header")
    return jar


def _cookie_header(name: str, value: str, auth: AuthService, settings: Settings) -> bytes:
    jar: SimpleCookie[str] = SimpleCookie()
    jar[name] = value
    morsel = jar[name]
    morsel["path"] = "/"
    morsel["max-age"] = str(auth.max_age)
    morsel["samesite"] = "lax"
    if settings.cookie_secure:
        morsel["secure"] = True
    return morsel.OutputString().encode("latin-1")


class BoundaryMiddleware:
    """CSRF, recovery cookie, security and cache headers without buffering."""

    def __init__(self, app: Any, auth: AuthService, settings: Settings) -> None:
        self.app = app
        self.auth = auth
        self.settings = settings

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        jar = _cookies(scope)
        session = jar.get(SESSION_COOKIE)
        csrf = jar.get(CSRF_COOKIE)
        needs_csrf = bool(session and not csrf)
        csp_exempt = path.startswith(("/docs", "/redoc", "/openapi.json"))
        if path.startswith("/assets/"):
            cache_mode = "asset"
        elif path.startswith(("/api/", "/ws/", "/healthz", "/rss/", "/dav/")):
            cache_mode = "none"
        else:
            cache_mode = "store"

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {key.lower() for key, _ in headers}

                def add(name: str, value: str) -> None:
                    if name.encode("latin-1").lower() not in existing:
                        headers.append((name.encode("latin-1"), value.encode("latin-1")))

                add("x-content-type-options", "nosniff")
                add("x-frame-options", "DENY")
                add("referrer-policy", "same-origin")
                add("permissions-policy", "camera=(), microphone=(), geolocation=()")
                if not csp_exempt:
                    add("content-security-policy", self._csp())
                if cache_mode == "asset":
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"public, max-age=31536000, immutable"))
                elif cache_mode == "store":
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"no-store, must-revalidate"))
                    add("pragma", "no-cache")
                if needs_csrf:
                    headers.append((b"set-cookie", _cookie_header(
                        CSRF_COOKIE, self.auth.new_csrf_token(), self.auth, self.settings
                    )))
                message = {**message, "headers": headers}
            await send(message)

        if method not in {"GET", "HEAD", "OPTIONS"} and path.startswith("/api/"):
            header = ""
            for key, value in scope.get("headers", []):
                if key.lower() == CSRF_HEADER.encode("latin-1").lower():
                    header = value.decode("latin-1")
                    break
            if session and not self.auth.csrf_ok(csrf.value if csrf else None, header or None):
                await JSONResponse(
                    {"detail": "csrf token missing or invalid"}, status_code=403
                )(scope, receive, send_with_headers)
                return

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _csp() -> str:
        return (
            "default-src 'self'; "
            "base-uri 'self'; "
            "object-src 'none'; "
            "frame-ancestors 'none'; "
            "form-action 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "font-src 'self' data:; "
            "connect-src 'self' ws: wss:; "
            "worker-src 'self'; "
            "manifest-src 'self'"
        )
