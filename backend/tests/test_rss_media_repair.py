"""The offline RSS object repair tool: dry run, apply, idempotence, honest failures."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import sqlite3
from pathlib import Path

from PIL import Image


def _load():
    path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "rss_media_repair.py"
    spec = importlib.util.spec_from_file_location("rss_media_repair", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _jpeg(width: int = 900, height: int = 600) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "tgcopy.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE rss_media (id INTEGER PRIMARY KEY, feed_id INTEGER, item_id INTEGER,"
        " idx INTEGER, variant TEXT, sha1 TEXT, ext TEXT, mime TEXT, size INTEGER,"
        " width INTEGER, height INTEGER)"
    )
    con.commit()
    con.close()
    return path


def _add(conn, *, feed_id=1, item_id=1, idx=0, variant="thumb", data=b"", sha1=None, size=None):
    digest = sha1 or hashlib.sha1(data).hexdigest()
    conn.execute(
        "INSERT INTO rss_media (feed_id,item_id,idx,variant,sha1,ext,mime,size,width,height)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (feed_id, item_id, idx, variant, digest, "jpg", "image/jpeg", len(data) if size is None else size, None, None),
    )
    return digest


def test_a_missing_thumb_is_reported_in_dry_run_and_rebuilt_on_apply(tmp_path):
    tool = _load()
    db = _db(tmp_path)
    objects = tmp_path / "objects"
    original = _jpeg()
    orig_sha = hashlib.sha1(original).hexdigest()
    (objects / orig_sha[:2]).mkdir(parents=True)
    (objects / orig_sha[:2] / f"{orig_sha}.jpg").write_bytes(original)
    con = sqlite3.connect(db)
    _add(con, variant="orig", data=original)
    _add(con, variant="thumb", sha1="a" * 40, size=1234)
    con.commit()
    con.close()

    dry = tool.repair(db, objects, apply=False)
    assert dry["missing"] == 1 and dry["would_rebuild"] == 1 and dry["rebuilt"] == 0
    assert not (objects / ("a" * 2) / ("a" * 40 + ".jpg")).exists()

    applied = tool.repair(db, objects, apply=True)
    assert applied["rebuilt"] == 1
    con = sqlite3.connect(db)
    row = con.execute("SELECT sha1, ext, size, width, height FROM rss_media WHERE variant='thumb'").fetchone()
    con.close()
    sha1, ext, size, width, height = row
    assert sha1 != "a" * 40
    assert ext == "jpg" and size > 0 and width <= 480 and height <= 480
    assert (objects / sha1[:2] / f"{sha1}.{ext}").is_file()

    again = tool.repair(db, objects, apply=True)
    assert again["rebuilt"] == 0 and again["present"] == 2


def test_a_missing_original_is_unrecoverable_not_invented(tmp_path):
    tool = _load()
    db = _db(tmp_path)
    con = sqlite3.connect(db)
    _add(con, variant="orig", sha1="b" * 40, size=100)
    _add(con, variant="thumb", sha1="c" * 40, size=50)
    con.commit()
    con.close()

    stats = tool.repair(db, tmp_path / "objects", apply=True)
    assert stats["unrecoverable"] == 2
    assert stats["rebuilt"] == 0


def test_an_undecodable_original_is_a_failure_and_the_row_keeps_its_old_sha(tmp_path):
    tool = _load()
    db = _db(tmp_path)
    objects = tmp_path / "objects"
    broken = b"not-an-image"
    sha = hashlib.sha1(broken).hexdigest()
    (objects / sha[:2]).mkdir(parents=True)
    (objects / sha[:2] / f"{sha}.jpg").write_bytes(broken)
    con = sqlite3.connect(db)
    _add(con, variant="orig", data=broken)
    _add(con, variant="thumb", sha1="d" * 40, size=50)
    con.commit()
    con.close()

    stats = tool.repair(db, objects, apply=True)
    assert stats["failed"] == 1 and stats["rebuilt"] == 0
    con = sqlite3.connect(db)
    assert con.execute("SELECT sha1 FROM rss_media WHERE variant='thumb'").fetchone()[0] == "d" * 40
    con.close()
