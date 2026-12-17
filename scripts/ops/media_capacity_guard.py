#!/usr/bin/env python3
"""Host-side capacity guard for the qBittorrent -> Amane -> tg-copy pipeline.

The guard is intentionally dependency-free so it can run on the Docker host.
It has two independent jobs:

1. Protect the filesystem: stop qBittorrent downloads before free space gets
   critical.
2. Reject an oversized single torrent.

The qBittorrent container is never paused or started by this service.  Which
torrents may run is decided by *fit*: a torrent is admitted only when the bytes
it still owes fit inside ``free - RESERVE_BYTES``, so the guard can never reserve
more room than the disk has.  Torrents that do not fit are parked, which keeps
qB's own queue from promoting them the moment a slot frees.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

GiB = 1024**3


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser()


QB_URL = os.environ.get("QB_URL", "http://127.0.0.1:8080").rstrip("/")
QB_USER = os.environ.get("QB_USER", "admin")
QB_PASS = os.environ.get("QB_PASS", "")
QB_CONTAINER = os.environ.get("QB_CONTAINER", "qbittorrent")
AMANE_CONTAINER = os.environ.get("AMANE_CONTAINER", "amane")
TGCOPY_CONTAINER = os.environ.get("TGCOPY_CONTAINER", "tg-copy")

DOWNLOAD_ROOT = env_path("QB_DOWNLOAD_ROOT", "/mnt/qb/download")
READY_ROOT = env_path("QB_READY_ROOT", "/mnt/qb/ready")
FINISH_ROOT = env_path("FINISH_ROOT", "/mnt/gx/complete/finish")
FAIL_ROOT = env_path("FAIL_ROOT", "/mnt/gx/complete/fail")
CACHE_ROOT = env_path("TGCOPY_CACHE_ROOT", "/opt/tg-copy/data/cache/library")

STATE_PATH = env_path("CAPACITY_STATE_PATH", "/opt/media-capacity/state.json")
STATUS_PATH = env_path("CAPACITY_STATUS_PATH", "/run/media-capacity/status.json")
ALERT_LOG = env_path("CAPACITY_ALERT_LOG", "/opt/media-capacity/alerts.log")
# Alert timestamps live in their own file: run_once writes state.json from a
# snapshot taken at the start of the run, which used to clobber the timestamps
# alert() had just stored and made every alert fire four times in a row.
ALERTS_PATH = env_path("CAPACITY_ALERTS_PATH", "/opt/media-capacity/alerts.json")
COLD_PATH = env_path("CAPACITY_COLD_PATH", "/opt/qbittorrent/cold.json")

PAUSE_BYTES = env_int("CAPACITY_PAUSE_BYTES", 12 * GiB)
RESUME_BYTES = env_int("CAPACITY_RESUME_BYTES", 20 * GiB)
CRITICAL_BYTES = env_int("CAPACITY_CRITICAL_BYTES", 8 * GiB)
RESERVE_BYTES = env_int("CAPACITY_RESERVE_BYTES", 15 * GiB)
MAX_STAGED_BYTES = env_int("CAPACITY_MAX_STAGED_BYTES", 28 * GiB)
MAX_SINGLE_BYTES = env_int("CAPACITY_MAX_SINGLE_BYTES", 20 * GiB)
# Torrents above this size are never handed to qB's queue blindly: the guard
# starts one only when the disk still holds every byte it owes plus the reserve
# and the resume headroom, and stops it again when it cannot.  The hard ceiling
# above is separate: raising it must not let one torrent eat the whole disk.
GATE_ABOVE_BYTES = env_int("CAPACITY_GATE_ABOVE_BYTES", 10 * GiB)
# An oversize torrent was blocked forever in the old list form: even after the
# user freed space it stayed in blocked_hashes with no release date.  Blocks now
# carry a timestamp and expire, so a bigger disk or a changed limit can retry.
BLOCK_TTL_SECONDS = float(env_int("CAPACITY_BLOCK_TTL_SECONDS", 8 * 86400))
# A gated torrent is never deleted by the guard.  It may be user-owned or
# intentionally paused; deleting it (with files) is an operator decision, not
# a capacity action.  Keep the block and its data until the operator resolves
# it.  CAPACITY_OVERSIZE_TTL_SECONDS is retained only as a deprecated config
# key so old env files do not break startup.
PAUSED_STATES = {"stoppedDL", "pausedDL"}
EMERGENCY_BYTES = env_int("CAPACITY_EMERGENCY_BYTES", 5 * GiB)
EMERGENCY_RESUME_BYTES = env_int("CAPACITY_EMERGENCY_RESUME_BYTES", 18 * GiB)
# Space that must stay free on top of the bytes still owed to active torrents
# before downloads are allowed to resume.
RESUME_HEADROOM_BYTES = env_int("CAPACITY_RESUME_HEADROOM_BYTES", 4 * GiB)
PIPELINE_SERVICES = (
    "amane-unraid-stage-mover.service",
    "amane-fail-mover.service",
    "qbittorrent-handoff.service",
)
EMERGENCY_CONTAINERS = ("qbittorrent",)
POLL_SECONDS = max(2, env_int("CAPACITY_POLL_SECONDS", 15))
DU_SECONDS = max(POLL_SECONDS, env_int("CAPACITY_DU_SECONDS", 30))
ALERT_INTERVAL = max(60, env_int("CAPACITY_ALERT_INTERVAL", 1800))
SETTLE_SECONDS = max(3, env_int("CAPACITY_SETTLE_SECONDS", 10))
# qB accepts /torrents/start before the torrent actually leaves stoppedDL.
# Confirm over a short bounded window; an HTTP 200 or one second is not proof.
CONFIRM_POLLS = max(1, env_int("CAPACITY_CONFIRM_POLLS", 5))
CONFIRM_INTERVAL_SECONDS = max(
    0.1, float(os.environ.get("CAPACITY_CONFIRM_INTERVAL_SECONDS", "1"))
)
ADMISSION_MAX_ATTEMPTS = max(1, env_int("CAPACITY_ADMISSION_MAX_ATTEMPTS", 3))
ADMISSION_RETRY_SECONDS = max(
    30, env_int("CAPACITY_ADMISSION_RETRY_SECONDS", 300)
)

ACTIVE_STATES = {
    "downloading",
    "forcedDL",
    "stalledDL",
    "checkingDL",
    "allocated",
    "moving",
}

# A low-water stop must also cover the queue.  Stopping only the single active
# torrent lets qB immediately promote the next queued torrent and keeps writing
# to the full disk in 15-second bursts.
# qB downloads at most max_active_downloads torrents at once.  Reserving space
# for every "active" entry over-reserves massively and makes admission
# oscillate (stop all -> need 0 -> resume -> stop all).
ACTIVE_SLOTS = max(1, int(os.environ.get("CAPACITY_ACTIVE_SLOTS", "1")))

# Legacy cold entries predate the ownership fields.  A near-complete one can
# be adopted explicitly for one generation so the normal single-slot admission
# can finish it; this is not a general bypass for unowned torrents.
ADOPT_LEGACY_NEAR = os.environ.get(
    "CAPACITY_ADOPT_LEGACY_NEAR_COMPLETE", "0"
).strip().lower() in {"1", "true", "yes", "on"}
ADOPT_LEGACY_MAX_LEFT = env_int(
    "CAPACITY_ADOPT_LEGACY_MAX_LEFT", 512 * 1024 * 1024
)
ADOPT_LEGACY_MIN_PROGRESS = float(
    os.environ.get("CAPACITY_ADOPT_LEGACY_MIN_PROGRESS", "0.999")
)

# When the staging area is already above MAX_STAGED_BYTES only torrents that are
# nearly done may start: they shrink the staged total instead of growing it.
FINISH_BYTES = env_int("CAPACITY_FINISH_BYTES", 1 * GiB)
NEAR_PROGRESS = 0.85
NEAR_LEFT_BYTES = 512 * 1024 * 1024

STOPPABLE_STATES = ACTIVE_STATES | {
    "queuedDL",
    "metaDL",
    "forcedMetaDL",
    "checkingResumeData",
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


def run_command(args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def docker_status(name: str) -> str:
    code, out = run_command(
        ["docker", "inspect", "-f", "{{.State.Status}}", name]
    )
    if code != 0:
        return "missing"
    return out.splitlines()[-1].strip() if out else "unknown"


def docker_action(action: str, name: str) -> bool:
    code, out = run_command(["docker", action, name])
    if code != 0:
        log(f"docker {action} {name} failed: {out}")
        return False
    return True


def service_active(unit: str) -> bool:
    code, out = run_command(["systemctl", "is-active", unit])
    return code == 0 and out.strip() == "active"


def systemd_action(action: str, unit: str) -> bool:
    code, out = run_command(["systemctl", action, unit])
    if code != 0:
        log(f"systemctl {action} {unit} failed: {out}")
        return False
    return True


def stop_pipeline(state: dict[str, Any]) -> list[str]:
    """Stop writers that can create new staged copies under disk pressure."""
    stopped: list[str] = list(state.get("stopped_services", []))
    for unit in PIPELINE_SERVICES:
        if service_active(unit):
            if systemd_action("stop", unit):
                if unit not in stopped:
                    stopped.append(unit)
                log(f"emergency stopped {unit}")
    state["stopped_services"] = stopped
    return stopped


def start_pipeline(state: dict[str, Any]) -> list[str]:
    started: list[str] = []
    for unit in list(state.get("stopped_services", [])):
        if not service_active(unit):
            if systemd_action("start", unit):
                started.append(unit)
                log(f"recovered {unit}")
    # Drop markers for units that are running again, even when this pass did
    # not start them (e.g. the operator restarted them manually).  Otherwise
    # the partial-recovery branch keeps firing on a healthy pipeline.
    state["stopped_services"] = [
        u
        for u in state.get("stopped_services", [])
        if u not in started and not service_active(u)
    ]
    return started


def stop_container(name: str, state: dict[str, Any]) -> bool:
    if docker_status(name) != "running":
        return False
    if not docker_action("stop", name):
        return False
    stopped = list(state.get("stopped_containers", []))
    if name not in stopped:
        stopped.append(name)
    state["stopped_containers"] = stopped
    log(f"emergency stopped container {name}")
    return True


def start_container(name: str, state: dict[str, Any]) -> bool:
    if docker_status(name) == "running":
        return False
    if not docker_action("start", name):
        return False
    state["stopped_containers"] = [
        c for c in state.get("stopped_containers", []) if c != name
    ]
    log(f"recovered container {name}")
    return True


def tree_bytes(root: Path, *, allocated: bool = False) -> int:
    """Return regular-file bytes below root without following symlinks.

    qB writes incomplete torrents as sparse files: ``st_size`` can be the full
    torrent size while only a few hundred MB are actually allocated.  Capacity
    decisions must use allocated blocks; otherwise a stalled multi-hundred-GB
    download queue looks like it has already consumed the disk.
    """
    try:
        st = root.lstat()
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_blocks * 512 if allocated else st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                fst = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(fst.st_mode):
                total += fst.st_blocks * 512 if allocated else fst.st_size
    return total


def free_bytes() -> int:
    try:
        return shutil.disk_usage(DOWNLOAD_ROOT).free
    except OSError:
        return 0


def total_bytes() -> int:
    try:
        return shutil.disk_usage(DOWNLOAD_ROOT).total
    except OSError:
        return 0


def clear_cache() -> int:
    """Delete disposable tg-copy read-cache files, keeping the root directory."""
    removed = 0
    if not CACHE_ROOT.is_dir():
        return 0
    for dirpath, dirnames, filenames in os.walk(CACHE_ROOT, topdown=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or path.is_file():
                    removed += path.stat().st_size
                    path.unlink()
            except OSError:
                pass
        for name in dirnames:
            path = Path(dirpath) / name
            try:
                path.rmdir()
            except OSError:
                pass
    return removed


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

    def stop(self, hashes: list[str]) -> bool:
        if not hashes:
            return True
        status, body = self._request(
            "/api/v2/torrents/stop",
            data={"hashes": "|".join(hashes)},
        )
        return status == 200

    def start(self, hashes: list[str]) -> bool:
        if not hashes:
            return True
        status, body = self._request(
            "/api/v2/torrents/start",
            data={"hashes": "|".join(hashes)},
        )
        return status == 200

    def delete(self, hashes: list[str], delete_files: bool = True) -> bool:
        if not hashes:
            return True
        status, body = self._request(
            "/api/v2/torrents/delete",
            data={
                "hashes": "|".join(hashes),
                "deleteFiles": "true" if delete_files else "false",
            },
        )
        return status == 200


def alert(key: str, message: str) -> None:
    alerts = read_json(ALERTS_PATH, {})
    if not alerts:
        # One-time migration from the version that kept timestamps in state.json.
        legacy = read_json(STATE_PATH, {}).get("alerts")
        if isinstance(legacy, dict):
            alerts = {str(k): int(v or 0) for k, v in legacy.items()}
    now = int(time.time())
    last = int(alerts.get(key, 0) or 0)
    if now - last < ALERT_INTERVAL:
        return
    alerts[key] = now
    write_json(ALERTS_PATH, alerts)
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {message}"
    log("ALERT " + message)
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ALERT_LOG.open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    run_command(["logger", "-t", "media-capacity-guard", message])
    webhook = os.environ.get("CAPACITY_ALERT_WEBHOOK_URL", "").strip()
    if webhook:
        try:
            req = urllib.request.Request(
                webhook,
                data=json.dumps({"text": message}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=10).close()
        except (OSError, ValueError):
            pass


def is_active(torrent: dict[str, Any]) -> bool:
    return str(torrent.get("state", "")) in ACTIVE_STATES


def strict_nonnegative_int(value: Any) -> int | None:
    """Parse a non-negative byte count without bool/NaN/Inf/overflow drift."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        number = int(value)
        return number if number >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        try:
            number = int(text)
        except (ValueError, OverflowError):
            return None
        return number if number >= 0 else None
    return None


