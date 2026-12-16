#!/usr/bin/env python3
"""Conditionally evict low-value incomplete qBittorrent downloads.

This is the single controller allowed to delete qB torrents.  The capacity
guard may stop/start them, but never deletes.  Deletion is evidence-based and
conservative: completed media, keep-tagged tasks, user pauses, paths outside
the managed download root, shared trees and nearly finished files are protected
before any rule is evaluated.

Rules (all measured from observed state, not one last_activity sample):

* metadata black hole: no metadata for 24 h after at least 3 probes;
* seedless swarm: num_complete == 0 for 48 h, 3 windows, >= 1 h active;
* no progress: 72 h;
* slow: >= 48 h old, >= 6 h active, average < 64 KiB/s, ETA > 7 days;
* oversize: cannot fit current guard room, >= 6 h, progress < 5%;
* capacity-blocked: blocked by the guard for 7 days;
* near-complete: protected until 72 h + 24 h grace;
* queue backlog: metadata-less queued entry for 30 days.

Each run is capped at 3 deletions / 10 per day / 10 GiB per day, re-confirms
the exact hash, archives a bounded private record, deletes files only for an
exclusive path, and stops the batch on any unverified deletion.  Nothing is
deleted while the capacity guard has qBittorrent paused.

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
GUARD_STATE = Path(
    os.environ.get("QB_GUARD_STATE", "/opt/media-capacity/state.json")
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
SLOW_SECONDS = float(os.environ.get("QB_REAPER_SLOW_SECONDS", "1800"))
SLOW_GRACE_SECONDS = float(os.environ.get("QB_REAPER_SLOW_GRACE_SECONDS", "900"))
# Never throw away a nearly finished file just because the last few peers
# disappeared.  The remaining bytes are cheap to keep and expensive to redownload.
KEEP_PROGRESS = float(os.environ.get("QB_REAPER_KEEP_PROGRESS", "0.95"))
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
ROTATE_SPEED_BYTES = int(os.environ.get("QB_REAPER_ROTATE_SPEED_BYTES", "65536"))
ROTATE_SECONDS = float(os.environ.get("QB_REAPER_ROTATE_SECONDS", "1800"))
ROTATE_MAX_PROGRESS = float(
    os.environ.get("QB_REAPER_ROTATE_MAX_PROGRESS", "0.95")
)
ROTATE_RETRY_SECONDS = float(
    os.environ.get("QB_REAPER_ROTATE_RETRY_SECONDS", "7200")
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
# --- Conditional eviction policy (iteration-017) -------------------------
# This reaper is the only component allowed to delete qB torrents.  The
# capacity guard may stop/start torrents, but it must never delete them.
# Deletion is a last resort for project-managed, low-value incomplete tasks;
# user-paused tasks, keep-tagged tasks, completed media and conflict bundles
# are protected before any rule is evaluated.
PROTECTED_TAGS = {
    item.strip().lower()
    for item in os.environ.get(
        "QB_REAPER_PROTECTED_TAGS", "keep,protected,tgcopy-keep,no-reap"
    ).split(",")
    if item.strip()
}
META_BLACKHOLE_SECONDS = float(
    os.environ.get("QB_REAPER_META_BLACKHOLE_SECONDS", "21600")
)
META_PROBES_REQUIRED = int(os.environ.get("QB_REAPER_META_PROBES_REQUIRED", "3"))
SEEDLESS_SECONDS = float(os.environ.get("QB_REAPER_SEEDLESS_SECONDS", "43200"))
SEEDLESS_WINDOWS_REQUIRED = int(
    os.environ.get("QB_REAPER_SEEDLESS_WINDOWS_REQUIRED", "3")
)
SEEDLESS_MIN_ACTIVE_SECONDS = float(
    os.environ.get("QB_REAPER_SEEDLESS_MIN_ACTIVE_SECONDS", "3600")
)
NO_PROGRESS_SECONDS = float(
    os.environ.get("QB_REAPER_NO_PROGRESS_SECONDS", "86400")
)
NO_PROGRESS_ACTIVE_SECONDS = float(
    os.environ.get("QB_REAPER_NO_PROGRESS_ACTIVE_SECONDS", "7200")
)
NO_PROGRESS_RESET_GAP_SECONDS = int(
    os.environ.get("QB_REAPER_NO_PROGRESS_RESET_GAP_SECONDS", "21600")
)
SLOW_MIN_AGE_SECONDS = float(
    os.environ.get("QB_REAPER_SLOW_MIN_AGE_SECONDS", "86400")
)
SLOW_ACTIVE_SECONDS = float(
    os.environ.get("QB_REAPER_SLOW_ACTIVE_SECONDS", "10800")
)
SLOW_ETA_SECONDS = float(os.environ.get("QB_REAPER_SLOW_ETA_SECONDS", "604800"))
SLOW_SPEED_BYTES = int(os.environ.get("QB_REAPER_SLOW_SPEED_BYTES", "65536"))
SLOW_MAX_PROGRESS = float(os.environ.get("QB_REAPER_SLOW_MAX_PROGRESS", "0.95"))
OVERSIZE_TTL_SECONDS = float(
    os.environ.get("QB_REAPER_OVERSIZE_TTL_SECONDS", "21600")
)
OVERSIZE_CONFIRMATIONS = int(
    os.environ.get("QB_REAPER_OVERSIZE_CONFIRMATIONS", "3")
)
OVERSIZE_MAX_PROGRESS = float(
    os.environ.get("QB_REAPER_OVERSIZE_MAX_PROGRESS", "0.05")
)
CAPACITY_BLOCKED_TTL_SECONDS = float(
    os.environ.get("QB_REAPER_CAPACITY_BLOCKED_TTL_SECONDS", "259200")
)
NEAR_COMPLETE_GRACE_SECONDS = float(
    os.environ.get("QB_REAPER_NEAR_COMPLETE_GRACE_SECONDS", "43200")
)
NEAR_COMPLETE_LEFT_BYTES = int(
    os.environ.get("QB_REAPER_NEAR_COMPLETE_LEFT_BYTES", str(512 * 1024**2))
)
MAX_DELETIONS_PER_RUN = int(os.environ.get("QB_REAPER_MAX_DELETIONS_PER_RUN", "3"))
MAX_DELETIONS_PER_DAY = int(
    os.environ.get("QB_REAPER_MAX_DELETIONS_PER_DAY", "10")
)
MAX_BYTES_PER_DAY = int(
    os.environ.get("QB_REAPER_MAX_BYTES_PER_DAY", str(10 * 1024**3))
)
MAX_SINGLE_BYTES = int(
    os.environ.get("QB_REAPER_MAX_SINGLE_BYTES", str(20 * 1024**3))
)
META_MIN_ATTEMPT_SECONDS = float(
    os.environ.get("QB_REAPER_META_MIN_ATTEMPT_SECONDS", "3600")
)
PRESSURE_META_BLACKHOLE_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_META_BLACKHOLE_SECONDS", "10800")
)
PRESSURE_SEEDLESS_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_SEEDLESS_SECONDS", "21600")
)
PRESSURE_NO_PROGRESS_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_NO_PROGRESS_SECONDS", "43200")
)
PRESSURE_SLOW_MIN_AGE_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_SLOW_MIN_AGE_SECONDS", "43200")
)
PRESSURE_SLOW_ACTIVE_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_SLOW_ACTIVE_SECONDS", "10800")
)
PRESSURE_SLOW_ETA_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_SLOW_ETA_SECONDS", "259200")
)
PRESSURE_OVERSIZE_TTL_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_OVERSIZE_TTL_SECONDS", "7200")
)
PRESSURE_CAPACITY_BLOCKED_TTL_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_CAPACITY_BLOCKED_TTL_SECONDS", "172800")
)
PRESSURE_NEAR_COMPLETE_GRACE_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_NEAR_COMPLETE_GRACE_SECONDS", "43200")
)
PRESSURE_QUEUE_TTL_SECONDS = float(
    os.environ.get("QB_REAPER_PRESSURE_QUEUE_TTL_SECONDS", "259200")
)
PRESSURE_MAX_DELETIONS_PER_RUN = int(
    os.environ.get("QB_REAPER_PRESSURE_MAX_DELETIONS_PER_RUN", "5")
)
PRESSURE_MAX_DELETIONS_PER_DAY = int(
    os.environ.get("QB_REAPER_PRESSURE_MAX_DELETIONS_PER_DAY", "20")
)
EVICTION_COOLDOWN_SECONDS = float(
    os.environ.get("QB_REAPER_COOLDOWN_SECONDS", str(7 * 86400))
)
EVICTION_ARCHIVE = Path(
    os.environ.get("QB_REAPER_ARCHIVE", "/opt/qbittorrent/evictions.jsonl")
)
EVICTION_ARCHIVE_MAX_LINES = int(
    os.environ.get("QB_REAPER_ARCHIVE_MAX_LINES", "500")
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

# --- FAST_TURNOVER (iteration-038) ---------------------------------------
# The default remains the conservative legacy policy until the host env is
# switched deliberately.  In FAST_TURNOVER every user-submitted torrent is
# accepted by qB; only an actual, effective probe can make it a deletion
# candidate.  Queue time, capacity blocks, pauses and shared failures are not
# failure evidence.
FAST_TURNOVER = os.environ.get("QB_REAPER_FAST_TURNOVER", "1").strip().lower() in {
    "1",
    "true",
    "yes",
}
FAST_WARMUP_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_WARMUP_SECONDS", "300")
)
FAST_NO_PROGRESS_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_NO_PROGRESS_SECONDS", "900")
)
FAST_PROBE_MIN_ACTIVE_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_PROBE_MIN_ACTIVE_SECONDS", "1200")
)
FAST_MIN_SAMPLES = int(os.environ.get("QB_REAPER_FAST_MIN_SAMPLES", "3"))
FAST_SAMPLE_GAP_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_SAMPLE_GAP_SECONDS", "900")
)
FAST_SLOW_WINDOW_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_SLOW_WINDOW_SECONDS", "600")
)
FAST_SLOW_SPEED_BYTES = int(
    os.environ.get("QB_REAPER_FAST_SLOW_SPEED_BYTES", str(256 * 1024))
)
FAST_SLOW_ETA_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_SLOW_ETA_SECONDS", str(8 * 3600))
)
FAST_MAX_ETA_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_MAX_ETA_SECONDS", str(2 * 3600))
)
FAST_SWARM_MIN_AVAILABILITY = float(
    os.environ.get("QB_REAPER_FAST_SWARM_MIN_AVAILABILITY", "0.999")
)
FAST_METADATA_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_METADATA_SECONDS", "600")
)
FAST_NEAR_LEFT_BYTES = int(
    os.environ.get("QB_REAPER_FAST_NEAR_LEFT_BYTES", str(512 * 1024**2))
)
FAST_NEAR_PROGRESS = float(
    os.environ.get("QB_REAPER_FAST_NEAR_PROGRESS", "0.95")
)
FAST_NEAR_GRACE_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_NEAR_GRACE_SECONDS", "600")
)
FAST_MAX_DELETIONS_PER_RUN = int(
    os.environ.get("QB_REAPER_FAST_MAX_DELETIONS_PER_RUN", "3")
)
FAST_MAX_DELETIONS_PER_DAY = int(
    os.environ.get("QB_REAPER_FAST_MAX_DELETIONS_PER_DAY", "24")
)
FAST_MAX_BYTES_PER_DAY = int(
    os.environ.get("QB_REAPER_FAST_MAX_BYTES_PER_DAY", str(10 * 1024**3))
)
FAST_TOMBSTONE_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_TOMBSTONE_SECONDS", str(7 * 86400))
)
FAST_CIRCUIT_FAILURES = int(
    os.environ.get("QB_REAPER_FAST_CIRCUIT_FAILURES", "3")
)
FAST_CIRCUIT_SECONDS = float(
    os.environ.get("QB_REAPER_FAST_CIRCUIT_SECONDS", "1800")
)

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
USER_PAUSED_STATES = {"pausedDL"}
SYSTEM_STOPPED_STATES = {"stoppedDL"}
PAUSED_STATES = USER_PAUSED_STATES | SYSTEM_STOPPED_STATES
STOP_CONFIRM_POLLS = int(os.environ.get("QB_REAPER_STOP_CONFIRM_POLLS", "5"))
STOP_CONFIRM_INTERVAL_SECONDS = float(
    os.environ.get("QB_REAPER_STOP_CONFIRM_INTERVAL_SECONDS", "1")
)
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
    """Persist state atomically before any qB mutation.

    The fsync is intentional: a pre-delete intent is only useful if it survives
    a host crash between saving the state and calling qBittorrent.
    """
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, ensure_ascii=False, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, STATE_PATH)
    try:
        directory = os.open(STATE_PATH.parent, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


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


def observe_progress(record: dict[str, Any], torrent: dict[str, Any], at: float) -> bool:
    """Update last_progress from cumulative bytes, not one sample.

    A slow but real task can move less than one MiB between two five-minute
    reaper samples and still make steady progress.  Keeping a byte baseline
    lets several small deltas add up instead of letting the no-progress clock
    delete a task that is merely slow.  A recheck or selected-file change that
    increases ``amount_left`` is a generation change for progress purposes and
    restarts the baseline without treating the increase as a failure.
    """
    left = _as_int(torrent.get("amount_left"), -1)
    if left < 0:
        return False
    base = record.get("progress_base_left")
    if not isinstance(base, (int, float)):
        record["progress_base_left"] = left
        return False
    base = int(base)
    if left > base or base - left >= MIN_PROGRESS_BYTES:
        record["progress_base_left"] = left
        record["last_progress"] = at
        record["no_progress_active_seconds"] = 0.0
        return True
    return False


def is_active(torrent: dict[str, Any]) -> bool:
    """States that already own or are trying to own a download slot."""
    return str(torrent.get("state") or "") in {
        "downloading",
        "forcedDL",
        "stalledDL",
        "metaDL",
        "forcedMetaDL",
        "checkingDL",
        "checkingResumeData",
        "allocating",
        "moving",
    }


DOWNLOAD_ACTIVE_STATES = {"downloading", "forcedDL", "stalledDL"}


def observe_active(record: dict[str, Any], torrent: dict[str, Any], at: float) -> float:
    """Track active opportunity without losing it at every cold rotation.

    ``active_seconds`` is the current continuous window; ``active_total_seconds``
    survives a reaper cold park so several short attempts can add up.  Both are
    reset when qB's generation (hash + added_on) changes, and neither includes
    queued/paused time.  Return the active delta for the no-progress clock.
    """
    generation = f"{torrent.get('hash') or ''}:{_as_int(torrent.get('added_on'), 0)}"
    if record.get("generation") not in (None, generation):
        record["attempt_generation"] = record.get("generation")
        record["active_seconds"] = 0.0
        record["active_total_seconds"] = 0.0
        record["no_progress_active_seconds"] = 0.0
        record["active_window"] = False
        record.pop("active_seen", None)
    record["generation"] = generation
    if str(torrent.get("state") or "") in DOWNLOAD_ACTIVE_STATES:
        previous = record.get("active_seen")
        if record.get("active_window") is not True or previous is None:
            record["active_seconds"] = 0.0
            previous = at
        delta = max(0.0, at - _as_float(previous, at))
        record["active_seconds"] = min(
            86400.0,
            _as_float(record.get("active_seconds"), 0.0) + delta,
        )
        record["active_total_seconds"] = min(
            604800.0,
            _as_float(record.get("active_total_seconds"), 0.0) + delta,
        )
        record["active_window"] = True
        record["active_seen"] = at
        return delta
    record["active_seconds"] = 0.0
    record["active_window"] = False
    record["active_seen"] = at
    return 0.0


def observe_fast_probe(
    record: dict[str, Any],
    torrent: dict[str, Any],
    at: float,
) -> None:
    """Accumulate only real download/metadata opportunity for FAST_TURNOVER.

    A stopped/queued torrent gets no credit: waiting for a slot is not evidence
    that the swarm is dead.  A service gap longer than ``FAST_SAMPLE_GAP_SECONDS``
    is also not credited, because the script cannot prove qB was running during
    that gap.  The byte baseline uses ``amount_left`` so a tiny tail movement is
    visible even when it is below the legacy 1 MiB progress threshold.
    """
    state = str(torrent.get("state") or "")
    active = state in DOWNLOAD_ACTIVE_STATES or state in {"metaDL", "forcedMetaDL"}
    if not active:
        # A queue/stop/pause is not download evidence.  Reset the speed
        # windows so wall-clock time spent outside an active slot can never
        # mature into a slow/ETA eviction when the task is admitted again.
        record["fast_probe_last_active"] = False
        record["fast_speed_since"] = at
        record["fast_speed_left"] = max(0, _as_int(torrent.get("amount_left"), 0))
        record["fast_slow_windows"] = 0
        record["fast_eta_windows"] = 0
        # Waiting for a slot is not no-progress evidence either: restart the
        # no-progress clock when the task is active again.
        record["fast_probe_last_gain"] = at
        return
    left = max(0, _as_int(torrent.get("amount_left"), 0))
    started = _as_float(record.get("fast_probe_started"), 0.0)
    if started <= 0:
        record.update(
            {
                "fast_probe_started": at,
                "fast_probe_last_sample": at,
                "fast_probe_active_seconds": 0.0,
                "fast_probe_samples": 1,
                "fast_probe_left": left,
                "fast_probe_last_gain": at,
                "fast_probe_last_active": True,
                "fast_speed_since": at,
                "fast_speed_left": left,
                "fast_slow_windows": 0,
                "fast_eta_windows": 0,
            }
        )
        return
    previous_sample = _as_float(record.get("fast_probe_last_sample"), at)
    gap = max(0.0, at - previous_sample)
    if record.get("fast_probe_last_active") is True and gap <= FAST_SAMPLE_GAP_SECONDS:
        record["fast_probe_active_seconds"] = min(
            604800.0,
            _as_float(record.get("fast_probe_active_seconds"), 0.0) + gap,
        )
    elif gap > FAST_SAMPLE_GAP_SECONDS:
        # The service was not observing this task for the whole gap.  Do not
        # carry an old speed window across an outage or restart.
        record["fast_speed_since"] = at
        record["fast_speed_left"] = left
        record["fast_slow_windows"] = 0
        record["fast_eta_windows"] = 0
        record["fast_probe_last_gain"] = at
    if gap >= 60:
        record["fast_probe_samples"] = min(
            10000, _as_int(record.get("fast_probe_samples"), 1) + 1
        )
    previous_left = _as_int(record.get("fast_probe_left"), left)
    if left < previous_left:
        record["fast_probe_last_gain"] = at
    if left > previous_left:
        # A selected-file/checking change is not progress; start a new speed
        # window instead of treating the larger remaining amount as a stall.
        record["fast_speed_since"] = at
        record["fast_speed_left"] = left
        record["fast_slow_windows"] = 0
        record["fast_eta_windows"] = 0
    record["fast_probe_left"] = left
    record["fast_probe_last_sample"] = at
    record["fast_probe_last_active"] = True

    speed_since = _as_float(record.get("fast_speed_since"), at)
    speed_left = _as_int(record.get("fast_speed_left"), left)
    elapsed = at - speed_since
    if elapsed < FAST_SLOW_WINDOW_SECONDS:
        return
    gained = speed_left - left
    average = gained / elapsed if elapsed > 0 and gained >= 0 else 0.0
    eta = left / average if average > 0 else float("inf")
    if average < FAST_SLOW_SPEED_BYTES and eta > FAST_SLOW_ETA_SECONDS:
        record["fast_slow_windows"] = min(
            10000, _as_int(record.get("fast_slow_windows"), 0) + 1
        )
    else:
        record["fast_slow_windows"] = 0
    if eta > FAST_SLOW_ETA_SECONDS:
        record["fast_eta_windows"] = min(
            10000, _as_int(record.get("fast_eta_windows"), 0) + 1
        )
    else:
        record["fast_eta_windows"] = 0
    record["fast_avg_speed"] = average
    record["fast_eta_seconds"] = eta
    record["fast_speed_since"] = at
    record["fast_speed_left"] = left


def fast_eviction_reason(
    torrent: dict[str, Any],
    record: dict[str, Any],
    guard: dict[str, Any],
    at: float,
    cold: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Evidence gate for FAST_TURNOVER; pure so fake-clock tests can exercise it."""
    protected = protected_reason(torrent, guard, at, cold)
    if protected:
        return False, protected
    state = str(torrent.get("state") or "")
    if state in COMPLETE_STATES:
        return False, "complete-state"
    size = _as_int(torrent.get("size"), 0)
    if size > MAX_SINGLE_BYTES:
        return False, "single-size-safety"
    left = max(0, _as_int(torrent.get("amount_left"), 0))
    progress = _as_float(torrent.get("progress"))
    active = _as_float(record.get("fast_probe_active_seconds"), 0.0)
    samples = _as_int(record.get("fast_probe_samples"), 0)
    if state not in DOWNLOAD_ACTIVE_STATES and state not in {"metaDL", "forcedMetaDL"}:
        return False, "waiting-for-slot"
    if state in {"metaDL", "forcedMetaDL"}:
        if active >= FAST_METADATA_SECONDS and samples >= FAST_MIN_SAMPLES:
            return True, "metadata-probe-timeout"
        return False, "metadata-probe-pending"
    if active < FAST_WARMUP_SECONDS:
        return False, "probe-warmup"
    if samples < FAST_MIN_SAMPLES:
        return False, "probe-sampling"
    last_gain = _as_float(record.get("fast_probe_last_gain"), at)
    no_progress = max(0.0, at - last_gain)
    near = progress >= FAST_NEAR_PROGRESS or (0 < left <= FAST_NEAR_LEFT_BYTES)
    if near and no_progress >= FAST_NO_PROGRESS_SECONDS:
        extra_until = _as_float(record.get("fast_near_extra_until"), 0.0)
        if not extra_until:
            record["fast_near_extra_until"] = at + FAST_NEAR_GRACE_SECONDS
            return False, "near-complete-grace"
        if at < extra_until:
            return False, "near-complete-grace"
        return True, "near-complete-no-progress"
    availability = torrent.get("availability")
    availability_value = None
    if availability is not None:
        try:
            availability_value = float(availability)
        except (TypeError, ValueError):
            availability_value = None
    if (
        active >= FAST_PROBE_MIN_ACTIVE_SECONDS
        and no_progress >= FAST_NO_PROGRESS_SECONDS
        and availability_value is not None
        and 0.0 <= availability_value < FAST_SWARM_MIN_AVAILABILITY
    ):
        # Availability is only a risk signal.  Delete only after a real
        # no-progress window; a healthy task can finish from partial peers
        # without ever reporting one complete seed.
        return True, "swarm-incomplete"
    if no_progress >= FAST_NO_PROGRESS_SECONDS and active >= FAST_PROBE_MIN_ACTIVE_SECONDS:
        return True, "no-progress-probe"
    # Slow/ETA windows are evidence only after the same minimum active
    # window as no-progress/swarm decisions.  Two 10-minute windows normally
    # reach this, but a short/paused/outage record must not bypass it.
    if active >= FAST_PROBE_MIN_ACTIVE_SECONDS:
        if _as_int(record.get("fast_slow_windows"), 0) >= 2:
            return True, "slow-probe"
        if _as_int(record.get("fast_eta_windows"), 0) >= 2:
            return True, "eta-probe"
    if active >= FAST_PROBE_MIN_ACTIVE_SECONDS and samples >= FAST_MIN_SAMPLES:
        eta = _as_float(record.get("fast_eta_seconds"), 0.0)
        if eta > FAST_MAX_ETA_SECONDS:
            return True, "eta-too-long"
    return False, "healthy-probe"


