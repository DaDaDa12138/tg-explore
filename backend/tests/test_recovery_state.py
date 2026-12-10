"""Synthetic, secret-free proof that an 0010 backup preserves encrypted state.

This intentionally does not start a real Telegram account. It exercises the
same SecretBox implementation used by the application, the SQLite online
backup entry point, and representative task/part/cleanup rows.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import backup_sqlite
from app.security.crypto import SecretBox

KEY = "synthetic-iteration-015-key"
SESSION = "synthetic-telegram-session-material"


def _seed(path: Path, box: SecretBox) -> None:
    db = sqlite3.connect(path)
    db.executescript(
        """
        create table alembic_version(version_num text primary key);
        insert into alembic_version values ('0010');
        create table accounts(id integer primary key, session_enc text not null);
        create table library_files(id integer primary key, status text);
        create table library_parts(id integer primary key, file_id integer, channel_id integer);
        create table library_jobs(id integer primary key, status text, manifest_state text);
        create table library_cleanups(id integer primary key, status text);
        """
    )
    db.execute("insert into accounts values (1, ?)", (box.encrypt(SESSION),))
    db.execute("insert into library_files values (1, 'done')")
    db.execute("insert into library_parts values (1, 1, 4452022718)")
    db.execute("insert into library_jobs values (1, 'done', 'sent')")
    db.execute("insert into library_jobs values (2, 'failed', 'none')")
    db.execute("insert into library_cleanups values (1, 'done')")
    db.commit()
    db.close()


def test_0010_backup_restores_encrypted_session_and_task_state(tmp_path: Path) -> None:
    source = tmp_path / "prod.db"
    box = SecretBox(KEY)
    _seed(source, box)
    destination = tmp_path / "backup.db"
    result = backup_sqlite.backup(source, destination)
    assert result["revision"] == "0010"
    assert result["files"] == 1
    assert result["parts"] == 1
    assert result["jobs"] == 2
    assert result["cleanups"] == 1
    assert result["sha256"]

    restored = tmp_path / "restored.db"
    shutil.copy2(destination, restored)
    db = sqlite3.connect(restored)
    try:
        token = db.execute("select session_enc from accounts where id=1").fetchone()[0]
        assert SecretBox(KEY).decrypt(token) == SESSION
        with pytest.raises(ValueError, match="secret key changed"):
            SecretBox("wrong-key").decrypt(token)
        assert db.execute("select status from library_jobs where id=1").fetchone()[0] == "done"
        assert db.execute("select manifest_state from library_jobs where id=1").fetchone()[0] == "sent"
        assert db.execute("select channel_id from library_parts where id=1").fetchone()[0] == 4452022718
        assert db.execute("select count(*) from library_cleanups").fetchone()[0] == 1
    finally:
        db.close()
