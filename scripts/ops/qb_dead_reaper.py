#!/usr/bin/env python3
"""Reap incomplete qBittorrent torrents that have stopped making progress.

A wall-clock timeout is unsafe: a large but healthy torrent can take more than
an hour, and the capacity guard deliberately pauses all downloads when the disk
is tight.  This reaper therefore measures *no progress*, not total age:

* one hour with no progress and no seeds is treated as dead;
* six hours with no progress even with seeds is treated as dead;
* completed, queued, checking and (by default) user-stopped torrents are left
  alone;
* nothing is deleted while the capacity guard has qBittorrent paused.

The script only uses the Python standard library and qBittorrent's Web API.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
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
STATE_PATH = Path(
    os.environ.get("QB_REAPER_STATE", "/opt/qbittorrent/reaper_state.json")
)
LOG_PATH = Path(os.environ.get("QB_REAPER_LOG", "/opt/qbittorrent/reaper.log"))
GUARD_STATUS = Path(
    os.environ.get("QB_GUARD_STATUS", "/run/media-capacity/status.json")
)
STALL_SECONDS = float(os.environ.get("QB_REAPER_STALL_SECONDS", "3600"))
HARD_STALL_SECONDS = float(os.environ.get("QB_REAPER_HARD_STALL_SECONDS", "21600"))
MIN_PROGRESS_BYTES = int(os.environ.get("QB_REAPER_MIN_PROGRESS_BYTES", "1048576"))
DRY_RUN = os.environ.get("QB_REAPER_DRY_RUN", "0").strip().lower() in {
    "1",
    "true",
    "yes",
}
INCLUDE_STOPPED = os.environ.get("QB_REAPER_INCLUDE_STOPPED", "0").strip().lower() in {
    "1",
    "true",
    "yes",
}

# States that are not actively trying to download.  queuedDL is deliberately
# excluded: it has not been given a slot yet, so "no progress" says nothing
# about whether the torrent is dead.
SKIP_STATES = {
    "allocating",
    "checkingDL",
    "checkingUP",
    "checkingResumeData",
    "moving",
    "queuedForChecking",
}
PAUSED_STATES = {"stoppedDL", "pausedDL"}
COMPLETE_STATES = {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP"}
DEAD_STATES = {"stalledDL", "metaDL", "forcedMetaDL", "missingFiles"}

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or now(), timezone.utc).isoformat(
        timespec="seconds"
    )


def log_event(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        print(f"reaper log write failed: {exc}", file=sys.stderr, flush=True)


def api(path: str, data: dict[str, str] | None = None) -> bytes:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(
        BASE + path,
        data=body,
        method="POST" if data is not None else "GET",
    )
    with opener.open(request, timeout=20) as response:
        return response.read()


def login() -> None:
    if not PASSWORD:
        raise RuntimeError("QB_PASS is not configured")
    api("/api/v2/auth/login", {"username": USER, "password": PASSWORD})


def load_state() -> dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "torrents": {}}
    if not isinstance(raw, dict):
        return {"version": 1, "torrents": {}}
    torrents = raw.get("torrents")
    if not isinstance(torrents, dict):
        raw["torrents"] = {}
    raw["version"] = 1
    return raw


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(temporary, STATE_PATH)


def guard_paused() -> bool:
    """Return true when the capacity guard has deliberately stopped qB."""
    try:
        raw = json.loads(GUARD_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    actions = raw.get("actions") or []
    if "pause-qb" in actions:
        return True
    qb = raw.get("qb") or {}
    if not isinstance(qb, dict):
        return False
    if qb.get("container") in {"paused", "exited", "dead"}:
        return True
    try:
        return int(qb.get("paused_hashes") or 0) > 0
    except (TypeError, ValueError):
        return False


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def progressed(record: dict[str, Any], torrent: dict[str, Any]) -> bool:
    """Return true when the torrent moved by at least one configured chunk."""
    old_left = _as_int(record.get("amount_left"), -1)
    new_left = _as_int(torrent.get("amount_left"), -1)
    if old_left >= 0 and new_left >= 0:
        return old_left - new_left >= MIN_PROGRESS_BYTES
    return _as_float(torrent.get("progress")) > _as_float(
        record.get("progress")
    ) + 1e-9


def should_delete(
    torrent: dict[str, Any],
    record: dict[str, Any],
    at: float,
) -> tuple[bool, str]:
    """Decide whether an incomplete torrent is dead.  Pure for unit tests."""
    progress = _as_float(torrent.get("progress"))
    if progress >= 0.999999:
        return False, "complete"
    state = str(torrent.get("state") or "")
    if state in COMPLETE_STATES:
        return False, "complete-state"
    if state in SKIP_STATES:
        return False, "transient-state"
    if state == "queuedDL":
        return False, "queued"
    if state in PAUSED_STATES and not INCLUDE_STOPPED:
        return False, "paused-by-user-or-guard"

    age = at - _as_float(record.get("since"), at)
    if age < STALL_SECONDS:
        return False, "young"
    seeds = _as_int(torrent.get("num_seeds"))
    if seeds == 0 or state in DEAD_STATES:
        return True, "no-progress-no-seeds"
    if age >= HARD_STALL_SECONDS:
        return True, "no-progress-hard-timeout"
    return False, "slow-but-has-seeds"


def delete_torrent(torrent_hash: str, torrent: dict[str, Any], reason: str) -> bool:
    payload = {
        "hashes": torrent_hash,
        "deleteFiles": "true",
    }
    event = {
        "ts": iso(),
        "hash": torrent_hash,
        "name": torrent.get("name") or "",
        "state": torrent.get("state") or "",
        "progress": round(_as_float(torrent.get("progress")), 6),
        "amount_left": _as_int(torrent.get("amount_left")),
        "num_seeds": _as_int(torrent.get("num_seeds")),
        "reason": reason,
        "dry_run": DRY_RUN,
    }
    if DRY_RUN:
        event["action"] = "would-delete"
        log_event(event)
        return False
    try:
        api("/api/v2/torrents/delete", payload)
    except (OSError, urllib.error.URLError) as exc:
        event["action"] = "delete-failed"
        event["error"] = str(exc)
        log_event(event)
        return False
    event["action"] = "deleted"
    log_event(event)
    return True


def run() -> int:
    state = load_state()
    records = state.setdefault("torrents", {})
    at = now()

    if guard_paused():
        # Downloads are frozen on purpose.  Do not count that pause as a
        # stall; restart the clock for every incomplete torrent.
        for record in records.values():
            if isinstance(record, dict):
                record["since"] = at
                record["last_progress"] = at
        save_state(state)
        log_event({"ts": iso(at), "action": "skip", "reason": "capacity-guard-paused"})
        return 0

    login()
    payload = json.loads(api("/api/v2/torrents/info") or b"[]")
    torrents = payload if isinstance(payload, list) else []
    seen: set[str] = set()

    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash:
            continue
        seen.add(torrent_hash)
        progress = _as_float(torrent.get("progress"))
        if progress >= 0.999999:
            records.pop(torrent_hash, None)
            continue

        record = records.get(torrent_hash)
        if not isinstance(record, dict):
            records[torrent_hash] = {
                "name": torrent.get("name") or "",
                "amount_left": _as_int(torrent.get("amount_left")),
                "progress": progress,
                "since": at,
                "last_progress": at,
            }
            continue

        if progressed(record, torrent):
            record.update(
                {
                    "name": torrent.get("name") or "",
                    "amount_left": _as_int(torrent.get("amount_left")),
                    "progress": progress,
                    "since": at,
                    "last_progress": at,
                }
            )
            continue

        remove, reason = should_delete(torrent, record, at)
        if remove:
            if delete_torrent(torrent_hash, torrent, reason):
                records.pop(torrent_hash, None)
            continue

        record.update(
            {
                "name": torrent.get("name") or "",
                "amount_left": _as_int(torrent.get("amount_left")),
                "progress": progress,
            }
        )

    for torrent_hash in list(records):
        if torrent_hash not in seen:
            records.pop(torrent_hash, None)

    save_state(state)
    return 0


def main() -> int:
    try:
        return run()
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        log_event({"ts": iso(), "action": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
