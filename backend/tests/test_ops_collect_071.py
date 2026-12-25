"""Iteration 071 C: read-only evidence collector uses real jobs tables and app telemetry."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import collect_readonly_evidence as collector

NOW = datetime(2026, 12, 25, 7, 30, 0, tzinfo=timezone.utc)


def _db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE alembic_version (version_num TEXT);
        INSERT INTO alembic_version VALUES ('0019');
        CREATE TABLE accounts (id INTEGER PRIMARY KEY);
        CREATE TABLE sources (id INTEGER PRIMARY KEY, enabled INTEGER, last_error TEXT);
        CREATE TABLE folders (id INTEGER PRIMARY KEY);
        CREATE TABLE folder_sources (id INTEGER PRIMARY KEY);
        CREATE TABLE routes (id INTEGER PRIMARY KEY);
        CREATE TABLE deliveries (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE library_jobs (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE backfill_jobs (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE library_files (id INTEGER PRIMARY KEY);
        CREATE TABLE library_file_versions (id INTEGER PRIMARY KEY);
        CREATE TABLE library_parts (id INTEGER PRIMARY KEY);
        INSERT INTO accounts VALUES (1), (2);
        INSERT INTO sources VALUES (1, 1, 'boom'), (2, 1, ''), (3, 0, NULL);
        INSERT INTO deliveries VALUES (1, 'sent'), (2, 'sent'), (3, 'failed');
        INSERT INTO library_jobs VALUES (1, 'done'), (2, 'done'), (3, 'failed');
        """
    )
    conn.commit()
    conn.close()


def test_collect_db_uses_real_job_tables_and_never_invents_zero(tmp_path: Path) -> None:
    db = tmp_path / "tgcopy.db"
    _db(db)
    out = collector.collect_db(db, NOW)
    assert out["exists"] is True
    assert out["schema_revision"] == "0019"
    assert out["counts"]["sources"] == 3
    assert out["counts"]["library_jobs"] == 3
    assert out["counts"]["backfill_jobs"] == 0
    assert out["sources_enabled"] == 2
    assert out["sources_with_error"] == 1
    assert out["deliveries_by_status"] == {"sent": 2, "failed": 1}
    assert out["library_jobs_by_status"] == {"done": 2, "failed": 1}

    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE library_jobs")
    conn.commit()
    conn.close()
    broken = collector.collect_db(db, NOW)
    assert "error" in broken["library_jobs_by_status"]
    assert broken["counts"]["library_jobs"] == {"error": "no such table: library_jobs"}


def test_collect_db_missing_file_is_explicit(tmp_path: Path) -> None:
    out = collector.collect_db(tmp_path / "absent.db", NOW)
    assert out == {"path": str(tmp_path / "absent.db"), "exists": False, "bytes": None, "wal_bytes": None}


def test_collect_cache_prefers_app_telemetry_and_labels_legacy(tmp_path: Path) -> None:
    data = tmp_path / "data"
    tele_dir = data / "runtime" / "telemetry"
    tele_dir.mkdir(parents=True)
    fresh = {
        "schema": "tgcopy-cache-governance-1",
        "generated_at": "2026-12-25T07:29:45Z",
        "published_at": "2026-12-25T07:29:46Z",
        "mode": "enforce",
        "bytes": 100,
        "chunks": 3,
        "publish": {"ok": True, "generation": 9, "failures": 0, "last_success_at": "2026-12-25T07:29:46Z"},
    }
    (tele_dir / "library-cache-status.json").write_text(json.dumps(fresh))
    (data / "runtime" / "library-cache-status.json").write_text(
        json.dumps({"generated_at": "2026-12-24T14:13:56Z", "mode": "enforce"})
    )
    out = collector.collect_cache(data, NOW)
    assert out["preferred_source"] == "app_telemetry"
    assert out["telemetry"]["exists"] is True
    assert out["telemetry"]["generated_age_seconds"] == 15.0
    assert out["telemetry_fresh"] is True
    assert out["telemetry_publish_ok"] is True
    assert out["telemetry_generation"] == 9
    assert out["legacy"]["label"] == "legacy_read_only"
    assert out["legacy"]["exists"] is True
    assert out["legacy"]["generated_age_seconds"] > 60_000


def test_collect_cache_without_telemetry_reports_legacy_read_only(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "runtime").mkdir(parents=True)
    (data / "runtime" / "library-cache-status.json").write_text(json.dumps({"generated_at": "2026-12-24T14:13:56Z"}))
    out = collector.collect_cache(data, NOW)
    assert out["preferred_source"] == "legacy"
    assert out["telemetry"]["exists"] is False
    assert out["telemetry_fresh"] is False
    assert out["legacy"]["exists"] is True


def test_collect_cache_bad_json_is_an_explicit_error(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "runtime" / "telemetry").mkdir(parents=True)
    (data / "runtime" / "telemetry" / "library-cache-status.json").write_text("{not json")
    out = collector.collect_cache(data, NOW)
    assert "error" in out["telemetry"]
    assert out["telemetry_fresh"] is False
    assert out["telemetry_publish_ok"] is False


def test_collect_directories_counts_script_backups_and_db_fragments(tmp_path: Path) -> None:
    compose = tmp_path / "compose"
    data = compose / "data"
    (compose / "scripts" / ".backup-iter070-20261225T015918Z").mkdir(parents=True)
    (compose / "scripts" / ".backup-iter070-20261225T015918Z" / "storage_maintenance.py").write_text("x" * 10)
    (compose / "scripts" / ".backup-iter069-20261224T122419Z").mkdir()
    (compose / "scripts" / ".backup-iter069-20261224T122419Z" / "a.py").write_text("y" * 4)
    (compose / "docker-compose.yml.bak-iter070").write_text("z" * 7)
    data.mkdir(parents=True)
    (data / "tgcopy.db").write_text("live")
    (data / "tgcopy.db-wal").write_text("wal")
    (data / "tgcopy.db-shm").write_text("shm")
    (data / "iter006-src.db-shm").write_text("s" * 3)
    (data / "library.db").write_text("")
    out = collector.collect_directories(compose, data)
    assert out["script_backups"]["count"] == 2
    assert out["script_backups"]["bytes"] == 14
    assert out["compose_backups"]["count"] == 1
    assert out["compose_backups"]["bytes"] == 7
    names = {item["name"] for item in out["db_fragments"]["items"]}
    assert names == {"iter006-src.db-shm", "library.db"}
    assert out["db_fragments"]["count"] == 2


def test_collect_app_logs_counts_only_recent_files(tmp_path: Path) -> None:
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    fresh = logs / "tgcopy.log"
    fresh.write_text("ok\nERROR boom\nTraceback (most recent call last)\n")
    os.utime(fresh, (NOW.timestamp() - 60, NOW.timestamp() - 60))
    old = logs / "tgcopy.log.1"
    old.write_text("ERROR old\n")
    os.utime(old, (NOW.timestamp() - 48 * 3600, NOW.timestamp() - 48 * 3600))
    out = collector.collect_app_logs(data, NOW)
    assert [f["name"] for f in out["files"]] == ["tgcopy.log"]
    assert out["error_lines"] == 1
    assert out["traceback_lines"] == 1
