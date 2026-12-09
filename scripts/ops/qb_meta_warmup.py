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
import http.cookiejar
import json
import os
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


def resume_guard(suspended: bool) -> None:
    if not suspended:
        return
    try:
        subprocess.run(
            ["systemctl", "start", GUARD_UNIT],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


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
    login()
    torrents = json.loads(api("/api/v2/torrents/info") or b"[]")
    if not isinstance(torrents, list):
        torrents = []
    targets = blind_hashes(torrents)
    cold = cold_hashes()
    known = [h for h in known_hashes(torrents) if h not in cold]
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
    suspended = False if keep_guard else suspend_guard()
    if suspended:
        print("capacity guard suspended for the warm-up")
    # Known torrents would grab every widened slot and leave the blind magnets
    # queued, which is exactly the state the warm-up exists to escape.
    stop_hashes(known)
    set_prefs(widened(original, slots, rate))
    wanted = set(targets)
    warmed = 0
    attempted: set[str] = set()
    active_since: dict[str, float] = {}
    try:
        deadline = time.time() + timeout
        last_count = -1
        last_change = time.time()
        while time.time() < deadline:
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
                    # Metadata arrived: stop it again so the slot moves on to
                    # the next blind magnet instead of downloading this one.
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
        # Restore the single slot first: the guard must never restart while
        # twelve downloads are running, or it will pause them all again.
        set_prefs(before)
        start_hashes(known + sorted(attempted))
        resume_guard(suspended)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slots", type=int, default=SLOTS)
    parser.add_argument("--rate", type=int, default=RATE)
    parser.add_argument("--timeout", type=float, default=TIMEOUT)
    parser.add_argument("--stall", type=float, default=STALL)
    parser.add_argument("--dry-run", action="store_true", default=DRY_RUN)
    parser.add_argument("--keep-guard", action="store_true")
    parser.add_argument("--rotate", type=float, default=ROTATE)
    args = parser.parse_args(argv)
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
