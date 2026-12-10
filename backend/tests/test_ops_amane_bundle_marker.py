"""The Amane marker maps one DONE organize task to a bundle claim."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "amane_bundle_marker.py"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def _make_db(path: Path, root: Path, when: datetime) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE libraries (id INTEGER PRIMARY KEY, path TEXT, video_template TEXT);
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, type TEXT, status TEXT, started_at TEXT,
            finished_at TEXT, payload TEXT, result TEXT
        );
        """
    )
    conn.execute("INSERT INTO libraries VALUES (1, ?, ?)", (str(root), str(root / "{year}" / "{number}" / "{number}.{ext}")))
    conn.execute(
        "INSERT INTO tasks VALUES (7, 'ORGANIZE', 'DONE', ?, ?, ?, ?)",
        (
            _iso(when - timedelta(seconds=1)),
            _iso(when),
            json.dumps({"library_id": 1}),
            json.dumps({"organized": 1, "failed": 0}),
        ),
    )
    conn.commit()
    conn.close()


def test_a_done_task_writes_one_bundle_claim(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    (bundle / "extrafanart").mkdir(parents=True)
    video = bundle / "ADN-805.mp4"
    video.write_bytes(b"video")
    (bundle / "poster.jpg").write_bytes(b"poster")
    (bundle / "ADN-805.nfo").write_text("<movie/>")
    (bundle / "extrafanart" / "1.jpg").write_bytes(b"art")
    when = datetime.now(timezone.utc)
    for path in [bundle, bundle / "extrafanart", video, bundle / "poster.jpg", bundle / "ADN-805.nfo", bundle / "extrafanart" / "1.jpg"]:
        stamp = when.timestamp()
        import os

        os.utime(path, (stamp, stamp))
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    checkpoint = tmp_path / "state.json"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["scanned"] == 1
    assert len(report["marked"]) == 1
    marker = bundle / ".tgcopy-done"
    claim = json.loads(marker.read_text())
    assert claim["producer"] == "amane"
    assert claim["task_id"] == 7
    paths = {item["path"] for item in claim["files"]}
    assert {"ADN-805.mp4", "poster.jpg", "ADN-805.nfo", "extrafanart/1.jpg"} <= paths
    assert json.loads(checkpoint.read_text())["last_task_id"] == 7


def test_a_task_without_a_bundle_writes_nothing(tmp_path):
    root = tmp_path / "finish"
    (root / "2026" / "empty").mkdir(parents=True)
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    checkpoint = tmp_path / "state.json"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout)["marked"] == []
    assert not list(root.rglob(".tgcopy-done"))


def test_prune_removes_only_an_empty_bundle(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    marker = bundle / ".tgcopy-done"
    marker.write_text(json.dumps({"producer": "amane", "files": []}))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    checkpoint = tmp_path / "state.json"

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--db",
            str(db),
            "--checkpoint",
            str(checkpoint),
            "--apply",
            "--prune",
            str(bundle),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert str(bundle) in json.loads(result.stdout)["pruned"]
    assert not bundle.exists()

    kept = root / "2026" / "KEEP-1"
    kept.mkdir()
    (kept / ".tgcopy-done").write_text("{}")
    (kept / "poster.jpg").write_bytes(b"x")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--db",
            str(db),
            "--checkpoint",
            str(checkpoint),
            "--apply",
            "--prune",
            str(kept),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout)["pruned"] == []
    assert (kept / ".tgcopy-done").exists()
