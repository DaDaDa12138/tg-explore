"""Shared source resolution and immutable-layout identity for verification."""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from app.db.models import Library, LibraryFile, LibraryPart, LibraryWatchSource
from app.library import uploader
from app.telegram.peers import canonical_channel_id


class VerificationError(RuntimeError):
    """A verification precondition failed; the message is safe to classify."""


@dataclass(frozen=True)
class SourceSnapshot:
    """The exact local object a content check is allowed to read.

    Size/mtime are the file-row version; inode/device protect against a
    same-size replacement between resolution, open and the final fstat.
    """

    path: Path
    root: Path
    st_size: int
    st_mtime_ns: int
    st_ino: int
    st_dev: int
    st_ctime_ns: int = 0

    def matches_row(self, row: LibraryFile) -> bool:
        if getattr(row, "source_deleted_at", None) is not None:
            return False
        if int(row.size or 0) != int(self.st_size):
            return False
        if int(row.mtime_ns or 0) and int(row.mtime_ns) != int(self.st_mtime_ns):
            return False
        ino = int(getattr(row, "source_ino", 0) or 0)
        dev = int(getattr(row, "source_dev", 0) or 0)
        if ino and ino != int(self.st_ino):
            return False
        if dev and dev != int(self.st_dev):
            return False
        ctime = int(getattr(row, "source_ctime_ns", 0) or 0)
        if ctime and self.st_ctime_ns and ctime != int(self.st_ctime_ns):
            return False
        return True

    def open(self) -> "SourceHandle":
        return SourceHandle(self)


class SourceHandle:
    """An open fd bound to one snapshot; reads never reopen the path."""

    def __init__(self, snapshot: SourceSnapshot) -> None:
        self.snapshot = snapshot
        self.fd: int | None = None

    def __enter__(self) -> "SourceHandle":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.snapshot.path, flags)
        self.fd = fd
        try:
            self._check_stat(os.fstat(fd))
        except BaseException:
            os.close(fd)
            self.fd = None
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    def _check_stat(self, st: os.stat_result) -> None:
        snap = self.snapshot
        if (
            int(st.st_size) != int(snap.st_size)
            or int(st.st_mtime_ns) != int(snap.st_mtime_ns)
            or int(st.st_ino) != int(snap.st_ino)
            or int(st.st_dev) != int(snap.st_dev)
        ):
            raise VerificationError("local source changed during verification")

    def verify_unchanged(self) -> None:
        if self.fd is None:
            raise VerificationError("local source is not open")
        # The open fd may still refer to the old inode after the path was
        # replaced.  Check the path itself as well, without following links.
        try:
            current = os.stat(self.snapshot.path, follow_symlinks=False)
        except OSError as exc:
            raise VerificationError("local source disappeared during verification") from exc
        self._check_stat(current)
        self._check_stat(os.fstat(self.fd))

    def read_range(self, offset: int, length: int) -> bytes:
        if self.fd is None:
            raise VerificationError("local source is not open")
        offset = int(offset)
        length = int(length)
        if offset < 0 or length < 0:
            raise VerificationError("invalid local source range")
        if offset + length > int(self.snapshot.st_size):
            raise VerificationError("local source range exceeds file size")
        chunks: list[bytes] = []
        cursor = offset
        remaining = length
        while remaining > 0:
            data = os.pread(self.fd, remaining, cursor)
            if not data:
                raise VerificationError("local source short read")
            chunks.append(data)
            cursor += len(data)
            remaining -= len(data)
        return b"".join(chunks)

    def sha256_range(self, offset: int, length: int) -> str:
        digest = hashlib.sha256()
        offset = int(offset)
        length = int(length)
        if offset < 0 or length < 0:
            raise VerificationError("invalid local source range")
        if offset + length > int(self.snapshot.st_size):
            raise VerificationError("local source range exceeds file size")
        cursor = offset
        remaining = length
        while remaining > 0:
            data = self.read_range(cursor, min(4 * 1024 * 1024, remaining))
            digest.update(data)
            cursor += len(data)
            remaining -= len(data)
        self.verify_unchanged()
        return digest.hexdigest()


