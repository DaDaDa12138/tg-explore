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


def _run(tmp_path, root, *extra):
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    checkpoint = tmp_path / "state.json"
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply", *extra],
        check=True,
        capture_output=True,
        text=True,
    )


def test_an_ambiguous_task_writes_no_claim(tmp_path):
    root = tmp_path / "finish"
    for name in ("A", "B"):
        bundle = root / "2026" / name
        bundle.mkdir(parents=True)
        (bundle / f"{name}.mp4").write_bytes(b"video")
        (bundle / "poster.jpg").write_bytes(b"poster")
    when = datetime.now(timezone.utc).timestamp()
    for path in root.rglob("*"):
        if path.is_file():
            import os
            os.utime(path, (when, when))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(tmp_path / "state.json"), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["marked"] == []
    assert "ambiguous" in report["deferred"][0]["reason"]
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["last_task_id"] == 7
    assert state["deferred"]["7"]["attempts"] == 1
    assert not list(root.rglob(".tgcopy-done"))


def test_a_partial_task_result_writes_no_claim(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-1"
    bundle.mkdir(parents=True)
    (bundle / "ADN-1.mp4").write_bytes(b"video")
    when = datetime.now(timezone.utc).timestamp()
    import os
    os.utime(bundle, (when, when))
    os.utime(bundle / "ADN-1.mp4", (when, when))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET result = ? WHERE id = 7", (json.dumps({"organized": 1, "failed": 1}),))
    conn.commit()
    conn.close()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(tmp_path / "state.json"), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["marked"] == []
    assert "not one clean" in report["skipped"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_an_ambiguous_task_does_not_block_a_later_clean_task(tmp_path):
    root = tmp_path / "finish"
    first = datetime.now(timezone.utc)
    second = first + timedelta(minutes=5)
    for name, when in (("A", first), ("B", first), ("C", second)):
        bundle = root / "2026" / name
        bundle.mkdir(parents=True)
        video = bundle / f"{name}.mp4"
        video.write_bytes(b"video")
        import os
        os.utime(video, (when.timestamp(), when.timestamp()))
        os.utime(bundle, (when.timestamp(), when.timestamp()))
    db = tmp_path / "amane.db"
    _make_db(db, root, first)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO tasks VALUES (8, 'ORGANIZE', 'DONE', ?, ?, ?, ?)",
        (
            _iso(second - timedelta(seconds=1)),
            _iso(second),
            json.dumps({"library_id": 1}),
            json.dumps({"organized": 1, "failed": 0}),
        ),
    )
    conn.commit()
    conn.close()
    checkpoint = tmp_path / "state.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert [item["task"] for item in report["marked"]] == [8]
    assert [item["task"] for item in report["deferred"]] == [7]
    state = json.loads(checkpoint.read_text())
    assert state["last_task_id"] == 8
    assert "7" in state["deferred"]


def test_prune_recovers_a_stale_temp_marker_after_a_crash(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    stale = bundle / ".tgcopy-done.123.prune"
    stale.write_text("{}")
    _run(tmp_path, root, "--prune", str(bundle))
    assert not bundle.exists()


def test_prune_recovers_a_temp_marker_left_in_the_parent_after_a_crash(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    stale = bundle.parent / ".tgcopy-done.ADN-805.123.prune"
    stale.write_text("{}")
    _run(tmp_path, root, "--prune", str(bundle))
    assert not bundle.exists()
    assert not stale.exists()


def test_prune_refuses_a_path_outside_the_configured_roots(tmp_path):
    root = tmp_path / "finish"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / ".tgcopy-done"
    marker.write_text("{}")
    _run(tmp_path, root, "--prune", str(outside))
    assert marker.exists()


def test_prune_refuses_a_symlinked_bundle(tmp_path):
    root = tmp_path / "finish"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".tgcopy-done").write_text("{}")
    link = root / "2026" / "LINK"
    link.parent.mkdir()
    link.symlink_to(outside)
    _run(tmp_path, root, "--prune", str(link))
    assert (outside / ".tgcopy-done").exists()


def test_a_second_scanner_does_not_enter_the_same_run(tmp_path):
    import fcntl

    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"video")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    checkpoint = tmp_path / "state.json"
    lock = checkpoint.with_name(checkpoint.name + ".lock")
    lock.write_text("")
    with lock.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
            check=True,
            capture_output=True,
            text=True,
        )
    assert json.loads(result.stdout)["skipped"] == "another marker scan is running"
    assert not (bundle / ".tgcopy-done").exists()
