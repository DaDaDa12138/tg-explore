#!/usr/bin/env python3
"""Read-only qBittorrent progress sampler for the media pipeline.

Writes one bounded JSON line per run to a local JSONL file.  It never changes
qBittorrent state and never logs credentials, torrent names, magnets or paths.
The sampler is intentionally independent of the guard and reaper so a stuck
admission loop still leaves a trail of what the queue looked like.
"""

from __future__ import annotations

import errno
import hashlib
import http.cookiejar
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_PATH = Path(os.environ.get("QB_MONITOR_ENV", "/opt/qbittorrent/reaper.env"))
OUT_PATH = Path(os.environ.get("QB_MONITOR_OUT", "/opt/qbittorrent/monitor/qb-progress.jsonl"))
STATE_PATH = Path(os.environ.get("QB_MONITOR_STATE", "/opt/qbittorrent/monitor/qb-progress.state.json"))
GUARD_STATUS = Path(os.environ.get("QB_MONITOR_GUARD", "/run/media-capacity/status.json"))
GUARD_STATE = Path(os.environ.get("QB_MONITOR_GUARD_STATE", "/opt/media-capacity/state.json"))
REVIEW_FAIL_ROOT = Path(
    os.environ.get("QB_MONITOR_REVIEW_FAIL_ROOT", "/mnt/gx/complete/fail")
)
REVIEW_NEEDS_REVIEW_ROOT = Path(
    os.environ.get("QB_MONITOR_REVIEW_NEEDS_REVIEW_ROOT", "/mnt/gx/complete/needs_review")
)
AMANE_DB = Path(os.environ.get("QB_MONITOR_AMANE_DB", "/opt/amane/data/amane.db"))
REVIEW_MAX_DIRS = 32
REVIEW_MAX_FILES = 64
REVIEW_MAX_ENTRIES = 512
REVIEW_ITEM_LIMIT = 16
REVIEW_SCAN_SECONDS = 2.0
REVIEW_TASK_LIMIT = 2000
REVIEW_TASK_LINK_LIMIT = 2000
REVIEW_TASK_PAYLOAD_BYTES = 2048
REVIEW_VIDEO_SUFFIXES = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".webm", ".flv", ".m4v",
}
REVIEW_CATEGORIES = {
    "metadata_missing",
    "organize_failed",
    "processing",
    "failed_other",
    "unknown",
}
PIPELINE_DB = Path(os.environ.get("QB_MONITOR_DB", "/opt/tg-copy/data/tgcopy.db"))
HANDOFF_EVENTS = Path(
    os.environ.get("QB_MONITOR_HANDOFF_EVENTS", "/opt/qbittorrent/handoff_events.jsonl")
)
EVICTION_LOG = Path(
    os.environ.get("QB_MONITOR_EVICTIONS", "/opt/qbittorrent/evictions.jsonl")
)
REAPER_STATE = Path(
    os.environ.get("QB_MONITOR_REAPER_STATE", "/opt/qbittorrent/reaper_state.json")
)
RUNTIME_SUMMARY = Path(
    os.environ.get("QB_MONITOR_RUNTIME_SUMMARY", "/opt/tg-copy/data/runtime/summary.json")
)
RUNTIME_SCHEMA_VERSION = 1
RUNTIME_MAX_BYTES = 64 * 1024
LIFECYCLE_SNAPSHOT = Path(
    os.environ.get("QB_MONITOR_LIFECYCLE", "/opt/tg-copy/data/runtime/lifecycle.json")
)
LIFECYCLE_MAX_BYTES = 512 * 1024
LIFECYCLE_MAX_JOBS = 300
LIFECYCLE_STALE_SECONDS = 900
HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SOURCE_MAX_BYTES = 2 * 1024 * 1024
MAX_SPEED_SAMPLES = 2000
MAX_LINES = int(os.environ.get("QB_MONITOR_MAX_LINES", "20000"))
MAX_SEEN = int(os.environ.get("QB_MONITOR_MAX_SEEN", "2000"))
MAX_LEDGER = int(os.environ.get("QB_MONITOR_MAX_LEDGER", "2000"))
RUNTIME_GID = int(os.environ.get("QB_MONITOR_RUNTIME_GID", "10001"))
LEDGER_VERSION = 2
COHORT_SECONDS = 7 * 86400
REAL_EVICTION_REASONS = {
    "no-progress-probe",
    "slow-probe",
    "eta-probe",
    "swarm-incomplete",
    "eta-too-long",
    "near-complete-no-progress",
    "metadata-probe-timeout",
}
ACTIVE_CONTENT = {"downloading", "forcedDL", "stalledDL"}
ACTIVE_META = {"metaDL", "forcedMetaDL"}
PAUSED = {"stoppedDL", "pausedDL", "queuedDL"}


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


