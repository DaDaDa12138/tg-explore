#!/usr/bin/env python3
"""Read-only production evidence collector for tg-copy (iteration 071).

Collects a bounded JSON snapshot of the running deployment:

* health endpoint, container identity/OCI labels/health, project images
* SQLite counts using the real tables (library_jobs, backfill_jobs)
* cache telemetry: app-owned data/runtime/telemetry first, legacy path labeled
* filesystem/memory, storage state, systemd timer, app/container log error counts
* bounded inventory of script backups, compose backups, legacy DB fragments and
  rotated container log files

The collector never writes to the data directory, the database or Docker state:
SQLite is opened with mode=ro, JSON/stat reads only, Docker/Systemd are queried
read-only. Missing tables/files are reported as explicit errors, never as zero.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "tgcopy-readonly-evidence-1"
CACHE_FRESH_SECONDS = 120

COUNT_TABLES = {
    "accounts": "accounts",
    "sources": "sources",
    "folders": "folders",
    "folder_sources": "folder_sources",
    "routes": "routes",
    "deliveries": "deliveries",
    "library_jobs": "library_jobs",
    "backfill_jobs": "backfill_jobs",
    "library_files": "library_files",
    "library_file_versions": "library_file_versions",
    "library_parts": "library_parts",
}

CACHE_KEYS = (
    "schema",
    "generated_at",
    "published_at",
    "mode",
    "bytes",
    "max_bytes",
    "soft_bytes",
    "high_watermark_bytes",
    "low_watermark_bytes",
    "ttl_seconds",
    "chunks",
    "temp_chunks",
    "temp_bytes",
    "evictions",
    "evictions_bytes",
    "bypasses",
    "bypass_reasons",
    "active_leases",
    "pinned_bytes",
    "hits",
    "misses",
    "skip_reason",
    "last_action",
    "last_action_at",
    "last_action_bytes",
    "pid",
)

PUBLISH_KEYS = (
    "ok",
    "generation",
    "last_success_at",
    "last_attempt_at",
    "failures",
    "last_error_at",
    "last_error_code",
)

OCI_LABELS = (
    "org.opencontainers.image.version",
    "org.opencontainers.image.revision",
    "io.tgcopy.source-dirty",
    "org.opencontainers.image.title",
    "org.opencontainers.image.created",
    "com.docker.compose.project",
    "com.docker.compose.service",
)

TIMER_PROPS = ("ActiveState", "SubState", "UnitFileState", "LastTriggerUSec", "NextElapseUSecRealtime", "Result")
SERVICE_PROPS = ("Result", "ExecMainStatus", "ExecMainStartTimestamp")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def age_seconds(value, now: datetime):
    parsed = parse_iso(value)
    if parsed is None:
        return None
    return round((now - parsed).total_seconds(), 1)


def run(argv, timeout: int = 20) -> dict:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": type(exc).__name__}
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        return {"returncode": proc.returncode, "error": message[:300]}
    return {"output": proc.stdout}


def stat_info(path: Path, now: datetime) -> dict:
    try:
        st = path.stat()
    except OSError:
        return {"exists": False}
    return {
        "exists": True,
        "mode": oct(st.st_mode & 0o777),
        "uid": st.st_uid,
        "gid": st.st_gid,
        "bytes": st.st_size,
        "mtime": iso(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)),
        "mtime_age_seconds": round(now.timestamp() - st.st_mtime, 1),
    }


def _scalar(conn: sqlite3.Connection, sql: str):
    try:
        row = conn.execute(sql).fetchone()
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    return None if row is None else row[0]


def _group_counts(conn: sqlite3.Connection, table: str) -> dict:
    try:
        rows = conn.execute(f"SELECT status, COUNT(*) FROM {table} GROUP BY status ORDER BY 2 DESC").fetchall()
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    return {str(row[0]): int(row[1]) for row in rows}


def collect_db(db_path: Path, now: datetime) -> dict:
    out = {
        "path": str(db_path),
        "exists": db_path.is_file(),
        "bytes": None,
        "wal_bytes": None,
    }
    wal = db_path.with_name(db_path.name + "-wal")
    if out["exists"]:
        try:
            out["bytes"] = db_path.stat().st_size
            out["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
        except OSError as exc:
            out["stat_error"] = str(exc)
    if not out["exists"]:
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:
        out["error"] = str(exc)
        return out
    try:
        out["schema_revision"] = _scalar(conn, "SELECT version_num FROM alembic_version")
        out["counts"] = {
            name: _scalar(conn, f"SELECT COUNT(*) FROM {table}") for name, table in COUNT_TABLES.items()
        }
        out["sources_enabled"] = _scalar(conn, "SELECT COUNT(*) FROM sources WHERE enabled = 1")
        out["sources_with_error"] = _scalar(
            conn, "SELECT COUNT(*) FROM sources WHERE last_error IS NOT NULL AND last_error != ''"
        )
        out["deliveries_by_status"] = _group_counts(conn, "deliveries")
        out["library_jobs_by_status"] = _group_counts(conn, "library_jobs")
        out["backfill_jobs_by_status"] = _group_counts(conn, "backfill_jobs")
    finally:
        conn.close()
    return out


def read_cache_file(path: Path, now: datetime) -> dict:
    info = stat_info(path, now)
    if not info["exists"]:
        return info
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return info
    if not isinstance(data, dict):
        info["error"] = "not_a_json_object"
        return info
    payload = {key: data[key] for key in CACHE_KEYS if key in data}
    publish = data.get("publish")
    if isinstance(publish, dict):
        payload["publish"] = {key: publish[key] for key in PUBLISH_KEYS if key in publish}
    info["json"] = payload
    info["generated_age_seconds"] = age_seconds(data.get("generated_at"), now)
    return info


def collect_cache(data_dir: Path, now: datetime) -> dict:
    runtime = data_dir / "runtime"
    telemetry = runtime / "telemetry" / "library-cache-status.json"
    legacy = runtime / "library-cache-status.json"
    tele = read_cache_file(telemetry, now)
    leg = read_cache_file(legacy, now)
    tele_json = tele.get("json", {}) if isinstance(tele.get("json"), dict) else {}
    publish = tele_json.get("publish") if isinstance(tele_json.get("publish"), dict) else {}
    generated_age = tele.get("generated_age_seconds")
    fresh = (
        bool(tele.get("exists"))
        and isinstance(generated_age, (int, float))
        and generated_age <= CACHE_FRESH_SECONDS
    )
    return {
        "fresh_threshold_seconds": CACHE_FRESH_SECONDS,
        "preferred_source": "app_telemetry" if tele.get("exists") else "legacy",
        "telemetry": tele,
        "legacy": {**leg, "label": "legacy_read_only"},
        "telemetry_fresh": fresh,
        "telemetry_publish_ok": publish.get("ok") is True,
        "telemetry_generation": publish.get("generation"),
        "telemetry_failures": publish.get("failures"),
        "telemetry_last_error_code": publish.get("last_error_code"),
        "runtime_dir": stat_info(runtime, now),
        "telemetry_dir": stat_info(runtime / "telemetry", now),
    }


def collect_health(url: str, timeout: float = 4.0) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = body[:200]
            return {"url": url, "status": resp.status, "body": parsed}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"url": url, "error": f"{type(exc).__name__}: {exc}"[:200]}


def collect_docker(container: str, repo_filter: str, now: datetime) -> dict:
    out: dict = {"container": container}
    inspected = run(["docker", "inspect", container], timeout=20)
    if "error" in inspected:
        out["inspect_error"] = inspected["error"]
        out["found"] = False
    else:
        try:
            raw = json.loads(inspected["output"])
            doc = raw[0] if isinstance(raw, list) and raw else {}
        except (ValueError, IndexError) as exc:
            doc = {}
            out["inspect_error"] = f"parse: {exc}"
        if doc:
            state = doc.get("State") or {}
            config = doc.get("Config") or {}
            labels = config.get("Labels") or {}
            health = state.get("Health") if isinstance(state.get("Health"), dict) else {}
            out.update(
                {
                    "found": True,
                    "name": doc.get("Name"),
                    "image_id": doc.get("Image"),
                    "image_ref": config.get("Image"),
                    "created": doc.get("Created"),
                    "status": state.get("Status"),
                    "running": state.get("Running"),
                    "started_at": state.get("StartedAt"),
                    "restart_count": doc.get("RestartCount"),
                    "health": health.get("Status"),
                    "health_log_tail": (health.get("Log") or [])[-1:] or [],
                    "labels": {key: labels.get(key) for key in OCI_LABELS if key in labels},
                    "log_path": doc.get("LogPath"),
                }
            )
    images = run(
        ["docker", "images", "--filter", f"reference={repo_filter}", "--format", "{{json .}}"], timeout=20
    )
    if "error" in images:
        out["images_error"] = images["error"]
    else:
        rows = []
        for line in images["output"].splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            rows.append(
                {
                    "repository": row.get("Repository"),
                    "tag": row.get("Tag"),
                    "id": row.get("ID"),
                    "size": row.get("Size"),
                    "created_at": row.get("CreatedAt"),
                }
            )
        out["project_images"] = rows
    return out


def collect_meminfo() -> dict:
    info: dict = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree", "Cached"):
                try:
                    info[key] = int(rest.strip().split()[0]) * 1024
                except (ValueError, IndexError):
                    continue
    except OSError as exc:
        info["error"] = str(exc)
    return info


def collect_df(path: Path) -> dict:
    try:
        st = os.statvfs(path)
    except OSError as exc:
        return {"path": str(path), "error": str(exc)}
    total = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used = total - st.f_bfree * st.f_frsize
    inodes_total = st.f_files
    inodes_used = st.f_files - st.f_ffree
    return {
        "path": str(path),
        "total_bytes": total,
        "used_bytes": used,
        "avail_bytes": avail,
        "used_percent": round(used / total * 100, 1) if total else None,
        "inodes_total": inodes_total,
        "inodes_used": inodes_used,
        "inodes_percent": round(inodes_used / inodes_total * 100, 1) if inodes_total else None,
    }


def _parse_systemctl(output: str) -> dict:
    props = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value
    return props


def collect_systemd(timer: str, service: str) -> dict:
    out: dict = {}
    timer_run = run(["systemctl", "show", timer, "-p", ",".join(TIMER_PROPS)], timeout=10)
    if "error" in timer_run:
        out["timer_error"] = timer_run["error"]
    else:
        out["timer"] = _parse_systemctl(timer_run["output"])
    service_run = run(["systemctl", "show", service, "-p", ",".join(SERVICE_PROPS)], timeout=10)
    if "error" in service_run:
        out["service_error"] = service_run["error"]
    else:
        out["service"] = _parse_systemctl(service_run["output"])
    return out


def collect_app_logs(data_dir: Path, now: datetime, hours: int = 24) -> dict:
    cutoff = now.timestamp() - hours * 3600
    files = sorted((data_dir / "logs").glob("tgcopy.log*"))
    scanned = []
    error_lines = 0
    traceback_lines = 0
    for path in files:
        try:
            st = path.stat()
        except OSError:
            continue
        if not path.is_file() or st.st_mtime < cutoff:
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if "ERROR" in line:
                        error_lines += 1
                    if "Traceback" in line:
                        traceback_lines += 1
        except OSError:
            continue
        scanned.append({"name": path.name, "bytes": st.st_size, "mtime": iso(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc))})
    return {
        "window_hours": hours,
        "files": scanned,
        "error_lines": error_lines,
        "traceback_lines": traceback_lines,
    }


def collect_container_logs(log_path: str | None, container: str, tail: int = 20000) -> dict:
    out: dict = {"tail_limit": tail}
    if log_path:
        base = Path(log_path)
        entries = []
        total = 0
        try:
            for path in sorted(base.parent.glob(base.name + "*")):
                try:
                    st = path.stat()
                except OSError:
                    continue
                if not path.is_file():
                    continue
                total += st.st_size
                if len(entries) < 20:
                    entries.append({"name": path.name, "bytes": st.st_size, "mtime": iso(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc))})
        except OSError as exc:
            out["rotated_error"] = str(exc)
        out["rotated_files"] = entries
        out["rotated_total_bytes"] = total
    proc = run(["docker", "logs", "--since", "24h", "--tail", str(tail), container], timeout=60)
    if "error" in proc:
        out["scan_error"] = proc["error"]
        return out
    lines = proc["output"].splitlines()
    out["scanned_lines"] = len(lines)
    out["error_lines"] = sum(1 for line in lines if "ERROR" in line)
    out["traceback_lines"] = sum(1 for line in lines if "Traceback" in line)
    return out


def collect_directories(compose_dir: Path, data_dir: Path, limit: int = 50) -> dict:
    def inventory(paths, root: Path) -> dict:
        items = []
        total = 0
        count = 0
        for path in sorted(paths, key=lambda p: p.name):
            try:
                if path.is_dir():
                    files = [f for f in path.rglob("*") if f.is_file()]
                    size = sum(f.stat().st_size for f in files)
                    entry = {"name": path.name, "kind": "dir", "bytes": size, "files": len(files)}
                else:
                    size = path.stat().st_size
                    entry = {"name": path.name, "kind": "file", "bytes": size, "files": 1}
            except OSError:
                continue
            total += size
            count += 1
            if len(items) < limit:
                items.append(entry)
        return {"count": count, "bytes": total, "truncated": count > len(items), "items": items}

    scripts = compose_dir / "scripts"
    script_backups = inventory(scripts.glob(".backup-iter*"), scripts)
    compose_backups = inventory(compose_dir.glob("docker-compose.yml.bak*"), compose_dir)
    fragments = [
        p
        for p in data_dir.iterdir()
        if p.is_file() and not p.name.startswith("tgcopy.db") and (p.name.endswith(".db") or p.name.endswith(".db-shm") or p.name.endswith(".db-wal"))
    ]
    return {
        "script_backups": script_backups,
        "compose_backups": compose_backups,
        "db_fragments": inventory(fragments, data_dir),
        "backup_dirs": {
            "state_backups": stat_info(compose_dir / "state" / "backups", utc_now()),
            "data_backups": stat_info(data_dir / "backups", utc_now()),
        },
    }


def collect(args) -> dict:
    now = utc_now()
    compose_dir = Path(args.compose_dir)
    data_dir = Path(args.data_dir)
    out: dict = {
        "schema": SCHEMA,
        "collected_at": iso(now),
        "host": {
            "hostname": os.uname().nodename,
            "loadavg": list(os.getloadavg()),
            "meminfo": collect_meminfo(),
            "df": [collect_df(Path(p)) for p in args.df_paths],
        },
        "health": collect_health(args.health_url),
        "docker": collect_docker(args.container, args.repo_filter, now),
        "db": collect_db(Path(args.db), now),
        "cache": collect_cache(data_dir, now),
        "systemd": collect_systemd(args.timer, args.service),
        "app_logs": collect_app_logs(data_dir, now),
        "directories": collect_directories(compose_dir, data_dir),
    }
    state_path = Path(args.state_dir) / "storage-state.json"
    try:
        out["deployment_state"] = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out["deployment_state_error"] = str(exc)[:200]
    status_path = Path(args.state_dir) / "storage-status.json"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
        out["storage_status"] = {
            key: status.get(key)
            for key in (
                "schema",
                "generated_at",
                "status",
                "complete",
                "partial_reasons",
                "reasons",
                "thresholds",
                "filesystem",
                "last_run",
            )
            if key in status
        }
    except (OSError, ValueError) as exc:
        out["storage_status_error"] = str(exc)[:200]
    log_path = out["docker"].get("log_path") if isinstance(out["docker"], dict) else None
    out["container_logs"] = collect_container_logs(log_path, args.container)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only tg-copy production evidence collector")
    parser.add_argument("--compose-dir", default="/opt/tg-copy")
    parser.add_argument("--data-dir", default="/opt/tg-copy/data")
    parser.add_argument("--state-dir", default="/opt/tg-copy/state")
    parser.add_argument("--db", default="/opt/tg-copy/data/tgcopy.db")
    parser.add_argument("--container", default="tg-copy")
    parser.add_argument("--service", default="tg-copy")
    parser.add_argument("--timer", default="tgcopy-storage-maintenance.timer")
    parser.add_argument("--health-url", default="http://127.0.0.1:8000/healthz")
    parser.add_argument("--repo-filter", default="tg-copy*")
    parser.add_argument("--df-paths", nargs="*", default=["/", "/opt/tg-copy"])
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    json.dump(collect(args), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
