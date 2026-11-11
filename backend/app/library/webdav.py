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
import logging
import mimetypes
import os
import re
import shutil
import uuid
from datetime import timezone
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from sqlalchemy import delete, or_, select
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from telethon.tl import types

from app.db.models import (
    LIB_FILE_DONE,
    LIB_FILE_VERIFYING,
    LIB_JOB_QUEUED,
    AppSetting,
    Library,
    LibraryDir,
    LibraryFile,
    LibraryJob,
    LibraryPart,
)
from app.library import scanner
from app.library.cache import ChunkCache, MissingPart
from app.library.runtime import library_runtime
from app.library.stream import LibraryStreamer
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
WRITE_CONTENT_METHODS = {"PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK"}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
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


class WebDAVApp:
    def __init__(
        self,
        *,
        settings,
        db,
        streamer: LibraryStreamer,
        cache: ChunkCache,
    ) -> None:
        self.settings = settings
        self.db = db
        self.streamer = streamer
        self.cache = cache
        self._stream_slots = asyncio.Semaphore(
            max(1, int(getattr(settings, "library_stream_concurrency", 2) or 1))
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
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

    async def _file_row(self, library: Library, rel: str) -> LibraryFile | None:
        async with self.db.read() as session:
            return (
                await session.execute(
                    select(LibraryFile).where(
                        LibraryFile.library_id == library.id,
                        LibraryFile.rel_path == rel,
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

    async def _purge_file(self, library: Library, row: LibraryFile) -> None:
        async with self.db.read() as session:
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart).where(LibraryPart.file_id == row.id)
                    )
                ).scalars().all()
            )
        messages = sorted({int(part.message_id) for part in parts if part.message_id})
        if messages:
            runtime = library_runtime(self.streamer.runtimes, library.account_id)
            if runtime is None or runtime.client is None:
                raise WriteError(503, "the account is offline; refusing to orphan Telegram parts")
            peer = self._peer(library)
            for start in range(0, len(messages), 100):
                try:
                    await runtime.client.delete_messages(peer, messages[start : start + 100])
                except Exception as exc:
                    log.warning("library: delete telegram parts for %s failed: %s", row.rel_path, exc)
                    raise WriteError(502, f"could not delete Telegram parts: {exc}") from exc
        async with self.db.write() as session:
            await session.execute(delete(LibraryPart).where(LibraryPart.file_id == row.id))
            current = await session.get(LibraryFile, row.id)
            if current is not None:
                await session.delete(current)

    async def _purge_tree(self, library: Library, rel: str) -> None:
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile).where(
                            LibraryFile.library_id == library.id,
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
                options_json={"source": "webdav", "ephemeral": True},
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
        if existing is not None:
            await self._purge_file(library, existing)
        await asyncio.to_thread(os.replace, temp, target)
        job_id = await self._enqueue_upload(library, root, safe)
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
        overwrite = self._header(scope, "overwrite").strip().upper() or "T"
        if target.exists() or await self._file_row(library, new_safe) is not None:
            if overwrite == "F":
                raise WriteError(412, "destination exists and Overwrite is F")
            existing = await self._file_row(library, new_safe)
            if existing is not None:
                await self._purge_file(library, existing)
            if await self._dirs(library, new_safe):
                await self._purge_tree(library, new_safe)
            if target.is_dir():
                await asyncio.to_thread(shutil.rmtree, target)
        if new_safe.startswith(f"{safe}/"):
            raise WriteError(409, "cannot move a collection into itself")
        source_is_dir = source.is_dir() or bool(await self._dirs(library, safe))
        if source_is_dir and not source.exists() and not await self._dirs(library, safe):
            raise WriteError(404, "source not found")
        if not source_is_dir and not source.exists() and await self._file_row(library, safe) is None:
            raise WriteError(404, "source not found")
        target.parent.mkdir(parents=True, exist_ok=True)
        if source_is_dir and target.exists():
            raise WriteError(409, "destination is an existing collection")
        async with self.db.write() as session:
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
            await Response(b"", status_code=304, headers=headers)({"type": "http"}, self._noop_receive, send)
            return
        start, end, status = 0, size - 1, 200
        range_header = self._header(scope, "range")
        if range_header:
            parsed = self._parse_range(range_header, size)
            if parsed is None:
                headers["content-range"] = f"bytes */{size}"
                await self._plain(send, 416, "range not satisfiable", extra=headers)
                return
            start, end = parsed
            status = 206
            headers["content-range"] = f"bytes {start}-{end}/{size}"
        length = max(0, end - start + 1)
        headers["content-length"] = str(length)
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

        async def body():
            try:
                async with self._stream_slots:
                    async for chunk in self.streamer.iter_range(library, file_row, start, length):
                        yield chunk
            except MissingPart as exc:
                log.warning("library stream %s failed: %s", file_row.rel_path, exc)
                raise

        await StreamingResponse(
            body(),
            status_code=status,
            headers=headers,
            media_type=headers.pop("content-type", None),
        )({"type": "http"}, receive, send)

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
