#!/usr/bin/env python3
"""Reap incomplete qBittorrent torrents that have stopped making progress.

A wall-clock timeout is unsafe: a large but healthy torrent can take more than
an hour, and the capacity guard deliberately pauses all downloads when the disk
is tight.  This reaper therefore measures *no progress*, not total age:

* one hour with no progress and no seeds is treated as dead;
* six hours with no progress even with seeds is treated as dead;
* an active download below 50 KiB/s averaged over 30 minutes, with less than
  50% progress, is treated as slow and deleted after a 15 minute grace period;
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
# num_complete == 0 means nobody in the swarm holds the whole file, so waiting
# cannot finish it.  A short grace lets DHT/tracker counts settle, then the
# single download slot is handed to a torrent that can actually complete.
SEEDLESS_GRACE_SECONDS = float(
    os.environ.get("QB_REAPER_SEEDLESS_GRACE_SECONDS", "1800")
)
# Slow-download policy.  This uses average bytes gained over a window, not the
# instantaneous qB speed, so a task that briefly reports 0 B/s is not killed.
SLOW_SPEED_BYTES = int(os.environ.get("QB_REAPER_SLOW_SPEED_BYTES", "51200"))
SLOW_SECONDS = float(os.environ.get("QB_REAPER_SLOW_SECONDS", "1800"))
SLOW_GRACE_SECONDS = float(os.environ.get("QB_REAPER_SLOW_GRACE_SECONDS", "900"))
SLOW_MAX_PROGRESS = float(os.environ.get("QB_REAPER_SLOW_MAX_PROGRESS", "0.5"))
# Never throw away a nearly finished file just because the last few peers
# disappeared.  The remaining bytes are cheap to keep and expensive to redownload.
KEEP_PROGRESS = float(os.environ.get("QB_REAPER_KEEP_PROGRESS", "0.90"))
# A magnet whose metadata never arrives has size 0 and can never download, yet
# it keeps a queue slot.  Give the metadata fetch a hard window; forty dead
# magnets once filled the whole queue and blocked every real download.
# Only a magnet that is actually fetching (metaDL) is judged on this window:
# qB never fetches metadata for a torrent that is still queued, so silence in
# queuedDL proves nothing.  Queued entries get a much longer queue TTL instead.
NO_METADATA_SECONDS = float(os.environ.get("QB_REAPER_NO_METADATA_SECONDS", "21600"))
QUEUE_TTL_SECONDS = float(os.environ.get("QB_REAPER_QUEUE_TTL_SECONDS", "2592000"))
# A swarm that lost its seeds decays into a crowd of leechers parked at the same
# percentage: nobody ahead of us holds the missing pieces, so the speed falls to
# zero and never recovers.  Waiting the full hard-stall window only keeps the
# single download slot busy, so park the torrent as soon as the frontier is
# visible and let the next one try.
FRONTIER_MARGIN = float(os.environ.get("QB_REAPER_FRONTIER_MARGIN", "0.01"))
FRONTIER_SECONDS = float(os.environ.get("QB_REAPER_FRONTIER_SECONDS", "900"))
# Rotation: with one download slot, a torrent crawling at 10 KiB/s holds the
# whole queue hostage for days.  When a torrent stays under ROTATE_SPEED_BYTES
# for ROTATE_SECONDS while other torrents wait for the slot, it is parked
# (partial files kept) so the slot moves on; cold retry brings it back later.
ROTATE_SPEED_BYTES = int(os.environ.get("QB_REAPER_ROTATE_SPEED_BYTES", "262144"))
ROTATE_SECONDS = float(os.environ.get("QB_REAPER_ROTATE_SECONDS", "1800"))
ROTATE_MAX_PROGRESS = float(
    os.environ.get("QB_REAPER_ROTATE_MAX_PROGRESS", "0.98")
)
# Deleting a half-downloaded torrent throws away every byte already paid for.
# Park it stopped (cold) instead, retry later, and only delete the files after
# the attempt budget or the age budget is exhausted.
COLD_ATTEMPTS = int(os.environ.get("QB_REAPER_COLD_ATTEMPTS", "3"))
COLD_RETRY_SECONDS = float(os.environ.get("QB_REAPER_COLD_RETRY_SECONDS", "43200"))
COLD_MAX_BYTES = int(os.environ.get("QB_REAPER_COLD_MAX_BYTES", "21474836480"))
COLD_MAX_AGE_SECONDS = float(
    os.environ.get("QB_REAPER_COLD_MAX_AGE_SECONDS", "604800")
)
COLD_PATH = Path(os.environ.get("QB_REAPER_COLD", "/opt/qbittorrent/cold.json"))
# A torrent that is missing only its last megabytes is worth retrying long
# before the 12 h cold timer: finishing it is the cheapest way to take bytes
# off the disk (2026-12-09: two parked torrents held 13 GiB hostage while the
# disk sat at 14 GiB free).  Near-complete retries do not burn the attempt
# budget; after NEAR_MAX_RETRIES the entry falls back to the normal cold path.
NEAR_COMPLETE_LEFT = int(
    os.environ.get("QB_REAPER_COLD_NEAR_LEFT", str(1 * 1024**3))
)
NEAR_RETRY_SECONDS = float(
    os.environ.get("QB_REAPER_COLD_NEAR_RETRY_SECONDS", "600")
)
NEAR_MAX_RETRIES = int(os.environ.get("QB_REAPER_COLD_NEAR_MAX_RETRIES", "6"))
# A magnet that never got metadata and was then parked by the guard has no
# bytes to preserve, and qB only fetches metadata for started torrents, so a
# paused blind magnet can never recover on its own.
NO_METADATA_PAUSED_SECONDS = float(
    os.environ.get("QB_REAPER_NO_METADATA_PAUSED_SECONDS", "43200")
)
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
# States in which the torrent is not trying: queued for a slot, waiting for
# metadata, paused, or not started yet.  Time spent here must not count as a
# stall, otherwise a magnet that waited four hours in the queue is deleted on
# the first pass after it finally starts.
INACTIVE_STATES = PAUSED_STATES | {
    "queuedDL",
    "metaDL",
    "forcedMetaDL",
    "checkingResumeData",
    "queuedForChecking",
    "queuedUP",
    "stoppedUP",
    "pausedUP",
}
COMPLETE_STATES = {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP"}
DEAD_STATES = {"stalledDL", "metaDL", "forcedMetaDL", "missingFiles"}
SLOW_SKIP_STATES = SKIP_STATES | PAUSED_STATES | COMPLETE_STATES | {"queuedDL"}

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
    # paused_hashes is the guard's normal parking list, not a pause signal:
    # treating it as one froze the reaper for good once admission control kept
    # a handful of torrents parked by design (2026-12-09).
    return qb.get("container") in {"paused", "exited", "dead"}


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


def swarm_seedless(torrent: dict[str, Any]) -> bool:
    """True when the swarm has no seeds at all, not merely no connections."""
    swarm = _as_int(torrent.get("num_complete"), -1)
    if swarm >= 0:
        return swarm == 0
    return _as_int(torrent.get("num_seeds")) == 0


def peer_progress_max(peers: dict[str, Any] | None) -> float | None:
    """Highest progress among the connected peers, or None when unknown."""
    if not isinstance(peers, dict):
        return None
    best: float | None = None
    for peer in peers.values():
        if not isinstance(peer, dict):
            continue
        value = _as_float(peer.get("progress"), -1.0)
        if value < 0:
            continue
        if best is None or value > best:
            best = value
    return best


def frontier_stalled(
    torrent: dict[str, Any],
    peers: dict[str, Any] | None,
    record: dict[str, Any],
    at: float,
) -> tuple[bool, str]:
    """True when the swarm cannot give us another byte.

    Every leecher sits at the same percentage and no seed is connected, so the
    missing pieces are simply not in the swarm.  The download crawls up to that
    frontier and stops for good.
    """
    if str(torrent.get("state") or "") != "downloading":
        return False, "not-active"
    progress = _as_float(torrent.get("progress"))
    if progress >= KEEP_PROGRESS:
        return False, "near-complete-kept"
    best = peer_progress_max(peers)
    if best is None:
        return False, "no-peer-data"
    if best - progress >= FRONTIER_MARGIN or _as_int(torrent.get("num_seeds")) > 0:
        record.pop("frontier_since", None)
        return False, "peer-ahead"
    since = _as_float(record.get("frontier_since"), 0.0)
    if since <= 0:
        record["frontier_since"] = at
        return False, "frontier-grace"
    if at - since < FRONTIER_SECONDS:
        return False, "frontier-wait"
    return True, "frontier-stalled"


def fetch_peers(torrent_hash: str) -> dict[str, Any] | None:
    """Return qB's connected peer table, or None when it cannot be read."""
    try:
        payload = json.loads(
            api("/api/v2/sync/torrentPeers?hash=" + urllib.parse.quote(torrent_hash))
            or b"{}"
        )
    except (urllib.error.URLError, ValueError):
        return None
    return payload.get("peers") if isinstance(payload, dict) else None