def layout_hash(
    file_id: int,
    version: str,
    account_id: int,
    channel_id: int,
    parts: list[LibraryPart],
) -> str:
    rows = sorted(parts, key=lambda part: int(part.idx))
    material = "\n".join(
        [
            f"file={int(file_id)}",
            f"version={version}",
            f"account={int(account_id)}",
            f"channel={int(channel_id)}",
            *[
                f"{int(part.idx)}:{int(part.offset)}:{int(part.length)}:"
                f"{int(part.message_id or 0)}:{int(part.channel_id or 0)}:"
                f"{int(getattr(part, 'document_id', 0) or 0)}:"
                f"{int(getattr(part, 'document_size', 0) or 0)}:"
                f"{int(getattr(part, 'remote_account_id', 0) or 0)}"
                for part in rows
            ],
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def check_layout(
    file_row: LibraryFile,
    parts: list[LibraryPart],
    library: Library,
) -> None:
    """Reject gaps, overlap, duplicate remote messages and stale JSON views.

    O(n) in the number of parts.  The child table is the authority; the
    projection must contain every required legacy key and agree with every
    identity field the child knows about.  A missing or partial projection is
    rejected rather than treated as a second source of truth.
    """
    if not parts:
        raise VerificationError("file has no uploaded parts")
    expected_size = int(file_row.size or 0)
    cursor = 0
    seen_messages: set[tuple[int, int]] = set()
    expected_channel = canonical_channel_id(int(library.channel_id or 0))
    expected_account = int(getattr(library, "account_id", 0) or 0)
    for index, part in enumerate(sorted(parts, key=lambda item: int(item.idx))):
        if int(part.idx) != index:
            raise VerificationError(f"part index gap: expected {index}, got {part.idx}")
        if int(part.offset) != cursor:
            raise VerificationError(f"part {part.idx} offset does not continue the previous range")
        if int(part.length) <= 0:
            raise VerificationError(f"part {part.idx} has a non-positive length")
        message_id = int(part.message_id or 0)
        if message_id <= 0:
            raise VerificationError(f"part {part.idx} has no Telegram message")
        part_channel = canonical_channel_id(int(part.channel_id or 0))
        if part_channel and expected_channel and part_channel != expected_channel:
            raise VerificationError(f"part {part.idx} belongs to another channel")
        doc_id = int(getattr(part, "document_id", 0) or 0)
        doc_size = getattr(part, "document_size", None)
        if doc_id and (doc_size is None or int(doc_size) != int(part.length)):
            raise VerificationError(f"part {part.idx} has an inconsistent remote document identity")
        remote_account = int(getattr(part, "remote_account_id", 0) or 0)
        if remote_account and expected_account and remote_account != expected_account:
            raise VerificationError(f"part {part.idx} belongs to another account")
        key = (part_channel or expected_channel or 0, message_id)
        if key in seen_messages:
            raise VerificationError(f"part {part.idx} reuses a remote message")
        seen_messages.add(key)
        cursor += int(part.length)
    if cursor != expected_size:
        raise VerificationError(f"part sizes add up to {cursor}, expected {expected_size}")
    if int(file_row.part_count or 0) not in (0, len(parts)):
        raise VerificationError("part_count does not match the part table")
    cached = file_row.parts_json
    if cached is not None:
        if not isinstance(cached, list) or len(cached) != len(parts):
            raise VerificationError("parts_json does not match the part table")
        ordered = sorted(parts, key=lambda item: int(item.idx))
        for raw, part in zip(cached, ordered, strict=False):
            if not isinstance(raw, dict):
                raise VerificationError("parts_json contains a non-object entry")
            required = ("idx", "offset", "length", "message_id")
            for key_name in required:
                if key_name not in raw:
                    raise VerificationError(
                        f"parts_json is missing {key_name} for part {part.idx}"
                    )
            expected = {
                "idx": int(part.idx),
                "offset": int(part.offset),
                "length": int(part.length),
                "message_id": int(part.message_id or 0),
                "channel_id": int(part.channel_id or 0),
                "document_id": int(getattr(part, "document_id", 0) or 0),
                "document_size": int(getattr(part, "document_size", 0) or 0),
                "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
            }
            for key_name, value in expected.items():
                if key_name == "channel_id" and key_name not in raw and value == 0:
                    continue
                if key_name in {"document_id", "document_size", "remote_account_id"}:
                    if key_name not in raw and value == 0:
                        continue
                if key_name not in raw:
                    raise VerificationError(
                        f"parts_json is missing {key_name} for part {part.idx}"
                    )
                if int(raw.get(key_name) or 0) != value:
                    raise VerificationError(f"parts_json disagrees on {key_name} for part {part.idx}")


async def resolve_source(
    session,
    library: Library,
    row: LibraryFile,
    settings,
    *,
    root_override: Path | None = None,
) -> SourceSnapshot | None:
    """Resolve the one local source a content check is allowed to read.

    Watch-source rows use their external source_path and source root; ordinary
    rows use the library root.  Escapes, symlinks, deleted sources and
    non-regular files are unavailable.  Metadata checks still work without
    calling this helper.
    """
    if row.deleted_at is not None or row.source_deleted_at is not None:
        return None
    if row.watch_source_id is not None:
        source = await session.get(LibraryWatchSource, int(row.watch_source_id))
        if source is None or int(source.library_id) != int(library.id):
            return None
        if not row.source_path:
            return None
        raw_root = Path(source.path).expanduser()
        raw_path = Path(row.source_path).expanduser()
    else:
        if root_override is not None:
            raw_root = Path(root_override)
        elif library.root:
            raw_root = Path(library.root)
        elif getattr(settings, "library_roots", None):
            raw_root = Path(settings.library_roots[0])
        else:
            return None
        raw_path = raw_root / row.rel_path
    try:
        root = await asyncio.to_thread(raw_root.expanduser().resolve)
        path = await asyncio.to_thread(raw_path.expanduser().resolve)
    except OSError:
        return None
    try:
        if not uploader.ensure_under_root(root, path):
            return None
        if await asyncio.to_thread(raw_path.is_symlink):
            return None
        st = await asyncio.to_thread(path.stat)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return SourceSnapshot(
        path=path,
        root=root,
        st_size=int(st.st_size),
        st_mtime_ns=int(st.st_mtime_ns),
        st_ino=int(st.st_ino),
        st_dev=int(st.st_dev),
        st_ctime_ns=int(st.st_ctime_ns),
    )