class QB:
    def __init__(self, base: str, user: str, password: str) -> None:
        self.base = base.rstrip("/")
        self.user = user
        self.password = password
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def login(self) -> None:
        body = urllib.parse.urlencode(
            {"username": self.user, "password": self.password}
        ).encode()
        req = urllib.request.Request(
            self.base + "/api/v2/auth/login",
            data=body,
            headers={"Referer": self.base},
        )
        with self.opener.open(req, timeout=15) as response:
            status = int(getattr(response, "status", 0) or 0)
            text = response.read().decode("utf-8", "replace").strip()
        if status not in (200, 204) or text.lower().startswith("fails"):
            raise RuntimeError("qB login rejected")

    def get(self, path: str) -> Any:
        req = urllib.request.Request(
            self.base + path, headers={"Referer": self.base}
        )
        with self.opener.open(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", "replace"))


def short_hash(value: Any) -> str:
    return str(value or "")[:12]


def int_value(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def optional_int(value: Any) -> int | None:
    """Return a real non-negative integer, or None for missing/invalid data."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def event_time(value: Any, fallback: int) -> int:
    """Normalise Reaper ISO timestamps and monitor epoch timestamps."""
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if isinstance(value, str) and value:
        try:
            numeric = float(value)
        except ValueError:
            numeric = None
        if numeric is not None and numeric > 0:
            return int(numeric)
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            stamp = int(parsed.timestamp())
            # Epoch zero/negative is a placeholder, not a real event time.
            return stamp if stamp > 0 else fallback
        except (ValueError, OverflowError, OSError):
            pass
    return fallback


def read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def read_json_source(
    path: Path,
    now: int,
    *,
    max_age: int = 900,
    ts_keys: tuple[str, ...] = (),
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read a JSON source and report its own status/time, never a fake zero."""
    meta: dict[str, Any] = {
        "status": "unavailable",
        "as_of": None,
        "age_seconds": None,
        "reason": "missing",
    }
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None, meta
    except PermissionError:
        meta["reason"] = "permission"
        return None, meta
    except OSError:
        meta["reason"] = "unreadable"
        return None, meta
    try:
        if stat.st_size > SOURCE_MAX_BYTES:
            meta.update(status="invalid", reason="too-large")
            return None, meta
        raw = json.loads(path.read_text(encoding="utf-8"))
    except PermissionError:
        meta["reason"] = "permission"
        return None, meta
    except (OSError, ValueError, UnicodeDecodeError):
        meta.update(status="invalid", reason="invalid-json")
        return None, meta
    if not isinstance(raw, dict):
        meta.update(status="invalid", reason="not-object")
        return None, meta
    as_of: int | None = None
    for key in ts_keys:
        stamp = event_time(raw.get(key), 0)
        if stamp > 0:
            as_of = stamp
            break
    if as_of is None:
        as_of = int(stat.st_mtime)
    age = now - as_of
    meta.update(as_of=as_of, age_seconds=max(0, age))
    if age < -300:
        meta.update(status="invalid", reason="future")
        return raw, meta
    if age > max_age:
        meta.update(status="stale", reason="stale")
        return raw, meta
    meta.update(status="fresh", reason=None)
    return raw, meta


def read_env_source(path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    values: dict[str, str] = {}
    try:
        stat = path.stat()
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values, {"status": "unavailable", "as_of": None, "age_seconds": None, "reason": "missing"}
    except OSError:
        return values, {"status": "unavailable", "as_of": None, "age_seconds": None, "reason": "unreadable"}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values, {
        "status": "fresh",
        "as_of": int(stat.st_mtime),
        "age_seconds": None,
        "reason": None,
    }


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def guard_summary(now: int) -> tuple[dict[str, Any], dict[str, Any]]:
    raw, meta = read_json_source(GUARD_STATUS, now, ts_keys=("ts",))
    if raw is None:
        return {
            "free": None,
            "room": None,
            "reserve": None,
            "staged": None,
            "torrents": None,
            "active": None,
            "paused": None,
            "blocked": None,
            "cold_due": None,
            "admit": None,
            "need": None,
            "pressure": None,
            "emergency": None,
        }, meta
    qb = raw.get("qb") if isinstance(raw.get("qb"), dict) else {}
    pressure = raw.get("pressure")
    emergency = raw.get("emergency")
    return {
        "free": optional_int(raw.get("free")),
        "room": optional_int(qb.get("room")),
        "reserve": optional_int(raw.get("reserve_bytes")),
        "staged": optional_int(raw.get("staged")),
        "torrents": optional_int(qb.get("torrents")),
        "active": optional_int(qb.get("active")),
        "paused": optional_int(qb.get("paused_hashes")),
        "blocked": optional_int(qb.get("blocked_hashes")),
        "cold_due": optional_int(qb.get("cold_due")),
        "admit": optional_int(qb.get("admit")),
        "need": optional_int(qb.get("need")),
        "pressure": pressure if isinstance(pressure, bool) else None,
        "emergency": emergency if isinstance(emergency, bool) else None,
    }, meta


def _source_combined(*sources: dict[str, Any]) -> dict[str, Any]:
    """Combine independent source states: unknown/stale never becomes fresh."""
    bad = [source for source in sources if source.get("status") != "fresh"]
    chosen = bad[0] if bad else (sources[0] if sources else {})
    return {
        "status": chosen.get("status", "unavailable"),
        "as_of": chosen.get("as_of"),
        "age_seconds": chosen.get("age_seconds"),
        "reason": chosen.get("reason"),
    }


def budget_from_state(
    raw: dict[str, Any] | None,
    env: dict[str, str],
    now: int,
    source_meta: dict[str, Any],
    env_meta: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Mirror the Reaper's rolling budget contract without importing it."""
    env_ok = env_meta.get("status") == "fresh"
    if env_ok:
        raw_flag = env.get("QB_REAPER_FAST_TURNOVER", "1").strip().lower()
        enabled: bool | None = raw_flag not in {"0", "false", "no", "off"}
        max_day = optional_int(env.get("QB_REAPER_FAST_MAX_DELETIONS_PER_DAY", "24")) or 24
        max_bytes = optional_int(
            env.get("QB_REAPER_FAST_MAX_BYTES_PER_DAY", str(10 * 1024**3))
        ) or 10 * 1024**3
    else:
        enabled = None
        max_day = None
        max_bytes = None
    empty = {
        "enabled": enabled,
        "max_day": max_day,
        "used_count": None,
        "max_bytes": max_bytes,
        "used_bytes": None,
        "pending_bytes": None,
        "remaining_bytes": None,
        "blocked": None,
        "reason": None,
    }
    if raw is None:
        return empty, _source_combined(env_meta, source_meta)
    events = raw.get("budget_events")
    if isinstance(events, list):
        recent = [
            item
            for item in events
            if isinstance(item, dict)
            and event_time(item.get("ts"), 0) > now - 86400
            and event_time(item.get("ts"), 0) > 0
        ]
        used_count = len(recent)
        used_bytes = sum(max(0, optional_int(item.get("bytes")) or 0) for item in recent)
        pending = raw.get("pending_evictions")
        pending_bytes = 0
        if isinstance(pending, dict):
            for item in pending.values():
                if not isinstance(item, dict):
                    continue
                if item.get("status") in {"CONFIRMED", "CANCELLED", "CANCELLED_PRE_REQUEST"}:
                    continue
                if item.get("budget_recorded"):
                    continue
                pending_bytes += max(0, optional_int(item.get("bytes")) or 0)
    else:
        # Legacy calendar-day shape; only the current UTC day is authoritative.
        budget = raw.get("budget") if isinstance(raw.get("budget"), dict) else {}
        today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        same_day = budget.get("day") == today
        used_count = optional_int(budget.get("count")) if same_day else 0
        used_bytes = optional_int(budget.get("bytes")) if same_day else 0
        pending_bytes = 0
        used_count = used_count if used_count is not None else 0
        used_bytes = used_bytes if used_bytes is not None else 0
    blocked: bool | None = None
    reason: str | None = None
    remaining: int | None = None
    if enabled is not None and max_day is not None and max_bytes is not None:
        blocked = bool(enabled and (used_count >= max_day or used_bytes + pending_bytes > max_bytes))
        if blocked:
            reason = "daily-count" if used_count >= max_day else "daily-bytes"
        remaining = max(0, max_bytes - used_bytes - pending_bytes)
    return {
        "enabled": enabled,
        "max_day": max_day,
        "used_count": used_count,
        "max_bytes": max_bytes,
        "used_bytes": used_bytes,
        "pending_bytes": pending_bytes,
        "remaining_bytes": remaining,
        "blocked": blocked,
        "reason": reason,
    }, _source_combined(env_meta, source_meta)


def reaper_budget(env: dict[str, str], now: int) -> dict[str, Any]:
    """Compatibility helper for callers that only need aggregate budget values."""
    raw, source_meta = read_json_source(REAPER_STATE, now)
    env_meta = {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None}
    budget, _ = budget_from_state(raw, env, now, source_meta, env_meta)
    return budget


QUEUE_LIMIT = 12
QUEUE_PHASE_ORDER = {"downloading": 0, "trial": 1, "budget": 2, "metadata": 3, "waiting": 4, "other": 5}
REAPER_FAILURE_REASONS = {
    "no-progress-probe",
    "slow-probe",
    "eta-probe",
    "swarm-incomplete",
    "eta-too-long",
    "near-complete-no-progress",
    "metadata-probe-timeout",
}


def _admission_at(
    admission: dict[str, Any] | None, now: int
) -> int | None:
    """One freshness rule shared by every Guard admission consumer.

    The outer Guard snapshot may be fresh while its embedded admission is old.
    A timestamp is therefore checked here, not inferred from the outer status.
    """
    if not isinstance(admission, dict):
        return None
    at = optional_int(admission.get("at"))
    if at is None or at <= 0 or at > now + 300 or now - at > 900:
        return None
    return at


def _guard_decision(
    hash_: str,
    generation: int | None,
    guard_state: dict[str, Any] | None,
    trusted: bool,
    now: int | None = None,
) -> str | None:
    """Return a same-generation Guard admission decision, never a guess.

    Legacy Guard states have only blocked/paused stamps.  Those stamps are not
    a generation identity, so they are deliberately not used here.
    """
    if not trusted or not hash_ or generation is None or not isinstance(guard_state, dict):
        return None
    admission = guard_state.get("admission")
    if _admission_at(admission, int(time.time()) if now is None else now) is None:
        return None
    decisions = admission.get("decisions")
    if not isinstance(decisions, dict):
        return None
    item = decisions.get(hash_)
    if not isinstance(item, dict):
        return None
    if optional_int(item.get("added_on")) != generation:
        return None
    reason = str(item.get("reason") or "")
    decision = str(item.get("decision") or "")
    if reason == "blocked":
        return "guard-blocked"
    if decision == "start":
        return "guard-selected"
    return {
        "slot": "guard-slot",
        "capacity": "guard-capacity",
        "staged": "guard-staged",
        "cold": "guard-cold",
        "retry": "guard-retry",
        "protected": "guard-protected",
        "parked": "guard-parked",
    }.get(reason)


def _wait_reason(
    torrent: dict[str, Any],
    record: dict[str, Any] | None,
    budget: dict[str, Any],
    guard: dict[str, Any],
    *,
    now: int | None = None,
    pending_evictions: dict[str, Any] | None = None,
    evicted: set[tuple[str, int]] | None = None,
    guard_decision: str | None = None,
    guard_trusted: bool = False,
    reaper_trusted: bool = False,
    budget_trusted: bool = False,
) -> tuple[str, str]:
    state = str(torrent.get("state") or "")
    hash_ = str(torrent.get("hash") or "")
    generation = optional_int(torrent.get("added_on"))
    if not reaper_trusted or generation is None or not isinstance(record, dict):
        record = None
    if isinstance(record, dict) and optional_int(record.get("added_on")) != generation:
        record = None
    decision = str(record.get("fast_decision") or "") if isinstance(record, dict) else ""
    eligible = record.get("fast_eligible") if isinstance(record, dict) else None
    probe = optional_float(record.get("fast_probe_active_seconds")) if isinstance(record, dict) else None
    decision_at = optional_float(record.get("fast_decision_at")) if isinstance(record, dict) else None
    fresh_decision = (
        now is not None
        and decision_at is not None
        and decision_at >= generation
        and 0 <= now - decision_at <= 900
    )
    if (
        record is not None
        and decision in REAPER_FAILURE_REASONS
        and eligible is True
        and fresh_decision
    ):
        if evicted and (hash_, generation) in evicted:
            return "budget", "eviction-confirmed"
        pending = pending_evictions if isinstance(pending_evictions, dict) else {}
        if any(
            isinstance(item, dict)
            and str(item.get("hash") or "") == hash_
            and optional_int(item.get("added_on")) == generation
            for item in pending.values()
        ):
            return "budget", "eviction-pending"
        if budget_trusted and budget.get("blocked") is True:
            return "budget", "budget-blocked"
        if budget_trusted and budget.get("blocked") is False:
            return "budget", "eviction-eligible"
        return "waiting", "unknown"
    if guard_decision:
        if guard_decision in {
            "guard-blocked",
            "guard-slot",
            "guard-capacity",
            "guard-staged",
            "guard-cold",
            "guard-retry",
            "guard-protected",
            "guard-parked",
        }:
            return "waiting", guard_decision
        if guard_decision == "guard-selected":
            return "waiting", "start-pending"
    if state in ACTIVE_CONTENT:
        speed = optional_float(torrent.get("dlspeed"))
        if speed is None:
            return "other", "speed-unknown"
        if state in {"downloading", "forcedDL"} and speed > 0:
            return "downloading", "downloading"
        if state == "stalledDL" or speed <= 0:
            if probe is not None and probe > 0:
                return "trial", "trial-no-progress"
            return "trial", "active-no-progress"
    if state in ACTIVE_META:
        return "metadata", "metadata"
    if state in PAUSED:
        if guard_decision:
            return "waiting", guard_decision
        return "waiting", "unknown"
    return "other", "other"


def queue_snapshot(
    info: list[dict[str, Any]],
    now: int,
    reaper_raw: dict[str, Any] | None,
    budget: dict[str, Any],
    guard: dict[str, Any],
    speeds: dict[str, int | None] | None = None,
    *,
    guard_state: dict[str, Any] | None = None,
    guard_trusted: bool = False,
    reaper_trusted: bool = False,
    budget_trusted: bool = False,
    evictions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bounded, read-only current task summaries with safe short identifiers."""
    records = reaper_raw.get("torrents") if isinstance(reaper_raw, dict) else {}
    records = records if isinstance(records, dict) else {}
    pending = (
        reaper_raw.get("pending_evictions")
        if isinstance(reaper_raw, dict) and isinstance(reaper_raw.get("pending_evictions"), dict)
        else {}
    )
    evicted: set[tuple[str, int]] = set()
    for event in evictions or []:
        if not isinstance(event, dict) or event.get("status") != "CONFIRMED":
            continue
        hash_ = str(event.get("hash") or "")
        added = optional_int(event.get("added_on"))
        if hash_ and added is not None:
            evicted.add((hash_, added))
    speeds = speeds or {}
    rows: list[dict[str, Any]] = []
    for torrent in info:
        if not isinstance(torrent, dict):
            continue
        hash_ = str(torrent.get("hash") or "")
        generation = optional_int(torrent.get("added_on"))
        record = records.get(hash_) if generation is not None else None
        if isinstance(record, dict) and optional_int(record.get("added_on")) != generation:
            record = None
        guard_decision = _guard_decision(
            hash_, generation, guard_state, guard_trusted and generation is not None, now
        )
        phase, wait_reason = _wait_reason(
            torrent,
            record if isinstance(record, dict) else None,
            budget,
            guard,
            now=now,
            pending_evictions=pending,
            evicted=evicted,
            guard_decision=guard_decision,
            guard_trusted=guard_trusted,
            reaper_trusted=reaper_trusted,
            budget_trusted=budget_trusted,
        )
        size = optional_int(torrent.get("size"))
        progress = optional_float(torrent.get("progress"))
        if size is None or size <= 0 or progress is None:
            progress = None
        else:
            progress = max(0.0, min(1.0, progress))
        probe = None
        if isinstance(record, dict):
            probe_value = optional_float(record.get("fast_probe_active_seconds"))
            if probe_value is not None:
                probe = int(probe_value)
        rows.append(
            {
                "id": short_hash(hash_),
                "state": str(torrent.get("state") or "")[:32],
                "phase": phase,
                "wait_reason": wait_reason,
                "progress": round(progress, 6) if progress is not None else None,
                "left_bytes": optional_int(torrent.get("amount_left")),
                "downloaded_bytes": optional_int(torrent.get("downloaded")),
                "speed_bytes": optional_int(speeds.get(hash_)) if hash_ in speeds else None,
                "seeds": optional_int(torrent.get("num_complete")),
                "availability": optional_float(torrent.get("availability")),
                "probe_active_seconds": probe,
                "added_at": generation,
            }
        )
    rows.sort(
        key=lambda row: (
            QUEUE_PHASE_ORDER.get(row["phase"], 9),
            -(row["progress"] if row["progress"] is not None else -1),
            row["id"],
        )
    )
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if row["id"] and row["id"] not in seen:
            seen.add(row["id"])
        else:
            row["id"] = f"task-{index + 1}"
    return {"total": len(info), "shown": min(len(rows), QUEUE_LIMIT), "items": rows[:QUEUE_LIMIT]}


CAPACITY_REASONS = {
    "slot",
    "capacity",
    "staged",
    "cold",
    "retry",
    "protected",
    "parked",
    "blocked",
    "left-unknown",
    "capacity-unknown",
}


def capacity_snapshot(
    guard_state: dict[str, Any] | None,
    trusted: bool,
    now: int,
) -> dict[str, Any] | None:
    """Expose the Guard's own last admission decision, never a local scheduler."""
    if not trusted or not isinstance(guard_state, dict):
        return None
    admission = guard_state.get("admission")
    at = _admission_at(admission, now)
    if at is None:
        return None
    values = {
        key: optional_int(admission.get(key))
        for key in (
            "free",
            "room",
            "reserve",
            "staged",
            "slots",
            "active",
            "candidate_count",
            "capacity_fit_count",
            "startable_count",
            "smallest_left_bytes",
            "gap_bytes",
        )
    }
    reasons_raw = admission.get("reasons")
    reasons: dict[str, int] | None = None
    if isinstance(reasons_raw, dict):
        reasons = {}
        for key, value in reasons_raw.items():
            count = optional_int(value)
            if key in CAPACITY_REASONS and count is not None and count >= 0:
                reasons[key] = count
    return {
        "as_of": at,
        "free_bytes": values["free"],
        "room_bytes": values["room"],
        "reserve_bytes": values["reserve"],
        "staged_bytes": values["staged"],
        "slots": values["slots"],
        "active": values["active"],
        "candidate_count": values["candidate_count"],
        "capacity_fit_count": values["capacity_fit_count"],
        "startable_count": values["startable_count"],
        "smallest_left_bytes": values["smallest_left_bytes"],
        "gap_bytes": values["gap_bytes"],
        "blocked_reasons": reasons,
    }


def runtime_summary(row: dict[str, Any], env: dict[str, str], now: int) -> dict[str, Any]:
    """Safe aggregate snapshot for the authenticated dashboard card.

    No torrent names, hashes, magnets, paths or raw errors cross this boundary.
    Missing sources remain None/unknown rather than becoming zero.
    """
    states = row.get("states") if isinstance(row.get("states"), dict) else {}
    guard = row.get("guard") if isinstance(row.get("guard"), dict) else {}
    pipeline = row.get("pipeline") if isinstance(row.get("pipeline"), dict) else None
    ledger = row.get("event_ledger") if isinstance(row.get("event_ledger"), dict) else {}
    window = ledger.get("24h") if isinstance(ledger.get("24h"), dict) else {}
    budget = row.get("budget") if isinstance(row.get("budget"), dict) else reaper_budget(env, now)
    sources = row.get("sources") if isinstance(row.get("sources"), dict) else {}
    review = row.get("review") if isinstance(row.get("review"), dict) else None
    capacity = row.get("capacity") if isinstance(row.get("capacity"), dict) else None
    queue = row.get("queue") if isinstance(row.get("queue"), dict) else {
        "total": optional_int(row.get("count")),
        "shown": 0,
        "items": [],
    }
    return {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "generated_at": int(now),
        "source": "qb-progress-monitor",
        "sources": sources,
        "qb": {
            "count": optional_int(row.get("count")),
            "active_content": optional_int(row.get("active_content")),
            "stalled": optional_int(states.get("stalledDL", 0)),
            "active_meta": optional_int(row.get("active_meta")),
            "waiting": optional_int(row.get("paused")),
            "other": optional_int(row.get("other")),
            "zero_progress": optional_int(row.get("zero_progress")),
            "progress_unknown": optional_int(row.get("progress_unknown")),
            "availability_zero": optional_int(row.get("availability_zero")),
            "availability_unknown": optional_int(row.get("availability_unknown")),
            "downloaded_bytes": optional_int(row.get("downloaded")),
            "delta_downloaded_bytes": optional_int(row.get("delta_downloaded")),
            "speed_bytes": optional_int(row.get("speed_bytes")),
            "speed_coverage": row.get("speed_coverage"),
            "speed_elapsed_seconds": optional_int(row.get("elapsed_seconds")),
            "total_size_bytes": optional_int(row.get("total_size")),
        },
        "guard": {
            "free_bytes": optional_int(guard.get("free")),
            "room_bytes": optional_int(guard.get("room")),
            "reserve_bytes": optional_int(guard.get("reserve")),
            "staged_bytes": optional_int(guard.get("staged")),
            "active": optional_int(guard.get("active")),
            "waiting": optional_int(guard.get("paused")),
            "blocked": optional_int(guard.get("blocked")),
            "torrents": optional_int(guard.get("torrents")),
        },
        "budget": budget,
        "pipeline": {
            "jobs_24h": optional_int(pipeline.get("jobs_24h")) if pipeline is not None else None,
            "sent_24h": optional_int(pipeline.get("sent_24h")) if pipeline is not None else None,
            "failed_24h": optional_int(pipeline.get("failed_24h")) if pipeline is not None else None,
        },
        "event_ledger": {
            "handoff_committed_24h": optional_int(window.get("handoff_committed")),
            "coverage_start": optional_int(ledger.get("coverage_start")),
        },
        "queue": queue,
        "review": review,
        "capacity": capacity,
    }


def write_runtime_summary(payload: dict[str, Any], path: Path = RUNTIME_SUMMARY) -> None:
    """Atomically replace a bounded, read-only summary with fixed permissions."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > RUNTIME_MAX_BYTES:
        raise ValueError("runtime summary exceeds size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o750)
        os.chown(path.parent, -1, RUNTIME_GID)
    except (AttributeError, PermissionError):
        pass
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o640)
    try:
        os.chown(tmp, -1, RUNTIME_GID)
    except (AttributeError, PermissionError):
        pass
    os.replace(tmp, path)


def rotate(path: Path) -> None:
    try:
        if path.stat().st_size < 5 * 1024 * 1024:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        keep = lines[-MAX_LINES:]
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def update_cohort(
    previous: dict[str, Any], info: list[dict[str, Any]], now: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bounded first-seen/completed/removed ledger for cohort rates.

    qB only exposes current torrents; a completed or evicted task disappears.
    Keeping a small local ledger lets the monitor say how many tasks first seen
    in a window completed, were removed (attribution unknown), or are still
    present.  It never claims a removed task was a successful completion.
    """
    raw_seen = previous.get("seen")
    seen = raw_seen if isinstance(raw_seen, dict) else {}
    current: dict[str, dict[str, Any]] = {}
    for torrent in info:
        hash_ = str(torrent.get("hash") or "")
        if not hash_:
            continue
        old = seen.get(hash_)
        record = dict(old) if isinstance(old, dict) else {}
        record.setdefault("first_seen", now)
        record["last_seen"] = now
        record["added_on"] = int_value(torrent.get("added_on")) or int_value(
            record.get("added_on")
        )
        record["size"] = int_value(torrent.get("size")) or int_value(
            record.get("size")
        )
        record["progress"] = round(float(torrent.get("progress") or 0.0), 6)
        record["left"] = int_value(torrent.get("amount_left"))
        record["state"] = str(torrent.get("state") or "")
        if record["progress"] >= 0.999999 and not record.get("completed_at"):
            record["completed_at"] = now
        current[hash_] = record
    for hash_, old in seen.items():
        if hash_ in current or not isinstance(old, dict):
            continue
        record = dict(old)
        record.setdefault("removed_at", now)
        current[hash_] = record
    kept = {
        hash_: record
        for hash_, record in current.items()
        if max(
            int_value(record.get("last_seen")),
            int_value(record.get("removed_at")),
            int_value(record.get("completed_at")),
        )
        >= now - COHORT_SECONDS
    }
    if len(kept) > MAX_SEEN:
        ordered = sorted(
            kept.items(),
            key=lambda item: int_value(item[1].get("last_seen")),
            reverse=True,
        )
        kept = dict(ordered[:MAX_SEEN])

    def window(seconds: int) -> dict[str, int]:
        start = now - seconds
        rows = [
            record
            for record in kept.values()
            if int_value(record.get("added_on") or record.get("first_seen")) >= start
        ]
        completed = sum(1 for record in rows if record.get("completed_at"))
        removed = sum(
            1
            for record in rows
            if record.get("removed_at") and not record.get("completed_at")
        )
        active = len(rows) - completed - removed
        total = completed + removed + active
        return {
            "total": total,
            "completed": completed,
            "removed_unattributed": removed,
            "active": active,
            "completion_rate": round(completed / total, 4) if total else 0.0,
        }

    return kept, {"24h": window(86400), "72h": window(3 * 86400)}



def read_event_tail(path: Path, limit: int = 2000) -> list[dict[str, Any]]:
    """Read a bounded tail of an append-only operational event file."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 2 * 1024 * 1024))
            lines = handle.read().decode("utf-8", "replace").splitlines()[-limit:]
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _origin_int(value: Any, minimum: int = 1) -> int | None:
    if type(value) is not int or value < minimum:
        return None
    return value


def _origin_float(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        return None
    return result


def pipeline_origins_status(limit: int = 5000) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recent qB-origin jobs plus an explicit collection status.

    SQLite failure and a real empty table must not look the same to the
    lifecycle snapshot: the caller gets ``ok=False``/``error`` in that case.
    """
    status: dict[str, Any] = {
        "ok": False,
        "error": None,
        "truncated": False,
        "rows": 0,
        "limit": limit,
        "window_days": 7,
    }
    if not PIPELINE_DB.exists():
        status["error"] = "db-missing"
        return [], status
    try:
        uri = f"file:{PIPELINE_DB}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as con:
            con.execute("PRAGMA query_only=ON")
            rows = con.execute(
                """
                SELECT j.id, j.status, j.manifest_state, j.created_at, j.finished_at, j.options_json,
                       COUNT(f.id),
                       COALESCE(SUM(CASE WHEN f.source_deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0),
                       MAX(f.source_deleted_at)
                FROM library_jobs j
                LEFT JOIN library_files f ON f.job_id = j.id
                WHERE julianday(j.created_at) >= julianday('now', '-7 day')
                GROUP BY j.id
                ORDER BY j.id DESC
                LIMIT ?
                """,
                (limit + 1,),
            ).fetchall()
    except sqlite3.Error as exc:
        status["error"] = f"sqlite-{type(exc).__name__}"
        return [], status
    status["ok"] = True
    status["truncated"] = len(rows) > limit
    rows = rows[:limit]
    result: list[dict[str, Any]] = []
    for job_id, job_status, manifest, created_at, finished_at, options_raw, files, deleted, last_deleted in rows:
        try:
            options = json.loads(options_raw or "{}")
        except (TypeError, ValueError):
            continue
        origin = options.get("origin") if isinstance(options, dict) else None
        if not isinstance(origin, dict):
            continue
        hash_ = origin.get("torrent_hash")
        added_on = _origin_int(origin.get("added_on"))
        completed_at = _origin_int(origin.get("completed_at"))
        torrent_size = _origin_int(origin.get("torrent_size"))
        handoff_at = _origin_float(origin.get("handoff_at"))
        if (
            not isinstance(hash_, str)
            or not HASH_RE.fullmatch(hash_)
            or added_on is None
            or completed_at is None
            or torrent_size is None
            or handoff_at is None
            or added_on > completed_at
            or completed_at > handoff_at
        ):
            continue
        covered = _origin_int(origin.get("covered_files"), minimum=0)
        total = _origin_int(origin.get("total_files"), minimum=0)
        result.append(
            {
                "job_id": int(job_id or 0),
                "torrent_hash": hash_,
                "torrent_size": torrent_size,
                "added_on": added_on,
                "completed_at": completed_at,
                "handoff_at": handoff_at,
                "covered_files": covered,
                "total_files": total,
                "amane_task_id": int_value(origin.get("amane_task_id")),
                "amane_source_task_id": int_value(origin.get("amane_source_task_id")),
                "amane_library_id": int_value(origin.get("amane_library_id")),
                "amane_task_finished_at": int_value(origin.get("amane_task_finished_at")),
                "status": str(job_status or ""),
                "manifest_state": str(manifest or ""),
                "created_at": str(created_at or ""),
                "finished_at": str(finished_at or ""),
                "files": int(files or 0),
                "files_deleted": int(deleted or 0),
                "source_cleanup_at": event_time(last_deleted, 0) if int(files or 0) and int(files or 0) == int(deleted or 0) else 0,
                "manifest_sent_at": event_time(finished_at, 0) if job_status == "done" and manifest == "sent" else 0,
            }
        )
    status["rows"] = len(result)
    return result, status


def pipeline_origins(limit: int = 5000) -> list[dict[str, Any]]:
    return pipeline_origins_status(limit)[0]


def _amane_organize_evidence(jobs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Verify ORGANIZE DONE evidence for qB jobs with bounded Amane queries.

    Only the task ids carried by the producer claim are used.  A missing link,
    different root, missing media id or non-terminal task is never promoted to
    a confirmed organize step.
    """
    result: dict[int, dict[str, Any]] = {}
    wanted: list[dict[str, Any]] = []
    task_ids: set[int] = set()
    for job in jobs[:LIFECYCLE_MAX_JOBS]:
        job_id = int_value(job.get("job_id"))
        organize_id = int_value(job.get("amane_task_id"))
        source_id = int_value(job.get("amane_source_task_id"))
        if organize_id <= 0 or source_id <= 0:
            result[job_id] = {"state": "unknown", "evidence": "missing-identity", "at": 0}
            continue
        wanted.append(job)
        task_ids.add(organize_id)
        task_ids.add(source_id)
    if not wanted:
        return result
    if not AMANE_DB.exists():
        for job in wanted:
            result[int_value(job.get("job_id"))] = {
                "state": "unknown", "evidence": "amane-unavailable", "at": 0,
            }
        return result
    ids = sorted(task_ids)[:600]
    id_set = set(ids)
    placeholders = ",".join("?" for _ in ids)
    try:
        uri = f"file:{AMANE_DB}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as con:
            con.execute("PRAGMA query_only=ON")
            task_rows = con.execute(
                f"SELECT id, type, status, payload, finished_at, root_task_id FROM tasks WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            link_rows = con.execute(
                "SELECT parent_task_id, child_task_id, key FROM task_links "
                f"WHERE child_task_id IN ({placeholders}) LIMIT 1000",
                ids,
            ).fetchall()
    except sqlite3.Error:
        for job in wanted:
            result[int_value(job.get("job_id"))] = {
                "state": "unknown", "evidence": "amane-unavailable", "at": 0,
            }
        return result
    tasks: dict[int, dict[str, Any]] = {}
    for task_id, task_type, status, payload_raw, finished_at, root_task_id in task_rows:
        try:
            payload = json.loads(payload_raw or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        tasks[int(task_id)] = {
            "type": str(task_type or ""),
            "status": str(status or ""),
            "payload": payload,
            "finished_at": finished_at,
            "root_task_id": int_value(root_task_id),
        }
    links: list[tuple[int, int, str]] = []
    for parent, child, key in link_rows:
        links.append((int_value(parent), int_value(child), str(key or "")))
    links_truncated = len(link_rows) >= 1000
    for job in wanted:
        job_id = int_value(job.get("job_id"))
        organize_id = int_value(job.get("amane_task_id"))
        source_id = int_value(job.get("amane_source_task_id"))
        if organize_id == source_id or organize_id not in id_set or source_id not in id_set:
            result[job_id] = {"state": "unknown", "evidence": "identity-limit", "at": 0}
            continue
        if links_truncated:
            result[job_id] = {"state": "unknown", "evidence": "links-truncated", "at": 0}
            continue
        organize = tasks.get(organize_id)
        scrape = tasks.get(source_id)
        if organize is None or scrape is None:
            result[job_id] = {"state": "unknown", "evidence": "missing-task", "at": 0}
            continue
        organize_payload = organize.get("payload") or {}
        scrape_payload = scrape.get("payload") or {}
        media_ids = organize_payload.get("media_file_ids")
        if not isinstance(media_ids, list):
            media_ids = []
        media_id = int_value(scrape_payload.get("media_file_id"))
        organize_links = [
            (parent, child)
            for parent, child, key in links
            if child == organize_id and key.startswith("organize:")
        ]
        linked = len(organize_links) == 1 and organize_links[0][0] == source_id
        root_ok = (
            organize.get("root_task_id", 0) > 0
            and organize.get("root_task_id") == scrape.get("root_task_id")
        )
        media_ok = media_id > 0 and media_id in {int_value(item) for item in media_ids}
        job_library = int_value(job.get("amane_library_id"))
        library_ok = job_library <= 0 or int_value(organize_payload.get("library_id")) == job_library
        job_finished = int_value(job.get("amane_task_finished_at"))
        finished_ok = job_finished <= 0 or event_time(organize.get("finished_at"), 0) == job_finished
        valid = (
            organize.get("type") == "ORGANIZE"
            and organize.get("status") == "DONE"
            and scrape.get("type") == "SCRAPE"
            and scrape.get("status") == "DONE"
            and linked
            and root_ok
            and media_ok
            and library_ok
            and finished_ok
        )
        if valid:
            result[job_id] = {
                "state": "confirmed",
                "evidence": "amane-task-links",
                "at": event_time(organize.get("finished_at"), 0),
            }
        else:
            result[job_id] = {
                "state": "ambiguous",
                "evidence": "amane-mismatch",
                "at": 0,
            }
    return result


def build_lifecycle_snapshot(
    jobs: list[dict[str, Any]],
    ledger: dict[str, Any],
    now: int,
    coverage_start: int,
    collection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded private lifecycle snapshot for the app read model.

    The snapshot keeps the full torrent hash only in this private file; API
    responses expose at most the existing 12-hex short hash.  Every stage is
    tied to the same hash+generation or to an explicit Amane task chain.
    """
    selected = sorted(jobs, key=lambda item: int_value(item.get("job_id")), reverse=True)[:LIFECYCLE_MAX_JOBS]
    organize = _amane_organize_evidence(selected)
    rows: list[dict[str, Any]] = []
    for job in selected:
        job_id = int_value(job.get("job_id"))
        hash_ = str(job.get("torrent_hash") or "")
        generation = int_value(job.get("added_on"))
        if job_id <= 0 or not HASH_RE.fullmatch(hash_) or generation <= 0:
            continue
        covered = int_value(job.get("covered_files"))
        total = int_value(job.get("total_files"))
        if covered is not None and total is not None and 0 <= covered <= total and total > 0:
            coverage = "complete" if covered == total else "partial"
        else:
            coverage = "unknown"
        record = ledger.get(hash_) if isinstance(ledger, dict) else None
        stages: dict[str, Any] = {}
        if isinstance(record, dict) and int_value(record.get("generation")) == generation:
            raw_stages = record.get("stages")
            if isinstance(raw_stages, dict):
                stages = raw_stages
        rows.append(
            {
                "job_id": job_id,
                "torrent_hash": hash_,
                "torrent_hash_short": hash_[:12],
                "generation": generation,
                "covered_files": covered,
                "total_files": total,
                "coverage": coverage,
                "accepted_at": event_time(stages.get("accepted"), 0),
                "baseline_observed_at": event_time(stages.get("baseline_observed"), 0),
                "probe_at": event_time(stages.get("first_effective_probe"), 0),
                "completed_at": event_time(stages.get("completed"), 0),
                "handoff_at": event_time(stages.get("handoff_committed"), 0),
                "job_created_at": event_time(job.get("created_at"), 0),
                "manifest_sent_at": event_time(job.get("manifest_sent_at"), 0),
                "source_cleanup_at": event_time(job.get("source_cleanup_at"), 0),
                "organize": organize.get(job_id, {"state": "unknown", "evidence": "missing", "at": 0}),
            }
        )
    return {
        "schema_version": 1,
        "generated_at": int(now),
        "coverage_start": int(coverage_start),
        "collection": collection or {
            "ok": True,
            "error": None,
            "truncated": False,
            "rows": len(rows),
            "limit": 0,
            "window_days": 7,
        },
        "jobs": rows,
    }


def write_lifecycle_snapshot(payload: dict[str, Any], path: Path = LIFECYCLE_SNAPSHOT) -> None:
    """Atomically write the private lifecycle snapshot within a hard size cap."""
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        jobs = []
    payload = dict(payload)
    payload["jobs"] = jobs[:LIFECYCLE_MAX_JOBS]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    while len(encoded.encode("utf-8")) > LIFECYCLE_MAX_BYTES and payload["jobs"]:
        payload["jobs"] = payload["jobs"][:-1]
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > LIFECYCLE_MAX_BYTES:
        raise ValueError("lifecycle snapshot exceeds size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o640)
    try:
        os.chown(tmp, -1, RUNTIME_GID)
    except (AttributeError, PermissionError):
        pass
    os.replace(tmp, path)


def update_event_ledger(
    previous: dict[str, Any],
    info: list[dict[str, Any]],
    handoffs: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    evictions: list[dict[str, Any]],
    now: int,
    *,
    baseline: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Same-generation event chain: accepted -> probe -> handoff -> job -> sent.

    Full hashes live only in the private state ledger.  A task removed by qB is
    not a completion unless handoff/job evidence exists; an invalid historical
    eviction is never counted as a healthy fast-turnover failure.

    The first sample after the monitor starts is a baseline observation, not a
    new user add.  ``baseline=True`` records those tasks as ``baseline_observed``
    and deliberately does not manufacture an ``accepted`` event for them.
    """
    ledger: dict[str, dict[str, Any]] = {
        str(hash_): dict(record)
        for hash_, record in (previous or {}).items()
        if isinstance(record, dict)
    }
    if baseline:
        # Migrate a pre-coverage ledger: records manufactured by the first
        # sample were only baseline observations, not user adds.
        for record in ledger.values():
            stages = record.setdefault("stages", {})
            if stages.get("accepted"):
                stages["baseline_observed"] = stages.pop("accepted")
            stages.setdefault("baseline_observed", int_value(record.get("first_seen")) or now)
    for torrent in info:
        hash_ = str(torrent.get("hash") or "")
        if not hash_:
            continue
        generation = int_value(torrent.get("added_on"))
        record = ledger.get(hash_)
        if not isinstance(record, dict) or int_value(record.get("generation")) != generation:
            if isinstance(record, dict):
                old_generation = optional_int(record.get("generation"))
                if old_generation is not None:
                    # Keep the prior generation as private history under a
                    # composite key; it must never become the current record.
                    ledger.setdefault(f"{hash_}:{old_generation}", dict(record))
            record = {"generation": generation, "first_seen": now, "stages": {}}
            if baseline:
                record["stages"]["baseline_observed"] = now
        record["last_seen"] = now
        record["size"] = int_value(torrent.get("size")) or int_value(record.get("size"))
        record["state"] = str(torrent.get("state") or "")
        record["progress"] = round(float(torrent.get("progress") or 0.0), 6)
        record["left"] = int_value(torrent.get("amount_left"))
        stages = record.setdefault("stages", {})
        if not baseline and not stages.get("baseline_observed"):
            stages["accepted"] = int_value(stages.get("accepted")) or now
        active = record["state"] in ACTIVE_CONTENT | ACTIVE_META
        moving = record["state"] in {"downloading", "forcedDL"} or int_value(torrent.get("dlspeed")) > 0
        if active and moving and record["left"] > 0 and not stages.get("first_effective_probe"):
            stages["first_effective_probe"] = now
        if record["progress"] >= 0.999999 and not stages.get("completed"):
            stages["completed"] = now
        ledger[hash_] = record

    def match(hash_: Any, added_on: Any) -> dict[str, Any] | None:
        generation = optional_int(added_on)
        if not hash_ or generation is None or generation <= 0:
            return None
        record = ledger.get(str(hash_))
        if record is None:
            return None
        if optional_int(record.get("generation")) != generation:
            return None
        return record

    for event in handoffs:
        event_at = event_time(event.get("ts"), 0)
        added_on = optional_int(event.get("added_on"))
        if event_at <= 0 or added_on is None:
            continue
        record = match(event.get("hash"), added_on)
        if record is None:
            hash_ = str(event.get("hash") or "")
            # A delayed event for an older generation must never replace the
            # current generation's ledger record.
            if not hash_ or hash_ in ledger or event_at < now - COHORT_SECONDS:
                continue
            record = {
                "generation": added_on,
                "first_seen": event_at,
                "last_seen": event_at,
                "size": int_value(event.get("size")),
                "state": "handoff_committed",
                "stages": {},
            }
            ledger[hash_] = record
        stages = record.setdefault("stages", {})
        stages.setdefault("completed", event_at)
        stages.setdefault("handoff_committed", event_at)

    for job in jobs:
        job_at = event_time(job.get("created_at"), 0)
        added_on = optional_int(job.get("added_on"))
        if job_at <= 0 or added_on is None:
            continue
        record = match(job.get("torrent_hash"), added_on)
        if record is None:
            hash_ = str(job.get("torrent_hash") or "")
            if not hash_ or hash_ in ledger or job_at < now - COHORT_SECONDS:
                continue
            record = {
                "generation": added_on,
                "first_seen": job_at,
                "last_seen": job_at,
                "size": 0,
                "state": "job_created",
                "stages": {},
            }
            ledger[hash_] = record
        stages = record.setdefault("stages", {})
        if int_value(job.get("completed_at")) > 0:
            stages.setdefault("completed", event_time(job.get("completed_at"), job_at))
        stages.setdefault("job_created", job_at)
        if job.get("status") == "done" and job.get("manifest_state") == "sent":
            sent_at = event_time(job.get("manifest_sent_at"), 0)
            if sent_at > 0:
                stages.setdefault("manifest_sent", sent_at)
        cleanup_at = event_time(job.get("source_cleanup_at"), 0)
        if job.get("files", 0) > 0 and job.get("files_deleted") == job.get("files") and cleanup_at > 0:
            stages.setdefault("source_cleanup", cleanup_at)

    for event in evictions:
        event_at = event_time(event.get("ts"), 0)
        added_on = optional_int(event.get("added_on"))
        if event_at <= 0 or added_on is None:
            continue
        record = match(event.get("hash"), added_on)
        if record is None:
            continue
        stages = record.setdefault("stages", {})
        reason = str(event.get("reason") or "")
        if str(event.get("status") or "").upper() == "CONFIRMED" and reason in REAL_EVICTION_REASONS:
            stages.setdefault("failed_evicted", event_at)
        else:
            stages.setdefault("invalid_eviction", event_at)

    for hash_, record in list(ledger.items()):
        if ":" in hash_:
            # Archived prior generations are read-only history.
            continue
        stages = record.setdefault("stages", {})
        terminal = any(
            stages.get(key)
            for key in ("handoff_committed", "job_created", "manifest_sent", "failed_evicted", "invalid_eviction")
        )
        if not terminal and hash_ not in {str(t.get("hash") or "") for t in info}:
            stages.setdefault("unknown_removed", now)

    kept = {
        hash_: record
        for hash_, record in ledger.items()
        if int_value(record.get("last_seen")) >= now - COHORT_SECONDS
    }
    if len(kept) > MAX_LEDGER:
        ordered = sorted(
            kept.items(), key=lambda item: int_value(item[1].get("last_seen")), reverse=True
        )
        kept = dict(ordered[:MAX_LEDGER])

    def window(seconds: int) -> dict[str, Any]:
        start = now - seconds
        records = [record for key, record in kept.items() if ":" not in key]
        stages = [record.get("stages") or {} for record in records]

        def count_at(key: str) -> int:
            return sum(1 for stage in stages if int_value(stage.get(key)) >= start)

        def terminal(stage: dict[str, Any]) -> bool:
            return any(
                stage.get(k)
                for k in ("manifest_sent", "failed_evicted", "invalid_eviction", "unknown_removed")
            )

        active = sum(
            1
            for record, stage in zip(records, stages, strict=False)
            if int_value(record.get("last_seen")) >= start
            and record.get("state") in ACTIVE_CONTENT | ACTIVE_META
            and not terminal(stage)
        )
        waiting = sum(
            1
            for record, stage in zip(records, stages, strict=False)
            if int_value(record.get("last_seen")) >= start
            and record.get("state") in PAUSED
            and not terminal(stage)
        )
        observed = sum(
            1 for record in records if int_value(record.get("first_seen")) >= start
        )
        accepted = count_at("accepted")
        sent = count_at("manifest_sent")
        return {
            "accepted": accepted,
            "baseline_observed": count_at("baseline_observed"),
            "observed": observed,
            "completed": count_at("completed"),
            "first_effective_probe": count_at("first_effective_probe"),
            "handoff_committed": count_at("handoff_committed"),
            "job_created": count_at("job_created"),
            "manifest_sent": sent,
            "source_cleanup": count_at("source_cleanup"),
            "failed_evicted": count_at("failed_evicted"),
            "invalid_eviction": count_at("invalid_eviction"),
            "unknown_removed": count_at("unknown_removed"),
            "active": active,
            "waiting": waiting,
            "completion_rate": round(sent / accepted, 4) if accepted else None,
        }

    return kept, {"24h": window(86400), "72h": window(3 * 86400)}


def pipeline_snapshot(now: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read-only job counts plus an explicit source state."""
    meta: dict[str, Any] = {
        "status": "unavailable",
        "as_of": None,
        "age_seconds": None,
        "reason": "missing",
    }
    if not PIPELINE_DB.exists():
        return None, meta
    try:
        uri = f"file:{PIPELINE_DB}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as con:
            con.execute("PRAGMA query_only=ON")
            row = con.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN status = 'done'
                        AND manifest_state = 'sent' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0)
                FROM library_jobs
                WHERE julianday(created_at) >= julianday('now', '-1 day')
                """
            ).fetchone()
    except sqlite3.Error:
        meta.update(status="invalid", reason="query-failed")
        return None, meta
    if not row:
        meta.update(status="invalid", reason="empty-result")
        return None, meta
    meta.update(status="fresh", as_of=now, age_seconds=0, reason=None)
    return {
        "jobs_24h": int(row[0] or 0),
        "sent_24h": int(row[1] or 0),
        "failed_24h": int(row[2] or 0),
    }, meta


def pipeline_summary() -> dict[str, Any] | None:
    """Compatibility wrapper used by older callers and tests."""
    summary, _meta = pipeline_snapshot(int(time.time()))
    return summary


def event_source(now: int) -> dict[str, Any]:
    """Append-only event files are valid whenever readable; mtime is not a heartbeat."""
    latest: int | None = None
    for path in (HANDOFF_EVENTS, EVICTION_LOG):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return {"status": "unavailable", "as_of": None, "age_seconds": None, "reason": "missing"}
        except OSError:
            return {"status": "unavailable", "as_of": None, "age_seconds": None, "reason": "unreadable"}
        latest = int(stat.st_mtime) if latest is None else max(latest, int(stat.st_mtime))
    return {
        "status": "fresh",
        "as_of": latest,
        "age_seconds": max(0, now - latest) if latest is not None else None,
        "reason": None,
    }


def _normalize_review_code(name: str) -> str:
    if name.startswith("FC2-PPV-"):
        return "FC2-" + name[len("FC2-PPV-") :]
    return name


def _review_recovery_condition(category: str) -> str:
    return {
        "metadata_missing": "requires-metadata-source",
        "failed_other": "requires-source-investigation",
        "organize_failed": "requires-organize-diagnosis",
        "processing": "wait-for-task",
        "organize_done": "verify-source-cleanup",
        "scrape_done_only": "verify-source-cleanup",
        "unknown": "insufficient-evidence",
    }.get(category, "insufficient-evidence")


def _review_task_evidence(
    codes: set[str], deadline: float
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """Bounded, read-only task-chain evidence for review directory codes.

    The directory name is only a clue.  We require the latest SCRAPE/ORGANIZE
    task for the normalized code, its root generation, and a real task_links
    edge for non-root tasks.  Multiple root generations are marked ambiguous.
    A later DONE task therefore supersedes an older FAILED task; SCRAPE DONE
    alone is never promoted to organize success.
    """
    if not AMANE_DB.exists():
        return None, "missing"
    if not codes:
        return {}, None
    try:
        uri = f"file:{AMANE_DB}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            con.execute("PRAGMA query_only=ON")
            con.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0, 1000
            )
            task_columns = {
                str(row[1]) for row in con.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if not {"id", "type", "status", "payload"}.issubset(task_columns):
                return None, "query-failed"
            root_expr = "root_task_id" if "root_task_id" in task_columns else "NULL"
            variants: set[str] = set()
            for code in codes:
                variants.add(code)
                if code.startswith("FC2-"):
                    variants.add("FC2-PPV-" + code[4:])
            placeholders = ",".join("?" for _ in variants)
            sql = (
                "SELECT id, type, status, error, finished_at, "
                f"{root_expr} AS root_task_id, substr(payload,1,?), length(payload) "
                "FROM tasks WHERE type IN ('SCRAPE','ORGANIZE') "
                "AND json_valid(payload) "
                f"AND json_extract(payload,'$.number') IN ({placeholders}) "
                "ORDER BY id DESC LIMIT ?"
            )
            rows = con.execute(
                sql,
                (REVIEW_TASK_PAYLOAD_BYTES, *sorted(variants), REVIEW_TASK_LIMIT),
            ).fetchall()
            links: dict[int, set[int]] = {}
            links_truncated = False
            try:
                has_links = bool(
                    con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_links'"
                    ).fetchone()
                )
            except sqlite3.Error:
                has_links = False
            if has_links and rows:
                ids = [int(row[0]) for row in rows]
                for offset in range(0, len(ids), 300):
                    remaining = REVIEW_TASK_LINK_LIMIT - sum(len(v) for v in links.values())
                    if remaining <= 0:
                        links_truncated = True
                        break
                    chunk = ids[offset : offset + 300]
                    marks = ",".join("?" for _ in chunk)
                    link_rows = con.execute(
                        "SELECT child_task_id, parent_task_id FROM task_links "
                        f"WHERE child_task_id IN ({marks}) LIMIT ?",
                        (*chunk, remaining),
                    ).fetchall()
                    for child, parent in link_rows:
                        links.setdefault(int(child), set()).add(int(parent))
                    if len(link_rows) >= remaining:
                        links_truncated = True
        finally:
            con.close()
    except sqlite3.Error as exc:
        if "interrupted" in str(exc).lower():
            return {}, "time-budget"
        return None, "query-failed"

    truncated_rows = len(rows) >= REVIEW_TASK_LIMIT
    payload_truncated = False
    grouped: dict[str, list[dict[str, Any]]] = {}
    for task_id, task_type, status, error, finished_at, root_id, payload, payload_len in rows:
        if payload_len is not None and int(payload_len) > REVIEW_TASK_PAYLOAD_BYTES:
            payload_truncated = True
            continue
        try:
            value = json.loads(payload or "{}")
        except (TypeError, ValueError):
            continue
        raw_code = value.get("number") if isinstance(value, dict) else None
        if not isinstance(raw_code, str) or not raw_code:
            continue
        code = _normalize_review_code(raw_code)
        if code not in codes:
            continue
        grouped.setdefault(code, []).append(
            {
                "id": int(task_id or 0),
                "type": str(task_type or ""),
                "status": str(status or ""),
                "error": str(error or ""),
                "finished_at": event_time(finished_at, 0),
                "root_task_id": int(root_id) if root_id is not None else None,
            }
        )

    evidence: dict[str, dict[str, Any]] = {}
    for code in codes:
        task_rows = grouped.get(code) or []
        if not task_rows:
            evidence[code] = {
                "ambiguous": False,
                "task_id": None,
                "task_type": None,
                "task_status": None,
                "task_finished_at": None,
                "task_root_id": None,
                "task_chain_state": "none",
                "category": "unknown",
                "recovery_condition": "insufficient-evidence",
            }
            continue
        task_rows.sort(key=lambda item: item["id"], reverse=True)
        latest = task_rows[0]
        roots = {
            int(row["root_task_id"])
            for row in task_rows
            if row.get("root_task_id") is not None and int(row["root_task_id"]) > 0
        }
        rows_by_id = {row["id"]: row for row in task_rows}
        parent_ids = links.get(latest["id"], set())
        if latest["type"] == "SCRAPE" and latest.get("root_task_id") == latest["id"]:
            linked = True
        else:
            linked = any(
                parent in rows_by_id or parent == latest.get("root_task_id")
                for parent in parent_ids
            )
        ambiguous = len(roots) > 1 or not linked
        if latest["status"] not in {"DONE", "FAILED", "CANCELLED"}:
            chain_state = "processing"
        elif latest["type"] == "SCRAPE" and latest["status"] == "FAILED":
            text = latest["error"]
            chain_state = (
                "metadata_missing"
                if "未找到" in text and "元数据" in text
                else "failed_other"
            )
        elif latest["type"] == "ORGANIZE" and latest["status"] == "FAILED":
            chain_state = "organize_failed"
        elif latest["type"] == "ORGANIZE" and latest["status"] == "DONE":
            chain_state = "organize_done"
        elif latest["type"] == "SCRAPE" and latest["status"] == "DONE":
            chain_state = "scrape_done_only"
        else:
            chain_state = "unknown"
        if ambiguous:
            chain_state = "ambiguous"
        category = (
            chain_state
            if not ambiguous
            and chain_state
            in {"metadata_missing", "failed_other", "organize_failed", "processing"}
            else "unknown"
        )
        evidence[code] = {
            "ambiguous": ambiguous,
            "task_id": latest["id"],
            "task_type": latest["type"],
            "task_status": latest["status"],
            "task_finished_at": latest["finished_at"] or None,
            "task_root_id": latest.get("root_task_id"),
            "task_chain_state": chain_state,
            "category": category,
            "recovery_condition": _review_recovery_condition(category),
        }

    error: str | None = None
    if payload_truncated:
        error = "payload-truncated"
    elif truncated_rows:
        error = "truncated"
    elif links_truncated:
        error = "truncated"
    if error is not None:
        # A bounded query that ran out of rows/links/payload cannot prove a
        # unique task chain.  Degrade every affected code to ambiguous rather
        # than letting an older FAILED row look like the current terminal state.
        evidence = {
            code: {
                "ambiguous": True,
                "task_id": None,
                "task_type": None,
                "task_status": None,
                "task_finished_at": None,
                "task_root_id": None,
                "task_chain_state": "ambiguous",
                "category": "unknown",
                "recovery_condition": "insufficient-evidence",
            }
            for code in codes
        }
    return evidence, error


def review_snapshot(now: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bounded read-only summary of fixed Amane review directories.

    Only counts, media sizes, coarse categories, redacted task evidence and
    wait seconds cross the boundary. Names, paths, raw errors and arbitrary
    filesystem reads never do.  The entry/time budget covers every directory
    entry and the Amane query, not merely accepted videos.
    """
    started = time.monotonic()
    deadline = started + REVIEW_SCAN_SECONDS
    partial = False
    reasons: list[str] = []
    roots_present = 0
    entries: list[tuple[str, str, int, int]] = []
    visited_entries = 0
    for root, namespace in ((REVIEW_FAIL_ROOT, "0"), (REVIEW_NEEDS_REVIEW_ROOT, "1")):
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if root == REVIEW_FAIL_ROOT:
                partial = True
                reasons.append("missing-root")
            continue
        except OSError as exc:
            partial = True
            reasons.append("symlink" if exc.errno == errno.ELOOP else "unreadable-root")
            continue
        roots_present += 1
        try:
            with os.scandir(root_fd) as iterator:
                for entry in iterator:
                    if visited_entries >= REVIEW_MAX_ENTRIES:
                        partial = True
                        reasons.append("entry-budget")
                        break
                    visited_entries += 1
                    if time.monotonic() > deadline:
                        partial = True
                        reasons.append("time-budget")
                        break
                    try:
                        if entry.is_symlink():
                            partial = True
                            reasons.append("symlink")
                            continue
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        if len(entries) >= REVIEW_MAX_DIRS:
                            partial = True
                            reasons.append("truncated")
                            break
                        child_fd = os.open(
                            entry.name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=root_fd,
                        )
                    except OSError as exc:
                        partial = True
                        reasons.append(
                            "symlink" if exc.errno == errno.ELOOP else "unreadable-entry"
                        )
                        continue
                    try:
                        mtime = int(os.fstat(child_fd).st_mtime)
                    except OSError:
                        mtime = 0
                    entries.append((namespace, entry.name, child_fd, mtime))
        except OSError:
            partial = True
            reasons.append("unreadable-root")
        finally:
            os.close(root_fd)
    if roots_present == 0:
        return {
            "status": "unavailable",
            "as_of": now,
            "count": None,
            "shown": 0,
            "media_files": None,
            "logical_bytes": None,
            "logical_bytes_complete": False,
            "complete": False,
            "exclusive_bytes": None,
            "physical_status": "unknown",
            "categories": None,
            "oldest_wait_seconds": None,
            "items": [],
        }, {"status": "unavailable", "as_of": now, "age_seconds": 0, "reason": "missing-root"}

    codes = {_normalize_review_code(name) for _, name, _, _ in entries}
    categories_map, category_error = _review_task_evidence(codes, deadline)
    if category_error and category_error != "missing":
        partial = True
        reasons.append(category_error)
    items: list[dict[str, Any]] = []
    media_files = 0
    total_logical = 0
    total_for_scan = 0
    stop_scan = False
    for namespace, name, child_fd, mtime in entries:
        if stop_scan:
            os.close(child_fd)
            continue
        files = 0
        size = 0
        try:
            with os.scandir(child_fd) as iterator:
                for file_entry in iterator:
                    if visited_entries >= REVIEW_MAX_ENTRIES:
                        partial = True
                        reasons.append("entry-budget")
                        stop_scan = True
                        break
                    visited_entries += 1
                    if time.monotonic() > deadline:
                        partial = True
                        reasons.append("time-budget")
                        stop_scan = True
                        break
                    try:
                        if file_entry.is_symlink():
                            partial = True
                            reasons.append("symlink")
                            continue
                        if not file_entry.is_file(follow_symlinks=False):
                            continue
                        if Path(file_entry.name).suffix.lower() not in REVIEW_VIDEO_SUFFIXES:
                            continue
                        if media_files + files >= REVIEW_MAX_FILES:
                            partial = True
                            reasons.append("truncated")
                            stop_scan = True
                            break
                        file_fd = os.open(
                            file_entry.name,
                            os.O_RDONLY
                            | getattr(os, "O_NOFOLLOW", 0)
                            | getattr(os, "O_CLOEXEC", 0)
                            | getattr(os, "O_NONBLOCK", 0),
                            dir_fd=child_fd,
                        )
                        try:
                            info = os.fstat(file_fd)
                        finally:
                            os.close(file_fd)
                        if not stat.S_ISREG(info.st_mode):
                            continue
                    except OSError:
                        partial = True
                        reasons.append("unreadable-file")
                        continue
                    files += 1
                    size += max(0, int(info.st_size))
        except OSError:
            partial = True
            reasons.append("unreadable-directory")
            os.close(child_fd)
            continue
        os.close(child_fd)
        if files <= 0:
            continue
        media_files += files
        total_for_scan += 1
        total_logical += size
        meta = categories_map.get(_normalize_review_code(name)) if categories_map is not None else None
        evidence = "none"
        if isinstance(meta, dict):
            if meta.get("ambiguous"):
                evidence = "ambiguous"
            elif meta.get("task_id") is None:
                evidence = "none"
            elif meta.get("task_finished_at") and mtime and 0 <= mtime - int(meta["task_finished_at"]) <= 600:
                evidence = "task-chain"
            else:
                evidence = "code-only"
        category = "unknown"
        if evidence == "task-chain" and isinstance(meta, dict):
            candidate = str(meta.get("category") or "unknown")
            if candidate in REVIEW_CATEGORIES:
                category = candidate
        recovery_key = category
        if (
            evidence == "task-chain"
            and isinstance(meta, dict)
            and meta.get("task_chain_state") in {"organize_done", "scrape_done_only"}
        ):
            recovery_key = str(meta["task_chain_state"])
        recovery = _review_recovery_condition(recovery_key)
        task = meta if isinstance(meta, dict) else {}
        items.append(
            {
                "id": "r" + namespace + hashlib.sha256(name.encode("utf-8")).hexdigest()[:10],
                "category": category,
                "files": files,
                "logical_bytes": size,
                "wait_seconds": max(0, now - mtime) if mtime else None,
                "identity_verified": False,
                "task_id": task.get("task_id"),
                "task_type": task.get("task_type"),
                "task_status": task.get("task_status"),
                "task_finished_at": task.get("task_finished_at"),
                "task_root_id": task.get("task_root_id"),
                "task_chain_state": str(task.get("task_chain_state") or "none"),
                "task_evidence": evidence,
                "recovery_available": False,
                "recovery_condition": recovery,
                "extra_write_bytes": None,
                "source_retained": True,
                "cleanup_confirmed": False,
                "receipt_stage": "diagnosis",
            }
        )
    if categories_map is None and total_for_scan and not partial:
        partial = True
        reasons.append(category_error or "query-failed")
    all_items = sorted(
        items,
        key=lambda item: (item["wait_seconds"] is None, -(item["wait_seconds"] or 0), item["id"]),
    )
    counts = {key: 0 for key in sorted(REVIEW_CATEGORIES)}
    for item in all_items:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    wait_values = [item["wait_seconds"] for item in all_items if item["wait_seconds"] is not None]
    unique = all_items
    if len(unique) > REVIEW_ITEM_LIMIT:
        partial = True
        reasons.append("truncated")
        unique = unique[:REVIEW_ITEM_LIMIT]
    complete = not partial
    review = {
        "status": "partial" if partial else "fresh",
        "as_of": now,
        "count": total_for_scan,
        "shown": len(unique),
        "media_files": media_files,
        "logical_bytes": total_logical,
        "logical_bytes_complete": complete,
        "complete": complete,
        "exclusive_bytes": None,
        "physical_status": "unknown",
        "categories": None if categories_map is None else counts,
        "oldest_wait_seconds": max(wait_values) if wait_values else (0 if total_for_scan == 0 else None),
        "items": unique,
    }
    meta = {
        "status": review["status"],
        "as_of": now,
        "age_seconds": 0,
        "reason": reasons[0] if reasons else None,
    }
    return review, meta


def _sum_known(values: list[int | None]) -> int | None:
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def sample() -> dict[str, Any]:
    env, env_meta = read_env_source(ENV_PATH)
    base = env.get("QB_URL", "http://127.0.0.1:8080")
    client = QB(base, env.get("QB_USER", ""), env.get("QB_PASS", ""))
    client.login()
    info = client.get("/api/v2/torrents/info")
    if not isinstance(info, list):
        raise RuntimeError("qB torrents/info did not return a list")

    now = int(time.time())
    states = Counter(str(t.get("state") or "") for t in info)
    progress = [optional_float(t.get("progress")) for t in info]
    left = [optional_int(t.get("amount_left")) for t in info]
    downloaded_values = [optional_int(t.get("downloaded")) for t in info]
    size_values = [optional_int(t.get("size")) for t in info]
    availability = [optional_float(t.get("availability")) for t in info]
    completed = sum(1 for p in progress if p is not None and p >= 0.999999)
    near_complete = sum(
        1
        for p, n in zip(progress, left, strict=False)
        if p is not None and n is not None and p >= 0.999 and n > 0
    )
    zero_progress = sum(
        1
        for p, n in zip(progress, left, strict=False)
        if p is not None and n is not None and p <= 0 and n > 0
    )
    progress_unknown = sum(1 for p in progress if p is None)
    availability_zero = sum(1 for a in availability if a is not None and a <= 0)
    availability_unknown = sum(1 for a in availability if a is None)
    active_content = sum(1 for t in info if str(t.get("state") or "") in ACTIVE_CONTENT)
    active_meta = sum(1 for t in info if str(t.get("state") or "") in ACTIVE_META)
    paused = sum(1 for t in info if str(t.get("state") or "") in PAUSED)
    other = max(0, len(info) - active_content - active_meta - paused)
    added_24h = sum(1 for t in info if int_value(t.get("added_on")) >= now - 86400)
    completed_24h = sum(
        1
        for t in info
        if int_value(t.get("completion_on")) >= now - 86400
        and int_value(t.get("completion_on")) > 0
    )
    downloaded = _sum_known(downloaded_values)
    total_size = _sum_known(size_values)
    total_left = _sum_known(left)

    previous = read_json(STATE_PATH)
    prev_ts = optional_int(previous.get("ts")) or 0
    elapsed = now - prev_ts if prev_ts and now > prev_ts else None
    raw_speed_samples = previous.get("speed_samples")
    previous_speeds = raw_speed_samples if isinstance(raw_speed_samples, dict) else {}
    speeds: dict[str, int | None] = {}
    covered = 0
    total_delta = 0
    for torrent in info:
        hash_ = str(torrent.get("hash") or "")
        generation = optional_int(torrent.get("added_on"))
        downloaded_now = optional_int(torrent.get("downloaded"))
        old = previous_speeds.get(hash_)
        if (
            isinstance(old, dict)
            and generation is not None
            and downloaded_now is not None
            and elapsed is not None
            and optional_int(old.get("generation")) == generation
            and optional_int(old.get("downloaded")) is not None
        ):
            old_downloaded = optional_int(old.get("downloaded"))
            assert old_downloaded is not None
            delta = downloaded_now - old_downloaded
            if delta >= 0:
                covered += 1
                total_delta += delta
                speeds[hash_] = delta // elapsed if elapsed > 0 else None
            else:
                speeds[hash_] = None
        else:
            speeds[hash_] = None
    if not info:
        speed_bytes: int | None = 0
        speed_coverage: float | None = 1.0
        speed_elapsed: int | None = 0
        delta_downloaded: int | None = 0
    elif covered and elapsed is not None and elapsed > 0:
        speed_bytes = total_delta // elapsed
        speed_coverage = round(covered / len(info), 3)
        speed_elapsed = elapsed
        delta_downloaded = total_delta
    else:
        speed_bytes = None
        speed_coverage = round(covered / len(info), 3)
        speed_elapsed = None
        delta_downloaded = None
    prev_completed = optional_int(previous.get("completed"))
    delta_completed = (
        max(0, completed - prev_completed) if prev_completed is not None else None
    )
    top = sorted(
        info,
        key=lambda t: (
            optional_float(t.get("progress")) if optional_float(t.get("progress")) is not None else -1.0,
            -(optional_int(t.get("amount_left")) or 0),
        ),
        reverse=True,
    )[:8]
    top_rows = [
        {
            "hash": short_hash(t.get("hash")),
            "state": str(t.get("state") or ""),
            "progress": optional_float(t.get("progress")),
            "left": optional_int(t.get("amount_left")),
            "seeds": optional_int(t.get("num_complete")),
            "availability": optional_float(t.get("availability")),
        }
        for t in top
    ]
    guard, guard_meta = guard_summary(now)
    guard_state_raw, guard_state_meta = read_json_source(GUARD_STATE, now, max_age=900)
    guard_trusted = guard_meta.get("status") == "fresh" and guard_state_meta.get("status") == "fresh"
    reaper_raw, reaper_meta = read_json_source(REAPER_STATE, now, max_age=900)
    budget, budget_source = budget_from_state(reaper_raw, env, now, reaper_meta, env_meta)
    budget_trusted = budget_source.get("status") == "fresh"
    pipeline, pipeline_meta = pipeline_snapshot(now)
    review, review_meta = review_snapshot(now)
    sources = {
        "qb": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
        "guard": _source_combined(guard_meta, guard_state_meta),
        "reaper": reaper_meta,
        "env": env_meta,
        "pipeline": pipeline_meta,
        "events": event_source(now),
        "budget": budget_source,
        "review": review_meta,
    }
    handoffs = read_event_tail(HANDOFF_EVENTS)
    evictions = read_event_tail(EVICTION_LOG)
    capacity = capacity_snapshot(guard_state_raw, guard_trusted, now)
    queue = queue_snapshot(
        info,
        now,
        reaper_raw,
        budget,
        guard,
        speeds,
        guard_state=guard_state_raw,
        guard_trusted=guard_trusted,
        reaper_trusted=reaper_meta.get("status") == "fresh",
        budget_trusted=budget_trusted,
        evictions=evictions,
    )
    previous_seen = previous.get("seen") if isinstance(previous.get("seen"), dict) else {}
    cohort, cohort_summary = update_cohort(previous_seen, info, now)
    previous_ledger = previous.get("ledger") if isinstance(previous.get("ledger"), dict) else {}
    coverage_start = previous.get("ledger_coverage_start")
    baseline = previous.get("ledger_version") != LEDGER_VERSION
    if not isinstance(coverage_start, int) or coverage_start <= 0:
        coverage_start = now
    jobs = pipeline_origins()
    ledger, event_summary = update_event_ledger(
        previous_ledger, info, handoffs, jobs, evictions, now, baseline=baseline
    )
    event_summary["coverage_start"] = coverage_start
    row = {
        "ts": now,
        "iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "count": len(info),
        "states": dict(sorted(states.items())),
        "active_content": active_content,
        "active_meta": active_meta,
        "paused": paused,
        "other": other,
        "completed": completed,
        "near_complete": near_complete,
        "zero_progress": zero_progress,
        "progress_unknown": progress_unknown,
        "availability_zero": availability_zero,
        "availability_unknown": availability_unknown,
        "added_24h": added_24h,
        "completed_24h": completed_24h,
        "total_size": total_size,
        "left": total_left,
        "downloaded": downloaded,
        "delta_downloaded": delta_downloaded,
        "delta_completed": delta_completed,
        "elapsed_seconds": speed_elapsed,
        "speed_bytes": speed_bytes,
        "speed_coverage": speed_coverage,
        "guard": guard,
        "sources": sources,
        "budget": budget,
        "queue": queue,
        "review": review,
        "capacity": capacity,
        "cohort": cohort_summary,
        "event_ledger": event_summary,
        "pipeline": pipeline,
        "top": top_rows,
    }
    current_speed_samples: dict[str, dict[str, int]] = {}
    for torrent in info:
        if len(current_speed_samples) >= MAX_SPEED_SAMPLES:
            break
        hash_ = str(torrent.get("hash") or "")
        generation = optional_int(torrent.get("added_on"))
        downloaded_now = optional_int(torrent.get("downloaded"))
        if hash_ and generation is not None and downloaded_now is not None:
            current_speed_samples[hash_] = {
                "generation": generation,
                "downloaded": downloaded_now,
            }
    write_json(
        STATE_PATH,
        {
            "ts": now,
            "downloaded": downloaded,
            "completed": completed,
            "count": len(info),
            "speed_samples": current_speed_samples,
            "seen": cohort,
            "ledger": ledger,
            "ledger_coverage_start": coverage_start,
            "ledger_version": LEDGER_VERSION,
        },
    )
    return row


def main() -> int:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    rotate(OUT_PATH)
    row = sample()
    with OUT_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    write_runtime_summary(runtime_summary(row, read_env(ENV_PATH), int(row["ts"])))
    try:
        state = read_json(STATE_PATH)
        ledger = state.get("ledger") if isinstance(state, dict) else {}
        coverage_start = int_value(state.get("ledger_coverage_start")) if isinstance(state, dict) else 0
        pipeline_jobs, pipeline_collection = pipeline_origins_status()
        snapshot = build_lifecycle_snapshot(
            pipeline_jobs,
            ledger if isinstance(ledger, dict) else {},
            int(row["ts"]),
            coverage_start,
            collection=pipeline_collection,
        )
        write_lifecycle_snapshot(snapshot, LIFECYCLE_SNAPSHOT)
    except Exception as exc:  # keep the progress sampler alive; app will show stale/missing
        print(f"lifecycle snapshot failed: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