def slow_delete_reason(
    torrent: dict[str, Any],
    record: dict[str, Any],
    at: float,
) -> tuple[bool, str]:
    """Return true when an active task has a persistently slow average speed.

    A single low qB ``dlspeed`` sample is noisy, so this compares the bytes
    remaining at the start and end of a full window.  High-progress tasks are
    left to finish; deleting an 80% complete torrent to save a little bandwidth
    is worse than keeping it.
    """
    progress = _as_float(torrent.get("progress"))
    if progress >= 0.999999:
        return False, "complete"
    state = str(torrent.get("state") or "")
    if state in SLOW_SKIP_STATES:
        return False, "slow-skip-state"
    if progress >= SLOW_MAX_PROGRESS:
        return False, "slow-but-high-progress"

    left = _as_int(torrent.get("amount_left"), -1)
    if left <= 0:
        return False, "unknown-remaining"

    first_seen = _as_float(record.get("first_seen"), at)
    if at - first_seen < SLOW_GRACE_SECONDS:
        return False, "slow-grace"

    speed_since = _as_float(record.get("speed_since"), at)
    speed_left = _as_int(record.get("speed_left"), left)
    elapsed = at - speed_since
    if elapsed < SLOW_SECONDS:
        return False, "slow-window"
    gained = speed_left - left
    if gained < 0:
        return False, "slow-reset"
    average = gained / elapsed if elapsed > 0 else 0.0
    if average < SLOW_SPEED_BYTES:
        return True, f"slow-average-{int(average)}Bps"
    return False, "slow-fast-enough"