def fast_circuit_open(state: dict[str, Any], at: float) -> bool:
    circuit = state.get("fast_circuit")
    if not isinstance(circuit, dict):
        return False
    return _as_float(circuit.get("until"), 0.0) > at


def note_fast_circuit(state: dict[str, Any], ok: bool, at: float) -> None:
    """Open after three consecutive real delete failures, not evidence misses."""
    circuit = state.setdefault("fast_circuit", {})
    if not isinstance(circuit, dict):
        circuit = {}
        state["fast_circuit"] = circuit
    if ok:
        circuit["failures"] = []
        circuit.pop("until", None)
        return
    failures = circuit.get("failures")
    if not isinstance(failures, list):
        failures = []
    failures.append(at)
    failures = [value for value in failures if at - _as_float(value, at) <= FAST_CIRCUIT_SECONDS]
    circuit["failures"] = failures[-FAST_CIRCUIT_FAILURES:]
    if len(circuit["failures"]) >= FAST_CIRCUIT_FAILURES:
        circuit["until"] = at + FAST_CIRCUIT_SECONDS
        circuit["failures"] = []


def record_fast_tombstone(
    state: dict[str, Any],
    torrent: dict[str, Any],
    at: float,
) -> None:
    """Record a bounded history entry; it never blocks a user re-add."""
    tombstones = state.setdefault("tombstones", {})
    if not isinstance(tombstones, dict):
        tombstones = {}
        state["tombstones"] = tombstones
    torrent_hash = str(torrent.get("hash") or "")
    if not torrent_hash:
        return
    tombstones[torrent_hash] = {
        "deleted_at": at,
        "added_on": _as_int(torrent.get("added_on")),
        "size": _as_int(torrent.get("size")),
        "until": at + FAST_TOMBSTONE_SECONDS,
    }
    for key, value in list(tombstones.items()):
        if not isinstance(value, dict) or _as_float(value.get("until"), 0) <= at:
            tombstones.pop(key, None)


