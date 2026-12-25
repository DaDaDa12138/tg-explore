"""FastAPI application factory: wiring, lifespan and SPA hosting."""
from __future__ import annotations

import logging
import mimetypes
import re
import secrets as pysecrets
from contextlib import asynccontextmanager

# The SPA catch-all hands static files to FileResponse, which guesses the type
# from the suffix. Python's table has no entry for .webmanifest, so the PWA
# manifest would be served as application/octet-stream and the browser would
# refuse to install the app.
mimetypes.add_type("application/manifest+json", ".webmanifest")

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import __version__
from app.api import (
    routes_accounts,
    routes_auth,
    routes_backfills,
    routes_debug,
    routes_destinations,
    routes_folders,
    routes_library,
    routes_routes,
    routes_runtime,
    routes_settings,
    routes_sources,
    routes_stats,
    routes_system,
    routes_traffic,
    ws,
)
from app.api.rss import admin as rss_admin
from app.api.rss import router as rss_router
from app.config import Settings, get_settings
from app.db.maintenance import reset_running_jobs
from app.db.session import Database
from app.library.cache import ChunkCache, MessageCache
from app.library.jobs import LibraryWorker
from app.library.read_diagnostics import ReadDiagnostics
from app.library.restore_preview import shutdown_preview_workers, start_preview_workers
from app.library.stream import LibraryStreamer
from app.library.webdav import WebDAVApp
from app.obs import logbuffer, logfile, logfilter
from app.obs import metrics as metrics_obs
from app.obs.events import EventBus
from app.rss import warm as rss_warm
from app.security.auth import AuthService
from app.security.boundary import BoundaryMiddleware
from app.security.crypto import SecretBox
from app.system.lock import InstanceLock
from app.telegram.login import LoginManager
from app.telegram.runtime import RuntimeManager
from app.utils import now

VERSION = __version__

# Everything the shell loads is same-origin: hashed bundles, the manifest, RSS
# media and thumbnails. 'unsafe-inline' stays in style-src only because React
# writes style attributes; script-src has no escape hatch.
log = logging.getLogger("tgcopy")


def configure_logging(level: int = logging.INFO, settings: Settings | None = None) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    # A dropped socket is a WARNING the client recovers from on its own; keeping
    # those out of the console makes the remaining warnings worth reading.
    for handler in logging.getLogger().handlers:
        logfilter.install(handler)
    # The diagnostics page reads this ring buffer instead of a database table.
    logbuffer.install()
    # The container is thrown away on every deploy; the file on /data is not.
    if settings is not None:
        logfile.install(settings.data_dir)
    # uvicorn.access keeps its own handler and does not propagate to root, so the
    # health check needs a filter on that logger rather than on the root handlers.
    logfilter.install_access()


LOOPBACK_ORIGIN = r"http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?"


def _cors_origin_regex(extra: str) -> str:
    """Loopback plus the operator's explicit origins.

    The browser talks to the API on the same origin in production; CORS exists for
    the Vite dev server and for a reverse-proxied admin host. A LAN-wide wildcard
    used to be allowed here, which quietly trusted every device on the network.
    """
    origins = [origin.strip().rstrip("/") for origin in extra.split(",") if origin.strip()]
    if not origins:
        return LOOPBACK_ORIGIN
    return "|".join([LOOPBACK_ORIGIN, *(re.escape(origin) for origin in origins)])