def strict_progress(value: Any) -> float | None:
    """Parse qB progress only when it is a finite number in [0, 1]."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        progress = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(progress) or progress < 0.0 or progress > 1.0:
        return None
    return progress


def known_amount_left(torrent: dict[str, Any]) -> int | None:
    """Bytes still owed, or None when qB did not provide enough evidence.

    A missing/invalid amount_left must not silently become zero: that would
    make an unknown task look complete, or make the smallest-candidate figure
    claim a precision the sample does not have.
    """
    raw = torrent.get("amount_left")
    if raw is not None and raw != "":
        return strict_nonnegative_int(raw)
    size = strict_nonnegative_int(torrent.get("size"))
    if size is None:
        size = strict_nonnegative_int(torrent.get("total_size"))
    progress = strict_progress(torrent.get("progress"))
    if size is None or size <= 0 or progress is None:
        return None
    return max(0, int(size * (1.0 - progress)))


def amount_left(torrent: dict[str, Any]) -> int:
    """Bytes this torrent still owes, however old the qB version is."""
    known = known_amount_left(torrent)
    return 0 if known is None else known


def is_near_complete(torrent: dict[str, Any]) -> bool:
    """Near-complete means high progress, not merely a small remainder.

    A 700 MiB remainder at 87% is a completion candidate; a 1 GiB remainder
    at 0% is not.  Keeping this in one helper stops the priority and
    fourth-slot fairness branches from drifting apart.
    """
    try:
        progress = float(torrent.get("progress") or 0.0)
    except (TypeError, ValueError):
        progress = 0.0
    left = amount_left(torrent)
    return progress >= NEAR_PROGRESS or (0 < left <= NEAR_LEFT_BYTES)


class Admission(NamedTuple):
    """What the guard lets run this cycle: start these, park those."""

    start: list[str]
    stop: list[str]
    need: int
    decisions: dict[str, dict[str, Any]]


def prune_queue_since(
    queue_since: dict[str, float], present: set[str] | frozenset[str]
) -> dict[str, float]:
    """Drop queue ages for hashes qB no longer has."""
    return {hash_: since for hash_, since in queue_since.items() if hash_ in present}


def admission_gate(free: int, state: dict[str, Any]) -> str:
    """Return pause, wait, or admit for qB capacity hysteresis."""
    if free < PAUSE_BYTES:
        return "pause"
    if state.get("qb_paused") and free < RESUME_BYTES:
        return "wait"
    return "admit"


def prune_legacy_adoptions(
    existing: dict[str, Any],
    by_hash: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Keep only adoptions that still describe the same live generation."""
    kept: dict[str, dict[str, Any]] = {}
    for hash_, record in existing.items():
        if not isinstance(record, dict):
            continue
        torrent = by_hash.get(str(hash_))
        if torrent is None:
            continue
        if str(torrent.get("state", "")) == "pausedDL":
            continue
        if amount_left(torrent) <= 0:
            continue
        current_added = int(float(torrent.get("added_on") or 0))
        stored_added = int(record.get("added_on") or 0)
        if current_added <= 0 or stored_added <= 0 or current_added != stored_added:
            continue
        kept[str(hash_)] = record
    return kept