def moved(record: dict[str, Any], torrent: dict[str, Any]) -> bool:
    """Return true for any real byte/piece movement, however small."""
    old_left = _as_int(record.get("amount_left"), -1)
    new_left = _as_int(torrent.get("amount_left"), -1)
    if old_left >= 0 and new_left >= 0:
        return new_left < old_left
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


def has_waiting_candidate(
    torrents: list[dict[str, Any]],
    cold: dict[str, Any],
    blocked: set[str] | frozenset[str],
    at: float,
) -> bool:
    """Return whether a stopped torrent can take the slot after a rotation.

    A cold entry is normally not a candidate: it is deliberately parked.  Once
    its retry time is due, however, the guard may admit it as soon as the slot
    is free.  Counting only a qB ``queuedDL`` waiter missed that case, so an
    active crawler could hold the single slot forever while every alternative
    was parked and due.  The guard remains the only process that starts it.
    """
    for item in torrents:
        if not isinstance(item, dict) or is_active(item):
            continue
        if _as_int(item.get("amount_left")) <= 0:
            continue
        hash_ = str(item.get("hash") or "")
        if not hash_ or hash_ in blocked:
            continue
        entry = cold.get(hash_)
        if isinstance(entry, dict) and entry.get("state") == "cold":
            retry_at = _as_float(entry.get("retry_at"), 0.0)
            if retry_at <= 0 or retry_at > at:
                continue
        return True
    return False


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
    keeps its slot while it is still moving, but a completely stalled one is
    parked after the same no-progress window: it is not deleted, just made
    available for a later retry, so its last piece cannot block the queue for
    hours.  Actual eviction still has its separate 24h near-complete grace.
    """
    near = _as_float(torrent.get("progress")) >= ROTATE_MAX_PROGRESS
    near_stalled = (
        near
        and _as_int(torrent.get("dlspeed"), 0) <= 0
        and _as_float(record.get("no_progress_active_seconds"), 0.0)
        >= ROTATE_SECONDS
    )
    if not queue_waiting and not near_stalled:
        record.pop("rotate_since", None)
        return False, "rotate-no-queue"
    if near:
        if _as_int(torrent.get("dlspeed"), 0) > 0:
            record.pop("rotate_since", None)
            return False, "rotate-near-complete-active"
        if _as_float(record.get("no_progress_active_seconds"), 0.0) < ROTATE_SECONDS:
            return False, "rotate-near-complete-window"
        if _as_int(torrent.get("amount_left"), 0) > 0:
            # The no-progress clock is the window that matters here; a
            # newly-created rotate_since must not add another 30 minutes.
            return True, "rotate-slow-0Bps"
    if str(torrent.get("state") or "") not in {
        "downloading",
        "stalledDL",
        "forcedDL",
    }:
        record.pop("rotate_since", None)
        return False, "rotate-not-active"
    left = _as_int(torrent.get("amount_left"), -1)
    if left <= 0:
        record.pop("rotate_since", None)
        return False, "rotate-complete"
    # Use bytes actually gained over the window, not one noisy dlspeed sample.
    since = _as_float(record.setdefault("rotate_since", at), at)
    start_left = _as_int(record.setdefault("rotate_left", left), left)
    elapsed = at - since
    if elapsed < ROTATE_SECONDS:
        return False, "rotate-window"
    gained = start_left - left
    if gained < 0:
        record["rotate_since"] = at
        record["rotate_left"] = left
        return False, "rotate-reset"
    average = gained / elapsed if elapsed > 0 else 0.0
    if average >= ROTATE_SPEED_BYTES:
        record["rotate_since"] = at
        record["rotate_left"] = left
        return False, "rotate-fast-enough"
    return True, f"rotate-slow-{int(average)}Bps"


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
        inactive_since = _as_float(record.pop("inactive_since"), at)
        record["since"] = at
        # A short cold rotation must not wipe accumulated evidence.  A long
        # pause (user/guard/service gap) starts a fresh no-progress window.
        if at - inactive_since > NO_PROGRESS_RESET_GAP_SECONDS:
            record["no_progress_active_seconds"] = 0.0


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


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_guard() -> dict[str, Any]:
    """Read guard state for pause ownership and real capacity headroom."""
    status = _read_json(GUARD_STATUS)
    state = _read_json(GUARD_STATE)
    qb = status.get("qb") if isinstance(status.get("qb"), dict) else {}
    raw_blocked = state.get("blocked_hashes") or {}
    blocked_since: dict[str, float] = {}
    if isinstance(raw_blocked, dict):
        for item, stamp in raw_blocked.items():
            blocked_since[str(item)] = _as_float(stamp, 0.0)
    elif isinstance(raw_blocked, list):
        for item in raw_blocked:
            blocked_since[str(item)] = 0.0
    return {
        "status": status,
        "paused": {
            str(item) for item in (state.get("paused_hashes") or []) if item
        },
        "blocked": set(blocked_since),
        "blocked_since": blocked_since,
        "room": _as_int(qb.get("room"), -1),
        "free": _as_int(status.get("free"), -1),
        "reserve": _as_int(status.get("reserve_bytes"), -1),
        "pressure": bool(status.get("pressure")),
    }


def torrent_tags(torrent: dict[str, Any]) -> set[str]:
    return {
        item.strip().lower()
        for item in str(torrent.get("tags") or "").split(",")
        if item.strip()
    }


def cold_owned(torrent: dict[str, Any], cold: dict[str, Any] | None) -> bool:
    """Return True only for a same-generation torrent stopped by the reaper.

    A cold entry without explicit provenance is an old/ambiguous record and
    stays protected.  New parks carry the qB generation fields; a hash that was
    re-added with a different ``added_on`` or size must not inherit the old
    ownership.
    """
    if not isinstance(cold, dict):
        return False
    entry = cold.get(str(torrent.get("hash") or ""))
    if not isinstance(entry, dict) or entry.get("state") != "cold":
        return False
    if entry.get("source") not in {"reaper-park", "reaper-cold", "reaper-legacy"}:
        return False
    if not entry.get("stop_confirmed"):
        return False
    for key in ("added_on", "size"):
        expected = _as_int(entry.get(key), 0)
        actual = _as_int(torrent.get(key), 0)
        if expected > 0 and actual > 0 and expected != actual:
            return False
    return True


def protected_reason(
    torrent: dict[str, Any],
    guard: dict[str, Any],
    at: float,
    cold: dict[str, Any] | None = None,
) -> str | None:
    """Return why a torrent must not be auto-deleted, or None."""
    torrent_hash = str(torrent.get("hash") or "")
    state = str(torrent.get("state") or "")
    progress = _as_float(torrent.get("progress"))
    if progress >= 0.999999 or state in COMPLETE_STATES:
        return "complete"
    if torrent_tags(torrent) & PROTECTED_TAGS:
        return "protected-tag"
    if state in USER_PAUSED_STATES:
        # qB 5 distinguishes a user pause from a system stop.  A pausedDL is
        # always a person's hold, even if an old cold record still exists.
        return "user-paused"
    if state in SYSTEM_STOPPED_STATES:
        if torrent_hash in guard["paused"] or torrent_hash in guard["blocked"]:
            pass
        elif not cold_owned(torrent, cold):
            # No trustworthy same-generation system-stop provenance: keep the
            # conservative user-paused classification instead of guessing.
            return "user-paused"
        if not INCLUDE_STOPPED:
            return "paused-disabled"
    path = str(torrent.get("content_path") or torrent.get("save_path") or "")
    allowed = os.environ.get("QB_REAPER_ALLOWED_ROOTS", "/downloads").split(",")
    if path and not any(path == root or path.startswith(root.rstrip("/") + "/") for root in allowed):
        return "path-outside-managed-root"
    return None


def eviction_reason(
    torrent: dict[str, Any],
    record: dict[str, Any],
    guard: dict[str, Any],
    at: float,
    state: dict[str, Any] | None = None,
    pressure: bool = False,
    cold: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return the single evidence-based reason to evict, or (False, reason).

    All thresholds are measured from observed progress/active time, not from a
    single ``last_activity`` sample.  Near-complete media gets an extra day;
    completed media, keep tags, user pauses and downstream/conflict paths are
    rejected before this function is reached.
    """
    protected = protected_reason(torrent, guard, at, cold)
    if protected:
        return False, protected
    if state is not None:
        cooldown = _as_float(
            (state.get("cooldowns") or {}).get(str(torrent.get("hash") or "")),
            0.0,
        )
        if cooldown > at:
            return False, "cooldown-hold"
    torrent_state = str(torrent.get("state") or "")
    progress = _as_float(torrent.get("progress"))
    left = _as_int(torrent.get("amount_left"), 0)
    size = _as_int(torrent.get("size"), 0)
    since = _as_float(record.get("since"), at)
    age = max(0.0, at - since)
    task_age = max(
        0.0,
        at - _as_float(record.get("first_seen", record.get("since", at)), at),
    )
    last_progress = _as_float(record.get("last_progress"), since)
    active = _as_float(
        record.get("active_total_seconds"),
        _as_float(record.get("active_seconds"), 0.0),
    )
    no_progress_active = _as_float(
        record.get("no_progress_active_seconds"),
        max(0.0, at - last_progress),
    )
    meta_ttl = PRESSURE_META_BLACKHOLE_SECONDS if pressure else META_BLACKHOLE_SECONDS
    seedless_ttl = PRESSURE_SEEDLESS_SECONDS if pressure else SEEDLESS_SECONDS
    no_progress_ttl = PRESSURE_NO_PROGRESS_SECONDS if pressure else NO_PROGRESS_SECONDS
    slow_age_ttl = PRESSURE_SLOW_MIN_AGE_SECONDS if pressure else SLOW_MIN_AGE_SECONDS
    slow_active = PRESSURE_SLOW_ACTIVE_SECONDS if pressure else SLOW_ACTIVE_SECONDS
    slow_eta_ttl = PRESSURE_SLOW_ETA_SECONDS if pressure else SLOW_ETA_SECONDS
    oversize_ttl = PRESSURE_OVERSIZE_TTL_SECONDS if pressure else OVERSIZE_TTL_SECONDS
    blocked_ttl = (
        PRESSURE_CAPACITY_BLOCKED_TTL_SECONDS
        if pressure
        else CAPACITY_BLOCKED_TTL_SECONDS
    )
    near_grace = (
        PRESSURE_NEAR_COMPLETE_GRACE_SECONDS
        if pressure
        else NEAR_COMPLETE_GRACE_SECONDS
    )
    queue_ttl = PRESSURE_QUEUE_TTL_SECONDS if pressure else QUEUE_TTL_SECONDS

    # A magnet with no metadata cannot make progress.  Do not kill on the
    # first zero; require a day and at least three independent observations.
    if size <= 0 or torrent.get("has_metadata") is False:
        probes = _as_int(record.get("meta_probes"), 0)
        born = born_at(torrent, record, at)
        if torrent_state in {"metaDL", "forcedMetaDL"}:
            if (
                at - born >= max(meta_ttl, META_MIN_ATTEMPT_SECONDS)
                and probes >= META_PROBES_REQUIRED
            ):
                return True, "metadata-blackhole"
            return False, "metadata-pending"
        if torrent_state in PAUSED_STATES:
            if (
                at - born >= max(meta_ttl, META_MIN_ATTEMPT_SECONDS)
                and probes >= META_PROBES_REQUIRED
            ):
                return True, "metadata-paused-blackhole"
            return False, "metadata-paused-pending"
        if torrent_state == "queuedDL":
            if at - born >= queue_ttl:
                return True, "queue-backlog"
            return False, "queued"
        return False, "metadata-pending"

    if torrent_state == "queuedDL":
        if age >= queue_ttl:
            return True, "queue-backlog"
        return False, "queued-for-slot"

    # Never sacrifice the last few percent, or a file with a downstream
    # reference, just because the last peers disappeared.
    near = progress >= KEEP_PROGRESS or (
        left > 0 and left <= NEAR_COMPLETE_LEFT_BYTES
    )
    if near:
        if (
            at - last_progress >= no_progress_ttl + near_grace
            and no_progress_active >= NO_PROGRESS_ACTIVE_SECONDS
        ):
            return True, "near-complete-no-progress"
        return False, "near-complete-kept"

    # An item that cannot fit even the current guard room is not going to
    # complete while the disk is full.  Require six hours and near-zero
    # progress, so a large but healthy download is not cut off.
    room = guard.get("room", -1)
    oversize = (
        room >= 0
        and left > room
        and progress < OVERSIZE_MAX_PROGRESS
        and size > MAX_SINGLE_BYTES
    )
    if oversize:
        record["oversize_confirms"] = min(
            20, _as_int(record.get("oversize_confirms"), 0) + 1
        )
    else:
        record.pop("oversize_confirms", None)
    if (
        oversize
        and task_age >= oversize_ttl
        and _as_int(record.get("oversize_confirms"), 0) >= OVERSIZE_CONFIRMATIONS
    ):
        return True, "oversize-permanent"

    torrent_hash = str(torrent.get("hash") or "")
    if torrent_hash in guard.get("blocked", set()):
        blocked_at = _as_float(
            (guard.get("blocked_since") or {}).get(torrent_hash),
            _as_float(record.get("blocked_since"), 0.0),
        )
        if blocked_at > 0 and at - blocked_at >= blocked_ttl:
            return True, "capacity-blocked-ttl"
        return False, "capacity-blocked-wait"

    # Seedless is evidence only after three windows and at least an hour of
    # active attempts.  num_complete == 0 is the swarm fact; num_seeds == 0 is
    # only our current connection state.
    if swarm_seedless(torrent):
        windows = _as_int(record.get("seedless_windows"), 0)
        if (
            task_age >= seedless_ttl
            and windows >= SEEDLESS_WINDOWS_REQUIRED
            and active >= SEEDLESS_MIN_ACTIVE_SECONDS
            and at - last_progress >= seedless_ttl
            and no_progress_active >= SEEDLESS_MIN_ACTIVE_SECONDS
        ):
            return True, "seedless-ttl"
        return False, "seedless-window"

    if (
        active >= NO_PROGRESS_ACTIVE_SECONDS
        and no_progress_active >= NO_PROGRESS_ACTIVE_SECONDS
        and at - last_progress >= no_progress_ttl
    ):
        return True, "no-progress-ttl"

    if torrent_state in {"downloading", "forcedDL", "stalledDL"} and active >= slow_active:
        speed_since = _as_float(record.get("speed_since"), at)
        speed_left = _as_int(record.get("speed_left"), left)
        elapsed = at - speed_since
        if elapsed >= SLOW_SECONDS and speed_left >= left:
            average = (speed_left - left) / elapsed if elapsed > 0 else 0.0
            eta = left / average if average > 0 else float("inf")
            if (
                task_age >= slow_age_ttl
                and progress < SLOW_MAX_PROGRESS
                and average < SLOW_SPEED_BYTES
                and eta > slow_eta_ttl
            ):
                return True, f"slow-ttl-{int(average)}Bps"
    return False, "waiting"


