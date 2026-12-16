#!/usr/bin/env python3
"""Read-only qBittorrent progress sampler for the media pipeline.

Writes one bounded JSON line per run to a local JSONL file.  It never changes
qBittorrent state and never logs credentials, torrent names, magnets or paths.
The sampler is intentionally independent of the guard and reaper so a stuck
admission loop still leaves a trail of what the queue looked like.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import sqlite3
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


def event_time(value: Any, fallback: int) -> int:
    """Normalise Reaper ISO timestamps and monitor epoch timestamps."""
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            stamp = int(parsed.timestamp())
            # Epoch zero/negative is a placeholder, not a real event time.
            return stamp if stamp > 0 else fallback
        except ValueError:
            pass
    return fallback


def read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def guard_summary() -> dict[str, Any]:
    raw = read_json(GUARD_STATUS)
    qb = raw.get("qb") if isinstance(raw.get("qb"), dict) else {}
    return {
        "free": int_value(raw.get("free")),
        "room": int_value(qb.get("room")),
        "reserve": int_value(raw.get("reserve_bytes")),
        "staged": int_value(raw.get("staged")),
        "torrents": int_value(qb.get("torrents")),
        "active": int_value(qb.get("active")),
        "paused": int_value(qb.get("paused_hashes")),
        "blocked": int_value(qb.get("blocked_hashes")),
        "cold_due": int_value(qb.get("cold_due")),
        "admit": int_value(qb.get("admit")),
        "need": int_value(qb.get("need")),
        "pressure": bool(raw.get("pressure")),
        "emergency": bool(raw.get("emergency")),
    }


def reaper_budget(env: dict[str, str], now: int) -> dict[str, Any]:
    """Read the private Reaper ledger and expose only aggregate budget numbers."""
    raw = read_json(REAPER_STATE)
    events = raw.get("budget_events") if isinstance(raw.get("budget_events"), list) else []
    recent = [
        item
        for item in events
        if isinstance(item, dict)
        and int_value(item.get("ts")) >= now - 86400
        and int_value(item.get("ts")) > 0
    ]
    used_bytes = sum(max(0, int_value(item.get("bytes"))) for item in recent)
    pending = raw.get("pending_evictions") if isinstance(raw.get("pending_evictions"), dict) else {}
    pending_bytes = sum(
        max(0, int_value(item.get("bytes")))
        for item in pending.values()
        if isinstance(item, dict)
        and item.get("status") not in {"CONFIRMED", "CANCELLED", "CANCELLED_PRE_REQUEST"}
    )
    max_day = max(1, int(env.get("QB_REAPER_FAST_MAX_DELETIONS_PER_DAY", "24") or 24))
    max_bytes = max(
        1,
        int(env.get("QB_REAPER_FAST_MAX_BYTES_PER_DAY", str(10 * 1024**3)) or 10 * 1024**3),
    )
    enabled = env.get("QB_REAPER_FAST_TURNOVER", "1") != "0"
    blocked = enabled and (len(recent) >= max_day or used_bytes + pending_bytes >= max_bytes)
    reason = None
    if blocked:
        reason = "daily-count" if len(recent) >= max_day else "daily-bytes"
    return {
        "enabled": enabled,
        "max_day": max_day,
        "used_count": len(recent),
        "max_bytes": max_bytes,
        "used_bytes": used_bytes,
        "pending_bytes": pending_bytes,
        "blocked": blocked,
        "reason": reason,
    }


def runtime_summary(row: dict[str, Any], env: dict[str, str], now: int) -> dict[str, Any]:
    """Safe aggregate snapshot for the authenticated dashboard card.

    No torrent names, hashes, magnets, paths or raw errors cross this boundary.
    """
    states = row.get("states") if isinstance(row.get("states"), dict) else {}
    guard = row.get("guard") if isinstance(row.get("guard"), dict) else {}
    pipeline = row.get("pipeline") if isinstance(row.get("pipeline"), dict) else {}
    ledger = row.get("event_ledger") if isinstance(row.get("event_ledger"), dict) else {}
    window = ledger.get("24h") if isinstance(ledger.get("24h"), dict) else {}
    return {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "generated_at": int(now),
        "source": "qb-progress-monitor",
        "qb": {
            "count": int_value(row.get("count")),
            "active_content": int_value(row.get("active_content")),
            "stalled": int_value(states.get("stalledDL")),
            "active_meta": int_value(row.get("active_meta")),
            "waiting": int_value(row.get("paused")),
            "zero_progress": int_value(row.get("zero_progress")),
            "availability_zero": int_value(row.get("availability_zero")),
            "downloaded_bytes": int_value(row.get("downloaded")),
            "delta_downloaded_bytes": int_value(row.get("delta_downloaded")),
            "speed_bytes": int_value(row.get("delta_downloaded"))
            // max(1, int_value(row.get("elapsed_seconds")))
            if int_value(row.get("elapsed_seconds")) > 0
            else None,
            "total_size_bytes": int_value(row.get("total_size")),
        },
        "guard": {
            "free_bytes": int_value(guard.get("free")),
            "room_bytes": int_value(guard.get("room")),
            "reserve_bytes": int_value(guard.get("reserve")),
            "staged_bytes": int_value(guard.get("staged")),
            "active": int_value(guard.get("active")),
            "waiting": int_value(guard.get("paused")),
            "blocked": int_value(guard.get("blocked")),
            "torrents": int_value(guard.get("torrents")),
        },
        "budget": reaper_budget(env, now),
        "pipeline": {
            "jobs_24h": int_value(pipeline.get("jobs_24h")),
            "sent_24h": int_value(pipeline.get("sent_24h")),
            "failed_24h": int_value(pipeline.get("failed_24h")),
        },
        "event_ledger": {
            "handoff_committed_24h": int_value(window.get("handoff_committed")),
            "coverage_start": int_value(ledger.get("coverage_start")),
        },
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


def pipeline_origins(limit: int = 5000) -> list[dict[str, Any]]:
    """Recent qB-origin jobs, read-only and bounded.

    This is the durable job side of the event chain: origin options are the
    producer's full hash/generation, never a short-hash guess.  A missing DB or
    old schema yields an empty list (unknown), not a zero completion claim.
    """
    if not PIPELINE_DB.exists():
        return []
    try:
        uri = f"file:{PIPELINE_DB}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as con:
            con.execute("PRAGMA query_only=ON")
            rows = con.execute(
                """
                SELECT j.id, j.status, j.manifest_state, j.created_at, j.options_json,
                       COUNT(f.id),
                       COALESCE(SUM(CASE WHEN f.source_deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0)
                FROM library_jobs j
                LEFT JOIN library_files f ON f.job_id = j.id
                WHERE julianday(j.created_at) >= julianday('now', '-7 day')
                GROUP BY j.id
                ORDER BY j.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    except sqlite3.Error:
        return []
    result: list[dict[str, Any]] = []
    for job_id, status, manifest, created_at, options_raw, files, deleted in rows:
        try:
            options = json.loads(options_raw or "{}")
        except (TypeError, ValueError):
            continue
        origin = options.get("origin") if isinstance(options, dict) else None
        if not isinstance(origin, dict):
            continue
        hash_ = str(origin.get("torrent_hash") or "")
        added_on = int_value(origin.get("added_on"))
        if len(hash_) < 16 or not added_on:
            continue
        result.append(
            {
                "job_id": int(job_id or 0),
                "torrent_hash": hash_,
                "added_on": added_on,
                "completed_at": int_value(origin.get("completed_at")),
                "status": str(status or ""),
                "manifest_state": str(manifest or ""),
                "created_at": str(created_at or ""),
                "files": int(files or 0),
                "files_deleted": int(deleted or 0),
            }
        )
    return result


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
        record = ledger.get(str(hash_ or ""))
        if record is None:
            return None
        if int_value(added_on) and int_value(added_on) != int_value(record.get("generation")):
            return None
        return record

    for event in handoffs:
        event_at = event_time(event.get("ts"), now)
        record = match(event.get("hash"), event.get("added_on"))
        if record is None and event_at >= now - COHORT_SECONDS:
            hash_ = str(event.get("hash") or "")
            if hash_:
                record = {
                    "generation": int_value(event.get("added_on")),
                    "first_seen": event_at,
                    "last_seen": event_at,
                    "size": int_value(event.get("size")),
                    "state": "handoff_committed",
                    "stages": {"accepted": event_at},
                }
                ledger[hash_] = record
        if record is None:
            continue
        stages = record.setdefault("stages", {})
        stages.setdefault("completed", event_at)
        stages.setdefault("handoff_committed", event_at)

    for job in jobs:
        job_at = event_time(job.get("created_at"), now)
        record = match(job.get("torrent_hash"), job.get("added_on"))
        if record is None and job_at >= now - COHORT_SECONDS:
            hash_ = str(job.get("torrent_hash") or "")
            if hash_:
                record = {
                    "generation": int_value(job.get("added_on")),
                    "first_seen": job_at,
                    "last_seen": job_at,
                    "size": 0,
                    "state": "job_created",
                    "stages": {"accepted": job_at},
                }
                ledger[hash_] = record
        if record is None:
            continue
        stages = record.setdefault("stages", {})
        if int_value(job.get("completed_at")) > 0:
            stages.setdefault("completed", event_time(job.get("completed_at"), job_at))
        stages.setdefault("job_created", job_at)
        if job.get("status") == "done" and job.get("manifest_state") == "sent":
            stages.setdefault("manifest_sent", job_at)
        if job.get("files", 0) > 0 and job.get("files_deleted") == job.get("files"):
            stages.setdefault("source_cleanup", now)

    for event in evictions:
        record = match(event.get("hash"), event.get("added_on"))
        if record is None:
            continue
        stages = record.setdefault("stages", {})
        reason = str(event.get("reason") or "")
        if str(event.get("status") or "").upper() == "CONFIRMED" and reason in REAL_EVICTION_REASONS:
            stages.setdefault("failed_evicted", event_time(event.get("ts"), now))
        else:
            stages.setdefault("invalid_eviction", event_time(event.get("ts"), now))

    for hash_, record in list(ledger.items()):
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
        rows = [
            record
            for record in kept.values()
            if int_value(record.get("first_seen")) >= start
        ]
        stages = [record.get("stages") or {} for record in rows]
        count = lambda key: sum(1 for stage in stages if stage.get(key))
        active = sum(
            1
            for record, stage in zip(rows, stages, strict=False)
            if record.get("state") in ACTIVE_CONTENT | ACTIVE_META
            and not any(stage.get(k) for k in ("manifest_sent", "failed_evicted", "invalid_eviction", "unknown_removed"))
        )
        waiting = sum(
            1
            for record, stage in zip(rows, stages, strict=False)
            if record.get("state") in PAUSED
            and not any(stage.get(k) for k in ("manifest_sent", "failed_evicted", "invalid_eviction", "unknown_removed"))
        )
        accepted = count("accepted")
        sent = count("manifest_sent")
        return {
            "accepted": accepted,
            "baseline_observed": count("baseline_observed"),
            "observed": len(rows),
            "completed": count("completed"),
            "first_effective_probe": count("first_effective_probe"),
            "handoff_committed": count("handoff_committed"),
            "job_created": count("job_created"),
            "manifest_sent": sent,
            "source_cleanup": count("source_cleanup"),
            "failed_evicted": count("failed_evicted"),
            "invalid_eviction": count("invalid_eviction"),
            "unknown_removed": count("unknown_removed"),
            "active": active,
            "waiting": waiting,
            "completion_rate": round(sent / accepted, 4) if accepted else 0.0,
        }

    return kept, {"24h": window(86400), "72h": window(3 * 86400)}


def pipeline_summary() -> dict[str, Any] | None:
    """Read-only library job counts for the last 24h.

    qB removes a torrent as soon as handoff moves it, so the qB-only cohort
    cannot see most completions.  These counts are the stable completion
    ledger: a job is complete only when it is done and its manifest was sent.
    """
    if not PIPELINE_DB.exists():
        return None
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
        return None
    if not row:
        return None
    return {
        "jobs_24h": int(row[0] or 0),
        "sent_24h": int(row[1] or 0),
        "failed_24h": int(row[2] or 0),
    }


def sample() -> dict[str, Any]:
    env = read_env(ENV_PATH)
    base = env.get("QB_URL", "http://127.0.0.1:8080")
    client = QB(base, env.get("QB_USER", ""), env.get("QB_PASS", ""))
    client.login()
    info = client.get("/api/v2/torrents/info")
    if not isinstance(info, list):
        raise RuntimeError("qB torrents/info did not return a list")

    now = int(time.time())
    states = Counter(str(t.get("state") or "") for t in info)
    progress = [float(t.get("progress") or 0.0) for t in info]
    left = [int_value(t.get("amount_left")) for t in info]
    completed = sum(1 for p in progress if p >= 0.999999)
    near_complete = sum(1 for p, n in zip(progress, left, strict=False) if p >= 0.999 and n > 0)
    zero_progress = sum(1 for p, n in zip(progress, left, strict=False) if p <= 0 and n > 0)
    availability_zero = sum(1 for t in info if float(t.get("availability") or 0.0) <= 0)
    active_content = sum(1 for t in info if str(t.get("state") or "") in ACTIVE_CONTENT)
    active_meta = sum(1 for t in info if str(t.get("state") or "") in ACTIVE_META)
    paused = sum(1 for t in info if str(t.get("state") or "") in PAUSED)
    added_24h = sum(1 for t in info if int_value(t.get("added_on")) >= now - 86400)
    completed_24h = sum(
        1
        for t in info
        if int_value(t.get("completion_on")) >= now - 86400
        and int_value(t.get("completion_on")) > 0
    )
    downloaded = sum(int_value(t.get("downloaded")) for t in info)
    previous = read_json(STATE_PATH)
    prev_downloaded = int_value(previous.get("downloaded"))
    prev_completed = int_value(previous.get("completed"))
    prev_ts = int_value(previous.get("ts"))
    elapsed = max(1, now - prev_ts) if prev_ts else 0
    delta_downloaded = max(0, downloaded - prev_downloaded) if prev_ts else 0
    delta_completed = max(0, completed - prev_completed) if prev_ts else 0
    top = sorted(
        info,
        key=lambda t: (float(t.get("progress") or 0.0), -int_value(t.get("amount_left"))),
        reverse=True,
    )[:8]
    top_rows = [
        {
            "hash": short_hash(t.get("hash")),
            "state": str(t.get("state") or ""),
            "progress": round(float(t.get("progress") or 0.0), 6),
            "left": int_value(t.get("amount_left")),
            "seeds": int_value(t.get("num_complete")),
            "availability": round(float(t.get("availability") or 0.0), 4),
        }
        for t in top
    ]
    guard = guard_summary()
    previous_seen = previous.get("seen") if isinstance(previous.get("seen"), dict) else {}
    cohort, cohort_summary = update_cohort(previous_seen, info, now)
    previous_ledger = previous.get("ledger") if isinstance(previous.get("ledger"), dict) else {}
    coverage_start = previous.get("ledger_coverage_start")
    baseline = previous.get("ledger_version") != LEDGER_VERSION
    if not isinstance(coverage_start, int) or coverage_start <= 0:
        coverage_start = now
    handoffs = read_event_tail(HANDOFF_EVENTS)
    evictions = read_event_tail(EVICTION_LOG)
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
        "completed": completed,
        "near_complete": near_complete,
        "zero_progress": zero_progress,
        "availability_zero": availability_zero,
        "added_24h": added_24h,
        "completed_24h": completed_24h,
        "total_size": sum(int_value(t.get("size")) for t in info),
        "left": sum(left),
        "downloaded": downloaded,
        "delta_downloaded": delta_downloaded,
        "delta_completed": delta_completed,
        "elapsed_seconds": elapsed,
        "guard": guard,
        "cohort": cohort_summary,
        "event_ledger": event_summary,
        "pipeline": pipeline_summary(),
        "top": top_rows,
    }
    write_json(
        STATE_PATH,
        {
            "ts": now,
            "downloaded": downloaded,
            "completed": completed,
            "count": len(info),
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
