"""Response headers and CORS: the browser-facing surface of a self-hosted app.

The API had exactly one security header (nosniff, only on RSS objects), and CORS
trusted every 192.168.x.x origin with credentials. Neither is needed to run the app,
and both are cheap to get right.
"""
from __future__ import annotations

from app.main import create_app
from fastapi.testclient import TestClient


def test_baseline_security_headers_are_present(client):
    response = client.get("/healthz")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    assert "camera=()" in response.headers["permissions-policy"]


def test_the_shell_carries_a_strict_csp(client):
    policy = client.get("/").headers["content-security-policy"]
    directives = {part.split()[0]: part for part in policy.split(";") if part.strip()}
    assert "'self'" in directives["script-src"]
    assert "'unsafe-inline'" not in directives["script-src"]
    assert directives["frame-ancestors"].endswith("'none'")
    assert "object-src 'none'" in policy


def test_swagger_ui_is_exempt_from_the_csp(client):
    """Swagger pulls its bundle from a CDN and injects inline script."""
    response = client.get("/docs")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_the_spa_shell_is_never_cached(client):
    response = client.get("/")
    assert "no-store" in response.headers["cache-control"]


def test_loopback_origins_are_allowed(client):
    response = client.get("/healthz", headers={"Origin": "http://localhost:5173"})
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_lan_and_foreign_origins_are_not_allowed(client):
    for origin in ("http://192.168.1.5:8080", "http://evil.example"):
        response = client.get("/healthz", headers={"Origin": origin})
        assert "access-control-allow-origin" not in response.headers, origin


def test_an_explicit_origin_can_be_allowed(settings):
    application = create_app(settings.model_copy(update={"allowed_origins": "https://admin.example.com"}))
    with TestClient(application) as test_client:
        allowed = test_client.get("/healthz", headers={"Origin": "https://admin.example.com"})
        other = test_client.get("/healthz", headers={"Origin": "https://other.example.com"})
    assert allowed.headers.get("access-control-allow-origin") == "https://admin.example.com"
    assert "access-control-allow-origin" not in other.headers


def test_head_on_the_shell_is_not_a_405(client):
    """The reverse proxy probes the root with HEAD; a GET-only catch-all 405s it."""
    response = client.head("/")
    # A clean checkout has no frontend/dist yet, so the shell route answers 503
    # with a build hint. What this test pins is the method: HEAD must reach the
    # SPA route instead of the GET-only catch-all's 405.
    # HEAD has no body, so a 503 cannot be told apart by its hint here; the
    # method is what matters (the GET-only catch-all answered 405).
    assert response.status_code in (200, 503)


def test_streaming_paths_are_not_wrapped_by_base_http_middleware(client):
    """BaseHTTPMiddleware re-emits bodies and breaks WebDAV 206 disconnects."""
    names = [middleware.cls.__name__ for middleware in client.app.user_middleware]
    assert "BoundaryMiddleware" in names
    assert "BaseHTTPMiddleware" not in names


def test_csrf_rejection_keeps_security_headers(client):
    client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    client.cookies.delete("tgc_csrf")
    response = client.post("/api/deliveries/retry", json={})
    assert response.status_code == 403
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "content-security-policy" in response.headers
    assert "tgc_csrf=" in response.headers["set-cookie"]


def test_csrf_is_checked_before_a_route_side_effect(client, admin):
    """A rejected request must not reach the handler at all."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    calls: list[str] = []

    async def probe(_request):
        calls.append("ran")
        return JSONResponse({"ok": True})

    client.app.router.routes.append(Route("/api/__csrf_probe", probe, methods=["POST"]))
    client.cookies.delete("tgc_csrf")
    rejected = client.post("/api/__csrf_probe")
    assert rejected.status_code == 403
    assert calls == []

    client.cookies.set("tgc_csrf", admin)
    accepted = client.post("/api/__csrf_probe", headers={"x-csrf-token": admin})
    assert accepted.status_code == 200
    assert calls == ["ran"]


def test_session_cookie_keeps_its_attributes(client):
    response = client.post(
        "/api/auth/setup", json={"username": "admin", "password": "supersecret123"}
    )
    assert response.status_code == 200
    cookies = response.headers.get_list("set-cookie")
    session = next(value for value in cookies if value.startswith("tgc_session="))
    assert "HttpOnly" in session
    assert "SameSite=lax" in session
    assert "Path=/" in session


def test_webdav_is_not_subject_to_csrf(client, admin):
    for authorization in ("Basic ZGF2OnRva2Vu", "Bearer token"):
        response = client.get("/dav/", headers={"Authorization": authorization})
        assert response.status_code == 405, response.text
        assert response.headers["x-content-type-options"] == "nosniff"


def test_error_responses_keep_the_security_headers(client):
    for path, expected in (("/api/does-not-exist", 404), ("/dav/", 405)):
        response = client.get(path)
        assert response.status_code == expected
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers.get_list("x-frame-options") == ["DENY"]


def test_health_reports_the_package_version(client):
    from app import __version__

    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["version"] == __version__