def rotate_stalled(
    record: dict[str, Any],
    torrent: dict[str, Any],
    at: float,
    queue_waiting: bool,
) -> tuple[bool, str]:
    """Park a crawling torrent so the single download slot can rotate.

    Only an active torrent that has stayed under ROTATE_SPEED_BYTES for the
    whole window counts, and only while another torrent is waiting for the
    slot: with an empty queue there is nothing to rotate to.  Nothing is
    discarded -- cold_park keeps the partial files.  A nearly finished torrent
    is left alone, its last megabytes are worth more than a fresh start.
    """
    if not queue_waiting:
        record.pop("rotate_since", None)
        return False, "rotate-no-queue"
    if _as_float(torrent.get("progress")) >= ROTATE_MAX_PROGRESS:
        record.pop("rotate_since", None)
        return False, "rotate-near-complete"
    if str(torrent.get("state") or "") not in {
        "downloading",
        "stalledDL",
        "forcedDL",
    }:
        record.pop("rotate_since", None)
        return False, "rotate-not-active"
    speed = _as_int(torrent.get("dlspeed"), 0)
    if speed >= ROTATE_SPEED_BYTES:
        record.pop("rotate_since", None)
        return False, "rotate-fast-enough"
    since = _as_float(record.setdefault("rotate_since", at), at)
    if at - since < ROTATE_SECONDS:
        return False, "rotate-window"
    return True, f"rotate-slow-{speed}Bps"


def refresh_speed_window(
    record: dict[str, Any],
    torrent: dict[str, Any],
    at: float,
) -> None:
    """Open a new averaging window after the old one has been consumed."""
    left = _as_int(torrent.get("amount_left"), -1)
    if left <= 0:
        return
    since = _as_float(record.get("speed_since"), at)
    if at - since >= SLOW_SECONDS:
        record["speed_since"] = at
        record["speed_left"] = left


