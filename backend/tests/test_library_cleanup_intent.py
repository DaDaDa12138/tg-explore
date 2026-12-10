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


def _add_file(
    client, library_id: int, rel: str, payload: bytes, message_id: int, channel_id: int = 920001
) -> int:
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
                    channel_id=channel_id,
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

    # Logical delete succeeded: the path is hidden, while the failed Telegram
    # batch stays in the durable intent for the worker.
    assert deleted.status_code == 204, deleted.text
    assert _rows(client, library_id, "keep.bin") == [file_id]
    assert _part_ids(client, file_id) == [802]
    cleanup = _cleanups(client)[0]
    assert cleanup[1] == "failed" and cleanup[2] == 1
    assert cleanup[3] == [802], "the pending intent must keep the ids for retry"


def test_failed_cleanup_hides_the_path_from_reads(env):
    client, root, library_id, auth, fake = env
    fake.fail = True
    (root / "hidden.bin").write_bytes(b"bytes")
    _add_file(client, library_id, "hidden.bin", b"bytes", 806)

    assert client.delete(f"/dav/{library_id}/hidden.bin", auth=auth).status_code == 204
    assert client.get(f"/dav/{library_id}/hidden.bin", auth=auth).status_code == 404
    listing = client.request(
        "PROPFIND",
        f"/dav/{library_id}/",
        headers={"Depth": "1"},
        auth=auth,
    )
    assert "hidden.bin" not in listing.text


def test_a_path_with_pending_cleanup_cannot_be_reused(env):
    client, root, library_id, auth, fake = env
    fake.fail = True
    (root / "busy.bin").write_bytes(b"old")
    _add_file(client, library_id, "busy.bin", b"old", 807)
    assert client.delete(f"/dav/{library_id}/busy.bin", auth=auth).status_code == 204

    response = client.put(f"/dav/{library_id}/busy.bin", content=b"new", auth=auth)

    assert response.status_code == 409, response.text
    # The local cache may already be gone; what matters is that the tombstoned
    # row still owns the path until its Telegram cleanup finishes.
    assert _rows(client, library_id, "busy.bin") == [1]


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


def test_recovery_rechecks_shared_messages_before_deleting(env):
    client, root, library_id, auth, fake = env
    (root / "crash.bin").write_bytes(b"bytes")
    (root / "owner.bin").write_bytes(b"bytes")
    file_id = _add_file(client, library_id, "crash.bin", b"bytes", 806)
    _add_file(client, library_id, "owner.bin", b"bytes", 806)

    async def crash_intent():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryCleanup(
                    library_id=library_id,
                    file_id=file_id,
                    account_id=1,
                    channel_id=920001,
                    channel_access_hash=1,
                    message_ids=[806],
                    state="pending",
                )
            )

    client.portal.call(crash_intent)
    client.portal.call(client.app.state.library_worker._recover_cleanups)

    assert fake.deleted == [], "a shared message must survive cleanup retry"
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


def _seed_second_library(client, root: Path, channel_id: int = 920002) -> int:
    async def run():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550921", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=channel_id,
                access_hash=2,
                title="Other channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Other library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=channel_id,
                channel_access_hash=2,
                channel_title="Other channel",
                verify_mode="sample",
                root=str(root / "other"),
                writable=True,
            )
            session.add(library)
            await session.flush()
            return int(library.id)

    return client.portal.call(run)


def test_same_message_id_in_another_channel_is_not_a_shared_reference(env):
    client, root, library_id, auth, fake = env
    (root / "a.bin").write_bytes(b"AB")
    _add_file(client, library_id, "a.bin", b"AB", 803, channel_id=920001)
    other = _seed_second_library(client, root)
    _add_file(client, other, "b.bin", b"AB", 803, channel_id=920002)

    deleted = client.delete(f"/dav/{library_id}/a.bin", auth=auth)

    assert deleted.status_code == 204, deleted.text
    assert fake.deleted == [803], "the numeric id belongs to this channel only"
    assert _rows(client, library_id, "a.bin") == []
    assert _rows(client, other, "b.bin") == [2]


def test_a_part_without_a_peer_is_never_deleted(env):
    client, root, library_id, auth, fake = env
    (root / "unknown.bin").write_bytes(b"AB")
    file_id = _add_file(client, library_id, "unknown.bin", b"AB", 804, channel_id=0)

    response = client.delete(f"/dav/{library_id}/unknown.bin", auth=auth)

    assert response.status_code == 409, response.text
    assert fake.deleted == []
    assert _rows(client, library_id, "unknown.bin") == [file_id]
    assert _part_ids(client, file_id) == [804]
