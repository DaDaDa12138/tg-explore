#!/usr/bin/env python3
"""Stop qBittorrent torrents only after their files have left /incomplete.

The old version stopped a completed torrent while qBittorrent was still moving
it from temp_path (/incomplete) to save_path (/downloads).  qBittorrent 5.3 then
kept the move in a "moving" state, and a second completed torrent could fill the
disk with a partial copy.  This version deliberately leaves such torrents alone,
retries a stuck move after ten minutes, and alerts on qBittorrent's
"No space left on device" errors.

The script uses only the Python standard library so it can run as a tiny
systemd service on the host.
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = os.environ.get("QB_URL", "http://127.0.0.1:8080").rstrip("/")
USER = os.environ.get("QB_USER", "admin")
PASSWORD = os.environ["QB_PASS"]
INCOMPLETE_ROOT = os.environ.get("QB_INCOMPLETE_PATH", "/incomplete").rstrip("/")
DOWNLOAD_ROOT = os.environ.get("QB_DOWNLOAD_PATH", "/downloads").rstrip("/")
DISK_PATH = os.environ.get("QB_DISK_PATH", "/mnt/qb/download")
MOVE_TIMEOUT = float(os.environ.get("QB_MOVE_TIMEOUT", "600"))
RETRY_INTERVAL = float(os.environ.get("QB_MOVE_RETRY_INTERVAL", "600"))
ALERT_INTERVAL = float(os.environ.get("QB_ALERT_INTERVAL", "3600"))
STATE_PATH = os.environ.get(
    "QB_STOP_STATE", "/opt/qbittorrent/stop_finished_state.json"
)
LOG_PATH = os.environ.get(
    "QB_LOG_PATH",
    "/opt/qbittorrent/config/qBittorrent/logs/qbittorrent.log",
)
ALERT_LOG = os.environ.get("QB_ALERT_LOG", "/opt/qbittorrent/alerts.log")
ALERT_WEBHOOK = os.environ.get("QB_ALERT_WEBHOOK_URL", "").strip()

ACTIVE_SEEDING = {
    "uploading",
    "stalledUP",
    "queuedUP",
    "forcedUP",
    "checkingUP",
    "queuedForChecking",
}

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
alerted: dict[str, float] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def call(
    path: str,
    data: dict[str, str] | None = None,
    *,
    timeout: float = 15.0,
) -> bytes:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(
        BASE + path,
        data=body,
        method="POST" if data is not None else "GET",
    )
    with opener.open(request, timeout=timeout) as response:
        return response.read()


def login() -> None:
    jar.clear()
    call(
        "/api/v2/auth/login",
        {"username": USER, "password": PASSWORD},
        timeout=10.0,
    )


def read_state() -> dict:
    state = {
        "moving": {},
        "retry": {},
        "log_offset": None,
        "log_inode": None,
    }
    try:
        with open(STATE_PATH, encoding="utf-8") as handle:
            saved = json.load(handle)
        if isinstance(saved, dict):
            for key in ("moving", "retry"):
                if isinstance(saved.get(key), dict):
                    state[key] = saved[key]
            for key in ("log_offset", "log_inode"):
                if saved.get(key) is not None:
                    state[key] = saved[key]
    except (OSError, ValueError):
        pass
    return state


def write_state(state: dict) -> None:
    directory = os.path.dirname(STATE_PATH) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = STATE_PATH + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, STATE_PATH)


def alert(key: str, message: str) -> None:
    now = time.time()
    previous = alerted.get(key, 0.0)
    if now - previous < ALERT_INTERVAL:
        return
    alerted[key] = now
    line = f"{now_iso()} ALERT {message}"
    try:
        with open(ALERT_LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)
    try:
        subprocess.run(
            ["logger", "-t", "qbittorrent-stop", message],
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    if ALERT_WEBHOOK:
        body = json.dumps({"text": message}, ensure_ascii=False).encode()
        request = urllib.request.Request(
            ALERT_WEBHOOK,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read(1)
        except (OSError, urllib.error.URLError):
            pass


def scan_log_errors(state: dict) -> None:
    """Alert for new qBittorrent "No space left on device" messages."""
    try:
        stat = os.stat(LOG_PATH)
    except OSError:
        return
    offset = state.get("log_offset")
    inode = state.get("log_inode")
    if offset is None or inode != stat.st_ino or int(offset) > stat.st_size:
        # Do not alert for historical errors on the first run after deployment.
        state["log_offset"] = stat.st_size
        state["log_inode"] = stat.st_ino
        return
    try:
        with open(LOG_PATH, "rb") as handle:
            handle.seek(int(offset))
            chunk = handle.read()
            state["log_offset"] = handle.tell()
    except OSError:
        return
    state["log_inode"] = stat.st_ino
    for raw in chunk.splitlines():
        text = raw.decode("utf-8", "replace").strip()
        if "No space left on device" not in text:
            continue
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
        alert(
            "no-space:" + digest,
            "qBittorrent 磁盘空间不足: " + text[:500],
        )


def is_in_incomplete(item: dict) -> bool:
    content_path = str(item.get("content_path") or "").rstrip("/")
    return content_path == INCOMPLETE_ROOT or content_path.startswith(
        INCOMPLETE_ROOT + "/"
    )


def move_target(item: dict) -> str:
    save_path = str(item.get("save_path") or "").rstrip("/")
    if not save_path or save_path == INCOMPLETE_ROOT:
        return DOWNLOAD_ROOT
    return save_path


def retry_move(item: dict, state: dict) -> bool:
    torrent_hash = str(item.get("hash") or "")
    if not torrent_hash:
        return False
    target = move_target(item)
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    free = shutil.disk_usage(DISK_PATH).free
    reserve = int(os.environ.get("QB_RETRY_MIN_FREE_BYTES", str(1024**3)))
    if size and size > max(0, free - reserve):
        state["retry"][torrent_hash] = time.time()
        alert(
            "move-blocked:" + torrent_hash,
            "qBittorrent 暂不重试移动: {} 需要 {} B，可用 {} B".format(
                torrent_hash[:12], size, free
            ),
        )
        return False
    call(
        "/api/v2/torrents/setLocation",
        {"hashes": torrent_hash, "location": target},
    )
    state["retry"][torrent_hash] = time.time()
    print(
        "retry move: {} -> {}".format(torrent_hash[:12], target),
        flush=True,
    )
    alert(
        "move-retry:" + torrent_hash,
        "qBittorrent 移动重试: {} -> {}".format(torrent_hash[:12], target),
    )
    return True


def stop_finished(state: dict) -> int:
    payload = json.loads(call("/api/v2/torrents/info") or b"[]")
    torrents = payload if isinstance(payload, list) else []
    now = time.time()
    moving = state.setdefault("moving", {})
    retries = state.setdefault("retry", {})
    to_stop: list[str] = []

    for item in torrents:
        if not isinstance(item, dict):
            continue
        torrent_hash = str(item.get("hash") or "")
        if not torrent_hash:
            continue
        if float(item.get("progress") or 0) < 0.999999:
            continue

        state_name = str(item.get("state") or "")
        in_incomplete = is_in_incomplete(item)
        if state_name == "moving" or in_incomplete:
            # Do not stop while qBittorrent is moving the file, and do not
            # stop a completed torrent whose content still lives in temp_path.
            first_seen = moving.setdefault(torrent_hash, now)
            try:
                elapsed = now - float(first_seen)
            except (TypeError, ValueError):
                elapsed = 0.0
                moving[torrent_hash] = now

            last_retry = float(retries.get(torrent_hash, 0.0) or 0.0)
            if elapsed >= MOVE_TIMEOUT and now - last_retry >= RETRY_INTERVAL:
                try:
                    retry_move(item, state)
                except Exception as exc:
                    print(
                        "retry move failed for {}: {}".format(
                            torrent_hash[:12], exc
                        ),
                        file=sys.stderr,
                        flush=True,
                    )

            if elapsed >= MOVE_TIMEOUT:
                alert(
                    "move-timeout:" + torrent_hash,
                    "qBittorrent 移动超过 {:.0f} 分钟: {} ({})".format(
                        MOVE_TIMEOUT / 60.0,
                        torrent_hash[:12],
                        item.get("content_path") or "unknown",
                    ),
                )
            continue

        moving.pop(torrent_hash, None)
        retries.pop(torrent_hash, None)
        if state_name in ACTIVE_SEEDING:
            to_stop.append(torrent_hash)

    if to_stop:
        call("/api/v2/torrents/stop", {"hashes": "|".join(to_stop)})
        print(
            "stopped finished torrent(s): " + ", ".join(to_stop),
            flush=True,
        )
    return len(to_stop)


def main() -> None:
    once = "--once" in sys.argv[1:]
    logged_in = False
    state = read_state()
    while True:
        try:
            if not logged_in:
                login()
                logged_in = True
            scan_log_errors(state)
            stop_finished(state)
            write_state(state)
        except Exception as exc:  # keep the service alive across qB restarts
            logged_in = False
            print(f"qBittorrent stop poller: {exc}", file=sys.stderr, flush=True)
        if once:
            return
        time.sleep(2.0)


if __name__ == "__main__":
    main()