def reset_stall_clock(
    record: dict[str, Any],
    torrent: dict[str, Any],
    at: float,
) -> None:
    """Count only time the torrent was actually allowed to run.

    A torrent that waited hours in queuedDL carries an old start stamp; without
    this reset it would be judged "no progress for three hours" the moment it
    finally starts.
    """
    state = str(torrent.get("state") or "")
    if state in INACTIVE_STATES:
        record.setdefault("inactive_since", at)
        return
    if "inactive_since" in record:
        record.pop("inactive_since", None)
        record["since"] = at


def born_at(torrent: dict[str, Any], record: dict[str, Any], at: float) -> float:
    """When this torrent first showed up, preferring qB's own timestamp.

    The reaper's own first_seen field is recreated whenever the state file is
    reset, which made an ancient metadata-less magnet look brand new and kept
    it alive forever.  qB's added_on never resets.
    """
    added = _as_float(torrent.get("added_on"), 0)
    if added > 0:
        return added
    return _as_float(record.get("first_seen"), at)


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
    age = at - _as_float(record.get("since"), at)
    size = torrent.get("size")
    if size is not None and _as_int(size) <= 0:
        # A metadata-less magnet has never downloaded a byte.  In queuedDL it
        # has not been given a slot, and qB only fetches metadata for started
        # torrents, so queue time is not evidence of death: those entries get
        # the queue TTL instead.  Only metaDL is actually trying.
        born = born_at(torrent, record, at)
        if state in PAUSED_STATES:
            if at - born >= NO_METADATA_PAUSED_SECONDS:
                return True, "no-metadata-paused"
            return False, "paused"
        if state in {"metaDL", "forcedMetaDL"}:
            if age >= NO_METADATA_SECONDS:
                return True, "no-metadata"
            return False, "metadata-pending"
        if state == "queuedDL":
            if at - born >= QUEUE_TTL_SECONDS:
                return True, "queue-ttl"
            return False, "queued"
        return False, "metadata-pending"
    if state == "queuedDL":
        # Metadata is in hand: this torrent is only waiting for qB's single
        # download slot.  A restore backlog can keep it queued for days without
        # anything being wrong, so queue age is not evidence against it; it gets
        # judged once qB promotes it to an active state.
        return False, "queued-for-slot"
    if state in PAUSED_STATES and not INCLUDE_STOPPED:
        return False, "paused-by-user-or-guard"
    if progress >= KEEP_PROGRESS:
        # Near-complete is normally sacred, but a seedless swarm will never
        # deliver the last bytes: keeping gigabytes hostage deadlocks the
        # download queue.
        if swarm_seedless(torrent) and age >= HARD_STALL_SECONDS:
            return True, "near-complete-no-seeds"
        return False, "near-complete-kept"
    if state not in PAUSED_STATES and swarm_seedless(torrent):
        if age >= SEEDLESS_GRACE_SECONDS:
            # Nobody holds the complete file: no amount of waiting finishes it.
            return True, "swarm-seedless"
        return False, "seedless-grace"
    if age < STALL_SECONDS:
        return False, "young"
    seeds = _as_int(torrent.get("num_seeds"))
    if seeds == 0 or state in DEAD_STATES:
        return True, "no-progress-no-seeds"
    if age >= HARD_STALL_SECONDS:
        return True, "no-progress-hard-timeout"
    return False, "slow-but-has-seeds"