def legacy_adoption_candidates(
    torrents: list[dict[str, Any]],
    cold: frozenset[str] | set[str],
    blocked: frozenset[str] | set[str],
    existing: dict[str, Any],
    *,
    now: float | None = None,
    max_left: int = ADOPT_LEGACY_MAX_LEFT,
    min_progress: float = ADOPT_LEGACY_MIN_PROGRESS,
) -> dict[str, dict[str, Any]]:
    """Adopt only cold, near-complete, unowned legacy generations.

    This is deliberately narrower than ``owned``: it requires cold membership,
    a positive generation anchor, at least 99.9% progress and a tiny remainder.
    A user-paused torrent is never adopted.  The caller still passes the result
    through the normal room/slot admission, so adoption does not start anything
    by itself.
    """
    now = time.time() if now is None else now
    adopted: dict[str, dict[str, Any]] = {
        str(h): dict(v) for h, v in existing.items() if isinstance(v, dict)
    }
    for torrent in torrents:
        hash_ = str(torrent.get("hash", ""))
        if not hash_ or hash_ in blocked or hash_ not in cold:
            continue
        if hash_ in adopted:
            continue
        if str(torrent.get("state", "")) == "pausedDL":
            continue
        left = amount_left(torrent)
        progress = float(torrent.get("progress") or 0.0)
        added = int(float(torrent.get("added_on") or 0))
        size = torrent_size(torrent)
        if left <= 0 or left > max_left or progress < min_progress:
            continue
        if added <= 0 or size <= 0:
            continue
        adopted[hash_] = {
            "added_on": added,
            "size": size,
            "progress": round(progress, 6),
            "left": left,
            "adopted_at": now,
            "reason": "legacy-near-complete",
        }
    return adopted


