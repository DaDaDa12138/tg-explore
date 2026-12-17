#!/usr/bin/env python3
"""Move one completed qBittorrent item into the single Amane ready slot.

qBittorrent downloads directly into /downloads (no temp copy).  Amane must
never watch that directory: a completed item is atomically renamed to
/mnt/qb/ready only after it is stable, complete and the capacity status file
says there is enough headroom.  This removes the partial-copy race that caused
the previous SCOP-930 incident.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

GiB = 1024**3


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


QB_URL = os.environ.get("QB_URL", "http://127.0.0.1:8080").rstrip("/")
QB_USER = os.environ.get("QB_USER", "admin")
QB_PASS = os.environ.get("QB_PASS", "")
QB_CONTAINER = os.environ.get("QB_CONTAINER", "qbittorrent")
DOWNLOAD_ROOT = Path(os.environ.get("QB_DOWNLOAD_ROOT", "/mnt/qb/download"))
READY_ROOT = Path(os.environ.get("QB_READY_ROOT", "/mnt/qb/ready"))
STATUS_PATH = Path(
    os.environ.get("CAPACITY_STATUS_PATH", "/run/media-capacity/status.json")
)
STATE_PATH = Path(
    os.environ.get("QB_HANDOFF_STATE_PATH", "/opt/qbittorrent/handoff_state.json")
)
HANDOFF_EVENTS = Path(
    os.environ.get("QB_HANDOFF_EVENTS_PATH", "/opt/qbittorrent/handoff_events.jsonl")
)
HANDOFF_PENDING = Path(
    os.environ.get("QB_HANDOFF_PENDING_PATH", "/opt/qbittorrent/handoff_pending.jsonl")
)
ALERT_LOG = Path(os.environ.get("CAPACITY_ALERT_LOG", "/opt/media-capacity/alerts.log"))

POLL_SECONDS = max(3, env_int("QB_HANDOFF_POLL_SECONDS", 10))
STABLE_SECONDS = max(3, env_int("QB_HANDOFF_STABLE_SECONDS", 10))
SIZE_TOLERANCE = env_int("QB_HANDOFF_SIZE_TOLERANCE", 1024**2)
RESERVE_BYTES = env_int("CAPACITY_RESERVE_BYTES", 15 * GiB)
MIN_MEDIA_BYTES = env_int("QB_HANDOFF_MIN_MEDIA_BYTES", 8 * 1024**2)
READY_STALE_MIN_BYTES = env_int("QB_HANDOFF_READY_MIN_BYTES", 50 * 1024**2)
READY_STALE_SECONDS = max(60, env_int("QB_HANDOFF_READY_STALE_SECONDS", 900))
READY_MARKER_GRACE_SECONDS = max(60, env_int("QB_HANDOFF_READY_MARKER_GRACE_SECONDS", 900))
READY_STALE_ROOT = Path(
    os.environ.get("QB_READY_STALE_ROOT", str(READY_ROOT.parent / "ready-stale"))
)
ORPHAN_PARTIAL_SECONDS = max(60, env_int("QB_HANDOFF_ORPHAN_PARTIAL_SECONDS", 300))
INVALID_ROOT = Path(
    os.environ.get("QB_INVALID_ROOT", str(DOWNLOAD_ROOT.parent / "invalid"))
)
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "/usr/bin/ffprobe")
FFPROBE_TIMEOUT = max(5, env_int("QB_HANDOFF_FFPROBE_TIMEOUT", 60))
VIDEO_EXTENSIONS = {
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".rmvb",
    ".ts",
    ".webm",
    ".wmv",
}


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%S%z"), message, flush=True)


def read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text())
        return raw if isinstance(raw, dict) else default
    except (OSError, ValueError):
        return default


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True))
    os.replace(tmp, path)


def alert(key: str, message: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {message}"
    log("ALERT " + message)
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ALERT_LOG.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    subprocess.run(
        ["logger", "-t", "qb-handoff", message],
        check=False,
        capture_output=True,
        timeout=10,
    )


def docker_status(name: str) -> str:
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", name],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return "missing"
    if proc.returncode != 0:
        return "missing"
    return (proc.stdout.strip().splitlines() or ["unknown"])[-1]


def safe_name(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and "/" not in name and "\x00" not in name


def tree_size(path: Path) -> tuple[int, int]:
    """Return (bytes, newest mtime_ns) without following symlinks."""
    try:
        st = path.lstat()
    except OSError:
        return 0, 0
    if stat.S_ISLNK(st.st_mode):
        return 0, 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size, st.st_mtime_ns
    if not stat.S_ISDIR(st.st_mode):
        return 0, 0
    total = 0
    newest = st.st_mtime_ns
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            child = Path(dirpath) / name
            try:
                fst = child.lstat()
            except OSError:
                continue
            if stat.S_ISREG(fst.st_mode):
                total += fst.st_size
                newest = max(newest, fst.st_mtime_ns)
    return total, newest


def largest_file_size(path: Path) -> int:
    """Return the largest regular-file size in ``path`` (0 if none)."""
    try:
        st = path.lstat()
    except OSError:
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    largest = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            child = Path(dirpath) / name
            try:
                fst = child.lstat()
            except OSError:
                continue
            if stat.S_ISREG(fst.st_mode):
                largest = max(largest, fst.st_size)
    return largest


def torrent_rel_path(name: str) -> Path | None:
    """Return a safe torrent-relative path, or None for traversal/absolute names."""
    raw = str(name or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        return None
    rel = Path(raw)
    if rel.is_absolute() or any(part in {"", ".", ".."} for part in rel.parts):
        return None
    return rel


def resolve_torrent_file(source: Path, name: str) -> Path | None:
    """Resolve a qB file name to a regular file inside ``source``.

    qB reports names relative to the torrent root.  For multi-file torrents the
    name usually includes the root directory (``NACT-205/video.mp4``) while
    ``content_path`` already points at that root.  Try both layouts, but never
    follow a path outside ``source`` or a symlink.
    """
    rel = torrent_rel_path(name)
    if rel is None:
        return None
    if source.is_file():
        return source if rel.name == source.name else None
    if not source.is_dir():
        return None
    root = source.resolve()
    candidates = [source / rel, source.parent / rel]
    if len(rel.parts) > 1:
        candidates.append(source / Path(*rel.parts[1:]))
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved == root or root not in resolved.parents:
            continue
        if candidate.is_symlink():
            continue
        try:
            st = candidate.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            return candidate
    return None


def selected_actual_size(
    source: Path, selected: list[dict[str, Any]]
) -> tuple[int, int]:
    """Return (bytes, newest mtime) for selected qB files only.

    The whole directory can contain a 2 MB priority=0 ad next to the real
    video.  Comparing that directory size with the sum of selected qB files
    makes every such torrent fail with a permanent size mismatch.
    """
    total = 0
    newest = 0
    seen: set[str] = set()
    for entry in selected:
        if int(entry.get("priority", 1) or 0) == 0:
            continue
        path = resolve_torrent_file(source, str(entry.get("name", "")))
        if path is None:
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            st = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or path.is_symlink():
            continue
        total += st.st_size
        newest = max(newest, st.st_mtime_ns)
    return total, newest


def probe_selected_media(
    source: Path, selected: list[dict[str, Any]]
) -> tuple[bool, str]:
    """Reject a completed torrent whose selected video has no readable stream.

    ``LIBRARY_VERIFY_MODE=sample`` only hashes three ranges, so a file with a
    missing ``moov`` atom can still pass upload verification and only fail
    later in Jellyfin.  Probe the container header locally before handoff.
    Small priority!=0 sample clips are ignored; the real media file must be
    above ``MIN_MEDIA_BYTES``.  A missing ffprobe fails open with a log entry
    rather than blocking every download.
    """
    for entry in selected:
        if int(entry.get("priority", 1) or 0) == 0:
            continue
        path = resolve_torrent_file(source, str(entry.get("name", "")))
        if path is None or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            st = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size < MIN_MEDIA_BYTES:
            continue
        try:
            proc = subprocess.run(
                [
                    FFPROBE_BIN,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "default=nw=1:nk=1",
                    str(path),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=FFPROBE_TIMEOUT,
            )
        except FileNotFoundError:
            log(f"ffprobe not found at {FFPROBE_BIN}; skipping media probe")
            return True, "ffprobe unavailable"
        except subprocess.TimeoutExpired:
            return False, f"{path.name}: ffprobe timeout"
        except OSError as exc:
            log(f"ffprobe failed to start for {path}: {exc}")
            return True, f"ffprobe unavailable: {exc}"
        output = (proc.stdout or "").strip()
        if proc.returncode != 0 or "video" not in output.lower():
            detail = (proc.stderr or output or "no video stream").strip()
            detail = detail.splitlines()[0][:200]
            return False, f"{path.name}: {detail}"
    return True, "ok"


def quarantine_invalid(
    source: Path,
    hash_: str,
    client: Any,
    state: dict[str, Any],
    reason: str,
) -> tuple[bool, str]:
    """Move the invalid source aside, then remove its qB record.

    Moving first keeps the bytes safe if qB deletion fails.  qB is told not to
    delete files, so the quarantine directory remains available for manual
    inspection or a later re-download.
    """
    try:
        INVALID_ROOT.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())
        dest = INVALID_ROOT / f"{source.name}.{stamp}"
        while dest.exists():
            stamp += 1
            dest = INVALID_ROOT / f"{source.name}.{stamp}"
        os.replace(source, dest)
    except OSError as exc:
        alert("invalid:" + hash_[:16], f"invalid media move failed for {source}: {exc}")
        return False, f"quarantine move failed: {exc}"
    state.pop(hash_, None)
    write_json(STATE_PATH, state)
    if not client.delete(hash_):
        alert(
            "invalid:" + hash_[:16],
            f"invalid media quarantined at {dest}, but qB delete failed",
        )
        return False, f"qB delete failed after quarantine at {dest}"
    alert(
        "invalid:" + hash_[:16],
        f"quarantined invalid media {source} -> {dest}: {reason}",
    )
    return True, str(dest)


def marker_file_identities(
    root: Path, selected: list[dict[str, Any]], *, limit: int = 64
) -> list[dict[str, Any]]:
    """Return bounded file identities for the selected qB payload.

    The marker is written after the atomic move, so these identities describe
    the actual destination bytes.  If the list is too large or any selected
    file cannot be stat'ed, the marker deliberately carries no file list and
    the watcher treats the origin as unknown.
    """
    identities: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in selected:
        if int(entry.get("priority", 1) or 0) == 0:
            continue
        path = resolve_torrent_file(root, str(entry.get("name", "")))
        if path is None:
            return []
        try:
            st = path.lstat()
        except OSError:
            return []
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return []
        rel = path.name if root.is_file() else path.relative_to(root).as_posix()
        if rel in seen:
            continue
        seen.add(rel)
        identities.append(
            {
                "path": rel,
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
                "dev": int(st.st_dev),
                "ino": int(st.st_ino),
            }
        )
        if len(identities) > limit:
            return []
    return identities


def write_completion_marker(
    path: Path,
    *,
    torrent_hash: str = "",
    torrent_name: str = "",
    torrent_size: int = 0,
    added_on: int = 0,
    completed_at: int = 0,
    files: list[dict[str, Any]] | None = None,
) -> bool:
    """Claim that ``path`` is fully written and ready for tg-copy.

    The watcher only honours this in ``LIBRARY_WATCH_COMPLETION=marker`` mode.
    The claim is written after the atomic handoff move, never before: a crash
    during the move leaves no marker, so the bytes stay unqueued instead of
    being uploaded as a prefix.

    A qB handoff also records a bounded origin identity.  It is deliberately
    metadata-only: no download path, magnet, credentials or qB control data.
    The watcher copies this to the job for traceability; it is not an
    authorization to delete or re-add the torrent.
    """
    marker = path / ".tgcopy-done" if path.is_dir() else path.with_name(path.name + ".tgcopy-done")
    payload: dict[str, Any] = {"kind": "qb-handoff", "name": path.name, "at": time.time()}
    if torrent_hash:
        payload.update(
            {
                "torrent_hash": str(torrent_hash),
                "torrent_name": str(torrent_name or path.name),
                "torrent_size": int(torrent_size or 0),
                "added_on": int(added_on or 0),
                "completed_at": int(completed_at or 0),
            }
        )
        if files:
            payload["files"] = files
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_name(marker.name + ".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True))
        os.replace(tmp, marker)
        return True
    except OSError as exc:
        log(f"failed to write completion marker for {path}: {exc}")
        return False


def handoff_event_payload(
    *, torrent_hash: str, added_on: int, size: int, completed_at: int, marker: Path
) -> dict[str, Any]:
    """Build the private, bounded event identity for one handoff generation."""
    return {
        "ts": int(time.time()),
        "event": "handoff_committed",
        "event_id": f"{torrent_hash}:{int(added_on or 0)}:handoff_committed",
        "hash": str(torrent_hash),
        "added_on": int(added_on or 0),
        "size": int(size or 0),
        "completed_at": int(completed_at or 0),
        "marker": str(marker),
    }


def _append_event(payload: dict[str, Any]) -> bool:
    try:
        HANDOFF_EVENTS.parent.mkdir(parents=True, exist_ok=True)
        with HANDOFF_EVENTS.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError as exc:
        log(f"failed to append handoff event for {str(payload.get('hash') or '')[:12]}: {exc}")
        return False


def append_handoff_event(
    *, torrent_hash: str, added_on: int, size: int, completed_at: int, marker: Path
) -> bool:
    """Append a private, bounded handoff-commit event after marker persistence."""
    return _append_event(
        handoff_event_payload(
            torrent_hash=torrent_hash,
            added_on=added_on,
            size=size,
            completed_at=completed_at,
            marker=marker,
        )
    )


def queue_handoff_event(payload: dict[str, Any]) -> bool:
    """Persist an event before the state transition; replay after a crash."""
    try:
        HANDOFF_PENDING.parent.mkdir(parents=True, exist_ok=True)
        with HANDOFF_PENDING.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError as exc:
        log(f"failed to queue handoff event for {str(payload.get('hash') or '')[:12]}: {exc}")
        return False


def ack_handoff_pending(payload: dict[str, Any]) -> bool:
    """Remove a delivered event from the pending outbox by event_id."""
    if not HANDOFF_PENDING.exists():
        return True
    event_id = str(payload.get("event_id") or "")
    if not event_id:
        return False
    try:
        rows = [
            json.loads(line)
            for line in HANDOFF_PENDING.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        remaining = [row for row in rows if not (isinstance(row, dict) and row.get("event_id") == event_id)]
        tmp = HANDOFF_PENDING.with_name(HANDOFF_PENDING.name + ".tmp")
        tmp.write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in remaining),
            encoding="utf-8",
        )
        os.replace(tmp, HANDOFF_PENDING)
        return True
    except (OSError, ValueError) as exc:
        log(f"failed to acknowledge pending handoff event: {exc}")
        return False


def flush_handoff_pending() -> int:
    """Replay pending events; at-least-once delivery is idempotent downstream."""
    if not HANDOFF_PENDING.exists():
        return 0
    try:
        rows = [
            json.loads(line)
            for line in HANDOFF_PENDING.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, ValueError) as exc:
        log(f"failed to read pending handoff events: {exc}")
        return 0
    delivered = 0
    remaining: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict) and _append_event(row):
            delivered += 1
        elif isinstance(row, dict):
            remaining.append(row)
    try:
        tmp = HANDOFF_PENDING.with_name(HANDOFF_PENDING.name + ".tmp")
        tmp.write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in remaining),
            encoding="utf-8",
        )
        os.replace(tmp, HANDOFF_PENDING)
    except OSError as exc:
        log(f"failed to rewrite pending handoff events: {exc}")
    return delivered


def remove_orphan_partials(active_hashes: set[str]) -> int:
    """Delete qB ``.<hash>.parts`` files whose torrent is no longer known.

    qB leaves these partial files in the download root for priority=0
    placeholders.  Once the torrent record is deleted after handoff they are
    unreachable by every other cleanup path and accumulate forever.
    """
    removed = 0
    now = time.time()
    try:
        candidates = list(DOWNLOAD_ROOT.glob(".*.parts"))
    except OSError:
        return 0
    for path in candidates:
        name = path.name[1:-6]
        if len(name) != 40 or any(c not in "0123456789abcdefABCDEF" for c in name):
            continue
        if name.lower() in active_hashes:
            continue
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or now - st.st_mtime < ORPHAN_PARTIAL_SECONDS:
                continue
            path.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        log(f"removed {removed} orphan qB .parts files")
    return removed


def remove_unselected(source: Path, files: list[dict[str, Any]]) -> int:
    """Delete priority=0 regular files from a moved torrent directory.

    These are the ad/txt placeholders qB was told not to download.  Removing
    them after the atomic move keeps Amane from seeing a fake 2 MB video next
    to the real file.  Failures are logged and never fail the handoff.
    """
    removed = 0
    for entry in files:
        if int(entry.get("priority", 1) or 0) != 0:
            continue
        path = resolve_torrent_file(source, str(entry.get("name", "")))
        if path is None:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            log(f"failed to remove unselected file {path}: {exc}")
    return removed


def has_partial_files(path: Path) -> bool:
    suffixes = (".parts", ".!qB", ".tmp", ".part")
    if path.is_file():
        return path.name.endswith(suffixes)
    for child in path.rglob("*"):
        if child.is_file() and child.name.endswith(suffixes):
            return True
    return False


class QBClient:
    def __init__(self) -> None:
        self.cookie = ""

    def _request(
        self,
        path: str,
        *,
        data: dict[str, str] | None = None,
        timeout: int = 15,
    ) -> tuple[int, str]:
        body = None
        headers = {"Referer": QB_URL + "/"}
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(
            QB_URL + path,
            data=body,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                cookie = response.headers.get("Set-Cookie", "")
                if cookie:
                    self.cookie = cookie.split(";", 1)[0]
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, str(exc)

    def login(self) -> bool:
        status, body = self._request(
            "/api/v2/auth/login",
            data={"username": QB_USER, "password": QB_PASS},
        )
        if status in (200, 204) and body.strip() in {"", "Ok."}:
            return True
        log(f"qB login failed: HTTP {status} {body[:200]}")
        return False

    def torrents(self) -> list[dict[str, Any]]:
        status, body = self._request("/api/v2/torrents/info")
        if status != 200:
            log(f"qB torrents failed: HTTP {status} {body[:200]}")
            return []
        try:
            rows = json.loads(body)
        except ValueError:
            return []
        return rows if isinstance(rows, list) else []

    def files(self, hash_: str) -> list[dict[str, Any]]:
        status, body = self._request(
            "/api/v2/torrents/files?hash=" + urllib.parse.quote(hash_)
        )
        if status != 200:
            log(f"qB files {hash_[:8]} failed: HTTP {status} {body[:200]}")
            return []
        try:
            rows = json.loads(body)
        except ValueError:
            return []
        return rows if isinstance(rows, list) else []

    def delete(self, hash_: str) -> bool:
        status, body = self._request(
            "/api/v2/torrents/delete",
            data={"hashes": hash_, "deleteFiles": "false"},
        )
        if status != 200:
            log(f"qB delete {hash_[:8]} failed: HTTP {status} {body[:200]}")
            return False
        return True


def ready_entries() -> list[Path]:
    try:
        return [
            p for p in READY_ROOT.iterdir()
            if p.name and not p.name.startswith(".")
        ]
    except OSError:
        return []


def marker_only_ready(entry: Path) -> bool:
    """Return whether a ready bundle contains only a trusted qB marker.

    A marker-only directory is the residue after Amane moved the payload.  It
    is still kept for a longer grace period and moved (not deleted) to the
    existing quarantine, so a slow downstream consumer or a crash during its
    own marker write never loses the provenance record.
    """
    if not entry.is_dir():
        return False
    try:
        names = [child.name for child in entry.iterdir()]
    except OSError:
        return False
    if names != [".tgcopy-done"]:
        return False
    try:
        claim = json.loads((entry / ".tgcopy-done").read_text(errors="replace"))
    except (OSError, ValueError):
        return False
    return isinstance(claim, dict) and claim.get("kind") == "qb-handoff"


def quarantine_stale_ready() -> None:
    """Move old placeholder-only ready entries out of the single slot.

    qB can finish an ad-only torrent (for example the 2 MB ``18+游戏大全``
    placeholder).  Moving that into ready used to occupy the slot forever and
    block every real completed video.  A ready entry without any file of at
    least ``READY_STALE_MIN_BYTES`` is not valid media; after a grace period
    move it aside instead of deleting it.  The separate, larger threshold is
    important: a 20 MB fake ``.mp4`` ad is above the 8 MiB handoff minimum but
    is still not a real video, and used to block the single ready slot forever.
    """
    now = time.time()
    for entry in ready_entries():
        marker_only = marker_only_ready(entry)
        size, newest = tree_size(entry)
        # Use the largest single file, not total bytes.  An ad pack can contain
        # hundreds of small PNG/MP4 files totalling gigabytes yet no file large
        # enough for Amane's min_file_size (50 MiB), so it can never produce an
        # upload and would otherwise occupy the ready slot forever.
        if largest_file_size(entry) >= READY_STALE_MIN_BYTES:
            continue
        if entry.is_dir() and not marker_only:
            try:
                names = [child.name for child in entry.iterdir()]
            except OSError:
                continue
            # Empty or all-hidden residue is not proven to be an ad pack;
            # protect it rather than quarantining an unknown marker state.
            if not names or all(name.startswith(".") for name in names):
                continue
        mtime = newest / 1_000_000_000 if newest else now
        grace = max(READY_STALE_SECONDS, READY_MARKER_GRACE_SECONDS) if marker_only else READY_STALE_SECONDS
        if now - mtime < grace:
            continue
        try:
            READY_STALE_ROOT.mkdir(parents=True, exist_ok=True)
            dest = READY_STALE_ROOT / f"{entry.name}.{int(now)}"
            os.replace(entry, dest)
            alert(
                "stale-ready:" + entry.name[:32],
                f"quarantined stale ready entry {entry} ({size} bytes) -> {dest}",
            )
        except OSError as exc:
            log(f"failed to quarantine stale ready entry {entry}: {exc}")


def ready_has_entry() -> bool:
    quarantine_stale_ready()
    return bool(ready_entries())


def capacity_ok(size: int, status: dict[str, Any]) -> tuple[bool, str]:
    """Handoff is a drain step, not an ingress step.

    ``staged`` deliberately includes qB's download directory.  Blocking the
    handoff when that value is above the ingress limit creates a deadlock:
    qB is paused because staged is high, and the completed item that could be
    uploaded (and free space) can never leave download.  The move itself is a
    same-filesystem rename and does not allocate ``size`` bytes; Amane is the
    consumer.  Only the free-space reserve is relevant here.
    """
    free = int(status.get("free", 0) or 0)
    if free < RESERVE_BYTES:
        return False, f"free {free} below reserve {RESERVE_BYTES}"
    return True, "ok"


def find_source(torrent: dict[str, Any]) -> Path | None:
    raw = str(torrent.get("content_path", "") or "")
    if not raw.startswith("/downloads/"):
        return None
    rel = raw[len("/downloads/") :]
    if not rel or rel.startswith("/"):
        return None
    source = (DOWNLOAD_ROOT / rel).resolve()
    root = DOWNLOAD_ROOT.resolve()
    if source != root and root not in source.parents:
        return None
    return source


def run_once(*, dry_run: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"ts": int(time.time()), "action": "idle"}
    if docker_status(QB_CONTAINER) != "running":
        result["action"] = "qB not running"
        return result
    flush_handoff_pending()
    if ready_has_entry():
        result["action"] = "ready slot occupied"
        return result
    status = read_json(STATUS_PATH, {})
    client = QBClient()
    if not client.login():
        result["action"] = "qB login failed"
        return result
    torrents = client.torrents()
    remove_orphan_partials({str(t.get("hash", "")).lower() for t in torrents})
    state = read_json(STATE_PATH, {})
    now = time.time()
    for torrent in torrents:
        progress = float(torrent.get("progress", 0) or 0)
        left = int(torrent.get("amount_left", 0) or 0)
        # A torrent that has all its bytes is done, however qB labels its
        # state: the capacity guard pauses everything as "stoppedDL", which
        # used to leave finished downloads stranded in the download dir.
        if int(torrent.get("size", 0) or 0) <= 0:
            continue
        if not (left == 0 or progress >= 0.999999):
            continue
        if str(torrent.get("state", "")) not in {
            "stoppedUP", "pausedUP", "stoppedDL", "stalledDL", "pausedDL",
        }:
            continue
        hash_ = str(torrent.get("hash", ""))
        if not hash_:
            continue
        source = find_source(torrent)
        if source is None or not source.exists():
            continue
        if has_partial_files(source):
            result["action"] = "partial files present"
            continue
        files = client.files(hash_)
        selected = [
            f for f in files
            if int(f.get("priority", 1) or 0) != 0
        ]
        if not selected:
            result["action"] = "no selected files"
            continue
        expected_size = sum(
            max(0, int(f.get("size", 0) or 0)) for f in selected
        )
        if expected_size <= 0:
            result["action"] = "empty selected files"
            continue
        actual_size, newest = selected_actual_size(source, selected)
        if actual_size < MIN_MEDIA_BYTES:
            result["action"] = f"media too small ({actual_size} bytes)"
            continue
        if abs(actual_size - expected_size) > SIZE_TOLERANCE:
            alert(
                "size:" + hash_[:16],
                f"{torrent.get('name', hash_)} size mismatch "
                f"actual={actual_size} expected={expected_size}",
            )
            result["action"] = "size mismatch"
            continue
        media_ok, media_reason = probe_selected_media(source, selected)
        if not media_ok:
            if dry_run:
                result["action"] = f"would quarantine invalid media: {media_reason}"
                return result
            quarantined, detail = quarantine_invalid(
                source, hash_, client, state, media_reason
            )
            result["action"] = (
                f"invalid media quarantined: {detail}"
                if quarantined
                else f"invalid media: {detail}"
            )
            return result
        ok, reason = capacity_ok(actual_size, status)
        if not ok:
            result["action"] = reason
            continue
        record = state.get(hash_)
        if not isinstance(record, dict):
            state[hash_] = {
                "size": actual_size,
                "mtime": newest,
                "first_seen": now,
                "name": source.name,
            }
            write_json(STATE_PATH, state)
            result["action"] = "recorded stable candidate"
            continue
        if record.get("size") != actual_size or record.get("mtime") != newest:
            state[hash_] = {
                "size": actual_size,
                "mtime": newest,
                "first_seen": now,
                "name": source.name,
            }
            write_json(STATE_PATH, state)
            result["action"] = "candidate changed; reset stability timer"
            continue
        if now - float(record.get("first_seen", now)) < STABLE_SECONDS:
            result["action"] = "waiting for stability"
            continue
        if not safe_name(source.name):
            alert("name:" + hash_[:16], f"unsafe qB content name: {source.name!r}")
            result["action"] = "unsafe name"
            continue
        READY_ROOT.mkdir(parents=True, exist_ok=True)
        dest = READY_ROOT / source.name
        if dest.exists():
            result["action"] = "destination already exists"
            continue
        if dry_run:
            result["action"] = f"would move {source} -> {dest}"
            return result
        try:
            os.replace(source, dest)
        except OSError as exc:
            alert("move:" + hash_[:16], f"handoff move failed for {source}: {exc}")
            result["action"] = "move failed"
            continue
        # os.replace preserves the directory's old mtime.  fail_mover and the
        # ready-stale check need the handoff arrival time, otherwise a freshly
        # handed-off file with an old download mtime looks stale.  A failure to
        # touch is non-fatal: the move already succeeded.
        try:
            os.utime(dest, None)
        except OSError as exc:
            log(f"failed to refresh handoff mtime for {dest}: {exc}")
        marker_ok = write_completion_marker(
            dest,
            torrent_hash=hash_,
            torrent_name=str(torrent.get("name") or dest.name),
            torrent_size=int(torrent.get("size") or 0),
            added_on=int(torrent.get("added_on") or 0),
            completed_at=int(torrent.get("completion_on") or 0),
            files=marker_file_identities(dest, selected),
        )
        payload = handoff_event_payload(
            torrent_hash=hash_,
            added_on=int(torrent.get("added_on") or 0),
            size=int(torrent.get("size") or 0),
            completed_at=int(torrent.get("completion_on") or 0),
            marker=dest / ".tgcopy-done"
            if dest.is_dir()
            else dest.with_name(dest.name + ".tgcopy-done"),
        )
        # Persist the event before mutating state.  A crash after this point
        # leaves a replayable event; a crash before it leaves the moved item
        # and marker for the next iteration, not a fabricated success.
        if marker_ok:
            queue_handoff_event(payload)
        removed = remove_unselected(dest, files)
        state.pop(hash_, None)
        write_json(STATE_PATH, state)
        if marker_ok:
            if _append_event(payload):
                ack_handoff_pending(payload)
        client.delete(hash_)
        log(
            f"handoff moved {source} -> {dest}; "
            f"removed {removed} unselected files"
        )
        result["action"] = f"moved {source.name}"
        return result
    return result


def main() -> int:
    once = "--once" in sys.argv
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        print(json.dumps(run_once(dry_run=True), ensure_ascii=False, indent=2))
        return 0
    log(
        "qB handoff starting: "
        f"download={DOWNLOAD_ROOT} ready={READY_ROOT} stable={STABLE_SECONDS}s"
    )
    while True:
        try:
            result = run_once()
            if once:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
        except Exception as exc:
            log(f"handoff iteration failed: {exc!r}")
            alert("iteration-failed", f"qB handoff iteration failed: {exc!r}")
            if once:
                return 1
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