def delete_torrent(
    torrent_hash: str,
    torrent: dict[str, Any],
    reason: str,
    delete_files: bool = True,
) -> bool:
    payload = {
        "hashes": torrent_hash,
        "deleteFiles": "true" if delete_files else "false",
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


def stop_torrent(torrent_hash: str) -> None:
    """Pause a torrent across qB 4.x and 5.x endpoint names."""
    try:
        api("/api/v2/torrents/stop", {"hashes": torrent_hash})
    except (OSError, urllib.error.URLError):
        api("/api/v2/torrents/pause", {"hashes": torrent_hash})


def start_torrent(torrent_hash: str) -> None:
    try:
        api("/api/v2/torrents/start", {"hashes": torrent_hash})
    except (OSError, urllib.error.URLError):
        api("/api/v2/torrents/resume", {"hashes": torrent_hash})


def load_cold() -> dict[str, Any]:
    try:
        data = json.loads(COLD_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cold(cold: dict[str, Any]) -> None:
    try:
        COLD_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = COLD_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(cold, ensure_ascii=False, sort_keys=True, indent=1),
            "utf-8",
        )
        tmp.replace(COLD_PATH)
    except OSError as exc:
        print(f"cold write failed: {exc}", file=sys.stderr, flush=True)


def cold_park(
    torrent_hash: str,
    torrent: dict[str, Any],
    reason: str,
    cold: dict[str, Any],
    at: float,
) -> str:
    """Keep a partial download instead of deleting it, and retry later.

    Returns "parked", "deleted", or "failed".  A torrent with nothing
    downloaded has nothing to preserve, so it is deleted outright.
    """
    size = _as_int(torrent.get("size"))
    left = _as_int(torrent.get("amount_left"))
    done = max(size - left, 0)
    entry = cold.get(torrent_hash)
    if not isinstance(entry, dict):
        entry = {"attempts": 0, "first_cold_at": at}
    previous_done = _as_int(entry.get("bytes_done"))
    entry["name"] = torrent.get("name") or entry.get("name") or ""
    entry["reason"] = reason
    entry["bytes_done"] = done
    entry["size"] = size
    entry["parked_at"] = at
    entry["state"] = "cold"
    if done > previous_done:
        # Real progress since the last park: the near-complete budget restarts.
        entry["near_retries"] = 0
    near = (
        0 < left <= NEAR_COMPLETE_LEFT
        and _as_int(entry.get("near_retries")) < NEAR_MAX_RETRIES
    )
    if near:
        entry["near_retries"] = _as_int(entry.get("near_retries")) + 1
        entry["retry_at"] = at + NEAR_RETRY_SECONDS
    else:
        entry["attempts"] = _as_int(entry.get("attempts")) + 1
        entry["retry_at"] = at + COLD_RETRY_SECONDS
    expired = entry["attempts"] >= COLD_ATTEMPTS or (
        at - _as_float(entry.get("first_cold_at"), at) >= COLD_MAX_AGE_SECONDS
    )
    if done <= 0 or expired:
        cold.pop(torrent_hash, None)
        if DRY_RUN:
            log_event(
                {
                    "ts": iso(at),
                    "hash": torrent_hash,
                    "name": entry.get("name") or "",
                    "reason": reason,
                    "attempts": entry["attempts"],
                    "action": "would-delete",
                }
            )
            return "deleted"
        if delete_torrent(torrent_hash, torrent, reason):
            log_event(
                {
                    "ts": iso(at),
                    "hash": torrent_hash,
                    "name": entry.get("name") or "",
                    "reason": reason,
                    "attempts": entry["attempts"],
                    "bytes_done": done,
                    "action": "deleted",
                }
            )
            return "deleted"
        return "failed"
    cold[torrent_hash] = entry
    if DRY_RUN:
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "name": entry.get("name") or "",
                "reason": reason,
                "attempts": entry["attempts"],
                "bytes_done": done,
                "action": "would-cold-park",
            }
        )
        return "parked"
    try:
        stop_torrent(torrent_hash)
    except (OSError, urllib.error.URLError) as exc:
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "name": entry.get("name") or "",
                "reason": reason,
                "error": str(exc),
                "action": "cold-park-failed",
            }
        )
        return "failed"
    log_event(
        {
            "ts": iso(at),
            "hash": torrent_hash,
            "name": entry.get("name") or "",
            "reason": reason,
            "attempts": entry["attempts"],
            "bytes_done": done,
            "action": "cold-parked",
        }
    )
    return "parked"