def plan_admission(
    torrents: list[dict[str, Any]],
    free: int,
    cold: frozenset[str] | set[str] = frozenset(),
    blocked: frozenset[str] | set[str] = frozenset(),
    *,
    cold_due: frozenset[str] | set[str] = frozenset(),
    resume: frozenset[str] | set[str] = frozenset(),
    staged_over: bool = False,
    slots: int | None = None,
    owned: frozenset[str] | set[str] | None = None,
    queue_since: dict[str, float] | None = None,
    admit_seq: int = 0,
    pending_retry: frozenset[str] | set[str] = frozenset(),
) -> Admission:
    """Choose which torrents may run, by fit instead of by total debt.

    The old rule reserved space for the largest outstanding torrent, so one
    19 GiB torrent that could never fit pinned the requirement above any room
    the disk could offer and froze every download (2026-12-09: 30 torrents
    stopped, 27 GiB of partials, eight hours without a single byte moved).
    Comparing each torrent's *remaining* bytes against ``free - RESERVE_BYTES``
    makes the requirement satisfiable by construction, and picking the cheapest
    remaining files first finishes and uploads them soonest, which is what
    actually takes data off the disk.

    Running torrents keep their slot while they still fit; the rest are parked
    so qB's queue cannot promote them the moment a slot frees.

    Every stopped torrent is a candidate, not just the ones this guard parked:
    qB's own queue demotes torrents to stoppedDL when it promotes another, and
    those used to fall out of both the guard's list and the reaper's, leaving
    the pipeline idle with nothing running.  The cold set (the reaper's parking
    lot) is the one exclusion, so rotation still decides when a parked torrent
    gets another turn.
    """
    slots = ACTIVE_SLOTS if slots is None else max(1, int(slots))
    room = max(0, free - RESERVE_BYTES)
    start: list[str] = []
    stop: list[str] = []
    total = 0
    decisions: dict[str, dict[str, Any]] = {}

    def hash_of(torrent: dict[str, Any]) -> str:
        return str(torrent.get("hash", ""))

    def note(
        torrent: dict[str, Any],
        *,
        decision: str | None = None,
        reason: str,
        candidate: bool | None = None,
        fit: bool | None = None,
    ) -> None:
        hash_ = hash_of(torrent)
        if not hash_:
            return
        entry = decisions.setdefault(
            hash_,
            {
                "decision": decision or "skip",
                "reason": reason,
                "candidate": False,
                "fit": False,
                "left": known_amount_left(torrent),
                "size": torrent_size(torrent),
                "added_on": int(float(torrent.get("added_on") or 0)),
            },
        )
        if decision is not None:
            entry["decision"] = decision
        entry["reason"] = reason
        if candidate is not None:
            entry["candidate"] = candidate
        if fit is not None:
            entry["fit"] = fit

    unknown_active = False
    unknown_active_count = 0
    for torrent in torrents:
        hash_ = hash_of(torrent)
        if not hash_:
            continue
        if hash_ in blocked:
            note(torrent, decision="skip", reason="blocked")
            continue
        if not is_active(torrent):
            continue
        left = known_amount_left(torrent)
        if left is None:
            # An active task with unknown remaining bytes must still occupy a
            # slot and keep capacity unknown.  Do not stop it, but do not let
            # this cycle start another task on top of an unmeasured writer.
            unknown_active = True
            unknown_active_count += 1
            note(
                torrent,
                decision="active",
                reason="left-unknown",
                fit=False,
            )
            continue
        if left <= 0:
            note(torrent, decision="active", reason="done")
            continue
        if len(start) + unknown_active_count < slots and total + left <= room:
            start.append(hash_)
            total += left
            note(torrent, decision="active", reason="active")
        else:
            stop.append(hash_)
            note(
                torrent,
                decision="stop",
                reason="slot" if len(start) + unknown_active_count >= slots else "capacity",
            )

    def eligible_stopped(torrent: dict[str, Any]) -> bool:
        hash_ = hash_of(torrent)
        if not hash_ or hash_ in blocked or is_active(torrent):
            return False
        if hash_ in cold and hash_ not in cold_due:
            return False
        left = known_amount_left(torrent)
        if left is not None and left <= 0:
            return False
        if hash_ in pending_retry:
            return False
        if owned is None:
            return True
        # A stoppedDL torrent is only ours if the guard parked it. A user pause
        # must never be undone by admission. qB's own queued/meta states are
        # safe to promote because qB, not the user, is holding them.
        return (
            hash_ in owned
            or hash_ in resume
            or str(torrent.get("state", "")) in {"queuedDL", "metaDL"}
        )

    pool = [torrent for torrent in torrents if eligible_stopped(torrent)]
    for torrent in torrents:
        hash_ = hash_of(torrent)
        if not hash_ or is_active(torrent) or hash_ in blocked:
            continue
        left = known_amount_left(torrent)
        if hash_ in cold and hash_ not in cold_due:
            note(torrent, decision="skip", reason="cold")
        elif hash_ in pending_retry:
            note(torrent, decision="skip", reason="retry")
        elif owned is not None and hash_ not in owned and hash_ not in resume and str(torrent.get("state", "")) not in {"queuedDL", "metaDL"}:
            note(torrent, decision="skip", reason="protected")
        elif left is None:
            note(
                torrent,
                decision="skip",
                reason="left-unknown",
                candidate=True,
                fit=False,
            )
        elif left <= 0:
            note(torrent, decision="skip", reason="done")
        else:
            staged_block = staged_over and left > FINISH_BYTES and hash_ not in resume
            note(
                torrent,
                decision="skip",
                reason="candidate",
                candidate=True,
                fit=left <= room and not staged_block and not unknown_active,
            )
    if queue_since is None:
        queue_since = {}
    if not queue_since and not cold_due:
        pool.sort(key=amount_left)
    else:
        # Prefer near-complete work, then a new torrent with real swarm
        # evidence, but never let a stream of new arrivals starve an old
        # qualified task.  Every fourth admission is reserved for the oldest
        # non-near-complete waiter; near-complete work always stays first.
        now_ts = time.time()

        def priority(torrent: dict[str, Any]) -> tuple[float, float, int]:
            hash_ = hash_of(torrent)
            left = amount_left(torrent)
            near = is_near_complete(torrent)
            waited = now_ts - queue_since.get(hash_, now_ts)
            added = float(torrent.get("added_on") or 0.0)
            new_seed = (
                added > 0
                and now_ts - added <= 48 * 3600
                and bool(torrent.get("has_metadata", True))
                and int(torrent.get("num_complete") or 0) > 0
            )
            if near:
                rank = 0
            elif new_seed:
                rank = 1
            elif hash_ in cold_due or waited >= 24 * 3600:
                rank = 2
            else:
                rank = 3
            return (rank, queue_since.get(hash_, now_ts), left)

        if admit_seq % 4 == 3:
            pool.sort(key=lambda torrent: (
                0 if is_near_complete(torrent) else 1,
                queue_since.get(hash_of(torrent), now_ts),
                amount_left(torrent),
            ))
        else:
            pool.sort(key=priority)
    for torrent in pool:
        hash_ = hash_of(torrent)
        left = known_amount_left(torrent)
        if left is None:
            note(torrent, decision="skip", reason="left-unknown", candidate=True, fit=False)
            continue
        if unknown_active:
            note(torrent, decision="skip", reason="capacity-unknown", candidate=True, fit=False)
            continue
        if len(start) >= slots:
            note(torrent, decision="skip", reason="slot", candidate=True)
            continue
        if staged_over and left > FINISH_BYTES and hash_ not in resume:
            note(torrent, decision="skip", reason="staged", candidate=True)
            continue
        if total + left > room:
            note(torrent, decision="skip", reason="capacity", candidate=True)
            continue
        start.append(hash_)
        total += left
        note(torrent, decision="start", reason="selected", candidate=True)

    # Anything qB could start on its own but cannot finish inside the room is
    # parked before it begins writing.
    for torrent in torrents:
        hash_ = hash_of(torrent)
        if not hash_ or hash_ in blocked or hash_ in start:
            continue
        if str(torrent.get("state", "")) in PAUSED_STATES:
            continue
        left = known_amount_left(torrent)
        if left is not None and left > room and hash_ not in stop:
            stop.append(hash_)
            note(torrent, decision="stop", reason="parked")

    return Admission(start, stop, total, decisions)


