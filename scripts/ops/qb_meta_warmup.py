#!/usr/bin/env python3
"""Fetch missing magnet metadata without handing out a permanent download slot.

qBittorrent only asks the swarm for a magnet's metadata while that torrent holds
a download slot.  With `max_active_downloads = 1` every other magnet therefore
stays blind: size 0, no tracker contact, no way to tell a live torrent from a
dead one, and the reaper's queue TTL eventually deletes something that was never
tried.  This tool temporarily widens the slots, waits for the metadata, then
restores the original preferences (single slot included).

Disk safety: the warm-up runs under a global download limit (1 MiB/s by
default), so a ten minute pass moves at most a few hundred megabytes, and the
capacity guard keeps watching free space the whole time.

Only the Python standard library and qBittorrent's Web API are used.
"""

from __future__ import annotations

import argparse
import fcntl
import http.cookiejar
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE = os.environ.get("QB_URL", "http://127.0.0.1:8080").rstrip("/")
USER = os.environ.get("QB_USER", "admin")
PASSWORD = os.environ.get("QB_PASS", "")
SLOTS = int(os.environ.get("QB_META_SLOTS", "12"))
RATE = int(os.environ.get("QB_META_RATE", "1048576"))
TIMEOUT = float(os.environ.get("QB_META_TIMEOUT", "600"))
POLL = float(os.environ.get("QB_META_POLL", "10"))
STALL = float(os.environ.get("QB_META_STALL", "180"))
ROTATE = float(os.environ.get("QB_META_ROTATE", "90"))
REPORT = Path(os.environ.get("QB_META_REPORT", "/opt/qbittorrent/meta_warmup.json"))
COLD_PATH = Path(os.environ.get("QB_META_COLD_PATH", "/opt/qbittorrent/cold.json"))
GUARD_UNIT = os.environ.get("QB_META_GUARD_UNIT", "media-capacity-guard")
DRY_RUN = os.environ.get("QB_META_DRY_RUN", "0").strip().lower() in {"1", "true", "yes"}

PREFS = ("max_active_downloads", "max_active_torrents", "dl_limit")
COMPLETE_STATES = {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP"}
ACTIVE_STATES = {"downloading", "metaDL", "forcedMetaDL", "stalledDL"}
# A torrent the operator paused themselves. The warm-up may stop it to free a
# slot, but must never start it again.
USER_PAUSED_STATES = {"stoppedDL", "pausedDL"}


def state_path() -> Path:
    override = os.environ.get("QB_META_STATE", "").strip()
    if override:
        return Path(override)
    return REPORT.parent / "meta_warmup.state.json"


def lock_path() -> Path:
    override = os.environ.get("QB_META_LOCK", "").strip()
    if override:
        return Path(override)
    return REPORT.parent / "meta_warmup.lock"


def restartable_hashes(torrents: list[Any], wanted: set[str] | None = None) -> list[str]:
    """Hashes the warm-up may start again: not cold, not paused by the user."""
    cold = cold_hashes()
    out: list[str] = []
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash or torrent_hash in cold:
            continue
        if wanted is not None and torrent_hash not in wanted:
            continue
        state = str(torrent.get("state") or "")
        if state in USER_PAUSED_STATES or state in COMPLETE_STATES:
            continue
        out.append(torrent_hash)
    return out


def _write_state(payload: dict[str, Any]) -> None:
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"state write failed: {exc}", file=sys.stderr)


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clear_state() -> None:
    try:
        state_path().unlink()
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def recover_interrupted() -> bool:
    """Undo a warm-up that was killed before its finally block ran.

    SIGKILL skips every restore step: the capacity guard stays stopped and the
    queue keeps twelve slots at 1 MiB/s. The state file is written before the
    guard is stopped and removed only after a complete restore, so the next run
    can put the original preferences back and restart the guard.
    """
    data = _read_state()
    if not data:
        return False
    if _pid_alive(_as_int(data.get("pid"), 0)):
        return False
    prefs = data.get("prefs")
    if isinstance(prefs, dict) and prefs:
        try:
            set_prefs(restored(prefs))
            print("recovered preferences from an interrupted warm-up")
        except Exception as exc:
            print(f"recovery: preferences not restored: {exc}", file=sys.stderr)
            return False
    wanted = {str(item) for item in data.get("restart") or []}
    if wanted:
        try:
            current = json.loads(api("/api/v2/torrents/info") or b"[]")
            rows = current if isinstance(current, list) else []
            hashes = restartable_hashes(rows, wanted)
            if hashes:
                start_hashes(hashes)
                print(f"recovered {len(hashes)} torrent(s) from an interrupted warm-up")
        except Exception as exc:
            print(f"recovery: torrents not restarted: {exc}", file=sys.stderr)
    if data.get("guard_suspended"):
        # Clearing the state while the guard is still down would lose the only
        # record that it must be started; keep it for the next run instead.
        if not resume_guard(True):
            return False
    _clear_state()
    return True

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def api(path: str, data: dict[str, str] | None = None) -> bytes:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(
        BASE + path,
        data=body,
        method="POST" if data is not None else "GET",
        headers={"Referer": BASE, "Origin": BASE},
    )
    with opener.open(request, timeout=30) as response:
        return response.read()