def _operation_id(route: APIRoute) -> str:
    """OpenAPI operation id that names every method, not just the first one.

    FastAPI derives the id from route.name + path + a single member of methods,
    which is a *set*: a route registered with methods=["GET", "HEAD"] therefore
    emitted the same id twice (app.openapi() warned "Duplicate Operation ID"), and
    the chosen method could even differ between processes. Code generators key off
    these ids, so the whole sorted method set goes into the suffix instead.
    """
    suffix = "_".join(sorted(method.lower() for method in route.methods))
    return re.sub(r"\W", "_", f"{route.name}{route.path_format}_{suffix}")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.ensure_dirs()
    secret = settings.resolve_secret()
    db = Database(settings.db_url)
    auth = AuthService(secret, settings.session_max_age)
    box = SecretBox(secret)
    bus = EventBus()
    login = LoginManager(
        settings.telegram_api_id,
        settings.telegram_api_hash,
        settings.telegram_device_model,
        settings.telegram_system_version,
    )
    runtimes = RuntimeManager(settings, db, box, bus)
    # Pictures must be captured while the message still exists, so the warmer runs as
    # part of the app rather than as a request handler: by the time a reader asks, the
    # channel may have deleted the post.
    warmer = rss_warm.Warmer(settings, db, runtimes)
    rss_warm.set_warmer(warmer)
    library_cache = ChunkCache(
        settings.library_cache_path,
        max_bytes=settings.library_cache_bytes,
        chunk_bytes=settings.library_cache_chunk,
        min_free_bytes=settings.library_cache_min_free_bytes,
        guard_reserve_bytes=settings.library_cache_guard_reserve_bytes,
        mode=settings.library_cache_mode,
        high_watermark_bytes=settings.library_cache_high_bytes,
        low_watermark_bytes=settings.library_cache_low_bytes or None,
        ttl_seconds=settings.library_cache_ttl_seconds,
        status_path=settings.library_cache_status_file,
    )
    # Publish the governance snapshot once at boot so the read-only storage
    # policy card can show mode/watermarks before the first cache write.  The
    # publisher task then refreshes it off the event loop on an idle heartbeat
    # (and when cache events set the wake flag), so a permission failure is
    # recorded in stats()/the payload instead of silently swallowed.
    library_cache.write_status()
    read_diagnostics = ReadDiagnostics()
    library_streamer = LibraryStreamer(
        db=db,
        runtimes=runtimes,
        cache=library_cache,
        messages=MessageCache(),
    )
    library_worker = LibraryWorker(
        settings=settings,
        db=db,
        runtimes=runtimes,
        streamer=library_streamer,
        cache=library_cache,
    )
    lock = InstanceLock(settings.instance_lock_path, enabled=not settings.allow_multi_instance)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings=settings)
        if not lock.acquire():
            owner = lock.owner or "another process"
            log.critical("data directory is already in use by %s", owner)
            raise RuntimeError(
                f"另一个实例正在使用 {settings.data_dir}（{owner}）。"
                "同一个数据目录只能跑一个实例，否则会重复发送并可能损坏 SQLite。"
            )
        app.state.started_at = now()
        start_preview_workers()
        await db.migrate()
        if settings.library_roots:
            # 0003 added libraries.root; rows created before that have an empty
            # value. Pin them to the first configured root so the UI and the
            # WebDAV write path do not have to guess.
            async with db.write() as session:
                await session.execute(
                    text("UPDATE libraries SET root = :root WHERE root IS NULL OR root = ''"),
                    {"root": str(settings.library_roots[0])},
                )
        await reset_running_jobs(db)
        await login.close_all()
        await runtimes.start_all()
        warmer.start()
        # The worker needs a connected client, so it starts after the runtimes and
        # stops before they do. Its jobs live in SQLite, not in the task.
        library_worker.start()
        library_cache.start_status_publisher()
        # Login flows must use the same proxy as the accounts, otherwise a network
        # that needs the proxy cannot log in at all.
        login.proxy = runtimes.proxy
        # Settings refuses to load a leaked api_id, so whatever is configured here
        # is the operator's own application.
        log.info("tg-copy %s ready on %s:%s (api_id %s)", VERSION, settings.host, settings.port, settings.telegram_api_id)
        try:
            yield
        finally:
            library_cache.stop_status_publisher()
            await library_worker.stop()
            await warmer.stop()
            await runtimes.stop_all()
            await login.close_all()
            shutdown_preview_workers()
            await db.close()
            lock.release()

    app = FastAPI(
        title=settings.app_name,
        version=VERSION,
        lifespan=lifespan,
        generate_unique_id_function=_operation_id,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.auth = auth
    app.state.box = box
    app.state.bus = bus
    app.state.login = login
    app.state.runtimes = runtimes
    app.state.warmer = warmer
    app.state.library_cache = library_cache
    app.state.library_streamer = library_streamer
    app.state.library_worker = library_worker
    app.state.version = VERSION

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=_cors_origin_regex(settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(BoundaryMiddleware, auth=auth, settings=settings)

    @app.get("/healthz", tags=["meta"])
    async def healthz():
        return {
            "ok": True,
            "version": VERSION,
            "public_api": settings.uses_public_api,
            "proxy": bool(runtimes.proxy),
            "accounts": len(runtimes.runtimes),
        }

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request):
        """Prometheus scrape target; invisible until a token is configured."""
        token = settings.metrics_token
        if not token:
            raise HTTPException(status_code=404, detail="not found")
        supplied = request.headers.get("authorization", "")
        if supplied.lower().startswith("bearer "):
            supplied = supplied[7:]
        supplied = supplied or request.query_params.get("token", "")
        if not pysecrets.compare_digest(supplied, token):
            raise HTTPException(status_code=403, detail="forbidden")
        body = await metrics_obs.render(db, runtimes)
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")

    app.include_router(routes_auth.router)
    app.include_router(routes_accounts.router)
    app.include_router(routes_folders.router)
    app.include_router(routes_sources.router)
    app.include_router(routes_destinations.router)
    app.include_router(routes_routes.router)
    app.include_router(routes_backfills.router)
    app.include_router(routes_stats.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_debug.router)
    app.include_router(routes_system.router)
    app.include_router(routes_traffic.router)
    app.include_router(routes_library.router)
    app.include_router(routes_runtime.router)
    # Registered before the SPA catch-all, which would otherwise answer /rss/*.
    app.include_router(rss_router)
    app.include_router(rss_admin)
    app.include_router(ws.router)
    app.state.read_diagnostics = read_diagnostics
    # The WebDAV endpoint is an ASGI app, not a FastAPI router: rclone speaks the
    # protocol directly and must not be wrapped in JSON validation.
    app.mount(
        "/dav",
        WebDAVApp(
            settings=settings,
            db=db,
            streamer=library_streamer,
            cache=library_cache,
            diagnostics=read_diagnostics,
        ),
        name="library-dav",
    )

    static_dir = settings.static_dir_resolved
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    # HEAD as well as GET: the reverse proxy in front of the app probes the root
    # with HEAD, and a GET-only catch-all answered 405 for every probe (it showed
    # up five times in the production log).
    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa(full_path: str):
        if full_path.startswith(("api/", "ws/")):
            return JSONResponse({"detail": "not found"}, status_code=404)
        # A scanner asking for /.git/config should not receive the SPA shell with
        # a 200: only real files and client-side routes fall through.
        if any(part.startswith(".") for part in full_path.split("/") if part):
            return JSONResponse({"detail": "not found"}, status_code=404)
        candidate = (static_dir / full_path).resolve()
        if full_path and candidate.is_file() and static_dir.resolve() in candidate.parents:
            return FileResponse(candidate)
        index = static_dir / "index.html"
        if index.is_file():
            return FileResponse(index)
        return JSONResponse(
            {
                "detail": "frontend bundle not found",
                "hint": "run 'pnpm build' inside frontend/ or use the Docker image",
                "docs": "/docs",
            },
            status_code=503,
        )

    return app


app = create_app()
