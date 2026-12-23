"""A small, read-only WebDAV endpoint for media libraries.

This is the protocol rclone (and therefore OpenList and Jellyfin) speaks. It is
intentionally not a general-purpose WebDAV server: there is no write path, no
locking and no quota. A library is mounted read-only because the authoritative
copy is the local folder plus the Telegram parts, not the mount.

Path layout:

- `/dav/` lists every enabled library as a collection (the aggregate mount);
- `/dav/{library_id}/...` is the stable per-library URL;
- `/dav/{folder_name}/...` is the human-readable alias used by the aggregate
  mount. Renaming a library changes the alias, never the numeric id.

The aggregate root needs the global token stored in ``app_settings``; a library
path accepts either that token or the library's own token. Tokens are hashed at
rest and compared in constant time.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import inspect
import logging
import mimetypes
import os
import re
import shutil
import uuid
from contextlib import aclosing
from datetime import timezone
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from sqlalchemy import delete, func, or_, select
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from telethon.tl import types

from app.db.models import (
    LIB_FILE_DONE,
    LIB_FILE_VERIFYING,
    LIB_JOB_QUEUED,
    AppSetting,
    Library,
    LibraryCleanup,
    LibraryDir,
    LibraryFile,
    LibraryJob,
    LibraryPart,
)
from app.library import scanner
from app.library.cache import ChunkCache, MissingPart
from app.library.read_diagnostics import ReadDiagnostics, classify_read_error
from app.library.runtime import library_runtime
from app.library.stream import LibraryStreamer, _segments, load_parts
from app.utils import now

log = logging.getLogger(__name__)


class WriteError(RuntimeError):
    """A write that cannot be completed without corrupting the index."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


READ_METHODS = "OPTIONS, PROPFIND, GET, HEAD"
WRITE_METHODS = "OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL, MOVE, PROPPATCH, LOCK, UNLOCK"
READY_STATUSES = (LIB_FILE_DONE, LIB_FILE_VERIFYING)


def _diagnostic_account_id(library) -> int:
    return int(getattr(library, "account_id", 0) or 0)
WRITE_CONTENT_METHODS = {"PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK"}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
# Small ranges are sent as one ASGI body frame.  Starlette's streaming
# response on ASGI 2.3 uses a task group that can cancel the body after the
# final chunk but before the empty terminal frame, which uvicorn reports as
# "ASGI callable returned without completing response".  A single frame has
# no separate terminal send and is safe for the image probes that trigger it.
BUFFERED_BODY_BYTES = 8 * 1024 * 1024
GLOBAL_TOKEN_KEY = "library_dav_global"

def folder_name(name: str, library_id: int) -> str:
    """Stable, path-safe folder name for the aggregate mount.

    Library names are unique in SQLite, so the common case is the name itself.
    Characters that cannot appear in a WebDAV path segment are replaced; an
    empty or dot-only result falls back to the numeric id.
    """
    safe = (name or "").strip()
    safe = "".join("-" if ch in "/\\" or ord(ch) < 32 else ch for ch in safe)
    safe = safe.strip(" .")
    if not safe or safe in {".", ".."}:
        safe = f"library-{library_id}"
    # Keep numeric names distinguishable from the stable /dav/{id} URL.
    if safe.isdigit():
        safe = f"{safe}-{library_id}"
    return safe[:120]


def library_folders(rows) -> dict[str, object]:
    """Map display folder -> library, de-duplicating sanitized collisions."""
    used: set[str] = set()
    out: dict[str, object] = {}
    for row in rows:
        base = folder_name(row.name, row.id)
        name = base
        if name in used:
            name = f"{base}-{row.id}"
        while name in used:
            name = f"{name}-{row.id}"
        used.add(name)
        out[name] = row
    return out



