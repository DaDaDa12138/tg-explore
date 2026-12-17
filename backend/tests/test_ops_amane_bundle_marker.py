"""The Amane marker maps one DONE organize task to a bundle claim."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "amane_bundle_marker.py"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def _make_db(path: Path, root: Path, when: datetime, number: str = "ADN-805") -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TABLE IF EXISTS task_links;
        DROP TABLE IF EXISTS tasks;
        DROP TABLE IF EXISTS libraries;
        CREATE TABLE libraries (id INTEGER PRIMARY KEY, path TEXT, video_template TEXT);
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, type TEXT, status TEXT, started_at TEXT,
            finished_at TEXT, payload TEXT, result TEXT, root_task_id INTEGER
        );
        CREATE TABLE task_links (
            parent_task_id INTEGER, child_task_id INTEGER, key TEXT,
            created_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO libraries VALUES (1, ?, ?)",
        (str(root), str(root / "{year}" / "{number}" / "{number}.{ext}")),
    )
    conn.execute(
        "INSERT INTO tasks VALUES (100, 'SCRAPE', 'DONE', ?, ?, ?, ?, 100)",
        (
            _iso(when - timedelta(seconds=5)),
            _iso(when - timedelta(seconds=2)),
            json.dumps({"number": number, "media_file_id": 1}),
            json.dumps({"type": "scrape"}),
        ),
    )
    conn.execute(
        "INSERT INTO tasks VALUES (7, 'ORGANIZE', 'DONE', ?, ?, ?, ?, 100)",
        (
            _iso(when - timedelta(seconds=1)),
            _iso(when),
            json.dumps({"library_id": 1, "media_file_ids": [1]}),
            json.dumps({"organized": 1, "failed": 0}),
        ),
    )
    conn.execute("INSERT INTO task_links VALUES (100, 7, 'organize:1', ?)", (_iso(when),))
    conn.commit()
    conn.close()


def _add_task(db: Path, task_id: int, parent_id: int, when: datetime, number: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'SCRAPE', 'DONE', ?, ?, ?, ?, ?)",
        (
            parent_id,
            _iso(when - timedelta(seconds=5)),
            _iso(when - timedelta(seconds=2)),
            json.dumps({"number": number, "media_file_id": 1}),
            json.dumps({"type": "scrape"}),
            parent_id,
        ),
    )
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'ORGANIZE', 'DONE', ?, ?, ?, ?, ?)",
        (
            task_id,
            _iso(when - timedelta(seconds=1)),
            _iso(when),
            json.dumps({"library_id": 1, "media_file_ids": [1]}),
            json.dumps({"organized": 1, "failed": 0}),
            parent_id,
        ),
    )
    conn.execute("INSERT INTO task_links VALUES (?, ?, 'organize:1', ?)", (parent_id, task_id, _iso(when)))
    conn.commit()
    conn.close()


def _identity(bundle: Path) -> dict:
    stat = bundle.stat()
    return {"device": int(stat.st_dev), "inode": int(stat.st_ino)}


def _marker(bundle: Path, *, identity: bool = True) -> Path:
    marker = bundle / ".tgcopy-done"
    payload: dict = {"producer": "amane", "files": []}
    if identity:
        payload["bundle_identity"] = _identity(bundle)
    marker.write_text(json.dumps(payload))
    return marker


def _run(tmp_path, root, *extra, number: str = "ADN-805"):
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc), number=number)
    checkpoint = tmp_path / "state.json"
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply", *extra],
        check=True,
        capture_output=True,
        text=True,
    )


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
    assert claim["source_task_id"] == 100
    assert claim["number"] == "ADN-805"
    assert claim["bundle_identity"] == _identity(bundle)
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
    report = json.loads(result.stdout)
    assert report["marked"] == []
    assert not list(root.rglob(".tgcopy-done"))
    assert report["deferred"][0]["reason"].startswith("ambiguous bundle candidates: 0")


def test_an_unrelated_unique_bundle_is_not_owned(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "OTHER-1"
    bundle.mkdir(parents=True)
    (bundle / "OTHER-1.mp4").write_bytes(b"video")
    when = datetime.now(timezone.utc).timestamp()
    os.utime(bundle, (when, when))
    os.utime(bundle / "OTHER-1.mp4", (when, when))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc), number="ADN-805")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(tmp_path / "state.json"), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["marked"] == []
    assert "ambiguous bundle candidates: 0" in report["deferred"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_prune_removes_only_an_empty_bundle(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    _marker(bundle)
    _run(tmp_path, root, "--prune", str(bundle))
    assert not bundle.exists()

    kept = root / "2026" / "KEEP-1"
    kept.mkdir()
    _marker(kept)
    (kept / "poster.jpg").write_bytes(b"x")
    result = _run(tmp_path, root, "--prune", str(kept))
    assert json.loads(result.stdout)["pruned"] == []
    assert (kept / ".tgcopy-done").exists()


def test_an_ambiguous_task_writes_no_claim(tmp_path):
    root = tmp_path / "finish"
    for year in ("2026", "2027"):
        bundle = root / year / "ADN-805"
        bundle.mkdir(parents=True)
        (bundle / "ADN-805.mp4").write_bytes(b"video")
        (bundle / "poster.jpg").write_bytes(b"poster")
    when = datetime.now(timezone.utc).timestamp()
    for path in root.rglob("*"):
        if path.is_file():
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
    os.utime(bundle, (when, when))
    os.utime(bundle / "ADN-1.mp4", (when, when))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc), number="ADN-1")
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
    assert "not one clean" in report["needs_review"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_an_ambiguous_task_does_not_block_a_later_clean_task(tmp_path):
    root = tmp_path / "finish"
    first = datetime.now(timezone.utc)
    second = first + timedelta(minutes=5)
    for year, name, when in (("2026", "ADN-805", first), ("2027", "ADN-805", first), ("2026", "C", second)):
        bundle = root / year / name
        bundle.mkdir(parents=True)
        video = bundle / f"{name}.mp4"
        video.write_bytes(b"video")
        os.utime(video, (when.timestamp(), when.timestamp()))
        os.utime(bundle, (when.timestamp(), when.timestamp()))
    db = tmp_path / "amane.db"
    _make_db(db, root, first)
    _add_task(db, 8, 101, second, "C")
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


def test_retry_exhaustion_is_a_persistent_review_not_a_silent_drop(tmp_path):
    root = tmp_path / "finish"
    for year in ("2026", "2027"):
        bundle = root / year / "ADN-805"
        bundle.mkdir(parents=True)
        (bundle / "ADN-805.mp4").write_bytes(b"video")
    when = datetime.now(timezone.utc).timestamp()
    for path in root.rglob("*"):
        if path.is_file():
            os.utime(path, (when, when))
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    checkpoint = tmp_path / "state.json"
    checkpoint.write_text(
        json.dumps({"last_task_id": 0, "deferred": {"7": {"attempts": 10, "next_at": 0}}})
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["marked"] == []
    state = json.loads(checkpoint.read_text())
    assert "7" not in state["deferred"]
    assert state["needs_review"]["7"]["reason"].startswith("ambiguous bundle candidates")
    assert state["needs_review"]["7"]["attempts"] == 11


def test_prune_recovers_a_stale_temp_marker_after_a_crash(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    stale = bundle / ".tgcopy-done.123.prune"
    stale.write_text(json.dumps({"bundle_identity": _identity(bundle)}))
    _run(tmp_path, root, "--prune", str(bundle))
    assert not bundle.exists()


def test_prune_recovers_a_temp_marker_left_in_the_parent_after_a_crash(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    stale = bundle.parent / ".tgcopy-done.ADN-805.123.prune"
    stale.write_text(json.dumps({"bundle_identity": _identity(bundle)}))
    _run(tmp_path, root, "--prune", str(bundle))
    assert not bundle.exists()
    assert not stale.exists()


def test_prune_refuses_a_stale_marker_for_a_recreated_directory(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    stale = bundle / ".tgcopy-done.123.prune"
    stale.write_text(json.dumps({"bundle_identity": {"device": 1, "inode": 1}}))
    _run(tmp_path, root, "--prune", str(bundle))
    assert bundle.exists()
    assert stale.exists()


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


def test_review_can_be_listed_retried_and_resolved(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"video")
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    checkpoint = tmp_path / "state.json"
    checkpoint.write_text(
        json.dumps(
            {
                "last_task_id": 7,
                "needs_review": {"7": {"task": 7, "reason": "manual"}},
                "deferred": {},
            }
        )
    )
    listed = subprocess.run(
        [sys.executable, str(SCRIPT), "--checkpoint", str(checkpoint), "--list-review"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "manual" in listed.stdout
    retried = subprocess.run(
        [sys.executable, str(SCRIPT), "--checkpoint", str(checkpoint), "--retry-review", "7"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(retried.stdout) == {"retried": 7}
    state = json.loads(checkpoint.read_text())
    assert "7" in state["deferred"]
    state["needs_review"] = {"7": {"task": 7, "reason": "manual"}}
    state["deferred"] = {}
    checkpoint.write_text(json.dumps(state))
    resolved = subprocess.run(
        [sys.executable, str(SCRIPT), "--checkpoint", str(checkpoint), "--resolve-review", "7", "--note", "checked"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(resolved.stdout) == {"resolved": 7}
    state = json.loads(checkpoint.read_text())
    assert "7" not in state["needs_review"]
    assert state["resolved_review"]["7"]["resolution"] == "checked"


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


def test_an_old_checkpoint_without_review_is_readable(tmp_path):
    checkpoint = tmp_path / "state.json"
    checkpoint.write_text(json.dumps({"last_task_id": 42154, "markers": [], "deferred": {}}))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--checkpoint", str(checkpoint), "--list-review"],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout)
    assert payload == {"needs_review": {}, "deferred": {}}


def test_wrong_organize_link_key_still_finds_the_scrape_parent(tmp_path):
    """Amane can emit organize:2 for a library-1 task when two media files exist.

    The parent link must be resolved by the SCRAPE type, not only by the exact
    key, otherwise the completed bundle is left in finish and never uploaded.
    """
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    db = tmp_path / "amane.db"
    _make_db(db, root, datetime.now(timezone.utc))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE task_links SET key='organize:2' WHERE child_task_id=7")
    conn.commit()
    conn.close()
    checkpoint = tmp_path / "state.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert (bundle / ".tgcopy-done").is_file(), result.stdout


def _add_extra_parent(
    db: Path,
    *,
    parent_id: int,
    child_id: int,
    when: datetime,
    number: str = "ADN-805",
    media_file_id: int = 1,
    root_task_id: int = 100,
    key: str = "organize:1",
) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO tasks VALUES (?, 'SCRAPE', 'DONE', ?, ?, ?, ?, ?)",
        (
            parent_id,
            _iso(when - timedelta(seconds=5)),
            _iso(when - timedelta(seconds=2)),
            json.dumps({"number": number, "media_file_id": media_file_id}),
            json.dumps({"type": "scrape"}),
            root_task_id,
        ),
    )
    conn.execute(
        "INSERT INTO task_links VALUES (?, ?, ?, ?)",
        (parent_id, child_id, key, _iso(when)),
    )
    conn.commit()
    conn.close()


def test_multiple_distinct_scrape_parents_fail_closed(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    _add_extra_parent(db, parent_id=101, child_id=7, when=when, root_task_id=100)
    checkpoint = tmp_path / "state.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--checkpoint", str(checkpoint), "--apply"],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(result.stdout)
    assert report["marked"] == []
    assert "ambiguous DONE SCRAPE parents" in report["needs_review"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_cross_generation_scrape_parent_fails_closed(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET root_task_id = 999 WHERE id = 100")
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
    assert report["marked"] == []
    assert "no DONE SCRAPE parent" in report["needs_review"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_scrape_parent_for_a_different_media_file_fails_closed(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE tasks SET payload = ? WHERE id = 100",
        (json.dumps({"number": "ADN-805", "media_file_id": 2}),),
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
    assert report["marked"] == []
    assert "no DONE SCRAPE parent" in report["needs_review"][0]["reason"]
    assert not (bundle / ".tgcopy-done").exists()


def test_a_failed_scrape_parent_is_not_eligible(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET status = 'FAILED' WHERE id = 100")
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
    assert report["marked"] == []
    assert not (bundle / ".tgcopy-done").exists()


def test_duplicate_link_to_the_same_parent_is_not_ambiguous(tmp_path):
    root = tmp_path / "finish"
    bundle = root / "2026" / "ADN-805"
    bundle.mkdir(parents=True)
    (bundle / "ADN-805.mp4").write_bytes(b"x")
    when = datetime.now(timezone.utc)
    db = tmp_path / "amane.db"
    _make_db(db, root, when)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO task_links VALUES (100, 7, 'organize:2', ?)",
        (_iso(when),),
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
    assert len(report["marked"]) == 1
    assert (bundle / ".tgcopy-done").is_file()


def test_bundle_marker_carries_validated_ready_origin(tmp_path):
    ready = tmp_path / "ready"
    finish = tmp_path / "finish"
    ready_bundle = ready / "ADN-805"
    finish_bundle = finish / "2026" / "ADN-805"
    ready_bundle.mkdir(parents=True)
    finish_bundle.mkdir(parents=True)
    video = ready_bundle / "ADN-805.mp4"
    video.write_bytes(b"video-bytes")
    stat = video.stat()
    when = datetime.now(timezone.utc)
    stamp = int(when.timestamp())
    (ready_bundle / ".tgcopy-done").write_text(
        json.dumps(
            {
                "kind": "qb-handoff",
                "name": "ADN-805",
                "at": stamp,
                "torrent_hash": "a" * 40,
                "torrent_name": "ADN-805",
                "torrent_size": stat.st_size,
                "added_on": stamp - 100,
                "completed_at": stamp - 50,
                "files": [
                    {
                        "path": "ADN-805.mp4",
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "dev": stat.st_dev,
                        "ino": stat.st_ino,
                    }
                ],
            }
        )
    )
    # The organizer moves the media across the bundle boundary; the inode,
    # size and mtime survive, which is the file identity the marker carries.
    video.rename(finish_bundle / "ADN-805.mp4")
    db = tmp_path / "amane.db"
    _make_db(db, finish, when, number="ADN-805")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE libraries SET path=?, video_template=? WHERE id=1",
        (str(ready), str(finish / "{year}" / "{number}" / "{number}.{ext}")),
    )
    conn.commit()
    conn.close()

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--db",
            str(db),
            "--checkpoint",
            str(tmp_path / "state.json"),
            "--apply",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout)["marked"]
    claim = json.loads((finish_bundle / ".tgcopy-done").read_text())
    origin = claim["origin"]
    assert origin["kind"] == "qb-handoff"
    assert origin["torrent_hash"] == "a" * 40
    assert origin["covered_files"] == 1
    assert origin["total_files"] == 1
    assert origin["files"][0]["path"] == "ADN-805.mp4"
    assert origin["files"][0]["ino"] == stat.st_ino


def test_ready_origin_scan_is_bounded_and_fails_closed(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("amane_bundle_marker_049", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    ready = tmp_path / "ready"
    ready.mkdir()
    for index in range(65):
        (ready / f"entry-{index:03d}").mkdir()
    origins, complete = module._load_ready_origins([ready])
    assert origins == [] and complete is False

    # A FIFO named like a marker must not block or count as an origin.
    fifo_root = tmp_path / "fifo-ready"
    fifo_bundle = fifo_root / "FIFO"
    fifo_bundle.mkdir(parents=True)
    os.mkfifo(fifo_bundle / ".tgcopy-done")
    origins, complete = module._load_ready_origins([fifo_root])
    assert origins == [] and complete is True
    assert module._origin_for_bundle(fifo_root, [{"path": "x", "size": 1, "mtime_ns": 1, "dev": 1, "ino": 1}], [], complete=False) is None
