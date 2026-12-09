#!/usr/bin/env python3
"""Mirror Jellyfin favorites into a tg-copy library through a watch-source inbox.

The script runs on the Docker host as the same uid as the tg-copy container
(amane / 10001 on the current host).  It downloads at most one favorite at
a time from Jellyfin into the watch-source inbox; the existing LibraryWorker
then uploads the staged file into the target library and removes it after the
upload is verified.  The script never talks to Telegram directly.

Safety properties:

* one download at a time (a lock plus a single .part file);
* the free-space guard includes the configured reserve;
* interrupted downloads resume with an HTTP Range request;
* a done row whose inbox file was not removed is cleaned up after a grace
  period, and a failed row that exhausted its retries is quarantined;
* the watch source is validated before any download starts.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

LOG = logging.getLogger("jellyfin-favorites-sync")

CHUNK = 1024 * 1024
TEMP_SUFFIXES = (
    ".part",
    ".!qb",
    ".tmp",
    ".crdownload",
    ".aria2",
    ".downloading",
    ".partial",
    ".!ut",
    ".upload",
)
# Scraper output that belongs next to the movie.  The watch source runs with
# include_mode=all because .nfo is not a media extension, so this list is what
# decides which files get mirrored besides the video itself.
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".ts", ".wmv", ".flv", ".webm"}
SIDECAR_SUFFIXES = (
    ".nfo",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".srt",
    ".ass",
    ".ssa",
    ".vtt",
    ".sub",
)
ACTIVE_FILE_STATUSES = {"pending", "hashing", "uploading", "verifying"}
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# ISO base media formats keep their index (moov) atom at the end unless the
# muxer wrote a faststart layout, so a file copied before the muxer finished
# has no index at all.  Those are the only containers we can verify cheaply
# without ffprobe on the host.
MP4_FAMILY = {".mp4", ".m4v", ".mov"}

# Top-level boxes a real movie file can carry.  Anything else after the last
# complete box is trailing padding, not a box: aggregator releases append a few
# dozen bytes of filler (repeated letters, a long digit run) after mdat, and
# reading that filler as a header reported healthy 6 GB files as "box declares
# 900 MB past EOF" (2026-12-08, ten of sixty sampled files).
KNOWN_BOX_TYPES = frozenset(
    {
        b"ftyp", b"styp", b"moov", b"moof", b"mdat", b"mfra", b"meco",
        b"sidx", b"ssix", b"prft", b"emsg", b"pdin", b"free", b"skip",
        b"wide", b"uuid", b"meta", b"udta",
    }
)

# Filler longer than this is not padding any more; something went wrong.
TRAILING_LIMIT = 1024 * 1024
INTEGRITY_MODES = {"off", "mp4"}


class SyncError(RuntimeError):
    """A configuration or runtime error that should be retried by the daemon."""


@dataclass(frozen=True)
class Config:
    jellyfin_url: str
    jellyfin_user_id: str
    jellyfin_token: str
    source_library_dir: str
    tgcopy_db: Path
    target_library_id: int
    target_prefix: str
    inbox: Path
    quarantine: Path
    state_dir: Path
    status_path: Path
    lock_path: Path
    reserve_bytes: int
    poll_active_seconds: int
    poll_idle_seconds: int
    error_retry_seconds: int
    max_files_per_run: int
    order: str
    flatten: bool
    dry_run: bool
    stuck_done_seconds: int
    stuck_failed_seconds: int
    max_attempts: int
    part_ttl_seconds: int
    integrity_check: str = "mp4"
    mirror_sidecars: bool = True
    sidecar_root: Path = Path("/mnt/tg-media/Media Nas 2")
    sidecar_max_files: int = 40
    sidecar_max_bytes: int = 512 * 1024**2


@dataclass(frozen=True)
class Favorite:
    item_id: str
    name: str
    path: str
    size: int
    date_created: str


@dataclass
class TargetRow:
    rel_path: str
    status: str
    size: int = 0
    next_attempt_at: str | None = None
    source_path: str | None = None
    source_deleted_at: str | None = None
    part_count: int = 0
    attempts: int = 0
    error: str | None = None


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    raw = env_str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SyncError(f"{name} must be an integer, got {raw!r}") from exc


def env_bool(name: str, default: bool) -> bool:
    raw = env_str(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def load_config() -> Config:
    state_dir = Path(env_str("STATE_DIR", "/opt/jellyfin-favorites")).expanduser()
    cfg = Config(
        jellyfin_url=env_str("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/"),
        jellyfin_user_id=env_str("JELLYFIN_USER_ID"),
        jellyfin_token=env_str("JELLYFIN_TOKEN"),
        source_library_dir=env_str("SOURCE_LIBRARY_DIR", "Media Nas 2"),
        tgcopy_db=Path(env_str("TGCOPY_DB", "/opt/tg-copy/data/tgcopy.db")).expanduser(),
        target_library_id=env_int("TARGET_LIBRARY_ID", 5),
        target_prefix=env_str("TARGET_PREFIX", "jellyfin-loved").strip("/"),
        inbox=Path(env_str("INBOX", "/srv/media/jellyfin-loved-inbox")).expanduser(),
        quarantine=Path(env_str("QUARANTINE", "/srv/media/jellyfin-loved-failed")).expanduser(),
        state_dir=state_dir,
        status_path=state_dir / "status.json",
        lock_path=state_dir / "sync.lock",
        reserve_bytes=env_int("RESERVE_BYTES", 12 * 1024**3),
        poll_active_seconds=env_int("POLL_ACTIVE_SECONDS", 30),
        poll_idle_seconds=env_int("POLL_IDLE_SECONDS", 300),
        error_retry_seconds=env_int("ERROR_RETRY_SECONDS", 60),
        max_files_per_run=env_int("MAX_FILES_PER_RUN", 0),
        order=env_str("ORDER", "size_asc"),
        flatten=env_bool("FLATTEN", False),
        dry_run=env_bool("DRY_RUN", False),
        stuck_done_seconds=env_int("STUCK_DONE_SECONDS", 3600),
        stuck_failed_seconds=env_int("STUCK_FAILED_SECONDS", 21600),
        max_attempts=env_int("MAX_ATTEMPTS", 5),
        part_ttl_seconds=env_int("PART_TTL_SECONDS", 86400),
        integrity_check=env_str("INTEGRITY_CHECK", "mp4").lower(),
        mirror_sidecars=env_bool("MIRROR_SIDECARS", True),
        sidecar_root=Path(
            env_str("SIDECAR_SOURCE_ROOT", "/mnt/tg-media/Media Nas 2")
        ).expanduser(),
        sidecar_max_files=env_int("SIDECAR_MAX_FILES", 40),
        sidecar_max_bytes=env_int("SIDECAR_MAX_BYTES", 512 * 1024**2),
    )
    if not cfg.jellyfin_user_id:
        raise SyncError("JELLYFIN_USER_ID is required")
    if not cfg.jellyfin_token:
        raise SyncError("JELLYFIN_TOKEN is required")
    if not cfg.target_prefix:
        raise SyncError("TARGET_PREFIX must not be empty")
    if any(char in cfg.target_prefix for char in "%_"):
        raise SyncError("TARGET_PREFIX must not contain SQL LIKE wildcards")
    if cfg.target_library_id <= 0:
        raise SyncError("TARGET_LIBRARY_ID must be positive")
    if not cfg.inbox.is_absolute() or not cfg.quarantine.is_absolute():
        raise SyncError("INBOX and QUARANTINE must be absolute paths")
    if cfg.order not in {"size_asc", "size_desc", "path", "newest"}:
        raise SyncError(f"ORDER must be size_asc, size_desc, path or newest, got {cfg.order!r}")
    if cfg.max_files_per_run < 0:
        raise SyncError("MAX_FILES_PER_RUN must be zero or positive")
    if cfg.part_ttl_seconds < 60:
        raise SyncError("PART_TTL_SECONDS must be at least 60")
    if cfg.error_retry_seconds < 5:
        raise SyncError("ERROR_RETRY_SECONDS must be at least 5")
    if cfg.integrity_check not in INTEGRITY_MODES:
        raise SyncError(f"INTEGRITY_CHECK must be one of {sorted(INTEGRITY_MODES)}, got {cfg.integrity_check!r}")
    return cfg


def format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def target_rel(path: str, source_library_dir: str, flatten: bool = False) -> str | None:
    """Map a Jellyfin path to a path relative to the target library root."""
    prefix = f"/media/{source_library_dir}/"
    if not path.startswith(prefix):
        return None
    rel = path[len(prefix) :]
    pure = PurePosixPath(rel)
    if pure.is_absolute() or not pure.parts or ".." in pure.parts:
        return None
    if flatten:
        return pure.name or None
    return pure.as_posix()


def is_temp_name(name: str) -> bool:
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in TEMP_SUFFIXES)


def needed_bytes(expected: int, part_size: int) -> int:
    return max(0, expected - max(0, part_size))


def disk_ok(free: int, need: int, reserve: int) -> bool:
    return free >= need + reserve


def existing_ancestor(path: Path) -> Path:
    """Nearest existing directory at or above `path` (for disk_usage)."""
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def resume_offset(expected: int, part_size: int) -> int:
    if expected <= 0 or part_size <= 0:
        return 0
    if part_size > expected:
        return 0
    return part_size


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fetch_favorites(cfg: Config) -> list[Favorite]:
    items: list[dict] = []
    start = 0
    while True:
        params = {
            "IsFavorite": "true",
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode,Video",
            "Fields": "Path,MediaSources,DateCreated",
            "Limit": "200",
            "StartIndex": str(start),
        }
        url = f"{cfg.jellyfin_url}/Users/{cfg.jellyfin_user_id}/Items?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"MediaBrowser Token={cfg.jellyfin_token}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            raise SyncError(f"Jellyfin returned HTTP {exc.code} for {url}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise SyncError(f"Jellyfin request failed: {exc}") from exc

        batch = payload.get("Items") or []
        total = int(payload.get("TotalRecordCount") or 0)
        items.extend(batch)
        start += len(batch)
        if not batch or start >= total:
            break

    favorites: list[Favorite] = []
    for item in items:
        path = (item.get("Path") or "").strip()
        if not path:
            LOG.warning("skipping favorite without Path: id=%s name=%s", item.get("Id"), item.get("Name"))
            continue
        sources = item.get("MediaSources") or []
        size = 0
        if sources:
            try:
                size = int((sources[0] or {}).get("Size") or 0)
            except (TypeError, ValueError):
                size = 0
        if size <= 0:
            LOG.warning("skipping favorite without a positive MediaSources[0].Size: %s", path)
            continue
        item_id = item.get("Id")
        if not item_id:
            LOG.warning("skipping favorite without Id: %s", path)
            continue
        favorites.append(
            Favorite(
                item_id=str(item_id),
                name=str(item.get("Name") or ""),
                path=path,
                size=size,
                date_created=str(item.get("DateCreated") or ""),
            )
        )
    return favorites


def load_rows(cfg: Config) -> dict[str, TargetRow]:
    if not cfg.tgcopy_db.exists():
        raise SyncError(f"tg-copy database not found: {cfg.tgcopy_db}")
    connection = sqlite3.connect(f"file:{cfg.tgcopy_db}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        rows = connection.execute(
            """
            SELECT rel_path, status, size, next_attempt_at, source_path,
                   source_deleted_at, part_count, attempts, error
              FROM library_files
             WHERE library_id = ? AND rel_path LIKE ?
            """,
            (cfg.target_library_id, f"{cfg.target_prefix}/%"),
        ).fetchall()
    finally:
        connection.close()
    return {
        str(row["rel_path"]): TargetRow(
            rel_path=str(row["rel_path"]),
            status=str(row["status"]),
            size=int(row["size"] or 0),
            next_attempt_at=row["next_attempt_at"],
            source_path=row["source_path"],
            source_deleted_at=row["source_deleted_at"],
            part_count=int(row["part_count"] or 0),
            attempts=int(row["attempts"] or 0),
            error=row["error"],
        )
        for row in rows
    }


def load_watch_source(cfg: Config) -> sqlite3.Row:
    if not cfg.tgcopy_db.exists():
        raise SyncError(f"tg-copy database not found: {cfg.tgcopy_db}")
    connection = sqlite3.connect(f"file:{cfg.tgcopy_db}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        row = connection.execute(
            """
            SELECT id, library_id, path, target_prefix, include_mode, recursive,
                   delete_after_upload, enabled
              FROM library_watch_sources
             WHERE path = ?
            """,
            (str(cfg.inbox),),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise SyncError(f"watch source not found for {cfg.inbox}; create it before starting")
    if int(row["library_id"]) != cfg.target_library_id:
        raise SyncError(
            f"watch source {cfg.inbox} belongs to library {row['library_id']}, expected {cfg.target_library_id}"
        )
    actual_prefix = str(row["target_prefix"] or "").strip("/")
    if actual_prefix != cfg.target_prefix:
        raise SyncError(f"watch source target_prefix is {actual_prefix!r}, expected {cfg.target_prefix!r}")
    if not int(row["enabled"] or 0):
        raise SyncError(f"watch source {cfg.inbox} is disabled")
    if not int(row["delete_after_upload"] or 0):
        raise SyncError(f"watch source {cfg.inbox} must have delete_after_upload=1")
    if not int(row["recursive"] or 0):
        raise SyncError(f"watch source {cfg.inbox} must be recursive")
    expected_mode = "all" if cfg.mirror_sidecars else "media"
    if str(row["include_mode"] or "media") != expected_mode:
        LOG.warning(
            "watch source include_mode is %s, expected %s",
            row["include_mode"],
            expected_mode,
        )
    return row


def inbox_regular_files(cfg: Config) -> list[Path]:
    if not cfg.inbox.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(cfg.inbox, followlinks=False):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in filenames:
            if name.startswith(".") or is_temp_name(name):
                continue
            path = Path(dirpath) / name
            if path.is_file():
                found.append(path)
    return found


def partial_paths(cfg: Config) -> list[Path]:
    if not cfg.inbox.is_dir():
        return []
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(cfg.inbox, followlinks=False):
        for name in filenames:
            if name.lower().endswith(".part"):
                found.append(Path(dirpath) / name)
    return found


def part_rel(part: Path, inbox: Path) -> str | None:
    try:
        rel = part.relative_to(inbox).as_posix()
    except ValueError:
        return None
    if not rel.endswith(".part"):
        return None
    return rel[: -len(".part")]


def dedicated_folder(folder: Path, video_name: str) -> bool:
    """True when the folder is named after this movie, so it owns its contents.

    The decision is name-based on purpose: counting the videos in the folder
    needs a directory listing over the rclone mount, and that listing can come
    back short while an upload is in flight.  A shared folder such as
    Movies/2026 would then look dedicated and every neighbour's artwork would be
    mirrored into this movie's folder.  The folder name cannot lie that way.
    """
    name = folder.name
    if not name or name in {".", ".."}:
        return False
    return PurePosixPath(video_name).stem.startswith(name)


def sidecar_files(folder: Path, video_name: str) -> list[Path]:
    """Scraper artifacts that belong to one movie: nfo, artwork, subtitles.

    A dedicated movie folder (one video) owns everything inside it, including
    the extrafanart tree.  When the movie shares its folder with other videos --
    Movies/2026 holds sixteen of them -- only files carrying the movie's own name
    belong to it, and the per-folder art directories are left alone: mirroring
    them would drag every neighbour's artwork into this movie's folder.
    """
    if not folder.is_dir():
        return []
    dedicated = dedicated_folder(folder, video_name)
    stem = PurePosixPath(video_name).stem
    if dedicated:
        candidates: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
            dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
            candidates.extend(Path(dirpath) / name for name in sorted(filenames))
    else:
        try:
            candidates = sorted(path for path in folder.iterdir() if path.is_file())
        except OSError:
            return []
    found: list[Path] = []
    for path in candidates:
        name = path.name
        if name.startswith(".") or is_temp_name(name):
            continue
        if PurePosixPath(name).suffix.lower() not in SIDECAR_SUFFIXES:
            continue
        if not dedicated and not name.startswith(stem):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size <= 0:
                continue
        except OSError:
            continue
        found.append(path)
    return sorted(found)


def missing_sidecars(
    cfg: Config,
    rows: Mapping[str, TargetRow],
    favorites: Sequence[Favorite],
) -> list[tuple[str, Path]]:
    """Sidecars of already-mirrored favorites that the target library lacks.

    Only favorites whose video row is done are considered: mirroring artwork for
    a movie that is not there yet only produces empty folders on the target.
    """
    if not cfg.mirror_sidecars or cfg.sidecar_max_files <= 0:
        return []
    root = Path(cfg.sidecar_root)
    done = {row.rel_path for row in rows.values() if row.status == STATUS_DONE}
    wanted: list[tuple[str, Path]] = []
    for item in favorites:
        rel = target_rel(item.path, cfg.source_library_dir, cfg.flatten)
        if rel is None or f"{cfg.target_prefix}/{rel}" not in done:
            continue
        folder = root / PurePosixPath(rel).parent
        try:
            folder_rel = folder.relative_to(root).as_posix()
        except ValueError:
            continue
        for path in sidecar_files(folder, PurePosixPath(rel).name):
            sub = path.relative_to(folder).as_posix()
            staged_rel = f"{folder_rel}/{sub}"
            if f"{cfg.target_prefix}/{staged_rel}" in rows:
                continue
            wanted.append((staged_rel, path))
    wanted.sort(key=lambda entry: entry[0])
    return wanted


def stage_sidecar(cfg: Config, source: Path, rel: str) -> int:
    """Copy one sidecar into the inbox without ever exposing a partial file."""
    destination = cfg.inbox / rel
    part = Path(str(destination) + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as reader, part.open("wb") as writer:
        shutil.copyfileobj(reader, writer, CHUNK)
        writer.flush()
        os.fsync(writer.fileno())
    expected = source.stat().st_size
    size = part.stat().st_size
    if size != expected:
        part.unlink(missing_ok=True)
        raise SyncError(f"short copy for sidecar {rel}: got {size}, expected {expected}")
    os.replace(part, destination)
    fsync_dir(destination.parent)
    return size


def run_sidecars(
    cfg: Config,
    rows: Mapping[str, TargetRow],
    favorites: Sequence[Favorite],
) -> int:
    """Stage a batch of missing sidecars and return how many were staged."""
    pending = missing_sidecars(cfg, rows, favorites)
    if not pending:
        return 0
    staged = 0
    staged_bytes = 0
    for rel, path in pending:
        if staged >= cfg.sidecar_max_files or staged_bytes >= cfg.sidecar_max_bytes:
            break
        try:
            size = path.stat().st_size
            free = shutil.disk_usage(existing_ancestor(cfg.inbox)).free
        except OSError as exc:
            LOG.warning("sidecar stat failed for %s: %s", rel, exc)
            continue
        if not disk_ok(free, size, cfg.reserve_bytes):
            LOG.warning(
                "waiting: free=%s need=%s reserve=%s for sidecar %s",
                format_bytes(free),
                format_bytes(size),
                format_bytes(cfg.reserve_bytes),
                rel,
            )
            break
        try:
            staged_bytes += stage_sidecar(cfg, path, rel)
        except (OSError, SyncError) as exc:
            LOG.warning("sidecar staging failed for %s: %s", rel, exc)
            continue
        staged += 1
    if staged:
        LOG.info(
            "staged %d sidecar(s) totalling %s; pending=%d",
            staged,
            format_bytes(staged_bytes),
            len(pending) - staged,
        )
    return staged


def target_stats(
    cfg: Config,
    rows: Mapping[str, TargetRow],
    favorites: Sequence[Favorite],
) -> dict[str, int]:
    """Count mirrored favorites separately from the sidecar rows beside them."""
    videos = 0
    for item in favorites:
        rel = target_rel(item.path, cfg.source_library_dir, cfg.flatten)
        if rel is None:
            continue
        row = rows.get(f"{cfg.target_prefix}/{rel}")
        if row is not None and row.status == STATUS_DONE:
            videos += 1
    done = sum(1 for row in rows.values() if row.status == STATUS_DONE)
    return {"videos": videos, "sidecars": max(0, done - videos)}


def active_rows(rows: Mapping[str, TargetRow]) -> list[TargetRow]:
    return [row for row in rows.values() if row.status in ACTIVE_FILE_STATUSES]


def select_candidate(
    favorites: Iterable[Favorite],
    rows: Mapping[str, TargetRow],
    cfg: Config,
    now: datetime,
    skipped: Mapping[str, dict] | None = None,
) -> tuple[tuple[Favorite, str] | None, list[str]]:
    candidates: list[tuple[Favorite, str]] = []
    manual: list[str] = []
    for favorite in favorites:
        rel = target_rel(favorite.path, cfg.source_library_dir, cfg.flatten)
        if rel is None:
            continue
        skip_entry = (skipped or {}).get(favorite.item_id)
        if skip_entry is not None and int(skip_entry.get("size") or -1) == favorite.size:
            continue
        target = f"{cfg.target_prefix}/{rel}"
        row = rows.get(target)
        if row is None:
            candidates.append((favorite, rel))
            continue
        if row.status == STATUS_DONE:
            if row.size == favorite.size:
                continue
            manual.append(target)
            continue
        if row.status in ACTIVE_FILE_STATUSES:
            continue
        if row.status == STATUS_FAILED:
            when = parse_dt(row.next_attempt_at)
            if when is not None and when > now:
                continue
            candidates.append((favorite, rel))
            continue
        if row.status == STATUS_SKIPPED:
            manual.append(target)
            continue
        candidates.append((favorite, rel))

    if cfg.order == "size_asc":
        candidates.sort(key=lambda item: (item[0].size, item[1]))
    elif cfg.order == "size_desc":
        candidates.sort(key=lambda item: (-item[0].size, item[1]))
    elif cfg.order == "newest":
        candidates.sort(key=lambda item: (item[0].date_created, item[1]), reverse=True)
    else:
        candidates.sort(key=lambda item: item[1])
    return (candidates[0] if candidates else None), manual


def cleanup_stale_parts(cfg: Config) -> None:
    cutoff = time.time() - cfg.part_ttl_seconds
    for part in partial_paths(cfg):
        try:
            if part.stat().st_mtime < cutoff:
                part.unlink()
                LOG.info("removed stale partial: %s", part)
                prune_empty_dirs(cfg.inbox, part.parent)
        except OSError as exc:
            LOG.warning("could not remove stale partial %s: %s", part, exc)


def cleanup_stuck_done(cfg: Config, rows: Mapping[str, TargetRow]) -> None:
    inbox = cfg.inbox.resolve()
    for row in rows.values():
        if row.status != STATUS_DONE or row.source_deleted_at or not row.source_path:
            continue
        path = Path(row.source_path)
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not is_relative_to(resolved, inbox):
            continue
        try:
            stat = resolved.stat()
        except OSError:
            continue
        if stat.st_size != row.size:
            continue
        if time.time() - stat.st_mtime < cfg.stuck_done_seconds:
            continue
        try:
            resolved.unlink()
            LOG.info("removed leftover inbox file for done row: %s", resolved)
            prune_empty_dirs(cfg.inbox, resolved.parent)
        except OSError as exc:
            LOG.warning("could not remove leftover %s: %s", resolved, exc)


def cleanup_stuck_failed(cfg: Config, rows: Mapping[str, TargetRow]) -> None:
    inbox = cfg.inbox.resolve()
    for row in rows.values():
        if row.status != STATUS_FAILED or not row.source_path:
            continue
        if row.attempts < cfg.max_attempts:
            continue
        path = Path(row.source_path)
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not is_relative_to(resolved, inbox):
            continue
        try:
            stat = resolved.stat()
        except OSError:
            continue
        if time.time() - stat.st_mtime < cfg.stuck_failed_seconds:
            continue
        try:
            rel = resolved.relative_to(inbox)
        except ValueError:
            continue
        destination = cfg.quarantine / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            destination = destination.with_name(f"{destination.name}.{int(time.time())}")
        try:
            os.replace(resolved, destination)
            LOG.warning("quarantined failed inbox file: %s -> %s", resolved, destination)
            prune_empty_dirs(cfg.inbox, resolved.parent)
        except OSError as exc:
            LOG.warning("could not quarantine %s: %s", resolved, exc)


def prune_empty_dirs(root: Path, start: Path) -> None:
    current = start
    while current != root and is_relative_to(current, root):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def write_status(cfg: Config, **fields: object) -> None:
    payload: dict[str, object] = {}
    previous: object = None
    try:
        previous = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if isinstance(previous, dict):
        for key, value in previous.items():
            if key not in ("updated_at", "pid"):
                payload[key] = value
    # Live values are written after the inherited ones: the merge exists to
    # carry counters forward, not to let a reserve raised in sync.env keep
    # advertising the previous process's value in status.json.
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    payload["pid"] = os.getpid()
    payload["reserve_bytes"] = cfg.reserve_bytes
    payload.update(fields)
    temporary = cfg.status_path.with_name(cfg.status_path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, cfg.status_path)
        fsync_dir(cfg.status_path.parent)
    except OSError as exc:
        LOG.warning("could not write status file %s: %s", cfg.status_path, exc)


def content_range_start(value: str) -> int | None:
    if not value.startswith("bytes "):
        return None
    range_part = value[6:].split("/", 1)[0]
    start = range_part.split("-", 1)[0]
    try:
        return int(start)
    except ValueError:
        return None


def skip_registry_path(cfg: Config) -> Path:
    return cfg.state_dir / "skipped.json"


def load_skipped(cfg: Config) -> dict[str, dict]:
    """Favorites that failed the integrity check and must not be retried."""
    path = skip_registry_path(cfg)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items() if isinstance(value, dict)}


def save_skipped(cfg: Config, entries: Mapping[str, dict]) -> None:
    path = skip_registry_path(cfg)
    tmp = path.with_suffix(".json.part")
    try:
        tmp.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        LOG.warning("could not persist %s: %s", path, exc)


def record_skip(cfg: Config, favorite: Favorite, rel: str, reason: str) -> None:
    entries = load_skipped(cfg)
    entries[favorite.item_id] = {
        "path": rel,
        "size": favorite.size,
        "reason": reason,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_skipped(cfg, entries)


def mp4_integrity_problem(path: Path) -> str | None:
    """Describe why an ISO base media file is truncated, or return None."""
    try:
        total = path.stat().st_size
    except OSError as exc:
        return f"cannot stat: {exc}"
    seen_ftyp = False
    seen_index = False
    offset = 0
    try:
        handle = path.open("rb")
    except OSError as exc:
        return f"cannot open: {exc}"
    junk = ""
    with handle:
        while offset + 8 <= total:
            handle.seek(offset)
            header = handle.read(8)
            if len(header) < 8:
                junk = f"box header truncated at offset {offset}"
                break
            box_size = int.from_bytes(header[0:4], "big")
            box_type = header[4:8]
            header_len = 8
            if box_size == 1:
                extra = handle.read(8)
                if len(extra) < 8:
                    junk = f"64-bit box size truncated at offset {offset}"
                    break
                box_size = int.from_bytes(extra, "big")
                header_len = 16
            elif box_size == 0:
                box_size = total - offset
            if not all(32 <= byte < 127 for byte in box_type):
                if not seen_ftyp:
                    return f"invalid box type at offset {offset}"
                junk = f"invalid box type at offset {offset}"
                break
            name = box_type.decode("ascii")
            if box_size < header_len:
                if not seen_ftyp:
                    return f"invalid {name} box size {box_size} at offset {offset}"
                junk = f"invalid {name} box size {box_size} at offset {offset}"
                break
            end = offset + box_size
            if end > total:
                if box_type not in KNOWN_BOX_TYPES:
                    # Filler that happens to look like a header, not a real box.
                    junk = f"invalid {name} box size {box_size} at offset {offset}"
                    break
                return f"{name} box declares {box_size} B at offset {offset}, {end - total} B past EOF"
            if box_type == b"ftyp":
                seen_ftyp = True
            elif box_type in {b"moov", b"moof"}:
                seen_index = True
            offset = end
    if not seen_ftyp:
        return "no ftyp box; not an ISO base media file"
    if not seen_index:
        return "no moov/moof atom; the file was truncated before its index was written"
    if junk and total - offset > TRAILING_LIMIT:
        return f"{junk}; {total - offset} B of trailing data"
    return None


def integrity_problem(cfg: Config, path: Path) -> str | None:
    if cfg.integrity_check == "off":
        return None
    if path.suffix.lower() not in MP4_FAMILY:
        return None
    return mp4_integrity_problem(path)


def quarantine_staged(cfg: Config, path: Path, rel: str) -> Path:
    target = cfg.quarantine / (rel + ".bad")
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(path, target)
    fsync_dir(target.parent)
    prune_empty_dirs(cfg.inbox, path.parent)
    return target


def download(cfg: Config, favorite: Favorite, rel: str) -> str:
    destination = cfg.inbox / rel
    part = Path(str(destination) + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True)

    if destination.exists():
        if destination.stat().st_size == favorite.size:
            problem = integrity_problem(cfg, destination)
            if problem is None:
                return "exists"
            target = quarantine_staged(cfg, destination, rel)
            record_skip(cfg, favorite, rel, problem)
            LOG.error("integrity check failed for %s: %s; quarantined at %s", rel, problem, target)
            return "quarantined"
        destination.unlink()

    part_size = part.stat().st_size if part.exists() else 0
    offset = resume_offset(favorite.size, part_size)
    if part.exists() and offset == 0 and part_size > 0:
        part.unlink()
    if offset == favorite.size:
        os.replace(part, destination)
        fsync_dir(destination.parent)
        return "resumed-complete"

    url = f"{cfg.jellyfin_url}/Videos/{urllib.parse.quote(favorite.item_id)}/stream?static=true"
    for _ in range(2):
        headers = {
            "Authorization": f"MediaBrowser Token={cfg.jellyfin_token}",
            "Accept": "*/*",
        }
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and offset:
                LOG.warning("Jellyfin rejected Range for %s; restarting from zero", rel)
                part.unlink(missing_ok=True)
                offset = 0
                continue
            raise SyncError(f"Jellyfin returned HTTP {exc.code} for {rel}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise SyncError(f"Jellyfin download failed for {rel}: {exc}") from exc

        with response:
            status = int(getattr(response, "status", 200))
            if status not in {200, 206}:
                raise SyncError(f"unexpected HTTP {status} while downloading {rel}")
            if status == 200 and offset:
                LOG.warning("Jellyfin ignored Range for %s; restarting from zero", rel)
                offset = 0
            if status == 206:
                start = content_range_start(str(response.headers.get("Content-Range") or ""))
                if start is not None and start != offset:
                    LOG.warning("unexpected Content-Range for %s (%s); restarting", rel, start)
                    offset = 0
            mode = "ab" if offset else "wb"
            total = offset
            last_log = time.monotonic()
            try:
                with part.open(mode) as handle:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
                        total += len(chunk)
                        if time.monotonic() - last_log >= 30:
                            LOG.info(
                                "downloading %s: %s / %s (%.1f%%)",
                                rel,
                                format_bytes(total),
                                format_bytes(favorite.size),
                                100.0 * total / favorite.size,
                            )
                            last_log = time.monotonic()
                    handle.flush()
                    os.fsync(handle.fileno())
            except (OSError, TimeoutError) as exc:
                raise SyncError(f"download interrupted for {rel}: {exc}") from exc
        if part.stat().st_size != favorite.size:
            raise SyncError(f"size mismatch for {rel}: got {part.stat().st_size}, expected {favorite.size}")
        os.replace(part, destination)
        fsync_dir(destination.parent)
        problem = integrity_problem(cfg, destination)
        if problem:
            target = quarantine_staged(cfg, destination, rel)
            record_skip(cfg, favorite, rel, problem)
            LOG.error("integrity check failed for %s: %s; quarantined at %s", rel, problem, target)
            return "quarantined"
        return "downloaded"
    raise SyncError(f"Range resume failed for {rel}")


_INBOX_NOTE = {"count": -1}


def note_inbox(count: int, first: str) -> None:
    """Log the inbox backlog once per size change instead of every poll."""
    if _INBOX_NOTE["count"] == count:
        return
    _INBOX_NOTE["count"] = count
    LOG.info("waiting: inbox already has %d regular file(s), first=%s", count, first)


def run_once(cfg: Config) -> bool:
    rows = load_rows(cfg)
    load_watch_source(cfg)
    favorites = fetch_favorites(cfg)
    skipped = load_skipped(cfg)
    now = datetime.now(timezone.utc)
    stats = target_stats(cfg, rows, favorites)

    cleanup_stale_parts(cfg)
    cleanup_stuck_done(cfg, rows)
    cleanup_stuck_failed(cfg, rows)
    partials = partial_paths(cfg)

    regular = inbox_regular_files(cfg)
    if regular:
        note_inbox(len(regular), regular[0])
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            inbox_files=len(regular),
            partials=len(partials),
            last_error="",
        )
        # The watch source is draining this batch; poll at the active cadence so
        # the next batch of sidecars leaves as soon as the inbox empties.  A
        # 700-file backlog at the idle cadence would take an hour of pure sleep.
        return True
    _INBOX_NOTE["count"] = -1

    active = active_rows(rows)
    if active:
        LOG.info("waiting: %d library file(s) are active, first=%s", len(active), active[0].rel_path)
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            active=len(active),
            partials=len(partials),
            last_error="",
        )
        return False

    candidate, manual = select_candidate(favorites, rows, cfg, now, skipped)
    partial_rels = {rel for part in partials if (rel := part_rel(part, cfg.inbox)) is not None}
    if partials and (candidate is None or candidate[1] not in partial_rels):
        by_rel = {
            rel: favorite
            for favorite in favorites
            if (rel := target_rel(favorite.path, cfg.source_library_dir, cfg.flatten)) is not None
        }
        alt, _ = select_candidate(
            [by_rel[rel] for rel in partial_rels if rel in by_rel],
            rows,
            cfg,
            now,
            skipped,
        )
        if alt is not None:
            candidate = alt

    if candidate is None:
        # Every video is mirrored, so there is room in the inbox for the scraper
        # output that belongs next to them.  Videos keep priority: this branch
        # only runs when no favorite is waiting to be downloaded.
        sidecars = run_sidecars(cfg, rows, favorites)
        if sidecars:
            write_status(
                cfg,
                favorites=len(favorites),
                done=stats["videos"],
                sidecars=stats["sidecars"],
                inbox_files=sidecars,
                sidecars_staged=sidecars,
                partials=len(partials),
                last_error="",
            )
            return True
        LOG.info(
            "idle: no candidate (favorites=%d done=%d manual=%d partials=%d quarantined=%d)",
            len(favorites),
            sum(1 for row in rows.values() if row.status == STATUS_DONE),
            len(manual),
            len(partials),
            len(skipped),
        )
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            manual=manual[:20],
            inbox_files=0,
            partials=len(partials),
            quarantined=len(skipped),
            last_error="",
        )
        return False

    favorite, rel = candidate
    part = Path(str(cfg.inbox / rel) + ".part")
    others = [candidate_part for candidate_part in partials if candidate_part != part]
    if others:
        LOG.info("waiting: partial for another file exists: %s", others[0])
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            candidate=rel,
            partials=len(partials),
            last_error="",
        )
        return False

    part_size = part.stat().st_size if part.exists() else 0
    need = needed_bytes(favorite.size, part_size)
    free = shutil.disk_usage(cfg.inbox).free
    if not disk_ok(free, need, cfg.reserve_bytes):
        LOG.warning(
            "waiting: free=%s need=%s reserve=%s for %s",
            format_bytes(free),
            format_bytes(need),
            format_bytes(cfg.reserve_bytes),
            rel,
        )
        # A video held back by the reserve must not hold back the artwork that
        # belongs next to already-mirrored videos: a sidecar batch is a few
        # hundred KiB and run_sidecars() applies the same reserve check itself.
        sidecars = run_sidecars(cfg, rows, favorites)
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            candidate=rel,
            free_bytes=free,
            needed_bytes=need,
            reserve_bytes=cfg.reserve_bytes,
            inbox_files=sidecars,
            sidecars_staged=sidecars,
            last_error="",
        )
        return bool(sidecars)

    if cfg.dry_run:
        LOG.info("dry-run: would download %s (%s) -> %s", favorite.name, format_bytes(favorite.size), rel)
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            candidate=rel,
            free_bytes=free,
            needed_bytes=need,
            dry_run=True,
            last_error="",
        )
        return False

    LOG.info(
        "downloading %s (%s) -> %s (free=%s reserve=%s)",
        favorite.name,
        format_bytes(favorite.size),
        rel,
        format_bytes(free),
        format_bytes(cfg.reserve_bytes),
    )
    result = download(cfg, favorite, rel)
    if result == "quarantined":
        write_status(
            cfg,
            favorites=len(favorites),
            done=stats["videos"],
            sidecars=stats["sidecars"],
            candidate=rel,
            last_result=result,
            quarantined=len(load_skipped(cfg)),
            last_error=f"integrity check failed: {rel}",
        )
        return True
    LOG.info("staged %s (%s); waiting for LibraryWorker", rel, result)
    write_status(
        cfg,
        favorites=len(favorites),
        done=stats["videos"],
        sidecars=stats["sidecars"],
        candidate=rel,
        last_result=result,
        quarantined=len(skipped),
        free_bytes=shutil.disk_usage(cfg.inbox).free,
        last_error="",
    )
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mirror Jellyfin favorites into a tg-copy watch-source inbox")
    parser.add_argument("--once", action="store_true", help="run a single scheduling pass and exit")
    parser.add_argument("--dry-run", action="store_true", help="select a candidate and print it without downloading")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    try:
        cfg = load_config()
    except SyncError as exc:
        LOG.error("configuration error: %s", exc)
        return 2
    if args.dry_run:
        cfg = replace(cfg, dry_run=True)

    try:
        cfg.inbox.mkdir(parents=True, exist_ok=True)
        cfg.quarantine.mkdir(parents=True, exist_ok=True)
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOG.error("could not create runtime directories: %s", exc)
        return 2

    lock_handle = open(cfg.lock_path, "w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("another instance already holds %s; exiting", cfg.lock_path)
            return 0

        processed = 0
        while True:
            failed = False
            try:
                worked = run_once(cfg)
            except SyncError as exc:
                LOG.error("run failed: %s", exc)
                write_status(cfg, last_error=str(exc))
                if args.once:
                    return 1
                worked = False
                failed = True
            except Exception as exc:
                LOG.exception("unexpected run failure: %s", exc)
                write_status(cfg, last_error=f"{type(exc).__name__}: {exc}")
                if args.once:
                    return 1
                worked = False
                failed = True

            if worked:
                processed += 1
            if args.once:
                return 0
            if cfg.max_files_per_run and processed >= cfg.max_files_per_run:
                LOG.info("reached MAX_FILES_PER_RUN=%d; exiting", cfg.max_files_per_run)
                return 0
            if worked:
                delay = cfg.poll_active_seconds
            elif failed:
                delay = min(cfg.error_retry_seconds, cfg.poll_idle_seconds)
            else:
                delay = cfg.poll_idle_seconds
            time.sleep(delay)
    finally:
        lock_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
