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
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

ENV_PATH = Path(os.environ.get("QB_MONITOR_ENV", "/opt/qbittorrent/reaper.env"))
OUT_PATH = Path(os.environ.get("QB_MONITOR_OUT", "/opt/qbittorrent/monitor/qb-progress.jsonl"))
STATE_PATH = Path(os.environ.get("QB_MONITOR_STATE", "/opt/qbittorrent/monitor/qb-progress.state.json"))
GUARD_STATUS = Path(os.environ.get("QB_MONITOR_GUARD", "/run/media-capacity/status.json"))
MAX_LINES = int(os.environ.get("QB_MONITOR_MAX_LINES", "20000"))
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
        "top": top_rows,
    }
    write_json(
        STATE_PATH,
        {
            "ts": now,
            "downloaded": downloaded,
            "completed": completed,
            "count": len(info),
        },
    )
    return row


def main() -> int:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    rotate(OUT_PATH)
    row = sample()
    with OUT_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