def _archive_line(payload: dict[str, Any]) -> bool:
    """Append a bounded private eviction record; return False on write failure."""
    if DRY_RUN:
        return True
    try:
        EVICTION_ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(EVICTION_ARCHIVE.parent, 0o700)
        with EVICTION_ARCHIVE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(EVICTION_ARCHIVE, 0o600)
        lines = EVICTION_ARCHIVE.read_text(encoding="utf-8").splitlines()
        if len(lines) > EVICTION_ARCHIVE_MAX_LINES:
            keep = lines[-EVICTION_ARCHIVE_MAX_LINES:]
            temporary = EVICTION_ARCHIVE.with_suffix(".tmp")
            temporary.write_text("\n".join(keep) + "\n", encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, EVICTION_ARCHIVE)
        return True
    except OSError as exc:
        log_event({"ts": iso(), "action": "archive-failed", "error": str(exc)})
        return False


def hydrate_archive_cooldowns(state: dict[str, Any], at: float) -> bool:
    """Seed 7-day cooldowns from confirmed archive lines.

    The first deployment of the transaction code predates cooldown metadata in
    the state file.  Without this, a hash evicted before the upgrade could be
    re-added upstream and selected again immediately.
    """
    cooldowns = state.setdefault("cooldowns", {})
    if not isinstance(cooldowns, dict):
        cooldowns = {}
        state["cooldowns"] = cooldowns
    changed = False
    try:
        lines = EVICTION_ARCHIVE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    cutoff = at - EVICTION_COOLDOWN_SECONDS
    for line in lines[-EVICTION_ARCHIVE_MAX_LINES:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("action") != "evict":
            continue
        digest = str(item.get("hash") or "").strip().lower()
        if len(digest) != 40 or any(char not in "0123456789abcdef" for char in digest):
            continue
        try:
            stamp = datetime.fromisoformat(str(item.get("ts") or "")).timestamp()
        except (TypeError, ValueError):
            continue
        if stamp < cutoff:
            continue
        until = stamp + EVICTION_COOLDOWN_SECONDS
        if cooldowns.get(digest, 0) < until:
            cooldowns[digest] = until
            changed = True
    return changed


def migrate_state(state: dict[str, Any], at: float) -> bool:
    """Upgrade the legacy day-budget shape without inventing history.

    Older deployments persisted only ``budget: {day, count, bytes}``.  The
    rolling 24 h budget needs an event timestamp, so use the confirmed archive
    entry when one exists; otherwise treat a same-day legacy count as having
    happened now.  That is deliberately conservative: the remaining quota is
    never freed early.  Missing ``pending_evictions`` is initialised empty, not
    fabricated.  The caller persists the result even when no candidate exists.
    """
    changed = False
    cooldowns = state.get("cooldowns")
    if not isinstance(cooldowns, dict):
        state["cooldowns"] = {}
        changed = True
    pending = state.get("pending_evictions")
    if not isinstance(pending, dict):
        state["pending_evictions"] = {}
        changed = True
    events = state.get("budget_events")
    if not isinstance(events, list):
        events = []
        state["budget_events"] = events
        changed = True

    if events:
        return changed

    archived: list[dict[str, Any]] = []
    try:
        lines = EVICTION_ARCHIVE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines[-EVICTION_ARCHIVE_MAX_LINES:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("action") != "evict":
            continue
        digest = str(item.get("hash") or "").strip().lower()
        if len(digest) != 40 or any(char not in "0123456789abcdef" for char in digest):
            continue
        try:
            stamp = datetime.fromisoformat(str(item.get("ts") or "")).timestamp()
        except (TypeError, ValueError):
            continue
        if not (at - 86400 <= stamp <= at + 300):
            continue
        archived.append(
            {
                "ts": stamp,
                "bytes": downloaded_bytes(item),
                "hash": digest,
                "operation_id": str(item.get("operation_id") or f"archive:{digest}:{stamp}"),
            }
        )

    if archived:
        seen: set[str] = set()
        for item in archived:
            key = str(item["operation_id"])
            if key in seen:
                continue
            seen.add(key)
            events.append(item)
        changed = True
    else:
        legacy = state.get("budget")
        day = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d")
        if (
            isinstance(legacy, dict)
            and legacy.get("day") == day
            and _as_int(legacy.get("count")) > 0
            and _as_int(legacy.get("bytes")) > 0
        ):
            events.append(
                {
                    "ts": at,
                    "bytes": _as_int(legacy.get("bytes")),
                    "hash": "",
                    "operation_id": "legacy-budget",
                }
            )
            changed = True
    return changed


def archive_has(operation_id: str) -> bool:
    if not operation_id or DRY_RUN:
        return False
    try:
        lines = EVICTION_ARCHIVE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines[-EVICTION_ARCHIVE_MAX_LINES:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("operation_id") == operation_id:
            return True
    return False


def archive_eviction(
    torrent: dict[str, Any],
    reason: str,
    delete_files: bool,
    operation_id: str = "",
) -> bool:
    return _archive_line(
        {
            "ts": iso(),
            "action": "evict",
            "status": "CONFIRMED",
            "operation_id": operation_id,
            "hash": str(torrent.get("hash") or ""),
            "name": str(torrent.get("name") or "")[:300],
            "size": _as_int(torrent.get("size")),
            "downloaded": downloaded_bytes(torrent),
            "amount_left": _as_int(torrent.get("amount_left")),
            "progress": round(_as_float(torrent.get("progress")), 6),
            "category": str(torrent.get("category") or "")[:100],
            "tags": str(torrent.get("tags") or "")[:300],
            "save_path": str(torrent.get("save_path") or "")[:300],
            "content_path": str(torrent.get("content_path") or "")[:500],
            "magnet_uri": str(torrent.get("magnet_uri") or "")[:8192],
            "added_on": _as_int(torrent.get("added_on")),
            "reason": reason,
            "delete_files": delete_files,
        }
    )


def fetch_torrent(
    torrent_hash: str, *, strict: bool = False
) -> dict[str, Any] | None:
    try:
        payload = json.loads(
            api("/api/v2/torrents/info?hashes=" + urllib.parse.quote(torrent_hash))
            or b"[]"
        )
    except (OSError, ValueError, urllib.error.URLError):
        if strict:
            raise
        return None
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload[0]
    return None


def reconfirm(torrent: dict[str, Any]) -> bool:
    """Re-read the exact hash and reject a changed generation/state/path."""
    torrent_hash = str(torrent.get("hash") or "")
    current = fetch_torrent(torrent_hash)
    if not current:
        return False
    for key in ("hash", "added_on", "size", "tags", "category", "content_path", "state"):
        if str(current.get(key)) != str(torrent.get(key)):
            return False
    if abs(_as_float(current.get("progress")) - _as_float(torrent.get("progress"))) > 1e-9:
        return False
    if _as_int(current.get("amount_left")) != _as_int(torrent.get("amount_left")):
        return False
    return True


def _has_payload(torrent: dict[str, Any]) -> bool:
    """Return true when a torrent can own bytes on disk.

    Metadata-only magnets often report the download root as ``save_path`` or
    even ``content_path``.  Treating that root as a shared tree blocks every
    eviction below it, which is exactly the deadlock observed on 2026-12-14.
    """
    if str(torrent.get("state") or "") in {"metaDL", "forcedMetaDL"}:
        return False
    size = _as_int(torrent.get("size"), 0)
    if size <= 0:
        return False
    downloaded = _as_int(torrent.get("downloaded"), 0)
    progress = _as_float(torrent.get("progress"), 0.0)
    return downloaded > 0 or progress > 0


def eviction_delete_files(torrent: dict[str, Any]) -> bool:
    """A metadata-only failure owns no files, so deleting its entry must not
    ask qBittorrent to delete a shared download root.
    """
    return _has_payload(torrent)


def exclusive_path(torrent: dict[str, Any], all_torrents: dict[str, dict[str, Any]]) -> bool:
    """True only when no other torrent with payload references the same tree."""
    if not _has_payload(torrent):
        # A metadata-only magnet may report /downloads as content_path while
        # every real payload lives below it.  It owns no bytes to delete.
        return True
    path = str(torrent.get("content_path") or torrent.get("save_path") or "").rstrip("/")
    if not path:
        return False
    for other_hash, other in all_torrents.items():
        if other_hash == str(torrent.get("hash") or ""):
            continue
        if not _has_payload(other):
            continue
        other_path = str(other.get("content_path") or other.get("save_path") or "").rstrip("/")
        if not other_path:
            continue
        if path == other_path or path.startswith(other_path + "/") or other_path.startswith(path + "/"):
            return False
    return True


def downloaded_bytes(torrent: dict[str, Any]) -> int:
    """Bytes actually on disk for this torrent, not its nominal size."""
    value = _as_int(torrent.get("downloaded"), -1)
    if value >= 0:
        return value
    return max(0, _as_int(torrent.get("size")) - _as_int(torrent.get("amount_left")))


def _rolling_events(state: dict[str, Any], at: float) -> list[dict[str, Any]]:
    raw = state.get("budget_events")
    if not isinstance(raw, list):
        return []
    events: list[dict[str, Any]] = []
    cutoff = at - 7 * 86400
    for item in raw:
        if not isinstance(item, dict):
            continue
        ts = _as_float(item.get("ts"), 0.0)
        if ts >= cutoff:
            events.append(item)
    state["budget_events"] = events
    return events


def _pending_bytes(state: dict[str, Any]) -> int:
    pending = state.get("pending_evictions")
    if not isinstance(pending, dict):
        return 0
    total = 0
    for item in pending.values():
        if not isinstance(item, dict):
            continue
        if item.get("status") in {"CONFIRMED", "CANCELLED", "CANCELLED_PRE_REQUEST"}:
            continue
        if item.get("budget_recorded"):
            continue
        total += max(0, _as_int(item.get("bytes")))
    return total


def budget_allows(
    state: dict[str, Any],
    at: float,
    candidate_bytes: int = 0,
    max_day: int | None = None,
    max_bytes: int | None = None,
) -> bool:
    """Rolling 24h count/byte budget, including reserved pending intents."""
    max_day = MAX_DELETIONS_PER_DAY if max_day is None else max_day
    max_bytes = MAX_BYTES_PER_DAY if max_bytes is None else max_bytes
    events = _rolling_events(state, at)
    if events or isinstance(state.get("budget_events"), list):
        recent = [e for e in events if at - _as_float(e.get("ts"), at) < 86400]
        used_bytes = sum(max(0, _as_int(e.get("bytes"))) for e in recent)
        return (
            len(recent) < max_day
            and used_bytes + _pending_bytes(state) + max(0, candidate_bytes)
            <= max_bytes
        )
    # Legacy calendar-day state remains readable until the first new record.
    day = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d")
    budget = state.get("budget")
    if not isinstance(budget, dict) or budget.get("day") != day:
        return True
    return (
        _as_int(budget.get("count")) < max_day
        and _as_int(budget.get("bytes")) + max(0, candidate_bytes) <= max_bytes
    )


def record_budget(
    state: dict[str, Any],
    torrent: dict[str, Any],
    operation_id: str = "",
    at: float | None = None,
) -> None:
    stamp = now() if at is None else at
    events = _rolling_events(state, stamp)
    if operation_id and any(
        isinstance(e, dict) and e.get("operation_id") == operation_id for e in events
    ):
        return
    byte_count = downloaded_bytes(torrent)
    events.append(
        {
            "ts": stamp,
            "bytes": byte_count,
            "hash": str(torrent.get("hash") or ""),
            "operation_id": operation_id,
        }
    )
    state["budget_events"] = events
    # Keep the old shape for older readers; it is no longer authoritative.
    budget = state.setdefault("budget", {"day": "", "count": 0, "bytes": 0})
    if not budget.get("day"):
        budget["day"] = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d")
    budget["count"] = _as_int(budget.get("count")) + 1
    budget["bytes"] = _as_int(budget.get("bytes")) + byte_count


def begin_eviction(
    state: dict[str, Any],
    torrent: dict[str, Any],
    reason: str,
    at: float,
    delete_files: bool,
) -> str:
    """Persist the intent before the qB API call; raise if it cannot be saved."""
    torrent_hash = str(torrent.get("hash") or "")
    operation_id = f"{torrent_hash}:{int(at)}:{os.urandom(3).hex()}"
    pending = state.setdefault("pending_evictions", {})
    if not isinstance(pending, dict):
        pending = {}
        state["pending_evictions"] = pending
    pending[operation_id] = {
        "operation_id": operation_id,
        "status": "PENDING",
        "created_at": at,
        "hash": torrent_hash,
        "name": str(torrent.get("name") or "")[:300],
        "size": _as_int(torrent.get("size")),
        "bytes": downloaded_bytes(torrent),
        "amount_left": _as_int(torrent.get("amount_left")),
        "progress": round(_as_float(torrent.get("progress")), 6),
        "added_on": _as_int(torrent.get("added_on")),
        "tags": str(torrent.get("tags") or "")[:300],
        "category": str(torrent.get("category") or "")[:100],
        "save_path": str(torrent.get("save_path") or "")[:300],
        "content_path": str(torrent.get("content_path") or "")[:500],
        "magnet_uri": str(torrent.get("magnet_uri") or "")[:8192],
        "reason": reason,
        "delete_files": delete_files,
        "budget_recorded": False,
    }
    save_state(state)
    return operation_id


def mark_eviction_requested(state: dict[str, Any], operation_id: str) -> None:
    item = (state.get("pending_evictions") or {}).get(operation_id)
    if not isinstance(item, dict):
        raise RuntimeError("eviction intent disappeared")
    item["status"] = "REQUESTED"
    item["requested_at"] = now()
    save_state(state)


def complete_eviction(
    state: dict[str, Any],
    operation_id: str,
    torrent: dict[str, Any],
    reason: str,
    at: float,
) -> bool:
    """Record a verified deletion, budget and cooldown; keep intent on failure."""
    pending = state.get("pending_evictions") or {}
    item = pending.get(operation_id)
    if not isinstance(item, dict):
        return False
    archived = archive_eviction(torrent, reason, bool(item.get("delete_files")), operation_id)
    item["status"] = "CONFIRMED" if archived else "CONFIRMED_ARCHIVE_FAILED"
    item["completed_at"] = at
    if not item.get("budget_recorded"):
        record_budget(state, torrent, operation_id, at)
        item["budget_recorded"] = True
    cooldowns = state.setdefault("cooldowns", {})
    if not isinstance(cooldowns, dict):
        cooldowns = {}
        state["cooldowns"] = cooldowns
    cooldowns[str(torrent.get("hash") or "")] = at + EVICTION_COOLDOWN_SECONDS
    if FAST_TURNOVER:
        record_fast_tombstone(state, torrent, at)
    if archived:
        pending.pop(operation_id, None)
    save_state(state)
    return archived


def reconcile_pending(state: dict[str, Any], at: float) -> int:
    """Resolve crash-left intents; never re-request an unconfirmed deletion."""
    pending = state.get("pending_evictions")
    if not isinstance(pending, dict):
        return 0
    resolved = 0
    for operation_id, item in list(pending.items()):
        if not isinstance(item, dict):
            pending.pop(operation_id, None)
            continue
        status = item.get("status")
        if archive_has(operation_id):
            if not item.get("budget_recorded"):
                torrent = {
                    "hash": item.get("hash"),
                    "downloaded": item.get("bytes"),
                }
                record_budget(state, torrent, operation_id, at)
                item["budget_recorded"] = True
            cooldowns = state.setdefault("cooldowns", {})
            if isinstance(cooldowns, dict):
                cooldowns[str(item.get("hash") or "")] = at + EVICTION_COOLDOWN_SECONDS
            pending.pop(operation_id, None)
            resolved += 1
            continue
        if status == "CONFIRMED_ARCHIVE_FAILED":
            torrent = {
                "hash": item.get("hash"),
                "name": item.get("name"),
                "size": item.get("size"),
                "downloaded": item.get("bytes"),
                "amount_left": item.get("amount_left"),
                "progress": item.get("progress"),
                "category": item.get("category"),
                "tags": item.get("tags"),
                "save_path": item.get("save_path"),
                "content_path": item.get("content_path"),
                "magnet_uri": item.get("magnet_uri"),
                "added_on": item.get("added_on"),
            }
            if archive_eviction(torrent, str(item.get("reason") or ""), True, operation_id):
                item["status"] = "CONFIRMED"
                pending.pop(operation_id, None)
                resolved += 1
            continue
        if status == "PENDING":
            # Saved but the API was never called (or the crash happened before
            # the request marker).  Safe to cancel.
            item["status"] = "CANCELLED_PRE_REQUEST"
            pending.pop(operation_id, None)
            resolved += 1
            continue
        if status not in {"REQUESTED", "UNKNOWN", "DELETE_UNVERIFIED"}:
            continue
        try:
            current = fetch_torrent(str(item.get("hash") or ""), strict=True)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            log_event({"ts": iso(at), "action": "pending-unknown", "error": str(exc)})
            continue
        if current is None:
            # The hash is gone.  Record it as reconciled rather than deleting
            # again; a re-added generation gets a fresh added_on and is not
            # touched by this intent.
            torrent = {
                "hash": item.get("hash"),
                "name": item.get("name"),
                "size": item.get("size"),
                "downloaded": item.get("bytes"),
                "amount_left": item.get("amount_left"),
                "progress": item.get("progress"),
                "category": item.get("category"),
                "tags": item.get("tags"),
                "save_path": item.get("save_path"),
                "content_path": item.get("content_path"),
                "magnet_uri": item.get("magnet_uri"),
                "added_on": item.get("added_on"),
            }
            if archive_eviction(torrent, str(item.get("reason") or ""), True, operation_id):
                item["status"] = "CONFIRMED"
                if not item.get("budget_recorded"):
                    record_budget(state, torrent, operation_id, at)
                    item["budget_recorded"] = True
                pending.pop(operation_id, None)
                resolved += 1
            continue
        # Still present: the delete did not complete.  Do not retry the same
        # generation automatically; a changed generation is also cancelled.
        item["status"] = "CANCELLED_STILL_PRESENT"
        pending.pop(operation_id, None)
        resolved += 1
    save_state(state)
    return resolved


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


def confirm_stopped(torrent_hash: str, expected: dict[str, Any]) -> bool:
    """Require qB to report the same generation in a stopped state.

    A successful HTTP call is not proof: qB can accept the request and keep
    the torrent queued/active, or a re-added hash can point at a new
    generation.  Only a bounded readback of the exact hash, added_on and size
    allows the cold record to claim system ownership.
    """
    expected_added = _as_int(expected.get("added_on"), 0)
    expected_size = _as_int(expected.get("size"), 0)
    for attempt in range(max(1, STOP_CONFIRM_POLLS)):
        current = fetch_torrent(torrent_hash)
        if current and str(current.get("state") or "") in PAUSED_STATES:
            actual_added = _as_int(current.get("added_on"), 0)
            actual_size = _as_int(current.get("size"), 0)
            if (
                (not expected_added or not actual_added or expected_added == actual_added)
                and (not expected_size or not actual_size or expected_size == actual_size)
            ):
                return True
        if attempt + 1 < max(1, STOP_CONFIRM_POLLS):
            time.sleep(max(0.0, STOP_CONFIRM_INTERVAL_SECONDS))
    return False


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


def park_rotation(
    torrent_hash: str,
    torrent: dict[str, Any],
    reason: str,
    cold: dict[str, Any],
    at: float,
) -> bool:
    """Stop one crawling torrent without deleting anything.

    The slot is the scarce resource.  Keep the partial files, record a short
    cold retry, and let the guard admit the next candidate.  Deletion remains
    a separate, evidence-gated transaction; rotation must never delete.
    """
    entry = cold.get(torrent_hash)
    if not isinstance(entry, dict):
        entry = {"attempts": 0, "first_cold_at": at}
    entry.update(
        {
            "name": torrent.get("name") or entry.get("name") or "",
            "reason": reason,
            "bytes_done": max(
                _as_int(torrent.get("size")) - _as_int(torrent.get("amount_left")),
                0,
            ),
            "size": _as_int(torrent.get("size")),
            "added_on": _as_int(torrent.get("added_on"), 0),
            "source": "reaper-park",
            "stop_confirmed": False,
            "parked_at": at,
            "retry_at": at + ROTATE_RETRY_SECONDS,
            "state": "cold",
        }
    )
    if DRY_RUN:
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "name": entry["name"],
                "reason": reason,
                "action": "would-rotate-park",
            }
        )
        return True
    try:
        stop_torrent(torrent_hash)
    except (OSError, urllib.error.URLError) as exc:
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "reason": reason,
                "error": str(exc),
                "action": "rotate-park-failed",
            }
        )
        return False
    if not confirm_stopped(torrent_hash, torrent):
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "reason": reason,
                "action": "rotate-park-unconfirmed",
            }
        )
        return False
    entry["stop_confirmed"] = True
    cold[torrent_hash] = entry
    log_event(
        {
            "ts": iso(at),
            "hash": torrent_hash,
            "name": entry["name"],
            "reason": reason,
            "action": "rotate-parked",
        }
    )
    return True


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
    entry["added_on"] = _as_int(torrent.get("added_on"), 0)
    entry["source"] = "reaper-cold"
    entry["stop_confirmed"] = False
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
        if not DRY_RUN:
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
    if not confirm_stopped(torrent_hash, torrent):
        log_event(
            {
                "ts": iso(at),
                "hash": torrent_hash,
                "name": entry.get("name") or "",
                "reason": reason,
                "action": "cold-park-unconfirmed",
            }
        )
        return "failed"
    entry["stop_confirmed"] = True
    cold[torrent_hash] = entry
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


