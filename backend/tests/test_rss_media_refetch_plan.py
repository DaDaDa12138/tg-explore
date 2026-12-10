"""AUD-015: a missing thumb re-fetch must start as a rate-limited dry-run plan."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "rss_media_refetch_plan.py"
spec = importlib.util.spec_from_file_location("rss_refetch_plan", MODULE_PATH)
assert spec and spec.loader
planner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(planner)


def _db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE rss_media (id INTEGER PRIMARY KEY, feed_id INTEGER, item_id INTEGER,"
        " src_channel_id INTEGER, src_msg_id INTEGER, idx INTEGER, variant TEXT,"
        " sha1 TEXT, ext TEXT, size INTEGER)"
    )
    conn.executemany(
        "INSERT INTO rss_media VALUES (?,?,?,?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    conn.close()


def test_plan_is_dry_run_and_resumable(tmp_path):
    db = tmp_path / "x.db"
    objects = tmp_path / "objects"
    objects.mkdir()
    (objects / ("bb")).mkdir()
    (objects / "bb" / ("b" * 40 + ".jpg")).write_bytes(b"x")
    _db(
        db,
        [
            (1, 1, 1, 900, 10, 0, "thumb", "a" * 40, "jpg", 10),
            (2, 1, 1, 900, 10, 1, "thumb", "b" * 40, "jpg", 10),
            (3, 1, 2, 900, 11, 0, "thumb", "c" * 40, "jpg", 10),
        ],
    )
    out = tmp_path / "plan.json"
    check = tmp_path / "check.json"
    code = planner.main(
        [
            "--db", str(db), "--objects", str(objects), "--out", str(out),
            "--checkpoint", str(check), "--rate", "10", "--batch", "1",
        ]
    )
    assert code == 0
    plan = json.loads(out.read_text())
    assert plan["dry_run"] is True and plan["requires_authorization"] is True
    assert plan["missing_rows"] == 2 and plan["distinct_messages"] == 2
    assert plan["distinct_objects"] == 2
    assert plan["batches"] == 2
    assert sum(len(item["objects"]) for item in plan["messages"]) == 2
    assert json.loads(check.read_text())["last_rss_media_id"] == 3
    assert planner.main(["--db", str(db), "--out", str(out), "--apply"]) == 3


def test_plan_accepts_the_parent_of_the_object_root(tmp_path):
    db = tmp_path / "x.db"
    root = tmp_path / "rss"
    (root / "objects" / "bb").mkdir(parents=True)
    (root / "objects" / "bb" / ("b" * 40 + ".jpg")).write_bytes(b"x")
    _db(db, [(1, 1, 1, 900, 10, 0, "thumb", "a" * 40, "jpg", 10)])
    out = tmp_path / "plan.json"
    assert planner.main(["--db", str(db), "--objects", str(root), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["missing_rows"] == 1