def retry_cold(
    cold: dict[str, Any],
    torrents: dict[str, dict[str, Any]],
    records: dict[str, Any],
    at: float,
) -> int:
    """Restart parked torrents whose retry time has come."""
    started = 0
    for torrent_hash, entry in list(cold.items()):
        if not isinstance(entry, dict):
            cold.pop(torrent_hash, None)
            continue
        if at < _as_float(entry.get("retry_at"), 0):
            continue
        torrent = torrents.get(torrent_hash)
        if torrent is None:
            cold.pop(torrent_hash, None)
            continue
        if DRY_RUN:
            entry["retry_at"] = at + COLD_RETRY_SECONDS
            started += 1
            continue
        try:
            start_torrent(torrent_hash)
        except (OSError, urllib.error.URLError):
            continue
        entry["retry_at"] = at + COLD_RETRY_SECONDS
        entry["last_retry_at"] = at
        entry["state"] = "warm"
        records.pop(torrent_hash, None)
        started += 1
    return started


def release_started_cold(
    cold: dict[str, Any],
    torrents: dict[str, dict[str, Any]],
) -> int:
    """Mark cold entries whose torrent was started by someone else as warm.

    Only the reaper may start a parked torrent.  The metadata warm-up, a guard
    resume or a qB restart can start one anyway, and while the entry still says
    "cold" the main loop skips it ("parked on purpose") -- so a torrent that is
    actually running never gets rotated again and can sit stalled forever
    (2026-12-09: three cold torrents ran with no rotation after the old warm-up
    restarted them).
    """
    released = 0
    for torrent_hash, entry in cold.items():
        if not isinstance(entry, dict) or entry.get("state") != "cold":
            continue
        torrent = torrents.get(torrent_hash)
        if torrent is None:
            continue
        if str(torrent.get("state") or "") in PAUSED_STATES:
            continue
        entry["state"] = "warm"
        released += 1
    return released


def enforce_cold_budget(
    cold: dict[str, Any],
    torrents: dict[str, dict[str, Any]],
    at: float,
) -> int:
    """Delete the oldest parked torrents when the cold cache outgrows its cap."""
    total = sum(
        _as_int(entry.get("bytes_done"))
        for entry in cold.values()
        if isinstance(entry, dict)
    )
    if total <= COLD_MAX_BYTES:
        return 0
    evicted = 0
    order = sorted(
        (item for item in cold.items() if isinstance(item[1], dict)),
        key=lambda item: _as_float(item[1].get("parked_at"), 0),
    )
    for torrent_hash, entry in order:
        if total <= COLD_MAX_BYTES:
            break
        torrent = torrents.get(torrent_hash) or {
            "hash": torrent_hash,
            "name": entry.get("name") or "",
        }
        if not DRY_RUN and not delete_torrent(
            torrent_hash, torrent, "cold-budget"
        ):
            continue
        total -= _as_int(entry.get("bytes_done"))
        cold.pop(torrent_hash, None)
        evicted += 1
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "name": entry.get("name") or "",
                "bytes_done": _as_int(entry.get("bytes_done")),
                "reason": "cold-budget",
                "action": "deleted",
            }
        )
    return evicted


def reclaim_frozen(
    records: dict[str, Any],
    at: float,
    cold: dict[str, Any] | None = None,
) -> int:
    """Reclaim seedless torrents while the capacity guard holds downloads."""
    cold = cold if cold is not None else {}
    login()
    payload = json.loads(api("/api/v2/torrents/info") or b"[]")
    torrents = payload if isinstance(payload, list) else []
    alive: set[str] = set()
    removed = 0
    for torrent in torrents:
        if not isinstance(torrent, dict):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash:
            continue
        progress = _as_float(torrent.get("progress"))
        left = _as_int(torrent.get("amount_left"))
        if progress >= 0.999999 or left <= 0:
            records.pop(torrent_hash, None)
            continue
        alive.add(torrent_hash)
        record = records.get(torrent_hash)
        if not isinstance(record, dict) or record.get("frozen_left") != left:
            records[torrent_hash] = {
                "name": torrent.get("name") or "",
                "amount_left": left,
                "progress": progress,
                "since": at,
                "last_progress": at,
                "first_seen": at,
                "speed_since": at,
                "speed_left": left,
                "frozen_left": left,
                "frozen_since": at,
            }
            continue
        if not swarm_seedless(torrent):
            continue
        if at - _as_float(record.get("frozen_since"), at) < HARD_STALL_SECONDS:
            continue
        outcome = cold_park(
            torrent_hash, torrent, "frozen-no-swarm-seeds", cold, at
        )
        if outcome != "failed":
            records.pop(torrent_hash, None)
            removed += 1
    for torrent_hash in list(records):
        if torrent_hash not in alive:
            records.pop(torrent_hash, None)
    return removed


