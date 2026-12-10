"""AUD-018: WebDAV PUT/MOVE must not destroy the old version before the new
bytes are safely staged, queued and indexed."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.db.models import (
    LIB_FILE_DONE,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryPart,
)
from sqlalchemy import select


def _library(client, root: Path) -> int:
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550918", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=918001,
                access_hash=1,
                title="Library channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Safety library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=918001,
                channel_access_hash=1,
                channel_title="Library channel",
                verify_mode="sample",
                root=str(root),
                writable=True,
            )
            session.add(library)
            await session.flush()
            return int(library.id)

    return client.portal.call(seed)


def _add_file(client, library_id: int, rel: str, payload: bytes, message_id: int) -> int:
    async def add():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path=rel,
                name=rel.rsplit("/", 1)[-1],
                media_kind="video",
                size=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                status=LIB_FILE_DONE,
                part_count=1,
                mime="application/octet-stream",
                parts_json=[],
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryPart(
                    file_id=row.id,
                    idx=0,
                    offset=0,
                    length=len(payload),
                    message_id=message_id,
                    status="verified",
                )
            )
            await session.flush()
            return int(row.id)

    return client.portal.call(add)


def _rows(client, library_id: int, rel: str) -> list[int]:
    async def query():
        async with client.app.state.db.read() as session:
            return list(
                (
                    await session.execute(
                        select(LibraryFile.id).where(
                            LibraryFile.library_id == library_id,
                            LibraryFile.rel_path == rel,
                        )
                    )
                ).scalars().all()
            )

    return client.portal.call(query)


def _part_ids(client, file_id: int) -> list[int]:
    async def query():
        async with client.app.state.db.read() as session:
            return list(
                (
                    await session.execute(
                        select(LibraryPart.message_id).where(LibraryPart.file_id == file_id)
                    )
                ).scalars().all()
            )

    return client.portal.call(query)


def _dav(client, library_id: int, admin: str) -> tuple[tuple[str, str], object]:
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    return ("dav", token), client


class _Client:
    def __init__(self, fail: bool = False):
        self.deleted: list[int] = []
        self.fail = fail

    async def delete_messages(self, peer, ids):
        if self.fail:
            raise RuntimeError("telegram is down")
        self.deleted.extend(int(i) for i in ids)


@pytest.fixture()
def write_env(client, admin, tmp_path, monkeypatch):
    library_id = _library(client, tmp_path)
    client.portal.call(client.app.state.library_worker.stop)
    client.app.state.settings.library_write_enabled = True
    fake = _Client()
    client.app.state.runtimes.get = lambda account_id: SimpleNamespace(client=fake)
    auth, _ = _dav(client, library_id, admin)
    return client, admin, tmp_path, library_id, auth, fake


def test_put_overwrite_of_indexed_file_is_refused(write_env):
    """AUD-018 reopened: enqueue acceptance must not destroy the only Telegram copy."""
    client, _, root, library_id, auth, fake = write_env
    (root / "movie.bin").write_bytes(b"old")
    old_id = _add_file(client, library_id, "movie.bin", b"old", 501)

    put = client.put(f"/dav/{library_id}/movie.bin", content=b"new-bytes", auth=auth)

    assert put.status_code == 409, put.text
    assert "refusing to overwrite an indexed file" in put.text
    assert (root / "movie.bin").read_bytes() == b"old"
    assert _rows(client, library_id, "movie.bin") == [old_id]
    assert _part_ids(client, old_id) == [501]
    assert fake.deleted == []
    jobs = client.get(f"/api/library/jobs?library_id={library_id}").json()["items"]
    assert jobs == [], "a refused overwrite must not queue an upload"


def test_put_enqueue_failure_restores_the_old_file(write_env, monkeypatch):
    """The same failure path for a brand-new path: no half-written target remains."""
    client, _, root, library_id, auth, fake = write_env
    mount = next(
        route for route in client.app.routes
        if getattr(route, "name", None) == "library-dav"
    ).app

    async def refuse(*args, **kwargs):
        from app.library.webdav import WriteError

        raise WriteError(503, "queue is closed")

    monkeypatch.setattr(mount, "_enqueue_upload", refuse)
    put = client.put(f"/dav/{library_id}/new.bin", content=b"new-bytes", auth=auth)

    assert put.status_code == 503, put.text
    assert not (root / "new.bin").exists()
    assert _rows(client, library_id, "new.bin") == []
    assert fake.deleted == []
    assert not list(root.glob(".*.upload"))


def test_move_into_itself_is_rejected_before_any_delete(write_env):
    client, _, root, library_id, auth, fake = write_env
    (root / "dir").mkdir()
    (root / "dir" / "keep.bin").write_bytes(b"keep")
    keep_id = _add_file(client, library_id, "dir/keep.bin", b"keep", 601)

    moved = client.request(
        "MOVE",
        f"/dav/{library_id}/dir",
        headers={"Destination": f"/dav/{library_id}/dir/inner"},
        auth=auth,
    )

    assert moved.status_code == 409, moved.text
    assert (root / "dir" / "keep.bin").read_bytes() == b"keep"
    assert _rows(client, library_id, "dir/keep.bin") == [keep_id]
    assert fake.deleted == []


def test_move_overwrite_of_indexed_destination_is_refused(write_env):
    client, _, root, library_id, auth, fake = write_env
    (root / "a.bin").write_bytes(b"AAA")
    (root / "b.bin").write_bytes(b"BBB")
    source = _add_file(client, library_id, "a.bin", b"AAA", 701)
    old_dest = _add_file(client, library_id, "b.bin", b"BBB", 702)

    moved = client.request(
        "MOVE",
        f"/dav/{library_id}/a.bin",
        headers={"Destination": f"/dav/{library_id}/b.bin"},
        auth=auth,
    )

    assert moved.status_code == 409, moved.text
    assert "refusing to overwrite an indexed destination" in moved.text
    assert (root / "a.bin").read_bytes() == b"AAA"
    assert (root / "b.bin").read_bytes() == b"BBB"
    assert _rows(client, library_id, "a.bin") == [source]
    assert _rows(client, library_id, "b.bin") == [old_dest]
    assert _part_ids(client, old_dest) == [702]
    assert fake.deleted == []


def test_move_refuses_a_destination_with_references_even_if_the_count_lies(write_env, monkeypatch):
    """The in-transaction guard is the last line: no MOVE may delete Telegram ids."""
    client, _, root, library_id, auth, fake = write_env
    (root / "a.bin").write_bytes(b"AAA")
    (root / "b.bin").write_bytes(b"BBB")
    source = _add_file(client, library_id, "a.bin", b"AAA", 701)
    old_dest = _add_file(client, library_id, "b.bin", b"BBB", 702)
    mount = next(
        route for route in client.app.routes
        if getattr(route, "name", None) == "library-dav"
    ).app

    async def lie(*args, **kwargs):
        return False

    monkeypatch.setattr(mount, "_indexed_parts", lie)
    moved = client.request(
        "MOVE",
        f"/dav/{library_id}/a.bin",
        headers={"Destination": f"/dav/{library_id}/b.bin"},
        auth=auth,
    )

    assert moved.status_code == 409, moved.text
    assert "Telegram references" in moved.text
    assert (root / "a.bin").read_bytes() == b"AAA"
    assert (root / "b.bin").read_bytes() == b"BBB"
    assert _rows(client, library_id, "a.bin") == [source]
    assert _rows(client, library_id, "b.bin") == [old_dest]
    assert _part_ids(client, old_dest) == [702]
    assert fake.deleted == []