def _xml(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _http_date(epoch: float) -> str:
    return formatdate(epoch, usegmt=True)


def _etag(file_row: LibraryFile) -> str:
    digest = (file_row.sha256 or f"file{file_row.id}")[:16]
    return f'"{digest}-{file_row.size}"'


class _ObservedSend:
    """Record ASGI acceptance, not reader production, for one response."""

    def __init__(self, send, observation) -> None:
        self._send = send
        self.observation = observation
        self.headers_sent = False
        self.completed = False
        self.send_failed = False
        self.error: BaseException | None = None
        self.accepted_bytes = 0

    async def __call__(self, message) -> None:
        try:
            await self._send(message)
        except BaseException as exc:
            self.send_failed = True
            self.error = exc
            raise
        kind = message.get("type")
        if kind == "http.response.start":
            self.headers_sent = True
            self.observation.mark_headers_sent()
        elif kind == "http.response.body":
            body = message.get("body", b"") or b""
            if body:
                self.accepted_bytes += len(body)
                self.observation.note_asgi_accepted(len(body))
                self.observation.mark_server_first_body()
            if not message.get("more_body", False):
                self.completed = True


def _identity_lock_status(exc: BaseException) -> int:
    code = classify_read_error(exc)
    return (
        503
        if code in {"rate_limited", "account_unavailable", "upstream_timeout", "cache_unavailable"}
        else 500
    )


class WebDAVApp:
    def __init__(
        self,
        *,
        settings,
        db,
        streamer: LibraryStreamer,
        cache: ChunkCache,
        diagnostics: ReadDiagnostics | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.streamer = streamer
        self.cache = cache
        self.diagnostics = diagnostics or ReadDiagnostics()
        self._stream_slots = asyncio.Semaphore(
            max(1, int(getattr(settings, "library_stream_concurrency", 2) or 1))
        )
        self._buffer_slots = asyncio.Semaphore(
            max(1, int(getattr(settings, "library_stream_buffer_concurrency", 4) or 1))
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        request_id = uuid.uuid4().hex[:12]
        scope["tgcopy.request_id"] = request_id
        raw_send = send

        async def send(message) -> None:
            # One id per request ties the access log, the uvicorn short-body
            # exception and the client's report together without guessing which
            # of the concurrent range reads failed.
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-tgcopy-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await raw_send(message)

        method = scope.get("method", "GET").upper()
        path = unquote(scope.get("path", "/"))
        segments = [part for part in path.split("/") if part]
        # Mounted at /dav, but some ASGI servers keep the mount prefix in
        # scope["path"]; accept both shapes so the handler is unambiguous.
        if segments and segments[0] == "dav":
            segments.pop(0)
        if not segments:
            if method == "OPTIONS":
                await self._options(send, allow=READ_METHODS)
                return
            if method != "PROPFIND":
                await self._plain(send, 405, "the aggregate mount only lists libraries", extra={"allow": READ_METHODS})
                return
            if not await self._authorised_global(scope):
                await self._plain(
                    send,
                    401,
                    "authentication required",
                    extra={"www-authenticate": 'Basic realm="tg-copy libraries"'},
                )
                return
            await self._propfind_root(scope, send)
            return
        ref = segments[0]
        library = await self._library_by_ref(ref)
        if library is None:
            await self._plain(send, 404, "library not found")
            return
        if not library.dav_enabled or not library.enabled:
            await self._plain(send, 403, "webdav is disabled for this library")
            return
        if not await self._authorised(scope, library):
            await self._plain(
                send,
                401,
                "authentication required",
                extra={"www-authenticate": 'Basic realm="tg-copy library"'},
            )
            return
        rel = "/".join(segments[1:])
        base = ref if not ref.isdigit() else str(library.id)
        writable = self._can_write(library)
        allow = WRITE_METHODS if writable else READ_METHODS
        if method == "OPTIONS":
            await self._options(send, allow=allow)
        elif method == "PROPFIND":
            await self._propfind(scope, send, library, rel, base=base)
        elif method in {"GET", "HEAD"}:
            await self._get(scope, receive, send, library, rel, head=method == "HEAD")
        elif method in WRITE_CONTENT_METHODS:
            if not writable:
                await self._plain(
                    send,
                    403,
                    "this library is read-only; set writable=true and LIBRARY_WRITE_ENABLED=true",
                    extra={"allow": READ_METHODS},
                )
                return
            try:
                if method == "PUT":
                    await self._put(scope, receive, send, library, rel)
                elif method == "DELETE":
                    await self._delete(send, library, rel)
                elif method == "MKCOL":
                    await self._mkcol(send, library, rel)
                elif method == "MOVE":
                    await self._move(scope, send, library, rel)
                elif method == "COPY":
                    await self._plain(send, 501, "COPY is not implemented; download and upload instead")
                elif method == "PROPPATCH":
                    await self._plain(send, 200, "")
                elif method == "LOCK":
                    await self._lock(send)
                elif method == "UNLOCK":
                    await self._plain(send, 204, "")
            except WriteError as exc:
                await self._plain(send, exc.status, exc.message)
            except scanner.PathError as exc:
                await self._plain(send, 400, str(exc))
            except PermissionError as exc:
                await self._plain(send, 403, str(exc))
            except FileNotFoundError as exc:
                await self._plain(send, 404, str(exc))
            except IsADirectoryError as exc:
                await self._plain(send, 409, str(exc))
            except OSError as exc:
                log.warning("library webdav write failed: %s", exc)
                await self._plain(send, 507, "host storage rejected the write")
        else:
            await self._plain(send, 405, "method not allowed", extra={"allow": allow})

    async def _library(self, library_id: int) -> Library | None:
        async with self.db.read() as session:
            return await session.get(Library, library_id)

    async def _libraries(self) -> list[Library]:
        async with self.db.read() as session:
            rows = await session.execute(
                select(Library)
                .where(Library.enabled.is_(True), Library.dav_enabled.is_(True))
                .order_by(Library.name)
            )
            return list(rows.scalars().all())

    async def _library_by_ref(self, ref: str) -> Library | None:
        try:
            return await self._library(int(ref))
        except ValueError:
            pass
        for name, row in library_folders(await self._libraries()).items():
            if name == ref:
                return row  # type: ignore[return-value]
        return None

    async def _global_token(self) -> dict:
        async with self.db.read() as session:
            row = await session.get(AppSetting, GLOBAL_TOKEN_KEY)
            return dict(row.value or {}) if row is not None else {}

    def _token(self, scope: Scope) -> str | None:
        header = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                header = value.decode("latin-1")
                break
        if not header:
            return None
        if header.lower().startswith("basic "):
            try:
                raw = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return None
            user, sep, password = raw.partition(":")
            if not sep or user != self.settings.library_dav_username:
                return None
            return password
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return None

    async def _authorised_global(self, scope: Scope) -> bool:
        token = self._token(scope)
        if not token:
            return False
        setting = await self._global_token()
        expected = str(setting.get("hash") or "")
        if not expected:
            return False
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, expected)

    async def _authorised(self, scope: Scope, library: Library) -> bool:
        token = self._token(scope)
        if not token:
            return False
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        setting = await self._global_token()
        expected = str(setting.get("hash") or "")
        if expected and hmac.compare_digest(digest, expected):
            return True
        return bool(library.dav_token_hash) and hmac.compare_digest(
            digest, library.dav_token_hash
        )

    def _can_write(self, library: Library) -> bool:
        return bool(
            self.settings.library_write_enabled
            and library.writable
            and library.enabled
            and library.dav_enabled
        )

    def _root(self, library: Library) -> Path:
        raw = (library.root or "").strip()
        if not raw:
            roots = getattr(self.settings, "library_roots", []) or []
            raw = str(roots[0]) if roots else ""
        if not raw:
            raise WriteError(503, "no host root is configured for this library")
        root = Path(raw).expanduser().resolve()
        if not root.is_dir():
            raise WriteError(503, f"library root does not exist: {root}")
        return root

    def _target(self, library: Library, rel: str) -> tuple[Path, str, Path]:
        safe = scanner.clean_rel(rel)
        if not safe:
            raise WriteError(409, "the library root is a collection, not a file")
        root = self._root(library)
        target = root / safe
        parent = target.parent.resolve()
        if not parent.is_relative_to(root):
            raise WriteError(403, "path escapes the library root")
        if target.is_symlink():
            raise WriteError(403, "symbolic links are not writable")
        return root, safe, target

    async def _indexed_parts(self, library: Library, row: LibraryFile) -> bool:
        async with self.db.read() as session:
            count = (
                await session.execute(
                    select(func.count()).select_from(LibraryPart).where(LibraryPart.file_id == row.id)
                )
            ).scalar_one()
        return bool(count)

    async def _file_row(self, library: Library, rel: str) -> LibraryFile | None:
        async with self.db.read() as session:
            return (
                await session.execute(
                    select(LibraryFile).where(
                        LibraryFile.library_id == library.id,
                        LibraryFile.rel_path == rel,
                        LibraryFile.deleted_at.is_(None),
                    )
                )
            ).scalars().first()

    async def _tombstone(self, library: Library, rel: str) -> LibraryFile | None:
        async with self.db.read() as session:
            return (
                await session.execute(
                    select(LibraryFile).where(
                        LibraryFile.library_id == library.id,
                        LibraryFile.rel_path == rel,
                        LibraryFile.deleted_at.is_not(None),
                    )
                )
            ).scalars().first()

    async def _dirs(self, library: Library, rel: str) -> list[str]:
        async with self.db.read() as session:
            rows = (
                await session.execute(
                    select(LibraryDir.rel_path).where(LibraryDir.library_id == library.id)
                )
            ).scalars().all()
        prefix = f"{rel}/" if rel else ""
        return [path for path in rows if not rel or path == rel or path.startswith(prefix)]

    def _peer(self, library: Library):
        channel_id = int(library.channel_id)
        access_hash = int(library.channel_access_hash or 0)
        if access_hash:
            return types.InputPeerChannel(channel_id, access_hash)
        return types.PeerChannel(channel_id)

    async def _purge_file(self, library: Library, row: LibraryFile) -> str:
        async with self.db.read() as session:
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart).where(LibraryPart.file_id == row.id)
                    )
                ).scalars().all()
            )
            messages = sorted({int(part.message_id) for part in parts if part.message_id})
            # AUD-022: a Telegram message id is only unique inside one peer.
            # A part with no peer, or with a peer that differs from the library
            # channel, has no safe deletion target; refuse instead of guessing.
            channels = {int(part.channel_id or 0) for part in parts if part.message_id}
            if channels - {int(library.channel_id or 0)}:
                raise WriteError(
                    409,
                    "file index has an unknown Telegram peer; refusing to delete",
                )
            shared: set[int] = set()
            if messages:
                # A message may be reachable from two index rows after a failed
                # migration or a manual fix. Deleting it for one row would turn
                # the other row into a dangling pointer, so shared ids stay.
                # Restrict the check to the same channel: the same numeric id in
                # another channel is a different message, not a shared reference.
                shared = set(
                    (
                        await session.execute(
                            select(LibraryPart.message_id)
                            .join(LibraryFile, LibraryPart.file_id == LibraryFile.id)
                            .join(Library, LibraryFile.library_id == Library.id)
                            .where(
                                LibraryPart.message_id.in_(messages),
                                LibraryPart.file_id != row.id,
                                LibraryPart.channel_id == int(library.channel_id or 0),
                                Library.channel_id == int(library.channel_id or 0),
                            )
                            .distinct()
                        )
                    ).scalars()
                )
        deletable = [message for message in messages if message not in shared]
        async with self.db.write() as session:
            cleanup = LibraryCleanup(
                library_id=library.id,
                file_id=row.id,
                account_id=library.account_id,
                channel_id=int(library.channel_id or 0),
                channel_access_hash=int(library.channel_access_hash or 0),
                message_ids=deletable,
                state="pending",
            )
            session.add(cleanup)
            # Logical delete happens in the same transaction as the intent: from
            # this commit on, GET/PROPFIND hide the path even if the first remote
            # batch later succeeds and the second one fails.
            current = await session.get(LibraryFile, row.id)
            if current is not None:
                current.deleted_at = now()
            await session.flush()
            cleanup_id = cleanup.id
        if deletable:
            runtime = library_runtime(self.streamer.runtimes, library.account_id)
            if runtime is None or runtime.client is None:
                await self._fail_cleanup(
                    cleanup_id, "the account is offline; cleanup stays pending"
                )
                log.warning(
                    "library webdav: DELETE %s hidden; Telegram cleanup waits for the account",
                    row.rel_path,
                )
                return "pending"
            failed: list[int] = []
            for start in range(0, len(deletable), 100):
                batch = deletable[start : start + 100]
                try:
                    await runtime.client.delete_messages(self._peer(library), batch)
                except Exception as exc:
                    log.warning(
                        "library: delete telegram parts for %s failed: %s",
                        row.rel_path,
                        exc,
                    )
                    failed.extend(batch)
            if failed:
                await self._fail_cleanup(
                    cleanup_id, f"could not delete {len(failed)} Telegram part(s)"
                )
                log.warning(
                    "library webdav: DELETE %s hidden; %s Telegram part(s) stay for retry",
                    row.rel_path,
                    len(failed),
                )
                return "pending"
        await self._close_cleanup(cleanup_id, row.id)
        return "deleted"

    async def _fail_cleanup(self, cleanup_id: int, message: str) -> None:
        async with self.db.write() as session:
            row = await session.get(LibraryCleanup, cleanup_id)
            if row is None:
                return
            row.state = "failed"
            row.attempts = int(row.attempts or 0) + 1
            row.last_error = message[:500]

    async def _close_cleanup(self, cleanup_id: int, file_id: int | None) -> None:
        async with self.db.write() as session:
            if file_id is not None:
                await session.execute(
                    delete(LibraryPart).where(LibraryPart.file_id == file_id)
                )
                current = await session.get(LibraryFile, file_id)
                if current is not None:
                    await session.delete(current)
            row = await session.get(LibraryCleanup, cleanup_id)
            if row is not None:
                row.state = "done"
                row.last_error = ""
                row.message_ids = []

    async def _delete_messages(self, library: Library, messages: list[int]) -> None:
        if not messages:
            return
        runtime = library_runtime(self.streamer.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            log.warning(
                "library: %s orphaned Telegram part(s) kept: the account is offline",
                len(messages),
            )
            return
        peer = self._peer(library)
        for start in range(0, len(messages), 100):
            batch = messages[start : start + 100]
            try:
                await runtime.client.delete_messages(peer, batch)
            except Exception as exc:
                log.warning(
                    "library: %s orphaned Telegram part(s) could not be deleted: %s",
                    len(batch),
                    exc,
                )

    async def _dir_rows(self, library: Library, rel: str) -> list[LibraryDir]:
        async with self.db.read() as session:
            return list(
                (
                    await session.execute(
                        select(LibraryDir).where(
                            LibraryDir.library_id == library.id,
                            or_(
                                LibraryDir.rel_path == rel,
                                LibraryDir.rel_path.startswith(f"{rel}/", autoescape=True),
                            ),
                        )
                    )
                ).scalars().all()
            )

    async def _purge_tree(self, library: Library, rel: str) -> None:
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile).where(
                            LibraryFile.library_id == library.id,
                            LibraryFile.deleted_at.is_(None),
                            or_(
                                LibraryFile.rel_path == rel,
                                LibraryFile.rel_path.startswith(f"{rel}/", autoescape=True),
                            ),
                        )
                    )
                ).scalars().all()
            )
        for row in rows:
            await self._purge_file(library, row)
        async with self.db.write() as session:
            dirs = list(
                (
                    await session.execute(
                        select(LibraryDir).where(
                            LibraryDir.library_id == library.id,
                            or_(
                                LibraryDir.rel_path == rel,
                                LibraryDir.rel_path.startswith(f"{rel}/", autoescape=True),
                            ),
                        )
                    )
                ).scalars().all()
            )
            for row in dirs:
                await session.delete(row)

    async def _enqueue_upload(self, library: Library, root: Path, rel: str) -> int:
        async with self.db.write() as session:
            job = LibraryJob(
                library_id=library.id,
                kind="upload",
                root=str(root),
                paths_json=[rel],
                options_json={
                    "source": "webdav",
                    "ephemeral": True,
                    "cleanup_policy": {
                        "delete_after_upload": True,
                        "verify_mode": str(getattr(library, "verify_mode", "") or ""),
                        "captured_at": int(now().timestamp()),
                    },
                },
                status=LIB_JOB_QUEUED,
                next_run_at=now(),
            )
            session.add(job)
            await session.flush()
            return int(job.id)

    async def _put(
        self, scope: Scope, receive: Receive, send: Send, library: Library, rel: str
    ) -> None:
        root, safe, target = self._target(library, rel)
        if target.exists() and target.is_dir():
            raise WriteError(409, "target is a collection")
        runtime = library_runtime(self.streamer.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise WriteError(503, "the account is offline; upload cannot be queued")
        existing = await self._file_row(library, safe)
        if existing is None and await self._tombstone(library, safe) is not None:
            raise WriteError(409, "this path is still being cleaned up; retry after the cleanup finishes")
        if existing is not None and await self._indexed_parts(library, existing):
            # AUD-018: enqueueing a replacement is not the same as the new bytes
            # being safe. Until there is a versioned swap, refuse the overwrite so
            # the only Telegram copy of the old version is never deleted.
            raise WriteError(
                409,
                "refusing to overwrite an indexed file; delete it first or upload under a new path",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.parent / f".{target.name}.{uuid.uuid4().hex}.upload"
        received = 0
        handle = await asyncio.to_thread(open, temp, "wb")
        try:
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    raise WriteError(400, "client disconnected during upload")
                chunk = message.get("body", b"") or b""
                if chunk:
                    await asyncio.to_thread(handle.write, chunk)
                    received += len(chunk)
                if not message.get("more_body", False):
                    break
        except Exception:
            await asyncio.to_thread(handle.close)
            await asyncio.to_thread(temp.unlink, True)
            raise
        await asyncio.to_thread(handle.close)
        expected = self._header(scope, "content-length")
        if expected:
            try:
                wanted = int(expected)
            except ValueError:
                wanted = -1
            if wanted >= 0 and wanted != received:
                await asyncio.to_thread(temp.unlink, True)
                raise WriteError(400, "content-length does not match the body")
        if received <= 0:
            await asyncio.to_thread(temp.unlink, True)
            raise WriteError(400, "empty files are not indexed")
        backup: Path | None = None
        if target.exists():
            backup = target.parent / f".{target.name}.{uuid.uuid4().hex}.old"
            try:
                await asyncio.to_thread(os.replace, target, backup)
            except OSError as exc:
                await asyncio.to_thread(temp.unlink, True)
                raise WriteError(409, f"could not stage the previous file: {exc}") from exc
        try:
            await asyncio.to_thread(os.replace, temp, target)
        except OSError as exc:
            if backup is not None:
                await asyncio.to_thread(os.replace, backup, target)
            await asyncio.to_thread(temp.unlink, True)
            raise WriteError(409, f"could not install the uploaded file: {exc}") from exc
        try:
            job_id = await self._enqueue_upload(library, root, safe)
        except Exception:
            if backup is not None:
                await asyncio.to_thread(os.replace, backup, target)
            else:
                await asyncio.to_thread(target.unlink, True)
            raise
        if existing is not None:
            try:
                await self._purge_file(library, existing)
            except WriteError as exc:
                log.warning(
                    "library webdav: PUT %s/%s queued as job %s but the old version was kept: %s",
                    library.id,
                    safe,
                    job_id,
                    exc,
                )
            else:
                if backup is not None:
                    await asyncio.to_thread(backup.unlink, True)
        elif backup is not None:
            log.warning(
                "library webdav: PUT %s/%s replaced an unindexed file; previous bytes kept at %s",
                library.id,
                safe,
                backup,
            )
        log.info("library webdav: PUT %s/%s (%s bytes) -> job %s", library.id, safe, received, job_id)
        headers = {"content-length": "0", "x-tgcopy-job": str(job_id)}
        await Response(b"", status_code=201, headers=headers)(
            {"type": "http"}, self._noop_receive, send
        )

    async def _mkcol(self, send: Send, library: Library, rel: str) -> None:
        if not rel:
            raise WriteError(405, "the library root already exists")
        root, safe, target = self._target(library, rel)
        if target.exists():
            raise WriteError(405 if target.is_dir() else 409, "target already exists")
        target.mkdir(parents=True, exist_ok=False)
        async with self.db.write() as session:
            parts = safe.split("/")
            for index in range(1, len(parts) + 1):
                path = "/".join(parts[:index])
                exists = (
                    await session.execute(
                        select(LibraryDir.id).where(
                            LibraryDir.library_id == library.id,
                            LibraryDir.rel_path == path,
                        )
                    )
                ).scalar_one_or_none()
                if exists is None:
                    session.add(LibraryDir(library_id=library.id, rel_path=path))
        await self._plain(send, 201, "")

    async def _delete(self, send: Send, library: Library, rel: str) -> None:
        if not rel:
            raise WriteError(405, "refusing to delete the library root")
        root, safe, target = self._target(library, rel)
        file_row = await self._file_row(library, safe)
        has_tree = bool(await self._dirs(library, safe))
        if file_row is None and not has_tree and not target.exists():
            raise WriteError(404, "path not found")
        if file_row is not None:
            await self._purge_file(library, file_row)
        if has_tree or (target.exists() and target.is_dir()):
            await self._purge_tree(library, safe)
        if target.is_symlink():
            await asyncio.to_thread(target.unlink)
        elif target.is_dir():
            await asyncio.to_thread(shutil.rmtree, target)
        elif target.exists():
            await asyncio.to_thread(target.unlink)
        await self._plain(send, 204, "")

    async def _move(self, scope: Scope, send: Send, library: Library, rel: str) -> None:
        if not rel:
            raise WriteError(405, "refusing to move the library root")
        destination = self._header(scope, "destination")
        if not destination:
            raise WriteError(400, "Destination header is required")
        parsed = urlparse(destination)
        path = unquote(parsed.path or "")
        segments = [part for part in path.split("/") if part]
        if segments and segments[0] == "dav":
            segments.pop(0)
        if not segments:
            raise WriteError(400, "invalid Destination path")
        if segments[0] not in {str(library.id), folder_name(library.name, library.id)}:
            raise WriteError(502, "cross-library moves are not supported")
        new_rel = "/".join(segments[1:])
        root, safe, source = self._target(library, rel)
        _, new_safe, target = self._target(library, new_rel)
        if safe == new_safe:
            await self._plain(send, 204, "")
            return
        # Validate the request before touching either side: a rejected MOVE
        # must never delete the destination or the source.
        if new_safe.startswith(f"{safe}/"):
            raise WriteError(409, "cannot move a collection into itself")
        source_is_dir = source.is_dir() or bool(await self._dirs(library, safe))
        if source_is_dir:
            if not source.exists() and not await self._dirs(library, safe):
                raise WriteError(404, "source not found")
        else:
            if not source.exists() and await self._file_row(library, safe) is None:
                raise WriteError(404, "source not found")
        overwrite = self._header(scope, "overwrite").strip().upper() or "T"
        dest_row = await self._file_row(library, new_safe)
        if dest_row is None and await self._tombstone(library, new_safe) is not None:
            raise WriteError(409, "the destination is still being cleaned up; retry after it finishes")
        if dest_row is not None and await self._indexed_parts(library, dest_row):
            # Same invariant as PUT: never delete an indexed destination before a
            # verified replacement exists.
            raise WriteError(
                409,
                "refusing to overwrite an indexed destination; move it away first",
            )
        dest_dirs = await self._dir_rows(library, new_safe)
        destination_exists = (
            target.exists() or dest_row is not None or bool(dest_dirs)
        )
        if destination_exists and overwrite == "F":
            raise WriteError(412, "destination exists and Overwrite is F")
        if source_is_dir and (target.exists() or dest_dirs):
            raise WriteError(409, "destination is an existing collection")
        if not source_is_dir and (target.is_dir() or dest_dirs):
            raise WriteError(409, "destination is an existing collection")
        backup: Path | None = None
        if target.exists():
            backup = target.parent / f".{target.name}.{uuid.uuid4().hex}.old"
            try:
                await asyncio.to_thread(os.replace, target, backup)
            except OSError as exc:
                raise WriteError(409, f"could not stage the destination: {exc}") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        messages: list[int] = []
        try:
            async with self.db.write() as session:
                # Detach the destination index now (its rel_path would collide
                # with the moved source), but keep its Telegram messages until
                # the transaction commits. A rollback restores the rows.
                if dest_row is not None:
                    parts = list(
                        (
                            await session.execute(
                                select(LibraryPart).where(LibraryPart.file_id == dest_row.id)
                            )
                        ).scalars().all()
                    )
                    messages = sorted(
                        {int(part.message_id) for part in parts if part.message_id}
                    )
                    if messages:
                        # _indexed_parts() should have rejected this already. If
                        # the row nevertheless has Telegram references, do not
                        # delete them through the MOVE path: shared-reference
                        # accounting belongs to _purge_file, not to a rename.
                        raise WriteError(
                            409,
                            "refusing to move over a destination with Telegram references",
                        )
                    await session.execute(
                        delete(LibraryPart).where(LibraryPart.file_id == dest_row.id)
                    )
                    await session.execute(
                        delete(LibraryFile).where(LibraryFile.id == dest_row.id)
                    )
                if dest_dirs:
                    await session.execute(
                        delete(LibraryDir).where(
                            LibraryDir.id.in_([row.id for row in dest_dirs])
                        )
                    )
                # Flush the deletes before the source rows take their rel_path:
                # SQLAlchemy otherwise emits the UPDATE first and hits the
                # (library_id, rel_path) unique constraint.
                await session.flush()
                rows = list(
                    (
                        await session.execute(
                            select(LibraryFile).where(
                                LibraryFile.library_id == library.id,
                                or_(
                                    LibraryFile.rel_path == safe,
                                    LibraryFile.rel_path.startswith(f"{safe}/", autoescape=True),
                                ),
                            )
                        )
                    ).scalars().all()
                )
                for row in rows:
                    row.rel_path = new_safe + row.rel_path[len(safe) :]
                    row.name = row.rel_path.rsplit("/", 1)[-1]
                dirs = list(
                    (
                        await session.execute(
                            select(LibraryDir).where(
                                LibraryDir.library_id == library.id,
                                or_(
                                    LibraryDir.rel_path == safe,
                                    LibraryDir.rel_path.startswith(f"{safe}/", autoescape=True),
                                ),
                            )
                        )
                    ).scalars().all()
                )
                for row in dirs:
                    row.rel_path = new_safe + row.rel_path[len(safe) :]
                # The parent-chain lookup below must see the renamed rows, otherwise
                # a directory move tries to insert its own destination a second time.
                await session.flush()
                # Keep the destination's parent chain visible even when it is empty.
                parts = new_safe.split("/")
                limit = len(parts) if source_is_dir else len(parts) - 1
                for index in range(1, limit + 1):
                    path = "/".join(parts[:index])
                    exists = (
                        await session.execute(
                            select(LibraryDir.id).where(
                                LibraryDir.library_id == library.id,
                                LibraryDir.rel_path == path,
                            )
                        )
                    ).scalar_one_or_none()
                    if exists is None:
                        session.add(LibraryDir(library_id=library.id, rel_path=path))
                try:
                    await session.flush()
                except Exception as exc:
                    raise WriteError(409, f"destination path conflicts: {exc}") from exc
                try:
                    if source_is_dir and source.exists():
                        await asyncio.to_thread(shutil.move, str(source), str(target))
                    elif not source_is_dir and source.exists():
                        await asyncio.to_thread(os.replace, source, target)
                except OSError as exc:
                    raise WriteError(409, f"could not move host path: {exc}") from exc
        except BaseException:
            if backup is not None:
                if not target.exists():
                    await asyncio.to_thread(os.replace, backup, target)
                else:
                    log.error(
                        "library webdav: MOVE %s -> %s failed after the host move; "
                        "previous destination bytes remain at %s",
                        safe,
                        new_safe,
                        backup,
                    )
            raise
        if backup is not None:
            await asyncio.to_thread(backup.unlink, True)
        await self._plain(send, 201, "")

    async def _lock(self, send: Send) -> None:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<d:prop xmlns:d="DAV:"><d:lockdiscovery><d:activelock>'
            '<d:locktype><d:write/></d:locktype><d:lockscope><d:exclusive/></d:lockscope>'
            '<d:depth>infinity</d:depth><d:timeout>Second-3600</d:timeout>'
            '</d:activelock></d:lockdiscovery></d:prop>'
        )
        payload = body.encode("utf-8")
        await Response(
            payload,
            status_code=200,
            headers={
                "content-type": "application/xml; charset=utf-8",
                "lock-token": "<opaquelocktoken:tgcopy>",
            },
        )({"type": "http"}, self._noop_receive, send)

    async def _options(self, send: Send, *, allow: str = READ_METHODS) -> None:
        await self._plain(
            send,
            200,
            "",
            extra={
                "dav": "1",
                "allow": allow,
                "ms-author-via": "DAV",
                "accept-ranges": "bytes",
            },
        )

    async def _plain(self, send: Send, status: int, text: str, *, extra: dict | None = None) -> None:
        body = text.encode("utf-8")
        headers = {"content-type": "text/plain; charset=utf-8", "content-length": str(len(body))}
        headers.update(extra or {})
        await Response(body, status_code=status, headers=headers)({"type": "http"}, self._noop_receive, send)

    async def _noop_receive(self):
        return {"type": "http.disconnect"}

    async def _files(self, library: Library, rel: str) -> list[LibraryFile]:
        prefix = f"{rel}/" if rel else ""
        async with self.db.read() as session:
            statement = select(LibraryFile).where(
                LibraryFile.library_id == library.id,
                LibraryFile.status.in_(READY_STATUSES),
                LibraryFile.deleted_at.is_(None),
            )
            if rel:
                statement = statement.where(
                    or_(
                        LibraryFile.rel_path == rel,
                        LibraryFile.rel_path.startswith(prefix, autoescape=True),
                    )
                )
            return list((await session.execute(statement.order_by(LibraryFile.rel_path))).scalars().all())

    async def _propfind(
        self, scope: Scope, send: Send, library: Library, rel: str, *, base: str
    ) -> None:
        depth = "1"
        for key, value in scope.get("headers", []):
            if key.lower() == b"depth":
                depth = value.decode("latin-1").strip().lower()
                break
        if depth == "infinity":
            await self._plain(send, 403, "Depth: infinity is not supported")
            return
        self.diagnostics.record_metadata(library.id, _diagnostic_account_id(library), "PROPFIND")
        rows = await self._files(library, rel)
        explicit_dirs = await self._dirs(library, rel)
        exact = next((row for row in rows if row.rel_path == rel), None)
        is_dir = exact is None
        if rel and exact is None and not rows and not explicit_dirs:
            await self._plain(send, 404, "path not found")
            return
        if not is_dir:
            entries = [(rel, exact)]
        else:
            children: dict[str, LibraryFile | None] = {}
            prefix = f"{rel}/" if rel else ""
            for path in explicit_dirs:
                if not path.startswith(prefix):
                    continue
                rest = path[len(prefix) :]
                if not rest:
                    continue
                name = rest.split("/", 1)[0]
                children.setdefault(prefix + name, None)
            for row in rows:
                if not row.rel_path.startswith(prefix):
                    continue
                rest = row.rel_path[len(prefix) :]
                if not rest:
                    continue
                name = rest.split("/", 1)[0]
                child = prefix + name
                if "/" in rest:
                    children.setdefault(child, None)
                else:
                    children[child] = row
            entries = [(rel, None)] if depth == "0" else [(rel, None)] + sorted(children.items())
        body = self._multistatus(library, entries, root=rel, base=base)
        payload = body.encode("utf-8")
        await Response(
            payload,
            status_code=207,
            headers={
                "content-type": "application/xml; charset=utf-8",
                "content-length": str(len(payload)),
                "dav": "1",
            },
        )({"type": "http"}, self._noop_receive, send)

    async def _propfind_root(self, scope: Scope, send: Send) -> None:
        depth = "1"
        for key, value in scope.get("headers", []):
            if key.lower() == b"depth":
                depth = value.decode("latin-1").strip().lower()
                break
        if depth == "infinity":
            await self._plain(send, 403, "Depth: infinity is not supported")
            return
        folders = library_folders(await self._libraries())
        entries: list[str] = [""]
        if depth != "0":
            entries.extend(sorted(folders))
        body = self._multistatus_root(entries)
        payload = body.encode("utf-8")
        await Response(
            payload,
            status_code=207,
            headers={
                "content-type": "application/xml; charset=utf-8",
                "content-length": str(len(payload)),
                "dav": "1",
            },
        )({"type": "http"}, self._noop_receive, send)

    def _multistatus_root(self, entries: list[str]) -> str:
        parts = ['<?xml version="1.0" encoding="utf-8"?>', '<d:multistatus xmlns:d="DAV:">']
        for name in entries:
            href = "/dav/"
            if name:
                href += quote(name, safe="") + "/"
            parts.append("<d:response>")
            parts.append(f"<d:href>{_xml(href)}</d:href>")
            parts.append("<d:propstat><d:prop>")
            parts.append(f"<d:displayname>{_xml(name or 'Media')}</d:displayname>")
            parts.append("<d:resourcetype><d:collection/></d:resourcetype>")
            parts.append("</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>")
            parts.append("</d:response>")
        parts.append("</d:multistatus>")
        return "".join(parts)

    def _multistatus(
        self,
        library: Library,
        entries: list[tuple[str, LibraryFile | None]],
        *,
        root: str,
        base: str,
    ) -> str:
        parts = ['<?xml version="1.0" encoding="utf-8"?>', '<d:multistatus xmlns:d="DAV:">']
        for rel, row in entries:
            is_dir = row is None
            href = f"/dav/{quote(base, safe='')}/"
            if rel:
                href += quote(rel, safe="/")
            if is_dir:
                href += "/" if not href.endswith("/") else ""
            display = library.name if not rel else rel.rsplit("/", 1)[-1]
            parts.append("<d:response>")
            parts.append(f"<d:href>{_xml(href)}</d:href>")
            parts.append("<d:propstat><d:prop>")
            parts.append(f"<d:displayname>{_xml(display)}</d:displayname>")
            if is_dir:
                parts.append("<d:resourcetype><d:collection/></d:resourcetype>")
            else:
                parts.append("<d:resourcetype/>")
                parts.append(f"<d:getcontentlength>{int(row.size)}</d:getcontentlength>")
                mime = row.mime or mimetypes.guess_type(row.name)[0] or "application/octet-stream"
                parts.append(f"<d:getcontenttype>{_xml(mime)}</d:getcontenttype>")
                stamp = row.uploaded_at or row.updated_at or row.created_at
                epoch = stamp.replace(tzinfo=timezone.utc).timestamp() if stamp else 0
                parts.append(f"<d:getlastmodified>{_http_date(epoch)}</d:getlastmodified>")
                parts.append(f"<d:getetag>{_xml(_etag(row))}</d:getetag>")
            parts.append("</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>")
            parts.append("</d:response>")
        parts.append("</d:multistatus>")
        return "".join(parts)

    def _iter_range_accepts_plan(self) -> bool:
        """Whether the active streamer consumes the immutable plan."""
        method = getattr(self.streamer, "iter_range", None)
        if method is None:
            return True
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return True
        return "plan" in parameters or any(
            item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values()
        )

    def _iter_range(self, library, file_row, start, length, observation, plan=None):
        """Pass observer/plan only to streamers that accept them.

        A few socket/legacy tests replace ``iter_range`` with a four-argument
        fake; keeping that shape working avoids changing the read contract.
        """
        method = self.streamer.iter_range
        try:
            parameters = inspect.signature(method).parameters
            has_kwargs = any(
                item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            )
            accepts_observer = has_kwargs or "observer" in parameters
            accepts_plan = has_kwargs or "plan" in parameters
        except (TypeError, ValueError):
            accepts_observer = True
            accepts_plan = True
        kwargs = {}
        if accepts_observer:
            kwargs["observer"] = observation
        if plan is not None and accepts_plan:
            kwargs["plan"] = plan
        return method(library, file_row, start, length, **kwargs)

    async def _get(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        library: Library,
        rel: str,
        *,
        head: bool,
    ) -> None:
        if not rel:
            await self._plain(send, 405, "cannot download a directory")
            return
        rows = await self._files(library, rel)
        file_row = next((row for row in rows if row.rel_path == rel), None)
        if file_row is None:
            await self._plain(send, 404, "file not found")
            return
        size = int(file_row.size)
        etag = _etag(file_row)
        headers: dict[str, str] = {
            "accept-ranges": "bytes",
            "etag": etag,
            "last-modified": _http_date(
                (file_row.uploaded_at or file_row.updated_at or file_row.created_at)
                .replace(tzinfo=timezone.utc)
                .timestamp()
            ),
            "content-type": file_row.mime or mimetypes.guess_type(file_row.name)[0] or "application/octet-stream",
        }
        inm = self._header(scope, "if-none-match")
        if inm and (inm.strip() == "*" or etag in [item.strip() for item in inm.split(",")]):
            self.diagnostics.record_metadata(library.id, _diagnostic_account_id(library), "HEAD" if head else "GET")
            await Response(b"", status_code=304, headers=headers)({"type": "http"}, self._noop_receive, send)
            return
        start, end, status = 0, size - 1, 200
        range_header = self._header(scope, "range")
        if range_header:
            parsed = self._parse_range(range_header, size)
            if parsed is None:
                self.diagnostics.record_rejected(
                    library.id,
                    _diagnostic_account_id(library),
                    error_code="invalid_range",
                    source="webdav",
                )
                headers["content-range"] = f"bytes */{size}"
                await self._plain(send, 416, "range not satisfiable", extra=headers)
                return
            start, end = parsed
            status = 206
            headers["content-range"] = f"bytes {start}-{end}/{size}"
        length = max(0, end - start + 1)
        headers["content-length"] = str(length)
        if head or length == 0:
            self.diagnostics.record_metadata(
                library.id, _diagnostic_account_id(library), "HEAD" if head else "GET"
            )
        observation = None
        if not head and length:
            observation = self.diagnostics.begin_media(
                library.id,
                _diagnostic_account_id(library),
                range_start=start,
                range_end=end + 1,
            )

        def finish_observation(status: str, *, error: str | None = None) -> None:
            if observation is None:
                return
            if error:
                observation.fail(error)
            observation.finish(status, expected_bytes=length)

        plan = None
        if not head and length:
            # Build one immutable snapshot before any header goes out. The
            # preflight and the eventual body must use the same part map and
            # the same locked legacy identities.
            try:
                indexed = await load_parts(self.db, file_row)
                builder = (
                    getattr(self.streamer, "build_read_plan", None)
                    if self._iter_range_accepts_plan()
                    else None
                )
                if builder is not None:
                    plan = await builder(
                        library, file_row, start, length, parts=indexed
                    )
                    observation.note_touched(
                        total=len(plan.touched_parts),
                        legacy=plan.legacy_touched_parts,
                    )
                elif indexed:
                    planner = getattr(self.streamer, "plan_read", None)
                    if planner is not None:
                        await planner(library, file_row, start, length, parts=indexed)
                    else:
                        _segments(indexed, start, end + 1)
            except MissingPart as exc:
                finish_observation("failed", error=classify_read_error(exc))
                log.warning("library stream %s is not readable: %s", file_row.rel_path, exc)
                headers.pop("content-length", None)
                await self._plain(send, 500, f"file index is incomplete: {exc}")
                return
            except (GeneratorExit, asyncio.CancelledError):
                finish_observation("cancelled", error="cancelled")
                raise
            except BaseException as exc:
                finish_observation("failed", error=classify_read_error(exc))
                log.warning(
                    "library stream %s: preflight failed before headers: %s",
                    file_row.rel_path,
                    exc,
                )
                raise
            if observation is not None:
                observation.mark_preflight_complete()
        if head:
            await Response(b"", status_code=status, headers=headers)(
                {"type": "http"}, self._noop_receive, send
            )
            return
        if length == 0:
            await Response(b"", status_code=status, headers=headers)(
                {"type": "http"}, self._noop_receive, send
            )
            return

        # Reserve the slot before the response starts. Acquiring it inside the
        # body generator means a saturated server sends 200 + headers first and
        # then stalls forever, which clients see as a hung download instead of
        # a retryable 503.
        timeout = float(getattr(self.settings, "library_stream_slot_timeout", 10.0) or 0)
        try:
            if timeout > 0:
                await asyncio.wait_for(self._stream_slots.acquire(), timeout=timeout)
            else:
                await self._stream_slots.acquire()
        except TimeoutError:
            finish_observation("failed", error="slot_timeout")
            headers["retry-after"] = "5"
            headers.pop("content-length", None)
            headers.pop("content-range", None)
            await self._plain(
                send,
                503,
                "too many concurrent streams, retry shortly",
                extra=headers,
            )
            return
        except (GeneratorExit, asyncio.CancelledError):
            finish_observation("cancelled", error="cancelled")
            raise
        except BaseException as exc:
            finish_observation("failed", error=classify_read_error(exc))
            raise

        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self._stream_slots.release()

        # Legacy parts have no document_id until Telegram confirms it. Lock
        # those identities after the slot is reserved but before any response
        # header exists: a 200/206 followed by a short body would be a worse
        # failure than a classified 5xx.
        if (
            plan is not None
            and not plan.identity_locked
            and self._iter_range_accepts_plan()
        ):
            locker = getattr(self.streamer, "lock_read_plan", None)
            if locker is not None:
                observation.mark_identity_lock_start()
                try:
                    plan = await locker(plan, library, observer=observation)
                    observation.mark_identity_lock_complete()
                except (GeneratorExit, asyncio.CancelledError):
                    observation.mark_identity_lock_complete()
                    finish_observation("cancelled", error="cancelled")
                    release()
                    raise
                except BaseException as exc:
                    observation.mark_identity_lock_complete()
                    finish_observation("failed", error=classify_read_error(exc))
                    release()
                    status_code = _identity_lock_status(exc)
                    if status_code == 503:
                        headers["retry-after"] = "5"
                    headers.pop("content-length", None)
                    headers.pop("content-range", None)
                    log.warning(
                        "library stream %s: identity lock failed before headers: %s",
                        file_row.rel_path,
                        exc,
                    )
                    await self._plain(
                        send,
                        status_code,
                        "read identity could not be locked",
                        extra=headers,
                    )
                    return

        if length <= BUFFERED_BODY_BYTES:
            buffer_acquired = False
            try:
                try:
                    if timeout > 0:
                        await asyncio.wait_for(self._buffer_slots.acquire(), timeout=timeout)
                    else:
                        await self._buffer_slots.acquire()
                    buffer_acquired = True
                except TimeoutError:
                    finish_observation("failed", error="buffer_slot_timeout")
                    release()
                    headers["retry-after"] = "5"
                    headers.pop("content-length", None)
                    headers.pop("content-range", None)
                    await self._plain(
                        send,
                        503,
                        "too many buffered reads, retry shortly",
                        extra=headers,
                    )
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    finish_observation("cancelled", error="cancelled")
                    release()
                    raise
                except BaseException as exc:
                    finish_observation("failed", error=classify_read_error(exc))
                    release()
                    raise
                payload = bytearray()
                try:
                    async with aclosing(
                        self._iter_range(library, file_row, start, length, observation, plan)
                    ) as stream:
                        async for chunk in stream:
                            observation.note_reader_bytes(len(chunk))
                            payload.extend(chunk)
                    if len(payload) != length:
                        raise RuntimeError(
                            f"buffered body ended at {len(payload)} of {length} bytes"
                        )
                except MissingPart as exc:
                    finish_observation("failed", error=classify_read_error(exc))
                    log.warning("library stream %s is not readable: %s", file_row.rel_path, exc)
                    release()
                    headers.pop("content-length", None)
                    await self._plain(send, 500, f"file index is incomplete: {exc}")
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    finish_observation("cancelled", error="cancelled")
                    release()
                    raise
                except BaseException as exc:
                    finish_observation("failed", error=classify_read_error(exc))
                    release()
                    raise
                # The stream slot is released before the network send, but the
                # buffer slot stays held until the send completes. Otherwise a
                # slow client can pin an unbounded number of full payloads.
                release()
                observed = _ObservedSend(send, observation)
                try:
                    await Response(
                        bytes(payload), status_code=status, headers=headers
                    )({"type": "http"}, self._noop_receive, observed)
                except (GeneratorExit, asyncio.CancelledError):
                    finish_observation("cancelled", error="cancelled")
                    raise
                except BaseException as exc:
                    finish_observation(
                        "failed",
                        error=(
                            classify_read_error(exc)
                            if isinstance(exc, MissingPart)
                            else "send_failed"
                        ),
                    )
                    log.info(
                        "library stream %s: buffered response failed after %d of %d accepted bytes: %s",
                        file_row.rel_path,
                        observed.accepted_bytes,
                        length,
                        f"{type(exc).__name__}: {exc}",
                    )
                    raise
                if observed.completed and observed.accepted_bytes == length:
                    finish_observation("complete")
                else:
                    finish_observation("failed", error="short_read")
                return
            finally:
                if buffer_acquired:
                    self._buffer_slots.release()

        body_state: dict = {
            "completed": False,
            "failed": False,
            "error": "",
            "error_code": "read_failed",
        }

        async def body():
            try:
                async with aclosing(
                    self._iter_range(library, file_row, start, length, observation, plan)
                ) as stream:
                    async for chunk in stream:
                        observation.note_reader_bytes(len(chunk))
                        yield chunk
                body_state["completed"] = True
            except MissingPart as exc:
                body_state["failed"] = True
                body_state["error"] = str(exc)
                body_state["error_code"] = classify_read_error(exc)
                raise
            except (GeneratorExit, asyncio.CancelledError):
                raise
            except BaseException as exc:
                body_state["failed"] = True
                body_state["error"] = f"{type(exc).__name__}: {exc}"
                body_state["error_code"] = classify_read_error(exc)
                raise
            finally:
                release()

        observed = _ObservedSend(send, observation)
        try:
            await StreamingResponse(
                body(),
                status_code=status,
                headers=headers,
                media_type=headers.pop("content-type", None),
            )(scope, receive, observed)
            await asyncio.sleep(0.05)
            if observed.completed and observed.accepted_bytes == length and not body_state["failed"]:
                finish_observation("complete")
            elif body_state["failed"]:
                finish_observation("failed", error=body_state["error_code"])
            else:
                finish_observation("cancelled", error="cancelled")
            release()
            return
        except RuntimeError as exc:
            if "shorter than Content-Length" not in str(exc):
                failed = body_state["failed"] or (
                    observed.send_failed and observed.accepted_bytes < length
                )
                finish_observation(
                    "failed" if failed else "cancelled",
                    error=(
                        "send_failed"
                        if failed and observed.send_failed
                        else (
                            body_state["error_code"]
                            if failed and body_state["failed"]
                            else ("read_failed" if failed else "cancelled")
                        )
                    ),
                )
                release()
                raise
            if body_state["failed"]:
                finish_observation("failed", error=body_state["error_code"])
                log.error(
                    "library stream %s: body failed after %d of %d bytes: %s",
                    file_row.rel_path,
                    observed.accepted_bytes,
                    length,
                    body_state["error"],
                )
                release()
                raise
            if not body_state["completed"]:
                finish_observation("cancelled", error="cancelled")
                log.info(
                    "library stream %s: client closed after %d of %d bytes",
                    file_row.rel_path,
                    observed.accepted_bytes,
                    length,
                )
                await asyncio.sleep(0.05)
                release()
                return
            if observed.accepted_bytes < length:
                finish_observation("failed", error="short_read")
                log.error(
                    "library stream %s: short body after %d of %d bytes",
                    file_row.rel_path,
                    observed.accepted_bytes,
                    length,
                )
                release()
                raise
            # Every byte was accepted; uvicorn only saw the peer close while
            # the final empty body frame was being written. This is not a
            # complete response: the terminal frame did not succeed.
            finish_observation("cancelled", error="cancelled")
            log.info(
                "library stream %s: client closed after the full %d-byte body",
                file_row.rel_path,
                length,
            )
            await asyncio.sleep(0.05)
            release()
            return
        except BaseException as exc:
            # The body generator never ran (client gone before the first send),
            # so its finally block cannot release the slot. A real upstream
            # timeout/failure is logged here; GeneratorExit/CancelledError do
            # not set failed and stay a quiet shutdown/client cancel.
            if body_state["failed"] or (
                observed.send_failed and observed.accepted_bytes < length
            ):
                finish_observation(
                    "failed",
                    error=(
                        "send_failed"
                        if observed.send_failed
                        else (
                            body_state["error_code"]
                            if body_state["failed"]
                            else "read_failed"
                        )
                    ),
                )
                log.error(
                    "library stream %s: body failed after %d of %d bytes: %s",
                    file_row.rel_path,
                    observed.accepted_bytes,
                    length,
                    body_state["error"] or f"{type(exc).__name__}: {exc}",
                )
            else:
                finish_observation("cancelled", error="cancelled")
            release()
            raise

    @staticmethod
    def _header(scope: Scope, name: str) -> str:
        for key, value in scope.get("headers", []):
            if key.lower() == name.encode("latin-1"):
                return value.decode("latin-1")
        return ""

    @staticmethod
    def _parse_range(value: str, size: int) -> tuple[int, int] | None:
        match = RANGE_RE.match(value.strip())
        if not match:
            return None
        raw_start, raw_end = match.groups()
        if not raw_start and not raw_end:
            return None
        if not raw_start:
            suffix = int(raw_end)
            if suffix <= 0:
                return None
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(raw_start)
            end = int(raw_end) if raw_end else size - 1
        if size <= 0 or start >= size or start > end:
            return None
        return start, min(end, size - 1)
