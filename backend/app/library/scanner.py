"""Safe browsing and scanning of the host directories a library imports.

The browser only ever names a path *relative* to one configured root. Every
lookup resolves the candidate and then checks `is_relative_to(root)`, so `..`,
an absolute path, a URL-encoded traversal and a symlink pointing outside the
root all fail the same way. Symlinks are never followed while scanning: a NAS
share that links to `/` must not turn one job into the whole filesystem.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import stat as stat_module
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Iterator

VIDEO_EXT = {"mp4", "mkv", "avi", "mov", "webm", "ts", "m2ts", "m4v", "wmv", "flv"}
AUDIO_EXT = {"mp3", "flac", "aac", "m4a", "opus", "ogg", "wav", "ape"}
IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "avif"}
SUBTITLE_EXT = {"srt", "ass", "ssa", "vtt", "sub"}
MEDIA_EXT = VIDEO_EXT | AUDIO_EXT | IMAGE_EXT | SUBTITLE_EXT

HIDDEN_PREFIX = "."
RESERVED_DIRS = {"_tgcopy", ".qBittorrent"}
# qBittorrent and common downloaders write visible partial files next to the
# final name. They must never be queued: Telegram would receive a truncated
# document that looks valid until someone tries to play it.
TEMP_SUFFIXES = (
    ".part",
    ".!qb",
    ".tmp",
    ".crdownload",
    ".aria2",
    ".downloading",
    ".partial",
    ".!ut",
)


def is_temporary_name(name: str) -> bool:
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in TEMP_SUFFIXES)


def is_control_name(name: str) -> bool:
    """Completion claims and their prune leftovers are never library files."""
    lowered = name.lower()
    return (
        lowered == ".tgcopy-done"
        or lowered.endswith(".tgcopy-done")
        or ".tgcopy-done." in lowered
    )


class PathError(ValueError):
    """The requested path is outside the root or otherwise unusable."""


@dataclass(frozen=True)
class ScanItem:
    rel_path: str
    abs_path: Path
    size: int
    mtime_ns: int
    ext: str
    media_kind: str
    ino: int = 0
    dev: int = 0
    ctime_ns: int = 0


@dataclass(frozen=True)
class ScanReport:
    """Bounded scan result with explicit completeness evidence.

    ``items`` is always a lower bound when ``complete`` is false.  A caller
    must not turn an unavailable, partial or truncated scan into "zero files".
    """

    items: tuple[ScanItem, ...]
    root_state: str
    entries_seen: int
    entries_limit: int | None
    max_files: int
    truncated: bool
    time_exhausted: bool
    errors: int
    complete: bool


def kind_of(name: str) -> str:
    ext = PurePosixPath(name).suffix.lower().lstrip(".")
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in IMAGE_EXT:
        return "image"
    if ext in SUBTITLE_EXT:
        return "subtitle"
    return "other"


def is_media(name: str) -> bool:
    return PurePosixPath(name).suffix.lower().lstrip(".") in MEDIA_EXT


def root_id(path: Path) -> str:
    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]


def roots(configured: list[Path]) -> list[dict]:
    return [
        {
            "id": root_id(root),
            "name": root.name or str(root),
            "path": str(root),
            "exists": root.is_dir(),
        }
        for root in configured
    ]


def find_root(configured: list[Path], wanted: str) -> Path:
    for root in configured:
        if root_id(root) == wanted:
            return root
    raise PathError("unknown library root")


def clean_rel(rel: str) -> str:
    """Normalise a browser-supplied relative path without letting it escape."""
    raw = (rel or "").replace("\\", "/").strip()
    if raw in {"", "."}:
        return ""
    if raw.startswith("/"):
        raise PathError("absolute paths are not allowed")
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        raise PathError("path traversal is not allowed")
    if any(part.startswith(HIDDEN_PREFIX) for part in path.parts):
        raise PathError("hidden paths are not listed")
    return path.as_posix()


def resolve(root: Path, rel: str) -> Path:
    """Resolve `rel` under `root`, following symlinks and then re-checking."""
    cleaned = clean_rel(rel)
    candidate = root if not cleaned else (root / Path(*PurePosixPath(cleaned).parts))
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise PathError(f"cannot resolve path: {exc}") from exc
    if resolved != root and not resolved.is_relative_to(root):
        raise PathError("path escapes the library root")
    return resolved


def _entry(row: os.DirEntry[str], root: Path) -> dict | None:
    name = row.name
    if (
        name.startswith(HIDDEN_PREFIX)
        or name in RESERVED_DIRS
        or is_control_name(name)
    ):
        return None
    try:
        is_dir = row.is_dir(follow_symlinks=False)
        is_file = row.is_file(follow_symlinks=False)
        stat = row.stat(follow_symlinks=False)
    except OSError:
        return None
    if not (is_dir or is_file):
        return None
    rel = (Path(row.path).relative_to(root)).as_posix()
    return {
        "name": name,
        "path": rel,
        "is_dir": is_dir,
        "size": 0 if is_dir else int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "media_kind": "dir" if is_dir else kind_of(name),
        "media": is_dir or is_media(name),
    }


def browse(root: Path, rel: str, *, limit: int = 200, offset: int = 0) -> dict:
    target = resolve(root, rel)
    if not target.is_dir():
        raise PathError("not a directory")
    cleaned = clean_rel(rel)
    rows: list[dict] = []
    with os.scandir(target) as entries:
        for row in entries:
            item = _entry(row, root)
            if item is not None:
                rows.append(item)
    rows.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    total = len(rows)
    window = rows[max(0, offset) : max(0, offset) + max(1, min(limit, 1000))]
    parent = ""
    if cleaned:
        parent = PurePosixPath(cleaned).parent.as_posix()
        if parent == ".":
            parent = ""
    return {
        "path": cleaned,
        "parent": parent,
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, 1000)),
        "entries": window,
    }


def _walk(root: Path, directory: Path, limit: int) -> Iterator[ScanItem]:
    if limit <= 0:
        return
    try:
        with os.scandir(directory) as entries:
            rows = sorted(entries, key=lambda row: row.name.lower())
    except OSError:
        return
    for row in rows:
        if (
            row.name.startswith(HIDDEN_PREFIX)
            or row.name in RESERVED_DIRS
            or is_control_name(row.name)
        ):
            continue
        try:
            if row.is_dir(follow_symlinks=False):
                yield from _walk(root, Path(row.path), limit)
                continue
            if not row.is_file(follow_symlinks=False) or not is_media(row.name):
                continue
            stat = row.stat(follow_symlinks=False)
            if stat.st_size <= 0:
                continue
        except OSError:
            continue
        yield ScanItem(
            rel_path=Path(row.path).relative_to(root).as_posix(),
            abs_path=Path(row.path),
            size=int(stat.st_size),
            mtime_ns=int(stat.st_mtime_ns),
            ext=PurePosixPath(row.name).suffix.lower().lstrip("."),
            media_kind=kind_of(row.name),
            ino=int(stat.st_ino),
            dev=int(stat.st_dev),
            ctime_ns=int(stat.st_ctime_ns),
        )
        limit -= 1
        if limit <= 0:
            return


def iter_media(root: Path, paths: list[str], *, max_files: int) -> Iterator[ScanItem]:
    """Yield media files under the selected relative paths (empty = whole root)."""
    selected = [clean_rel(item) for item in paths if clean_rel(item)]
    targets: list[Path] = []
    if not selected:
        targets.append(root)
    else:
        for rel in selected:
            target = resolve(root, rel)
            if not target.exists():
                raise PathError(f"selected path does not exist: {rel}")
            targets.append(target)
    seen: set[str] = set()
    count = 0
    for target in targets:
        if target.is_file():
            # An explicitly selected file (for example a WebDAV PUT of a
            # document or archive) is always indexed, even when it is not a
            # media type. Directory walks still filter to media/subtitles.
            stat = target.stat()
            if stat.st_size <= 0:
                continue
            rel = target.relative_to(root).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            yield ScanItem(
                rel_path=rel,
                abs_path=target,
                size=int(stat.st_size),
                mtime_ns=int(stat.st_mtime_ns),
                ext=target.suffix.lower().lstrip("."),
                media_kind=kind_of(target.name),
                ino=int(stat.st_ino),
                dev=int(stat.st_dev),
                ctime_ns=int(stat.st_ctime_ns),
            )
            count += 1
        elif target.is_dir():
            for item in _walk(root, target, max_files - count):
                if item.rel_path in seen:
                    continue
                seen.add(item.rel_path)
                yield item
                count += 1
        if count >= max_files:
            return


def scan_source_report(
    source_root: Path,
    *,
    include_mode: str = "media",
    recursive: bool = True,
    max_files: int = 20000,
    max_entries: int | None = None,
    deadline: float | None = None,
) -> ScanReport:
    """Bounded scan with explicit lower-bound and failure semantics.

    Every directory entry counts against ``max_entries`` (not only matching
    files).  ``max_files`` caps the returned items.  A symlink is never
    followed, and a FIFO or other non-regular entry is skipped without being
    opened.  Errors are counted; an unreadable root is ``unavailable``.
    """
    limit = max(1, int(max_files))
    entries_limit = None if max_entries is None else max(0, int(max_entries))
    empty = ScanReport((), "unavailable", 0, entries_limit, limit, False, False, 0, False)
    try:
        root = source_root.expanduser().resolve()
    except OSError:
        return empty
    try:
        root_stat = root.stat()
    except FileNotFoundError:
        return replace(empty, root_state="missing")
    except OSError:
        return empty
    if not stat_module.S_ISDIR(root_stat.st_mode):
        return replace(empty, root_state="not-directory")
    mode = include_mode if include_mode in {"video", "media", "all"} else "media"
    items: list[ScanItem] = []
    entries_seen = 0
    errors = 0
    truncated = False
    time_exhausted = False
    stack: list[Path] = [root]
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            time_exhausted = True
            truncated = True
            break
        directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            errors += 1
            continue
        try:
            with iterator:
                for entry in iterator:
                    if entries_limit is not None and entries_seen >= entries_limit:
                        truncated = True
                        break
                    entries_seen += 1
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if (
                                recursive
                                and not entry.name.startswith(HIDDEN_PREFIX)
                                and entry.name not in RESERVED_DIRS
                            ):
                                stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        name = entry.name
                        if (
                            name.startswith(HIDDEN_PREFIX)
                            or name in RESERVED_DIRS
                            or is_control_name(name)
                        ):
                            continue
                        if is_temporary_name(name):
                            continue
                        if mode == "video" and kind_of(name) != "video":
                            continue
                        if mode == "media" and not is_media(name):
                            continue
                        file_stat = entry.stat(follow_symlinks=False)
                        if not stat_module.S_ISREG(file_stat.st_mode) or file_stat.st_size <= 0:
                            continue
                        path = Path(entry.path)
                        items.append(
                            ScanItem(
                                rel_path=path.relative_to(root).as_posix(),
                                abs_path=path,
                                size=int(file_stat.st_size),
                                mtime_ns=int(file_stat.st_mtime_ns),
                                ext=path.suffix.lower().lstrip("."),
                                media_kind=kind_of(name),
                                ino=int(file_stat.st_ino),
                                dev=int(file_stat.st_dev),
                                ctime_ns=int(file_stat.st_ctime_ns),
                            )
                        )
                        if len(items) >= limit:
                            truncated = True
                            break
                    except OSError:
                        errors += 1
                        continue
        except OSError:
            errors += 1
        if truncated or time_exhausted:
            break
    complete = not truncated and not time_exhausted and errors == 0
    return ScanReport(
        items=tuple(items),
        root_state="ok",
        entries_seen=entries_seen,
        entries_limit=entries_limit,
        max_files=limit,
        truncated=truncated,
        time_exhausted=time_exhausted,
        errors=errors,
        complete=complete,
    )


def scan_source(
    source_root: Path,
    *,
    include_mode: str = "media",
    recursive: bool = True,
    max_files: int = 20000,
) -> list[ScanItem]:
    """Backward-compatible list wrapper around the bounded scanner."""
    return list(
        scan_source_report(
            source_root,
            include_mode=include_mode,
            recursive=recursive,
            max_files=max_files,
        ).items
    )

def scan_inbox(root: Path, directory: Path, *, max_files: int = 20000) -> list[ScanItem]:
    """Backward-compatible wrapper for the old per-library inbox.

    The watcher now uses `scan_source` directly; this remains for the migration
    tests and any one-off callers that still pass a directory inside the root.
    """
    try:
        root = root.resolve()
        directory = directory.resolve()
    except OSError:
        return []
    if not directory.is_relative_to(root) or not directory.is_dir():
        return []
    items = scan_source(directory, include_mode="all", max_files=max_files)
    prefix = directory.relative_to(root).as_posix()
    if not prefix:
        return items
    return [replace(item, rel_path=f"{prefix}/{item.rel_path}") for item in items]


def guess_mime(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime or "application/octet-stream"