def run() -> int:
    state = load_state()
    records = state.setdefault("torrents", {})
    cold = load_cold()
    at = now()

    if guard_paused():
        # Downloads are frozen on purpose, so a pause is not a stall.  Still
        # reclaim torrents whose swarm has no seeds at all once they have sat
        # unchanged for a hard window, otherwise a frozen queue can never
        # shrink and the capacity guard never resumes.
        reclaimed = reclaim_frozen(records, at, cold)
        enforce_cold_budget(cold, {}, at)
        save_cold(cold)
        save_state(state)
        log_event(
            {
                "ts": iso(at),
                "action": "frozen",
                "reason": "capacity-guard-paused",
                "reclaimed": reclaimed,
            }
        )
        return 0

    login()
    payload = json.loads(api("/api/v2/torrents/info") or b"[]")
    torrents = payload if isinstance(payload, list) else []
    by_hash = {
        str(item.get("hash")): item
        for item in torrents
        if isinstance(item, dict) and item.get("hash")
    }
    queue_waiting = any(
        str(item.get("state") or "") == "queuedDL"
        and _as_int(item.get("size")) > 0
        for item in by_hash.values()
    )
    restarted = retry_cold(cold, by_hash, records, at)
    if restarted:
        log_event({"ts": iso(at), "action": "cold-retry", "started": restarted})
    released = release_started_cold(cold, by_hash)
    if released:
        log_event({"ts": iso(at), "action": "cold-released", "count": released})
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
            cold.pop(torrent_hash, None)
            continue

        parked = cold.get(torrent_hash)
        if isinstance(parked, dict) and parked.get("state") == "cold":
            # Parked on purpose: stopped, files kept, waiting for its retry.
            continue

        record = records.get(torrent_hash)
        if not isinstance(record, dict):
            left = _as_int(torrent.get("amount_left"))
            records[torrent_hash] = {
                "name": torrent.get("name") or "",
                "amount_left": left,
                "progress": progress,
                "since": at,
                "last_progress": at,
                "first_seen": at,
                "speed_since": at,
                "speed_left": left,
            }
            continue

        reset_stall_clock(record, torrent, at)

        remove, reason = slow_delete_reason(torrent, record, at)
        if remove:
            if cold_park(torrent_hash, torrent, reason, cold, at) != "failed":
                records.pop(torrent_hash, None)
            else:
                refresh_speed_window(record, torrent, at)
            continue

        refresh_speed_window(record, torrent, at)

        rotate, rotate_reason = rotate_stalled(record, torrent, at, queue_waiting)
        if rotate:
            if cold_park(torrent_hash, torrent, rotate_reason, cold, at) != "failed":
                records.pop(torrent_hash, None)
                continue
            record.pop("rotate_since", None)

        if "first_seen" not in record:
            record["first_seen"] = _as_float(record.get("since"), at)
        if "speed_since" not in record:
            record["speed_since"] = at
        if "speed_left" not in record:
            record["speed_left"] = _as_int(torrent.get("amount_left"), 0)

        if progressed(record, torrent):
            record.pop("frontier_since", None)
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

        stalled, frontier_reason = frontier_stalled(
            torrent, fetch_peers(torrent_hash), record, at
        )
        if stalled:
            if cold_park(torrent_hash, torrent, frontier_reason, cold, at) != "failed":
                records.pop(torrent_hash, None)
            continue

        remove, reason = should_delete(torrent, record, at)
        if remove:
            if cold_park(torrent_hash, torrent, reason, cold, at) != "failed":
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
    for torrent_hash in list(cold):
        if torrent_hash not in seen:
            cold.pop(torrent_hash, None)

    enforce_cold_budget(cold, by_hash, at)
    save_cold(cold)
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