def torrent_size(torrent: dict[str, Any]) -> int:
    size = strict_nonnegative_int(torrent.get("size"))
    if size is None:
        size = strict_nonnegative_int(torrent.get("total_size"))
    return size if size is not None else 0


def pause_qb(client: QBClient, state: dict[str, Any]) -> None:
    torrents = client.torrents()
    candidates = [
        str(t.get("hash", ""))
        for t in torrents
        if str(t.get("state", "")) in STOPPABLE_STATES
    ]
    candidates = [h for h in candidates if h]
    if candidates:
        client.stop(candidates)
        tracked = set(state.get("paused_hashes", []))
        tracked.update(candidates)
        state["paused_hashes"] = sorted(tracked)
        log(f"stopped {len(candidates)} qB download torrents")


def clear_stale_amane_flag(state: dict[str, Any], amane_status: str) -> bool:
    """Drop amane_paused when the container is not actually paused.

    The 2026-12-06 emergency left amane_paused=true after the container was
    restarted by hand; the unpause branch only fires when the container is
    paused, so the stale flag survived for days.
    """
    if state.get("amane_paused") and amane_status != "paused":
        state["amane_paused"] = False
        return True
    return False


def cold_hashes(path: Path | None = None) -> set[str]:
    """Hashes the reaper has parked, so admission does not undo rotation."""
    target = COLD_PATH if path is None else path
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()
    return {str(key) for key, value in raw.items() if isinstance(value, dict)}


def cold_due_hashes(path: Path | None = None, now: float | None = None) -> set[str]:
    """Cold entries whose retry time has arrived.

    The guard is the only process allowed to start a download.  The reaper
    still decides when a rotation becomes cold, but a due entry is only a
    candidate; it must pass the same capacity, ownership and priority checks
    as every other admission.
    """
    target = COLD_PATH if path is None else path
    now = time.time() if now is None else now
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()
    due: set[str] = set()
    for key, value in raw.items():
        if not isinstance(value, dict) or value.get("state") != "cold":
            continue
        try:
            retry_at = float(value.get("retry_at") or 0)
        except (TypeError, ValueError):
            continue
        if retry_at and retry_at <= now:
            due.add(str(key))
    return due


def blocked_hashes(
    state: dict[str, Any],
    now: float | None = None,
) -> dict[str, float]:
    """Return hash -> blocked-at epoch seconds, pruning expired entries.

    Accepts the legacy list form (bare hashes, no timestamp) and stamps those
    entries with the current time so they get a full TTL instead of living
    forever.
    """
    now = time.time() if now is None else now
    raw = state.get("blocked_hashes", {})
    items: list[tuple[Any, Any]]
    if isinstance(raw, dict):
        items = list(raw.items())
    else:
        items = [(hash_, now) for hash_ in raw]
    blocked: dict[str, float] = {}
    for hash_, stamp in items:
        hash_ = str(hash_)
        if not hash_:
            continue
        try:
            at = float(stamp)
        except (TypeError, ValueError):
            at = now
        if at <= 0:
            at = now
        if now - at < BLOCK_TTL_SECONDS:
            blocked[hash_] = at
    state["blocked_hashes"] = blocked
    return blocked


def admission_record(torrent: dict[str, Any]) -> dict[str, Any]:
    """Identity-bearing evidence for one confirmed admission.

    The hash alone is not a generation: qB can remove and re-add the same
    magnet with the same hash.  Pin the size and added timestamp observed at
    confirmation so a later run cannot inherit an old authorization.
    """
    return {
        "at": int(time.time()),
        "left": amount_left(torrent),
        "size": torrent_size(torrent),
        "added_on": int(float(torrent.get("added_on") or 0)),
    }


def admission_matches(torrent: dict[str, Any], record: Any) -> bool:
    """True when a stored admission still describes this torrent generation."""
    if not isinstance(record, dict) or not record:
        return False
    current_size = torrent_size(torrent)
    stored_size = int(record.get("size") or 0)
    current_added = int(float(torrent.get("added_on") or 0))
    stored_added = int(record.get("added_on") or 0)
    # added_on is the generation anchor.  A legacy record without it cannot
    # prove that the current torrent is the one that was admitted; refusing it
    # is safer than inheriting an old authorization after a re-add.
    if current_added <= 0 or stored_added <= 0:
        return False
    if current_added != stored_added:
        return False
    if current_size > 0 and stored_size > 0 and current_size != stored_size:
        return False
    return True


def resume_hashes(
    client: QBClient,
    state: dict[str, Any],
    hashes: list[str],
) -> list[str]:
    """Start exactly the hashes the planner chose and confirm them.

    qB accepts ``/torrents/start`` before the torrent leaves stoppedDL.  A
    single one-second snapshot therefore cannot prove a failed start, and an
    HTTP 200 cannot prove a successful one.  Poll a bounded window, record only
    confirmed non-paused states, and keep a retryable pending entry otherwise.
    """
    blocked = set(blocked_hashes(state))
    requested = [
        h for h in (str(h) for h in hashes) if h and h not in blocked
    ]
    tracked = {str(h) for h in state.get("paused_hashes", [])}
    tracked.difference_update(blocked)
    admitted = state.setdefault("admitted_hashes", {})
    if not isinstance(admitted, dict):
        admitted = {}
        state["admitted_hashes"] = admitted
    pending = state.setdefault("admission_pending", {})
    if not isinstance(pending, dict):
        pending = {}
        state["admission_pending"] = pending
    if not requested:
        state["paused_hashes"] = sorted(tracked)
        return []

    def remember_pending(hash_: str, state_name: str) -> None:
        previous = pending.get(hash_) if isinstance(pending.get(hash_), dict) else {}
        attempts = int(previous.get("attempts", 0) or 0) + 1
        now = time.time()
        if attempts >= ADMISSION_MAX_ATTEMPTS:
            retry_at = now + ADMISSION_RETRY_SECONDS
            log(
                f"admission pending limit reached for {hash_[:8]} "
                f"(state={state_name}); retry in {ADMISSION_RETRY_SECONDS}s"
            )
        else:
            retry_at = now + CONFIRM_INTERVAL_SECONDS
        pending[hash_] = {
            "at": now,
            "attempts": attempts,
            "last_state": state_name,
            "retry_at": retry_at,
        }
        tracked.add(hash_)

    if not client.start(requested):
        log(f"resume failed: qB start rejected {len(requested)} torrent(s)")
        for hash_ in requested:
            remember_pending(hash_, "start-rejected")
            admitted.pop(hash_, None)
        state["paused_hashes"] = sorted(tracked)
        return []

    confirmed: list[str] = []
    remaining = set(requested)
    current: dict[str, dict[str, Any]] = {}
    for poll in range(CONFIRM_POLLS):
        current = {
            str(t.get("hash", "")): t
            for t in client.torrents()
        }
        for hash_ in list(remaining):
            torrent = current.get(hash_)
            if torrent is None:
                log(f"resume dropped missing qB torrent {hash_[:8]}")
                tracked.discard(hash_)
                pending.pop(hash_, None)
                admitted.pop(hash_, None)
                remaining.discard(hash_)
                continue
            current_state = str(torrent.get("state", ""))
            if current_state in PAUSED_STATES:
                continue
            tracked.discard(hash_)
            pending.pop(hash_, None)
            admitted[hash_] = admission_record(torrent)
            confirmed.append(hash_)
            remaining.discard(hash_)
        if not remaining:
            break
        if poll + 1 < CONFIRM_POLLS:
            time.sleep(CONFIRM_INTERVAL_SECONDS)

    for hash_ in remaining:
        torrent = current.get(hash_)
        remember_pending(
            hash_,
            str((torrent or {}).get("state", "unknown")),
        )
        # A stopped snapshot is not a confirmed authorization.  Drop an older
        # record so it cannot bypass a later fresh admission decision.
        admitted.pop(hash_, None)
    state["paused_hashes"] = sorted(tracked)
    if confirmed:
        log(f"resumed {len(confirmed)} qB torrent(s); {len(remaining)} still stopped")
    elif remaining:
        log(f"resume pending for {len(remaining)} qB torrent(s)")
    return confirmed


