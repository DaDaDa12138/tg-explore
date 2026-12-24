"""Automatic database copies: one is written, old ones are rotated away."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.config import Settings
from app.obs import backup as backup_store
from app.obs.events import EventBus
from app.telegram.runtime import RuntimeManager


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE note (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO note (body) VALUES ('hello')")
        conn.commit()
    finally:
        conn.close()


def _fake(root: Path, name: str) -> Path:
    path = root / name
    path.write_bytes(b"x" * 10)
    return path


async def test_a_copy_can_be_read_back(settings):
    _make_db(settings.db_file)

    result = await backup_store.create(settings)

    name = result["file"]["name"]
    assert backup_store.NAME_RE.match(name)
    stored = backup_store.folder(settings) / name
    assert stored.is_file()
    conn = sqlite3.connect(stored)
    try:
        assert conn.execute("SELECT body FROM note").fetchone()[0] == "hello"
    finally:
        conn.close()
    assert result["total_bytes"] == stored.stat().st_size


async def test_rotation_keeps_the_newest_copies(settings):
    root = backup_store.folder(settings)
    root.mkdir(parents=True)
    names = [f"tgcopy-2026010{day}-000000.db" for day in range(1, 6)]
    for name in names:
        _fake(root, name)

    removed = backup_store.rotate(root, 2)

    assert sorted(removed) == sorted(names[:3])
    assert [item["name"] for item in backup_store.list_backups(root)] == list(reversed(names[3:]))


async def test_rotation_keeps_at_least_one_copy(settings):
    root = backup_store.folder(settings)
    root.mkdir(parents=True)
    for day in range(1, 4):
        _fake(root, f"tgcopy-2026010{day}-000000.db")

    removed = backup_store.rotate(root, 0)

    assert len(removed) == 2
    assert len(backup_store.list_backups(root)) == 1


async def test_a_file_the_rotation_did_not_write_is_left_alone(settings):
    root = backup_store.folder(settings)
    root.mkdir(parents=True)
    keep = _fake(root, "notes.txt")
    manual = _fake(root, "tgcopy-manual.db")
    _fake(root, "tgcopy-20260101-000000.db")

    backup_store.rotate(root, 1)

    assert keep.exists()
    assert manual.exists()
    assert [item["name"] for item in backup_store.list_backups(root)] == [
        "tgcopy-20260101-000000.db"
    ]


async def test_the_manager_remembers_the_copy_it_wrote(settings):
    _make_db(settings.db_file)
    manager = RuntimeManager(settings=settings, db=None, box=None, bus=EventBus())

    result = await manager.backup_once()

    assert result["file"]["name"] == manager.backups["last_file"]
    assert manager.backups["last_error"] is None
    assert manager.backups["last_run"]


async def test_a_failed_copy_is_reported_not_swallowed(settings):
    settings.db_file.unlink(missing_ok=True)
    manager = RuntimeManager(settings=settings, db=None, box=None, bus=EventBus())

    assert await manager.backup_once() is None

    assert manager.backups["last_file"] is None
    assert "SQLite" in manager.backups["last_error"]


async def test_a_server_database_has_no_automatic_copy(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="unit-test-secret", database_url="postgresql+asyncpg://x/y")
    manager = RuntimeManager(settings=settings, db=None, box=None, bus=EventBus())

    assert await manager.backup_once() is None
    assert manager.backups["last_error"] is None

async def test_the_copy_is_self_contained(settings):
    _make_db(settings.db_file)

    result = await backup_store.create(settings)

    stored = backup_store.folder(settings) / result["file"]["name"]
    conn = sqlite3.connect(stored)
    try:
        # A copy left in WAL mode grows a -shm/-wal pair the first time anyone reads it.
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    finally:
        conn.close()
    assert not Path(str(stored) + "-wal").exists()
    assert not Path(str(stored) + "-shm").exists()


async def test_rotation_takes_the_sidecars_with_it(settings):
    root = backup_store.folder(settings)
    root.mkdir(parents=True)
    _fake(root, "tgcopy-20260101-000000.db")
    old = _fake(root, "tgcopy-20260102-000000.db")
    _fake(root, "tgcopy-20260103-000000.db")
    for extra in backup_store.sidecars(old):
        extra.write_bytes(b"")

    backup_store.rotate(root, 1)

    assert not old.exists()
    assert not any(extra.exists() for extra in backup_store.sidecars(old))


async def test_app_backup_refuses_while_host_maintenance_holds_the_lock(settings, tmp_path):
    import fcntl

    _make_db(settings.db_file)
    lock_path = tmp_path / "host.lock"
    lock_path.write_text("")
    fd = lock_path.open("r")
    fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
    settings.storage_lock_path = lock_path
    try:
        import pytest

        with pytest.raises(RuntimeError, match="主机部署或存储维护正在运行"):
            await backup_store.create(settings)
    finally:
        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        fd.close()
    # After the host releases the lock the same producer succeeds.
    result = await backup_store.create(settings)
    assert backup_store.NAME_RE.match(result["file"]["name"])