def release_started_cold(
    cold: dict[str, Any],
    torrents: dict[str, dict[str, Any]],
    records: dict[str, dict[str, Any]] | None = None,
    at: float | None = None,
) -> int:
    """Mark cold entries whose torrent was started by someone else as warm.

    Only the guard may start a parked torrent.  A guard resume or a qB restart
    can start one while the entry still says "cold"; the main loop would skip
    it ("parked on purpose"), so it must be released to normal rotation.

    A released torrent gets a fresh observation window.  Its previous attempt
    may have accumulated hours of active/no-progress time before the cold park;
    reusing those clocks makes a freshly resumed torrent look stale and the
    reaper parks it again within one run (2026-12-11 e54).  Keep
    ``active_total_seconds`` for long-term evidence, but reset the current
    window, no-progress clock, progress baseline and rotation/speed windows.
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
        record = records.get(torrent_hash) if records is not None else None
        if isinstance(record, dict) and at is not None:
            left = _as_int(torrent.get("amount_left"), 0)
            record["active_seconds"] = 0.0
            record["active_window"] = False
            record.pop("active_seen", None)
            record["no_progress_active_seconds"] = 0.0
            record["last_progress"] = at
            record["progress_base_left"] = left
            record.pop("rotate_since", None)
            record.pop("rotate_left", None)
            record["speed_since"] = at
            record["speed_left"] = left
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
                "progress_base_left": left,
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
    at = now()
    migrate_state(state, at)
    hydrate_archive_cooldowns(state, at)
    records = state.setdefault("torrents", {})
    cold = load_cold()
    at = now()
    guard = load_guard()
    pressure = bool(guard.get("pressure"))
    if FAST_TURNOVER:
        max_run = FAST_MAX_DELETIONS_PER_RUN
        max_day = FAST_MAX_DELETIONS_PER_DAY
    else:
        max_run = PRESSURE_MAX_DELETIONS_PER_RUN if pressure else MAX_DELETIONS_PER_RUN
        max_day = PRESSURE_MAX_DELETIONS_PER_DAY if pressure else MAX_DELETIONS_PER_DAY

    if guard_paused():
        # A guard pause is deliberate: do not delete anything while qB is
        # frozen.  The guard itself never deletes; the reaper resumes after
        # the pause clears.
        save_state(state)
        log_event(
            {
                "ts": iso(at),
                "action": "frozen",
                "reason": "capacity-guard-paused",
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
    reconcile_pending(state, at)
    # Cold entries are candidates only.  The capacity guard is the sole
    # process allowed to start/resume a download; the reaper must not open a
    # second start path here.
    released = release_started_cold(cold, by_hash, records, at)
    if released:
        log_event({"ts": iso(at), "action": "cold-released", "count": released})

    waiting = has_waiting_candidate(
        torrents, cold, guard.get("blocked", set()), at
    )
    seen: set[str] = set()
    deleted_this_run = 0
    budget_blocked = False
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
            # A due entry with same-generation provenance is eligible for the
            # normal evidence gate; a legacy/ambiguous entry stays protected.
            retry_at = _as_float(parked.get("retry_at"), at)
            if retry_at > at or not cold_owned(torrent, cold):
                continue

        added_on = _as_int(torrent.get("added_on"), 0)
        record = records.get(torrent_hash)
        if (
            isinstance(record, dict)
            and added_on
            and _as_int(record.get("added_on"), 0)
            and _as_int(record.get("added_on"), 0) != added_on
        ):
            # A manual re-add is a new generation.  Never let the previous
            # generation's probe clock or tombstone make it look stale.
            records.pop(torrent_hash, None)
            record = None
        if not isinstance(record, dict):
            left = _as_int(torrent.get("amount_left"))
            record = {
                "name": torrent.get("name") or "",
                "added_on": added_on,
                "amount_left": left,
                "progress": progress,
                "since": at,
                "last_progress": at,
                "progress_base_left": left,
                "first_seen": at,
                "speed_since": at,
                "speed_left": left,
            }
            records[torrent_hash] = record

        if torrent_hash in guard.get("blocked", set()):
            if not record.get("blocked_since"):
                record["blocked_since"] = _as_float(
                    (guard.get("blocked_since") or {}).get(torrent_hash), at
                )
        else:
            record.pop("blocked_since", None)
        reset_stall_clock(record, torrent, at)
        active_delta = observe_active(record, torrent, at)
        if observe_progress(record, torrent, at):
            pass
        elif active_delta:
            record["no_progress_active_seconds"] = min(
                604800.0,
                _as_float(record.get("no_progress_active_seconds"), 0.0) + active_delta,
            )
        if _as_int(torrent.get("size"), 0) <= 0 or torrent.get("has_metadata") is False:
            record["meta_probes"] = min(
                20, _as_int(record.get("meta_probes"), 0) + 1
            )
        else:
            record.pop("meta_probes", None)
        if swarm_seedless(torrent):
            record["seedless_windows"] = min(
                20, _as_int(record.get("seedless_windows"), 0) + 1
            )
        else:
            record["seedless_windows"] = 0

        if FAST_TURNOVER:
            observe_fast_probe(record, torrent, at)
        elif (
            str(torrent.get("state") or "") in {"downloading", "forcedDL", "stalledDL"}
            and torrent_hash not in guard.get("blocked", set())
        ):
            rotate, rotate_reason = rotate_stalled(
                record, torrent, at, waiting
            )
            if rotate and park_rotation(
                torrent_hash, torrent, rotate_reason, cold, at
            ):
                continue

        if FAST_TURNOVER:
            remove, reason = fast_eviction_reason(
                torrent, record, guard, at, cold
            )
        else:
            remove, reason = eviction_reason(
                torrent, record, guard, at, state, pressure=pressure, cold=cold
            )
        if FAST_TURNOVER:
            # Read-only monitor evidence: the current decision, without
            # importing the control policy or exposing a name/path.
            record["fast_decision"] = reason
            record["fast_decision_at"] = at
            record["fast_eligible"] = bool(remove)
        else:
            record.pop("fast_decision", None)
            record.pop("fast_decision_at", None)
            record.pop("fast_eligible", None)
        if not remove:
            record.update(
                {
                    "name": torrent.get("name") or "",
                    "amount_left": _as_int(torrent.get("amount_left")),
                    "progress": progress,
                }
            )
            continue

        if deleted_this_run >= max_run:
            break
        if FAST_TURNOVER and fast_circuit_open(state, at):
            log_event(
                {
                    "ts": iso(at),
                    "action": "fast-circuit-open",
                    "reason": "three consecutive delete failures",
                }
            )
            break
        if not budget_allows(
            state,
            at,
            downloaded_bytes(torrent),
            max_day=max_day,
            max_bytes=FAST_MAX_BYTES_PER_DAY if FAST_TURNOVER else None,
        ):
            # Keep observing every remaining torrent for this run.  A budget
            # stop forbids deletion, not evidence collection: otherwise the
            # first mature candidate would hide all later probes until the
            # rolling window clears.
            if not budget_blocked:
                log_event(
                    {
                        "ts": iso(at),
                        "action": "budget-stop",
                        "reason": "daily limit reached",
                    }
                )
            budget_blocked = True
            continue
        if not reconfirm(torrent):
            log_event(
                {
                    "ts": iso(at),
                    "action": "skip-reconfirm",
                    "hash": torrent_hash,
                    "reason": reason,
                }
            )
            continue
        if not exclusive_path(torrent, by_hash):
            log_event(
                {
                    "ts": iso(at),
                    "action": "skip-shared-path",
                    "hash": torrent_hash,
                    "reason": reason,
                }
            )
            continue

        # The path is exclusive to this incomplete torrent and the task is
        # below every keep threshold.  Files are useless without the torrent
        # record, so remove them together.  Archive only after qB confirms the
        # hash is gone, so a failed delete cannot leave a false eviction record.
        delete_files = eviction_delete_files(torrent)
        if DRY_RUN:
            delete_torrent(torrent_hash, torrent, reason, delete_files=delete_files)
            deleted_this_run += 1
            if deleted_this_run >= max_run:
                break
            continue
        operation_id = begin_eviction(state, torrent, reason, at, delete_files)
        mark_eviction_requested(state, operation_id)
        if not delete_torrent(torrent_hash, torrent, reason, delete_files=delete_files):
            if FAST_TURNOVER:
                note_fast_circuit(state, False, at)
            log_event(
                {
                    "ts": iso(at),
                    "action": "delete-failed-stop-batch",
                    "hash": torrent_hash,
                    "reason": reason,
                    "operation_id": operation_id,
                }
            )
            break
        try:
            still_there = fetch_torrent(torrent_hash, strict=True)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            pending = state.get("pending_evictions") or {}
            if isinstance(pending.get(operation_id), dict):
                pending[operation_id]["status"] = "UNKNOWN"
                pending[operation_id]["error"] = str(exc)
            save_state(state)
            log_event(
                {
                    "ts": iso(at),
                    "action": "delete-unknown-stop-batch",
                    "hash": torrent_hash,
                    "reason": reason,
                    "operation_id": operation_id,
                }
            )
            break
        if still_there is not None:
            if FAST_TURNOVER:
                note_fast_circuit(state, False, at)
            pending = state.get("pending_evictions") or {}
            if isinstance(pending.get(operation_id), dict):
                pending[operation_id]["status"] = "DELETE_UNVERIFIED"
            save_state(state)
            log_event(
                {
                    "ts": iso(at),
                    "action": "delete-unverified-stop-batch",
                    "hash": torrent_hash,
                    "reason": reason,
                    "operation_id": operation_id,
                }
            )
            break
        if not complete_eviction(state, operation_id, torrent, reason, at):
            if FAST_TURNOVER:
                note_fast_circuit(state, False, at)
            log_event(
                {
                    "ts": iso(at),
                    "action": "archive-failed-stop-batch",
                    "hash": torrent_hash,
                    "reason": reason,
                    "operation_id": operation_id,
                }
            )
            break
        records.pop(torrent_hash, None)
        cold.pop(torrent_hash, None)
        if FAST_TURNOVER:
            note_fast_circuit(state, True, at)
        deleted_this_run += 1
        if deleted_this_run >= max_run:
            break

    for torrent_hash in list(records):
        if torrent_hash not in seen:
            records.pop(torrent_hash, None)
    for torrent_hash in list(cold):
        if torrent_hash not in seen:
            cold.pop(torrent_hash, None)

    save_state(state)
    save_cold(cold)
    log_event(
        {
            "ts": iso(at),
            "action": "run-complete",
            "deleted": deleted_this_run,
            "mode": "fast-turnover" if FAST_TURNOVER else "legacy",
            "budget": state.get("budget", {}),
            "budget_blocked": budget_blocked,
        }
    )
    return 0


def main() -> int:
    try:
        return run()
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        log_event({"ts": iso(), "action": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