def resume_qb(client: QBClient, state: dict[str, Any]) -> None:
    """Resume every tracked torrent; kept for the manual/full-release path."""
    resume_hashes(
        client,
        state,
        [str(h) for h in state.get("paused_hashes", [])],
    )


def oversize_slack(free: int, torrent: dict[str, Any]) -> int:
    """Bytes left between the reserve and what the torrent still owes.

    Stopping a torrent frees nothing and downloading shrinks ``free`` and the
    remaining bytes by the same amount, so this value stays constant for the
    whole download and is a stable admission test.
    """
    return free - RESERVE_BYTES - amount_left(torrent)


def enforce_limits(
    client: QBClient,
    torrents: list[dict[str, Any]],
    state: dict[str, Any],
    free: int,
) -> None:
    """Admit or stop oversized torrents by available room, not by a fixed ban.

    Two jobs in one pass:

    * a block is not persistent state inside qB -- any other script can start
      the hash again while it stays in ``blocked_hashes``, which silently
      bypassed the size cap (2026-12-08: 55 oversized torrents re-queued);
      the real qB state is therefore re-checked every cycle;
    * a torrent bigger than ``MAX_SINGLE_BYTES`` is no longer banned forever.
      It is admitted when the disk can hold everything it still owes plus the
      resume headroom, and stopped again when it cannot.  Headroom is only
      required to *lift* a block, so a torrent hovering on the boundary is not
      started and stopped every cycle.
    """
    blocked = blocked_hashes(state)
    changed = False
    # A hash whose torrent is gone from qB can never be judged again; keeping it
    # would block a later re-add of the same torrent for the rest of the TTL.
    live = {str(t.get("hash", "")) for t in torrents}
    for stale in [h for h in blocked if h not in live]:
        blocked.pop(stale, None)
        changed = True
    # Never delete a blocked torrent here.  The old TTL sweep removed user
    # data when the disk stayed full; ownership and data retention belong to
    # the operator.  A later pass admits it automatically when room appears.
    for torrent in torrents:
        size = torrent_size(torrent)
        if size <= GATE_ABOVE_BYTES:
            continue
        hash_ = str(torrent.get("hash", ""))
        if not hash_:
            continue
        name = str(torrent.get("name", "unknown"))
        torrent_state = str(torrent.get("state", ""))
        known = hash_ in blocked
        if size > MAX_SINGLE_BYTES:
            # Above the hard ceiling no amount of free space admits it.
            if torrent_state not in PAUSED_STATES and client.stop([hash_]):
                changed = True
            if not known:
                blocked[hash_] = time.time()
                changed = True
                alert(
                    "oversize-hard:" + hash_[:16],
                    f"qB torrent {name} is {size} bytes, above the "
                    f"{MAX_SINGLE_BYTES} byte ceiling; it will not be started",
                )
            continue
        slack = oversize_slack(free, torrent)
        if slack >= (RESUME_HEADROOM_BYTES if known else 0):
            if known:
                blocked.pop(hash_, None)
                changed = True
                log(
                    f"admitted oversize torrent {hash_[:8]} "
                    f"({amount_left(torrent)} bytes left, {slack} bytes slack)"
                )
                if torrent_state in PAUSED_STATES:
                    # Do not start it here. plan_admission() owns the single
                    # active slot; starting an admitted torrent from this
                    # later pass made it active for one cycle and then parked
                    # again. Leave a guard-owned pause in place so the next
                    # planner pass can admit it only when a slot is free.
                    if hash_ in set(state.get("paused_hashes", [])):
                        log(
                            f"oversize torrent {hash_[:8]} admitted; "
                            "waiting for an active slot"
                        )
                    else:
                        log(
                            f"oversize torrent {hash_[:8]} admitted; "
                            "left paused (not owned by guard)"
                        )
            continue
        if known and torrent_state in PAUSED_STATES:
            continue
        if client.stop([hash_]):
            changed = True
            if not known:
                blocked[hash_] = time.time()
                alert(
                    "oversize:" + hash_[:16],
                    f"qB torrent {name} needs {amount_left(torrent)} bytes but "
                    f"only {max(0, slack)} bytes of room are available",
                )
    if changed:
        state["blocked_hashes"] = blocked


