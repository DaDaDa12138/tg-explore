"""AUD-020: Telegram deletes are committed as durable intents before the index
is touched, shared messages are reference-protected, and a crash between the
remote delete and the index close is repaired on worker start."""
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
    LibraryCleanup,
    LibraryFile,
    LibraryPart,
)
from sqlalchemy import select


class _Client:
    def __init__(self, fail: bool = False):
        self.deleted: list[int] = []
        self.fail = fail

    async def delete_messages(self, peer, ids):
        if self.fail:
            raise RuntimeError("telegram is down")
        self.deleted.extend(int(i) for i in ids)


def _seed(client, root: Path) -> int:
    async def run():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550920", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=920001,
                access_hash=1,
                title="Cleanup channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Cleanup library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=920001,
                channel_access_hash=1,
                channel_title="Cleanup channel",
                verify_mode="sample",
                root=str(root),
                writable=True,
            )
            session.add(library)
            await session.flush()
            return int(library.id)

    return client.portal.call(run)


def _add_file(client, library_id: int, rel: str, payload: bytes, message_id: int) -> int:
    async def run():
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

    return client.portal.call(run)


def _cleanups(client) -> list[tuple[int, str, int, list[int]]]:
    async def run():
        async with client.app.state.db.read() as session:
            rows = (
                await session.execute(select(LibraryCleanup).order_by(LibraryCleanup.id))
            ).scalars()
            return [(r.id, r.state, r.attempts, list(r.message_ids or [])) for r in rows]

    return client.portal.call(run)


def _rows(client, library_id: int, rel: str) -> list[int]:
    async def run():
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

    return client.portal.call(run)


def _part_ids(client, file_id: int) -> list[int]:
    async def run():
        async with client.app.state.db.read() as session:
            return list(
                (
                    await session.execute(
                        select(LibraryPart.message_id).where(LibraryPart.file_id == file_id)
                    )
                ).scalars().all()
            )

    return client.portal.call(run)


@pytest.fixture()
def env(client, admin, tmp_path):
    library_id = _seed(client, tmp_path)
    client.portal.call(client.app.state.library_worker.stop)
    client.app.state.settings.library_write_enabled = True
    fake = _Client()
    client.app.state.runtimes.get = lambda account_id: SimpleNamespace(client=fake)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    return client, tmp_path, library_id, ("dav", token), fake


def test_delete_writes_intent_and_closes_the_index(env):
    client, root, library_id, auth, fake = env
    (root / "gone.bin").write_bytes(b"bytes")
    file_id = _add_file(client, library_id, "gone.bin", b"bytes", 801)

    deleted = client.delete(f"/dav/{library_id}/gone.bin", auth=auth)

    assert deleted.status_code == 204, deleted.text
    assert fake.deleted == [801]
    assert _rows(client, library_id, "gone.bin") == []
    assert _part_ids(client, file_id) == []
    assert _cleanups(client) == [(1, "done", 0, [])]


def test_failed_telegram_delete_keeps_the_index_and_the_intent(env):
    client, root, library_id, auth, fake = env
    fake.fail = True
    (root / "keep.bin").write_bytes(b"bytes")
    file_id = _add_file(client, library_id, "keep.bin", b"bytes", 802)

    deleted = client.delete(f"/dav/{library_id}/keep.bin", auth=auth)

    assert deleted.status_code == 502, deleted.text
    assert _rows(client, library_id, "keep.bin") == [file_id]
    assert _part_ids(client, file_id) == [802]
    cleanup = _cleanups(client)[0]
    assert cleanup[1] == "failed" and cleanup[2] == 1
    assert cleanup[3] == [802], "the pending intent must keep the ids for retry"


def test_shared_message_is_not_deleted_for_one_row(env):
    client, root, library_id, auth, fake = env
    (root / "a.bin").write_bytes(b"AB")
    (root / "b.bin").write_bytes(b"AB")
    _add_file(client, library_id, "a.bin", b"AB", 803)
    second = _add_file(client, library_id, "b.bin", b"AB", 803)

    deleted = client.delete(f"/dav/{library_id}/a.bin", auth=auth)

    assert deleted.status_code == 204, deleted.text
    assert fake.deleted == [], "a message referenced by another row must survive"
    assert _rows(client, library_id, "a.bin") == []
    assert _rows(client, library_id, "b.bin") == [second]
    assert _part_ids(client, second) == [803]
    assert _cleanups(client) == [(1, "done", 0, [])]


def test_recovery_finishes_a_crash_between_delete_and_index_close(env):
    client, root, library_id, auth, fake = env
    file_id = _add_file(client, library_id, "crash.bin", b"bytes", 804)

    async def crash_intent():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryCleanup(
                    library_id=library_id,
                    file_id=file_id,
                    account_id=1,
                    channel_id=920001,
                    channel_access_hash=1,
                    message_ids=[804],
                    state="pending",
                )
            )

    client.portal.call(crash_intent)
    client.portal.call(client.app.state.library_worker._recover_cleanups)

    assert fake.deleted == [804]
    assert _rows(client, library_id, "crash.bin") == []
    assert _part_ids(client, file_id) == []
    assert _cleanups(client) == [(1, "done", 0, [])]


def test_recovery_keeps_the_intent_when_telegram_still_fails(env):
    client, root, library_id, auth, fake = env
    fake.fail = True
    file_id = _add_file(client, library_id, "retry.bin", b"bytes", 805)

    async def crash_intent():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryCleanup(
                    library_id=library_id,
                    file_id=file_id,
                    account_id=1,
                    channel_id=920001,
                    channel_access_hash=1,
                    message_ids=[805],
                    state="pending",
                )
            )

    client.portal.call(crash_intent)
    client.portal.call(client.app.state.library_worker._recover_cleanups)

    assert _rows(client, library_id, "retry.bin") == [file_id]
    cleanup = _cleanups(client)[0]
    assert cleanup[1] == "failed" and cleanup[2] == 1
    assert cleanup[3] == [805]