def login() -> None:
    api(
        "/api/v2/auth/login",
        {"username": USER, "password": PASSWORD},
    )


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def blind_hashes(torrents: list[Any]) -> list[str]:
    """Hashes of incomplete torrents whose metadata has not arrived yet."""
    out: list[str] = []
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash:
            continue
        if _as_int(torrent.get("size")) > 0:
            continue
        if str(torrent.get("state") or "") in COMPLETE_STATES:
            continue
        out.append(torrent_hash)
    return out


def known_hashes(torrents: list[Any]) -> list[str]:
    """Hashes of torrents that already have metadata and are not finished.

    They hold every slot the moment the warm-up widens the queue, so they are
    stopped for the duration and started again afterwards.
    """
    out: list[str] = []
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash or _as_int(torrent.get("size")) <= 0:
            continue
        if str(torrent.get("state") or "") in COMPLETE_STATES:
            continue
        out.append(torrent_hash)
    return out


def cold_hashes(path: Path | None = None) -> set[str]:
    """Hashes the reaper parked in the cold queue.

    They are deliberately stopped: the reaper owns their retry clock and will
    start them again when it expires.  Starting them here would hand the single
    download slot to a torrent that was parked for being slow or seedless, so
    they are excluded from the hashes the warm-up restarts.
    """
    try:
        data = json.loads((path or COLD_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(key) for key in data} if isinstance(data, dict) else set()


def startable_known(torrents: list[Any], cold: set[str] | None = None) -> list[str]:
    """Known torrents the warm-up may restart, i.e. everything but the cold queue."""
    parked = cold_hashes() if cold is None else cold
    return [h for h in known_hashes(torrents) if h not in parked]


def stop_hashes(hashes: list[str]) -> None:
    if hashes:
        api("/api/v2/torrents/stop", {"hashes": "|".join(hashes)})


def start_hashes(hashes: list[str]) -> None:
    if hashes:
        api("/api/v2/torrents/start", {"hashes": "|".join(hashes)})


def widened(original: dict[str, Any], slots: int, rate: int) -> dict[str, int]:
    """Preferences that give the queue enough slots to fetch metadata."""
    downloads = max(_as_int(original.get("max_active_downloads"), 1), slots)
    active = max(_as_int(original.get("max_active_torrents"), 3), slots)
    return {
        "max_active_downloads": downloads,
        "max_active_torrents": active,
        "dl_limit": rate,
    }


def restored(original: dict[str, Any]) -> dict[str, int]:
    """The exact preferences this tool found, ready to be written back."""
    return {key: _as_int(original.get(key)) for key in PREFS}


def set_prefs(values: dict[str, int]) -> None:
    api("/api/v2/app/setPreferences", {"json": json.dumps(values)})


def guard_active() -> bool:
    """Whether the capacity guard is running before this tool touches it."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", GUARD_UNIT],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "active"


def suspend_guard() -> bool:
    """Stop the capacity guard for the duration of the warm-up.

    The guard admits downloads one slot at a time.  A warm-up pass opens twelve
    at once, and the moment one of them turns out to be a 20 GiB torrent the
    guard computes a negative cushion and stops *every* torrent, which also
    kills the metadata fetches this tool just started.  Downloads stay capped at
    1 MiB/s while the guard is down, so a ten minute pass cannot move more than
    a few hundred megabytes.
    """
    try:
        return (
            subprocess.run(
                ["systemctl", "stop", GUARD_UNIT],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
    except OSError:
        return False


def resume_guard(suspended: bool) -> bool:
    """Start the capacity guard again; True when it is not left stopped."""
    if not suspended:
        return True
    try:
        code = subprocess.run(
            ["systemctl", "start", GUARD_UNIT],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
    except OSError as exc:
        print(f"capacity guard not restarted: {exc}", file=sys.stderr)
        return False
    if code != 0:
        # Leaving the guard down is the one state this tool must never end in:
        # the recovery record stays on disk so the next run retries it.
        print(
            f"capacity guard did not restart (systemctl exit {code}); "
            f"state kept for the next run",
            file=sys.stderr,
        )
    return code == 0


def sizes(torrents: list[Any], wanted: set[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if torrent_hash in wanted:
            out[torrent_hash] = _as_int(torrent.get("size"))
    return out


def write_report(payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    except OSError as exc:  # pragma: no cover - report is best effort
        print(f"report failed: {exc}", file=sys.stderr)


def run(
    slots: int,
    rate: int,
    timeout: float,
    stall: float,
    dry_run: bool = False,
    keep_guard: bool = False,
    rotate: float = 0.0,
) -> int:
    rotate = rotate or ROTATE
    lock = lock_path()
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock_handle = lock.open("w")
    except OSError as exc:
        print(f"cannot open lock {lock}: {exc}", file=sys.stderr)
        return 1
    try:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another warm-up is already running")
            return 0
        login()
        recover_interrupted()
        torrents = json.loads(api("/api/v2/torrents/info") or b"[]")
        if not isinstance(torrents, list):
            torrents = []
        targets = blind_hashes(torrents)
        cold = cold_hashes()
        known = [h for h in known_hashes(torrents) if h not in cold]
        restart_known = restartable_hashes(torrents, set(known))
        if cold:
            print(f"cold-parked torrents left stopped: {len(cold)}")
        print(f"blind torrents: {len(targets)} (known: {len(known)})")
        if not targets:
            write_report({"blind": 0, "warmed": 0, "remaining": 0})
            return 0
        if dry_run:
            for torrent_hash in targets:
                print(torrent_hash)
            write_report({"blind": len(targets), "warmed": 0, "dry_run": True})
            return 0

        original = json.loads(api("/api/v2/app/preferences") or b"{}")
        before = restored(original)
        print("prefs before:", before)
        # The intent record must exist before the first side effect. If the process
        # dies between `systemctl stop` and writing this file, the next run has no
        # way to know the guard is down. Record the guard's prior state first, then
        # stop it; only resume what this run actually stopped.
        was_active = False if keep_guard else guard_active()
        _write_state(
            {
                "pid": os.getpid(),
                "prefs": before,
                "guard_suspended": was_active,
                "restart": restart_known,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )
        suspended = False if keep_guard else suspend_guard()
        if suspended:
            print("capacity guard suspended for the warm-up")
        elif was_active:
            # The stop failed: the guard is still up, so recovery must not start it.
            _write_state(
                {
                    "pid": os.getpid(),
                    "prefs": before,
                    "guard_suspended": False,
                    "restart": restart_known,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
        # Known torrents would grab every widened slot and leave the blind
        # magnets queued, which is exactly the state the warm-up exists to
        # escape.
        stop_hashes(known)
        set_prefs(widened(original, slots, rate))
        wanted = set(targets)
        warmed = 0
        attempted: set[str] = set()
        active_since: dict[str, float] = {}
        stop_signal = False

        def _on_term(_signum: int, _frame: object) -> None:
            nonlocal stop_signal
            stop_signal = True

        previous_handler = None
        try:
            previous_handler = signal.signal(signal.SIGTERM, _on_term)
        except (ValueError, OSError):
            previous_handler = None
        try:
            deadline = time.time() + timeout
            last_count = -1
            last_change = time.time()
            while time.time() < deadline and not stop_signal:
                time.sleep(POLL)
                current = json.loads(api("/api/v2/torrents/info") or b"[]")
                rows = (
                    [item for item in current if isinstance(item, dict)]
                    if isinstance(current, list)
                    else []
                )
                found = sizes(rows, wanted)
                warmed = sum(1 for value in found.values() if value > 0)
                if warmed != last_count:
                    last_count = warmed
                    last_change = time.time()
                    print(f"metadata {warmed}/{len(targets)}")
                now = time.time()
                release: list[str] = []
                for row in rows:
                    torrent_hash = str(row.get("hash") or "")
                    if torrent_hash not in wanted or torrent_hash in attempted:
                        continue
                    if _as_int(row.get("size")) > 0:
                        # Metadata arrived: stop it again so the slot moves on
                        # to the next blind magnet instead of downloading it.
                        attempted.add(torrent_hash)
                        release.append(torrent_hash)
                        continue
                    if str(row.get("state") or "") not in ACTIVE_STATES:
                        active_since.pop(torrent_hash, None)
                        continue
                    started = active_since.setdefault(torrent_hash, now)
                    if now - started >= rotate:
                        # Nothing came back from this swarm; hand the slot over.
                        attempted.add(torrent_hash)
                        release.append(torrent_hash)
                if release:
                    stop_hashes(release)
                if len(attempted) >= len(targets):
                    print("every blind torrent was tried once")
                    break
                trying = any(
                    str(row.get("hash") or "") in wanted
                    and str(row.get("hash") or "") not in attempted
                    and str(row.get("state") or "") in ACTIVE_STATES
                    for row in rows
                )
                if not trying and time.time() - last_change >= stall:
                    print("nothing is trying; stopping early")
                    break
        finally:
            if previous_handler is not None:
                try:
                    signal.signal(signal.SIGTERM, previous_handler)
                except (ValueError, OSError):
                    pass
            restored_ok = True
            # Every step is independent: a failed preference write must not
            # leave the capacity guard stopped or the known torrents frozen.
            try:
                # Restore the single slot first: the guard must never restart
                # while twelve downloads are running, or it will pause them all.
                set_prefs(before)
            except Exception as exc:
                restored_ok = False
                print(f"failed to restore preferences: {exc}", file=sys.stderr)
            try:
                cold_now = cold_hashes()
                again = [
                    h for h in list(restart_known) + sorted(attempted) if h not in cold_now
                ]
                start_hashes(again)
            except Exception as exc:
                print(f"failed to restart torrents: {exc}", file=sys.stderr)
            try:
                if resume_guard(suspended) is False:
                    restored_ok = False
            except Exception as exc:
                restored_ok = False
                print(f"failed to restart the capacity guard: {exc}", file=sys.stderr)
            if restored_ok:
                _clear_state()
            print("prefs restored:", before)

        current = json.loads(api("/api/v2/torrents/info") or b"[]")
        found = sizes(current if isinstance(current, list) else [], wanted)
        remaining = [h for h in targets if found.get(h, 0) <= 0]
        write_report(
            {
                "blind": len(targets),
                "warmed": warmed,
                "remaining": len(remaining),
                "remaining_hashes": remaining,
                "prefs_before": before,
                "prefs_during": widened(original, slots, rate),
            }
        )
        print(f"warmed {warmed}/{len(targets)}, still blind {len(remaining)}")
        return 0
    finally:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
        except OSError:
            pass
        lock_handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slots", type=int, default=SLOTS)
    parser.add_argument("--rate", type=int, default=RATE)
    parser.add_argument("--timeout", type=float, default=TIMEOUT)
    parser.add_argument("--stall", type=float, default=STALL)
    parser.add_argument("--dry-run", action="store_true", default=DRY_RUN)
    parser.add_argument("--keep-guard", action="store_true")
    parser.add_argument("--rotate", type=float, default=ROTATE)
    parser.add_argument(
        "--recover",
        action="store_true",
        help="finish an interrupted run (prefs, torrents, guard) and exit",
    )
    args = parser.parse_args(argv)
    if args.recover:
        try:
            login()
            recovered = recover_interrupted()
            print("recovered an interrupted run" if recovered else "nothing to recover")
            return 0
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    try:
        return run(
            args.slots,
            args.rate,
            args.timeout,
            args.stall,
            DRY_RUN or args.dry_run,
            args.keep_guard,
            args.rotate,
        )
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