def run_once(*, dry_run: bool = False) -> dict[str, Any]:
    state = read_json(STATE_PATH, {})
    free = free_bytes()
    total = total_bytes()
    health_bytes = max(15 * GiB, int(total * 30 // 100))
    warning_bytes = max(10 * GiB, int(total * 20 // 100))
    hard_bytes = max(5 * GiB, int(total * 15 // 100))
    staged_roots = (DOWNLOAD_ROOT, READY_ROOT, FINISH_ROOT, FAIL_ROOT)
    staged = sum(tree_bytes(root, allocated=True) for root in staged_roots)
    staged_logical = sum(tree_bytes(root) for root in staged_roots)
    cache = tree_bytes(CACHE_ROOT)
    qb_status = docker_status(QB_CONTAINER)
    amane_status = docker_status(AMANE_CONTAINER)
    if clear_stale_amane_flag(state, amane_status) and not dry_run:
        log(f"cleared stale amane_paused flag (container={amane_status})")
    staged_over = staged > MAX_STAGED_BYTES
    raw_pressure = free < health_bytes or staged_over
    streak = int(state.get("pressure_streak", 0) or 0)
    streak = streak + 1 if raw_pressure else max(0, streak - 1)
    if not dry_run:
        state["pressure_streak"] = streak
    pressure = streak >= 2
    status: dict[str, Any] = {
        "ts": int(time.time()),
        "free": free,
        "total_bytes": total,
        "health_bytes": health_bytes,
        "warning_bytes": warning_bytes,
        "hard_bytes": hard_bytes,
        "max_single_bytes": MAX_SINGLE_BYTES,
        "active_slots": ACTIVE_SLOTS,
        "staged": staged,
        "staged_logical": staged_logical,
        "cache": cache,
        "pause_bytes": PAUSE_BYTES,
        "resume_bytes": RESUME_BYTES,
        "critical_bytes": CRITICAL_BYTES,
        "reserve_bytes": RESERVE_BYTES,
        "max_staged_bytes": MAX_STAGED_BYTES,
        "emergency_bytes": EMERGENCY_BYTES,
        "emergency_resume_bytes": EMERGENCY_RESUME_BYTES,
        "emergency": free < CRITICAL_BYTES,
        "stopped_services": list(state.get("stopped_services", [])),
        "stopped_containers": list(state.get("stopped_containers", [])),
        "qb": {"container": qb_status},
        "amane": {"container": amane_status},
        "staged_over": staged_over,
        "pressure": pressure,
        "pressure_streak": streak,
        "actions": [],
    }
    # staged only stops new downloads; it no longer gates the resume path, so a
    # full disk cannot deadlock the pipeline behind a staged total that only
    # uploads (which the pause itself blocks) could bring down.
    critical = free < CRITICAL_BYTES
    if critical:
        status["actions"].append("critical")
        if not dry_run:
            removed = clear_cache()
            if removed:
                log(f"cleared {removed} bytes of disposable read cache")
            stopped = stop_pipeline(state)
            if stopped:
                status["actions"].append("stop-pipeline")
            if free < EMERGENCY_BYTES:
                for name in EMERGENCY_CONTAINERS:
                    if stop_container(name, state):
                        status["actions"].append(f"stop-{name}")
            alert(
                "capacity-critical",
                f"capacity critical: free={free} staged={staged}; "
                "pipeline services stopped and qB container stopped below emergency threshold",
            )
        if amane_status == "running" and not dry_run:
            if docker_action("pause", AMANE_CONTAINER):
                state["amane_paused"] = True
                status["actions"].append("pause-amane")
    elif free >= CRITICAL_BYTES and (
        state.get("stopped_services") or state.get("stopped_containers")
    ):
        # Partial recovery: once back above the critical line, restart the
        # drain-only writers even if the full resume threshold is not met yet.
        # A fully stopped pipeline can never free the space it needs by itself.
        if not dry_run:
            started = start_pipeline(state)
            if started:
                status["actions"].append("start-pipeline")
            for name in list(state.get("stopped_containers", [])):
                if name == QB_CONTAINER:
                    continue
                if start_container(name, state):
                    status["actions"].append(f"start-{name}")
            if started:
                alert(
                    "capacity-partial-recovery",
                    f"partial recovery: free={free} staged={staged}",
                )
        if state.get("amane_paused") and amane_status == "paused" and not dry_run:
            if docker_action("unpause", AMANE_CONTAINER):
                state["amane_paused"] = False
                status["actions"].append("resume-amane")
    elif free >= EMERGENCY_RESUME_BYTES:
        if not dry_run:
            started = start_pipeline(state)
            if started:
                status["actions"].append("start-pipeline")
            for name in list(state.get("stopped_containers", [])):
                if start_container(name, state):
                    status["actions"].append(f"start-{name}")
            if state.get("stopped_services") or state.get("stopped_containers"):
                alert(
                    "capacity-recovered",
                    f"capacity recovered: free={free} staged={staged}",
                )
        if state.get("amane_paused") and amane_status == "paused" and not dry_run:
            if docker_action("unpause", AMANE_CONTAINER):
                state["amane_paused"] = False
                status["actions"].append("resume-amane")

    if qb_status == "running" and not dry_run:
        client = QBClient()
        if client.login():
            torrents = client.torrents()
            present = {str(t.get("hash", "")) for t in torrents}
            state["paused_hashes"] = [
                h for h in state.get("paused_hashes", []) if str(h) in present
            ]
            admitted = state.setdefault("admitted_hashes", {})
            if not isinstance(admitted, dict):
                admitted = {}
                state["admitted_hashes"] = admitted
            pending = state.setdefault("admission_pending", {})
            if not isinstance(pending, dict):
                pending = {}
                state["admission_pending"] = pending
            by_hash = {str(t.get("hash", "")): t for t in torrents}
            cold = cold_hashes()
            for hash_, torrent in by_hash.items():
                if hash_ and (
                    amount_left(torrent) <= 0
                    or float(torrent.get("progress") or 0.0) >= 0.999999
                ):
                    admitted.pop(hash_, None)
                    pending.pop(hash_, None)
            for hash_ in list(admitted):
                torrent = by_hash.get(str(hash_))
                if torrent is None:
                    admitted.pop(hash_, None)
                    continue
                if not admission_matches(torrent, admitted[hash_]):
                    log(f"admission identity changed for {str(hash_)[:8]}; releasing")
                    admitted.pop(hash_, None)
            for hash_ in list(pending):
                torrent = by_hash.get(str(hash_))
                if torrent is None or (
                    amount_left(torrent) <= 0
                    or float(torrent.get("progress") or 0.0) >= 0.999999
                ):
                    pending.pop(hash_, None)
                elif str(hash_) in cold and not is_active(torrent):
                    pending.pop(hash_, None)
            # Admission control: admit only torrents whose remaining bytes fit
            # in the room that exists.  A fixed free-space test or a debt test
            # over every paused torrent both deadlock once the partials on disk
            # exceed what the disk can reserve.
            now = time.time()
            previous_adopted = state.get("legacy_adopted")
            legacy_adopted = prune_legacy_adoptions(
                previous_adopted if isinstance(previous_adopted, dict) else {},
                by_hash,
            )
            if ADOPT_LEGACY_NEAR:
                legacy_adopted = legacy_adoption_candidates(
                    torrents,
                    cold,
                    set(blocked_hashes(state)),
                    legacy_adopted,
                    now=now,
                )
            state["legacy_adopted"] = legacy_adopted
            for hash_ in sorted(set(legacy_adopted) - set(
                previous_adopted if isinstance(previous_adopted, dict) else {}
            )):
                log(f"adopted legacy near-complete torrent {hash_[:8]}")
            queue_since = {
                str(key): float(value)
                for key, value in (state.get("queue_since") or {}).items()
                if str(key) and isinstance(value, (int, float))
            }
            # A hash removed by handoff/eviction must not keep a queue age
            # forever; it distorts the every-fourth-admission fairness clock.
            queue_since = prune_queue_since(queue_since, present)
            for torrent in torrents:
                hash_ = str(torrent.get("hash", ""))
                if not hash_:
                    continue
                if is_active(torrent) or hash_ not in present:
                    queue_since.pop(hash_, None)
                elif hash_ not in queue_since:
                    queue_since[hash_] = now
            running = {
                str(t.get("hash", "")) for t in torrents if is_active(t)
            }
            admit_seq = int(state.get("admission_round", 0) or 0)
            cold_due = cold_due_hashes()
            # A cold park is an intentional release of the slot.  Its old
            # admission record must not turn into a permanent resume bypass;
            # when it is due again it is admitted as a fresh generation.
            for hash_ in list(admitted):
                torrent = by_hash.get(str(hash_))
                if (
                    torrent is not None
                    and str(hash_) in cold
                    and not is_active(torrent)
                ):
                    admitted.pop(hash_, None)
            resume = {
                str(hash_)
                for hash_ in admitted
                if str(hash_) in present
                and not any(
                    str(t.get("hash", "")) == str(hash_) and is_active(t)
                    for t in torrents
                )
                and admission_matches(
                    by_hash[str(hash_)], admitted[str(hash_)]
                )
            }
            pending_retry = {
                str(hash_)
                for hash_, item in pending.items()
                if isinstance(item, dict)
                and float(item.get("retry_at", 0) or 0) > now
            }
            plan = plan_admission(
                torrents,
                free,
                cold,
                blocked_hashes(state),
                cold_due=set(cold_due) | set(legacy_adopted),
                resume=resume,
                staged_over=staged_over,
                owned=set(state.get("paused_hashes", []))
                | set(legacy_adopted),
                queue_since=queue_since,
                admit_seq=admit_seq,
                pending_retry=pending_retry,
            )
            room = free - RESERVE_BYTES
            status["qb"]["need"] = plan.need
            status["qb"]["room"] = room
            status["qb"]["headroom"] = RESUME_HEADROOM_BYTES
            status["qb"]["admit"] = len(plan.start)
            status["qb"]["park"] = len(plan.stop)
            status["qb"]["cold_due"] = len(cold_due)
            status["qb"]["legacy_adopted"] = len(legacy_adopted)
            gate = admission_gate(free, state)
            if gate == "pause":
                pause_qb(client, state)
                state["qb_paused"] = True
                status["actions"].append("pause-qb")
            elif gate == "wait":
                # Hysteresis: once capacity forced a pause, do not resume
                # admission until the healthy watermark, not merely above the
                # warning line.  This prevents pause/resume churn.
                status["actions"].append("qb-paused-wait-resume")
            else:
                if state.get("qb_paused"):
                    state["qb_paused"] = False
                if plan.stop:
                    client.stop(plan.stop)
                    tracked = {str(h) for h in state.get("paused_hashes", [])}
                    tracked.update(plan.stop)
                    state["paused_hashes"] = sorted(tracked)
                    log(
                        f"parked {len(plan.stop)} qB torrent(s) that cannot "
                        f"finish inside {room} bytes"
                    )
                confirmed = resume_hashes(
                    client,
                    state,
                    [h for h in plan.start if h not in running],
                )
                if confirmed:
                    state["admission_round"] = admit_seq + len(confirmed)
                    for hash_ in confirmed:
                        queue_since.pop(hash_, None)
                status["qb"]["start_confirmed"] = len(confirmed)
                status["qb"]["start_pending"] = len(
                    state.get("admission_pending") or {}
                )
            state["queue_since"] = queue_since
            enforce_limits(client, torrents, state, free)
            status["qb"]["torrents"] = len(torrents)
            status["qb"]["active"] = sum(1 for t in torrents if is_active(t))
            status["qb"]["paused_hashes"] = len(
                state.get("paused_hashes", [])
            )
            status["qb"]["blocked_hashes"] = len(blocked_hashes(state))
            candidates = [
                item for item in plan.decisions.values() if item.get("candidate")
            ]
            candidate_lefts = [item.get("left") for item in candidates]
            if any(left is None for left in candidate_lefts):
                smallest = None
            else:
                smallest = min((int(left) for left in candidate_lefts), default=None)
            reasons: dict[str, int] = {}
            for item in plan.decisions.values():
                if item.get("candidate") and item.get("decision") != "start":
                    reason = str(item.get("reason") or "unknown")
                    reasons[reason] = reasons.get(reason, 0) + 1
            state["admission"] = {
                "at": int(now),
                "free": int(free),
                "room": max(0, int(room)),
                "reserve": int(RESERVE_BYTES),
                "staged": int(staged),
                "slots": int(ACTIVE_SLOTS),
                "active": sum(1 for t in torrents if is_active(t)),
                "candidate_count": len(candidates),
                "capacity_fit_count": sum(1 for item in candidates if item.get("fit")),
                "startable_count": sum(
                    1 for item in plan.decisions.values() if item.get("decision") == "start"
                ),
                "smallest_left_bytes": smallest,
                "gap_bytes": max(0, smallest - max(0, int(room))) if smallest is not None else None,
                "reasons": dict(sorted(reasons.items())),
                "decisions": plan.decisions,
            }

    if not dry_run:
        state["last_run"] = int(time.time())
        state["last_free"] = free
        state["last_staged"] = staged
        write_json(STATE_PATH, state)
        write_json(STATUS_PATH, status)
    return status


def main() -> int:
    known = {"--once", "--dry-run", "--status"}
    unknown = [arg for arg in sys.argv[1:] if arg not in known]
    if unknown:
        print(f"unknown argument(s): {' '.join(unknown)}", file=sys.stderr)
        return 2
    if "--status" in sys.argv:
        # Read-only diagnostic.  It must never rewrite state or status: two
        # writers (daemon + old manual status process) were what produced the
        # pre-026 status schema in AUD-124.
        payload = {
            "state": read_json(STATE_PATH, {}),
            "status": read_json(STATUS_PATH, {}),
            "state_mtime": STATE_PATH.stat().st_mtime
            if STATE_PATH.exists() else None,
            "status_mtime": STATUS_PATH.stat().st_mtime
            if STATUS_PATH.exists() else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    once = "--once" in sys.argv
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        print(json.dumps(run_once(dry_run=True), ensure_ascii=False, indent=2))
        return 0
    log(
        "capacity guard starting: "
        f"pause={PAUSE_BYTES} resume={RESUME_BYTES} "
        f"critical={CRITICAL_BYTES} staged={MAX_STAGED_BYTES}"
    )
    while True:
        try:
            status = run_once()
            if once:
                print(json.dumps(status, ensure_ascii=False, indent=2))
                return 0
        except Exception as exc:  # keep the host guard alive
            log(f"guard iteration failed: {exc!r}")
            alert("iteration-failed", f"capacity guard iteration failed: {exc!r}")
            if once:
                return 1
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
