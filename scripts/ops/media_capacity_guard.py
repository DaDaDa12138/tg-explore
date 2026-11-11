#!/usr/bin/env python3
"""Host-side capacity guard for the qBittorrent -> Amane -> tg-copy pipeline.

The guard is intentionally dependency-free so it can run on the Docker host.
It has two independent jobs:

1. Protect the filesystem: stop qBittorrent downloads before free space gets
   critical.
2. Reject an oversized single torrent.

The qBittorrent container is never paused or started by this service.  qB's
own ``MaxActiveDownloads`` limit is the only concurrency control; the guard
does not stop one active torrent merely to make room for another.  Mixing a
host-side active-slot limit with qB's queue caused a stop/resume loop where
the same paused torrents were started and stopped every poll.
"""

from __future__ import annotations

import json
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

PAUSE_BYTES = env_int("CAPACITY_PAUSE_BYTES", 12 * GiB)
RESUME_BYTES = env_int("CAPACITY_RESUME_BYTES", 20 * GiB)
CRITICAL_BYTES = env_int("CAPACITY_CRITICAL_BYTES", 8 * GiB)
RESERVE_BYTES = env_int("CAPACITY_RESERVE_BYTES", 15 * GiB)
MAX_STAGED_BYTES = env_int("CAPACITY_MAX_STAGED_BYTES", 28 * GiB)
MAX_SINGLE_BYTES = env_int("CAPACITY_MAX_SINGLE_BYTES", 12 * GiB)
POLL_SECONDS = max(2, env_int("CAPACITY_POLL_SECONDS", 15))
DU_SECONDS = max(POLL_SECONDS, env_int("CAPACITY_DU_SECONDS", 30))
ALERT_INTERVAL = max(60, env_int("CAPACITY_ALERT_INTERVAL", 1800))
SETTLE_SECONDS = max(3, env_int("CAPACITY_SETTLE_SECONDS", 10))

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


def alert(key: str, message: str) -> None:
    state = read_json(STATE_PATH, {})
    alerts = state.setdefault("alerts", {})
    now = int(time.time())
    last = int(alerts.get(key, 0) or 0)
    if now - last < ALERT_INTERVAL:
        return
    alerts[key] = now
    write_json(STATE_PATH, state)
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


def torrent_size(torrent: dict[str, Any]) -> int:
    try:
        return max(0, int(torrent.get("size") or torrent.get("total_size") or 0))
    except (TypeError, ValueError):
        return 0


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


def resume_qb(client: QBClient, state: dict[str, Any]) -> None:
    """Start every tracked torrent and let qB's queue order them.

    Starting only one hash caused starvation: ordinary queued torrents kept
    winning qB's single download slot, while the guard-stopped hashes stayed
    paused.  Starting all of them is safe because qB's own
    ``MaxActiveDownloads`` is the only concurrency control; this guard never
    stops an active torrent just to promote another.
    """
    blocked = {str(h) for h in state.get("blocked_hashes", []) if str(h)}
    hashes = [
        str(h)
        for h in state.get("paused_hashes", [])
        if str(h) and str(h) not in blocked
    ]
    if not hashes:
        state["paused_hashes"] = []
        return
    if not client.start(hashes):
        log(f"resume failed: qB start rejected {len(hashes)} torrent(s)")
        return
    time.sleep(1)
    current = {
        str(t.get("hash", "")): t
        for t in client.torrents()
    }
    remaining: list[str] = []
    for hash_ in hashes:
        torrent = current.get(hash_)
        if torrent is None:
            log(f"resume dropped missing qB torrent {hash_[:8]}")
            continue
        current_state = str(torrent.get("state", ""))
        if current_state in {"stoppedDL", "pausedDL"}:
            remaining.append(hash_)
            log(
                f"resume did not take for {hash_[:8]} "
                f"(state={current_state}); will retry"
            )
    state["paused_hashes"] = remaining
    resumed = len(hashes) - len(remaining)
    if resumed:
        log(f"resumed {resumed} qB torrent(s); {len(remaining)} still stopped")


def enforce_limits(
    client: QBClient,
    torrents: list[dict[str, Any]],
    state: dict[str, Any],
) -> None:
    """Stop an oversized torrent; qB itself owns the active-slot limit."""
    for torrent in torrents:
        size = torrent_size(torrent)
        if size <= MAX_SINGLE_BYTES:
            continue
        hash_ = str(torrent.get("hash", ""))
        name = str(torrent.get("name", "unknown"))
        blocked = set(state.get("blocked_hashes", []))
        if not hash_ or hash_ in blocked:
            continue
        if client.stop([hash_]):
            blocked.add(hash_)
            state["blocked_hashes"] = sorted(blocked)
            alert(
                "oversize:" + hash_[:16],
                f"qB torrent {name} is {size} bytes, larger than max single size",
            )


def run_once(*, dry_run: bool = False) -> dict[str, Any]:
    state = read_json(STATE_PATH, {})
    free = free_bytes()
    staged_roots = (DOWNLOAD_ROOT, READY_ROOT, FINISH_ROOT, FAIL_ROOT)
    staged = sum(tree_bytes(root, allocated=True) for root in staged_roots)
    staged_logical = sum(tree_bytes(root) for root in staged_roots)
    cache = tree_bytes(CACHE_ROOT)
    qb_status = docker_status(QB_CONTAINER)
    amane_status = docker_status(AMANE_CONTAINER)
    status: dict[str, Any] = {
        "ts": int(time.time()),
        "free": free,
        "staged": staged,
        "staged_logical": staged_logical,
        "cache": cache,
        "pause_bytes": PAUSE_BYTES,
        "resume_bytes": RESUME_BYTES,
        "critical_bytes": CRITICAL_BYTES,
        "reserve_bytes": RESERVE_BYTES,
        "max_staged_bytes": MAX_STAGED_BYTES,
        "qb": {"container": qb_status},
        "amane": {"container": amane_status},
        "actions": [],
    }
    low = free < PAUSE_BYTES or staged > MAX_STAGED_BYTES
    critical = free < CRITICAL_BYTES
    if critical:
        status["actions"].append("critical")
        if not dry_run:
            removed = clear_cache()
            if removed:
                log(f"cleared {removed} bytes of disposable read cache")
        if amane_status == "running" and not dry_run:
            if docker_action("pause", AMANE_CONTAINER):
                state["amane_paused"] = True
                status["actions"].append("pause-amane")
    elif free >= RESUME_BYTES and staged <= MAX_STAGED_BYTES:
        if state.get("amane_paused") and amane_status == "paused" and not dry_run:
            if docker_action("unpause", AMANE_CONTAINER):
                state["amane_paused"] = False
                status["actions"].append("resume-amane")

    if qb_status == "running" and not dry_run:
        client = QBClient()
        if client.login():
            if low:
                pause_qb(client, state)
                status["actions"].append("pause-qb")
            elif free >= RESUME_BYTES and staged <= MAX_STAGED_BYTES:
                resume_qb(client, state)
            torrents = client.torrents()
            enforce_limits(client, torrents, state)
            status["qb"]["torrents"] = len(torrents)
            status["qb"]["active"] = sum(1 for t in torrents if is_active(t))
            status["qb"]["paused_hashes"] = len(
                state.get("paused_hashes", [])
            )
            status["qb"]["blocked_hashes"] = len(
                state.get("blocked_hashes", [])
            )

    if not dry_run:
        state["last_run"] = int(time.time())
        state["last_free"] = free
        state["last_staged"] = staged
        write_json(STATE_PATH, state)
        write_json(STATUS_PATH, status)
    return status


def main() -> int:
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
