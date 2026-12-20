"""058: exact-version, metadata-only remote probes and receipt identity."""
from __future__ import annotations

from types import SimpleNamespace

from app.db.models import (
    LIB_FILE_DONE,
    Account,
    Library,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryPart,
    LibraryRemoteProbe,
)
from telethon.tl import types


def _part(idx, offset, length, message_id, channel_id, account_id, document_id):
    return LibraryPart(
        idx=idx,
        offset=offset,
        length=length,
        message_id=message_id,
        channel_id=channel_id,
        remote_account_id=account_id,
        document_id=document_id,
        document_size=length,
        version_uuid="",
    )


def _projection(part: LibraryPart) -> dict:
    return {
        "idx": part.idx,
        "offset": part.offset,
        "length": part.length,
        "message_id": part.message_id,
        "channel_id": part.channel_id,
        "remote_account_id": part.remote_account_id,
        "document_id": part.document_id,
        "document_size": part.document_size,
    }


def _seed(client):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10005801", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="远端元数据检查库",
                account_id=account.id,
                channel_id=880058,
                channel_access_hash=445566,
                root="/srv/secret-root",
                verify_mode="size",
            )
            session.add(library)
            await session.flush()
            file_row = LibraryFile(
                library_id=library.id,
                rel_path="Movies/精确版本.mkv",
                name="精确版本.mkv",
                media_kind="video",
                size=10,
                mtime_ns=1,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                version_uuid="cur1",
                status=LIB_FILE_DONE,
                part_count=1,
            )
            session.add(file_row)
            await session.flush()
            current_part = _part(0, 0, 10, 101, 880058, account.id, 1001)
            cand_part_0 = _part(0, 0, 10, 201, 880058, account.id, 2011)
            cand_part_1 = _part(1, 10, 10, 202, 880058, account.id, 2021)
            for part in (current_part, cand_part_0, cand_part_1):
                part.file_id = file_row.id
            current_part.version_uuid = "cur1"
            cand_part_0.version_uuid = "cand1"
            cand_part_1.version_uuid = "cand1"
            session.add_all([current_part, cand_part_0, cand_part_1])
            session.add_all([
                LibraryFileVersion(
                    file_id=file_row.id, version_uuid="cur1", job_id=0,
                    size=10, sha256="a" * 64,
                    hash_provenance="original_local_bound",
                    parts_json=[_projection(current_part)], state="current",
                ),
                LibraryFileVersion(
                    file_id=file_row.id, version_uuid="cand1", job_id=0,
                    size=20, sha256="b" * 64,
                    hash_provenance="original_local_bound",
                    parts_json=[
                        _projection(cand_part_0), _projection(cand_part_1)
                    ],
                    state="verified",
                ),
            ])
            return library.id, file_row.id, account.id
    return client.portal.call(seed)


class FakeClient:
    def __init__(self, docs, *, none_ids=(), bad_size=None, hook=None):
        self.docs = dict(docs)
        self.none_ids = set(none_ids)
        self.bad_size = dict(bad_size or {})
        self.hook = hook
        self.calls: list[tuple[str, int, int]] = []

    async def get_messages(self, peer, ids):
        self.calls.append(("get_messages", int(peer.channel_id), int(ids)))
        if self.hook is not None:
            await self.hook(int(ids))
        if int(ids) in self.none_ids:
            return None
        doc_id = self.docs[int(ids)]
        return SimpleNamespace(
            id=int(ids),
            peer_id=types.PeerChannel(channel_id=int(peer.channel_id)),
            document=SimpleNamespace(
                id=doc_id, size=self.bad_size.get(int(ids), 10)
            ),
        )


class FakeRuntime:
    def __init__(self, account_id, client):
        self.account_id = account_id
        self.client = client
        self.flood_until = None
        self.flood_seconds: list[int] = []

    def throttled_for(self):
        if self.flood_until is None:
            return 0.0
        from app.utils import now

        return max(0.0, (self.flood_until - now()).total_seconds())

    async def note_flood(self, seconds):
        from datetime import timedelta

        from app.utils import now

        self.flood_seconds.append(int(seconds))
        deadline = now() + timedelta(seconds=int(seconds))
        if self.flood_until is None or deadline > self.flood_until:
            self.flood_until = deadline


def _install_worker(client, account_id, fake_client, *, running_state=False):
    worker = client.app.state.library_worker
    worker._running = False
    runtime = FakeRuntime(account_id, fake_client)
    worker.runtimes = SimpleNamespace(get=lambda aid: runtime if int(aid) == int(account_id) else None)
    worker._fake_runtime = runtime
    return worker


def test_remote_probe_queue_dedupe_cooldown_and_metadata_only_journey(client, admin):
    library_id, file_id, account_id = _seed(client)
    fake = FakeClient({201: 2011, 202: 2021})
    worker = _install_worker(client, account_id, fake)
    headers = {"x-csrf-token": admin}
    url = f"/api/library/libraries/{library_id}/entries/{file_id}/remote-probes"

    queued = client.post(url, headers=headers, json={"version_uuid": "cand1", "target_role": "candidate"})
    assert queued.status_code == 202, queued.text
    first = queued.json()
    assert first["state"] == "queued"
    assert first["total_parts"] == 2
    assert first["checked_parts"] == 0

    duplicate = client.post(url, headers=headers, json={"version_uuid": "cand1", "target_role": "candidate"})
    assert duplicate.status_code == 202
    assert duplicate.json()["id"] == first["id"]
    assert duplicate.json()["reused"] is True

    # 059 allows up to five bounded active probes per account; this test keeps
    # its original single-target scope so saved-state assertions stay focused.

    assert client.portal.call(worker._process_remote_probe) is True
    assert fake.calls == [("get_messages", 880058, 201), ("get_messages", 880058, 202)]

    latest = client.get(url + "/latest", params={"version_uuid": "cand1"}).json()["probe"]
    assert latest["state"] == "completed"
    assert latest["result_code"] == "metadata_match"
    assert latest["checked_parts"] == 2
    assert latest["total_parts"] == 2
    assert latest["failed_part"] is None
    assert "已核对 2/2" in latest["detail"]
    assert "/srv" not in latest["detail"] and "201" not in latest["detail"]

    # Reading saved state never touches Telegram, including for another version.
    before = list(fake.calls)
    current_latest = client.get(url + "/latest", params={"version_uuid": "cur1"})
    assert current_latest.status_code == 200
    assert current_latest.json()["probe"] is None
    fetched = client.get(f"{url}/{first['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == first["id"]
    assert fake.calls == before

    # The probe leaves archive/current/check evidence completely untouched.
    async def inspect():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            assert row.version_uuid == "cur1"
            assert row.size == 10 and row.sha256 == "a" * 64
            checks = (await session.execute(
                LibraryFileCheck.__table__.select().where(LibraryFileCheck.file_id == file_id)
            )).all()
            assert checks == []
    client.portal.call(inspect)

    cooled = client.post(url, headers=headers, json={"version_uuid": "cand1", "target_role": "candidate"})
    assert cooled.status_code == 409
    assert "刚完成" in cooled.json()["detail"]


def test_remote_probe_missing_mismatch_interrupted_and_target_change(client, admin):
    library_id, file_id, account_id = _seed(client)
    headers = {"x-csrf-token": admin}
    url = f"/api/library/libraries/{library_id}/entries/{file_id}/remote-probes"

    # A missing remote message reports the exact first failing part.
    fake = FakeClient({201: 2011, 202: 2021}, none_ids={202})
    worker = _install_worker(client, account_id, fake)
    created = client.post(url, headers=headers, json={"version_uuid": "cand1", "target_role": "candidate"})
    assert created.status_code == 202
    assert client.portal.call(worker._process_remote_probe) is True
    probe = client.get(f"{url}/{created.json()['id']}").json()
    assert probe["state"] == "completed"
    assert probe["result_code"] == "missing"
    assert probe["checked_parts"] == 1 and probe["failed_part"] == 1
    assert "不存在" in probe["detail"] and "201" not in probe["detail"]

    # A document size mismatch is reported without any content assertion.
    fake2 = FakeClient({101: 1001}, bad_size={101: 11})
    worker = _install_worker(client, account_id, fake2)
    current = client.post(url, headers=headers, json={"version_uuid": "cur1", "target_role": "current"})
    assert current.status_code == 202
    assert client.portal.call(worker._process_remote_probe) is True
    probe = client.get(f"{url}/{current.json()['id']}").json()
    assert probe["result_code"] == "mismatch"
    assert probe["checked_parts"] == 0 and probe["failed_part"] == 0

    # A restart marks an in-flight probe interrupted rather than replaying it.
    async def make_running():
        async with client.app.state.db.write() as session:
            session.add(LibraryRemoteProbe(
                library_id=library_id, file_id=file_id, version_uuid="cur1",
                target_role="current", account_id=account_id, state="running",
                total_parts=1, layout_hash="x", target_fingerprint="y",
                attempt_count=1, created_by_name="admin",
            ))
    client.portal.call(make_running)
    client.portal.call(worker._recover_remote_probes)
    async def running_probe():
        async with client.app.state.db.read() as session:
            rows = (await session.execute(
                LibraryRemoteProbe.__table__.select().where(
                    LibraryRemoteProbe.state.in_(["running", "interrupted"])
                )
            )).all()
            return [(r.state, r.result_code) for r in rows]
    assert client.portal.call(running_probe) == [("interrupted", "interrupted")]

    # A target layout change during the network call invalidates the result at commit.
    async def mutate_layout(_message_id):
        async with client.app.state.db.write() as session:
            from sqlalchemy import select
            part = (await session.execute(
                select(LibraryPart).where(
                    LibraryPart.file_id == file_id,
                    LibraryPart.version_uuid == "cur1",
                )
            )).scalar_one()
            part.document_id = 9999

    async def expire_cooldowns():
        from datetime import datetime, timedelta, timezone
        async with client.app.state.db.write() as session:
            from sqlalchemy import update
            await session.execute(
                update(LibraryRemoteProbe).values(
                    finished_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
                )
            )
    client.portal.call(expire_cooldowns)
    fake3 = FakeClient({101: 1001}, hook=mutate_layout)
    worker = _install_worker(client, account_id, fake3)
    changed = client.post(url, headers=headers, json={"version_uuid": "cur1", "target_role": "current"})
    assert changed.status_code == 202, changed.text
    assert client.portal.call(worker._process_remote_probe) is True
    result = client.get(f"{url}/{changed.json()['id']}").json()
    assert result["state"] == "completed"
    assert result["result_code"] == "target_changed"
    assert result["checked_parts"] == 0 and result["failed_part"] is None


def test_remote_probe_waits_for_running_job_and_rejects_bad_targets(client, admin):
    library_id, file_id, account_id = _seed(client)
    headers = {"x-csrf-token": admin}
    url = f"/api/library/libraries/{library_id}/entries/{file_id}/remote-probes"
    fake = FakeClient({201: 2011, 202: 2021})
    worker = _install_worker(client, account_id, fake)

    async def add_job():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id, kind="upload", status="running",
                total=1, done=0, manifest_state="none", manifest_generation=0,
            )
            session.add(job)
            await session.flush()
            return job.id
    job_id = client.portal.call(add_job)
    queued = client.post(url, headers=headers, json={"version_uuid": "cand1", "target_role": "candidate"})
    assert queued.status_code == 202
    assert client.portal.call(worker._process_remote_probe) is False
    probe = client.get(f"{url}/{queued.json()['id']}").json()
    assert probe["state"] == "queued"
    assert fake.calls == []

    async def finish_job():
        async with client.app.state.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            job.status = "done"
    client.portal.call(finish_job)
    assert client.portal.call(worker._process_remote_probe) is True
    assert len(fake.calls) == 2

    # Wrong role, unknown exact version and a foreign library are rejected.
    assert client.post(url, headers=headers, json={"version_uuid": "cur1", "target_role": "candidate"}).status_code == 422
    assert client.post(url, headers=headers, json={"version_uuid": "nope", "target_role": "current"}).status_code == 404
    assert client.post(
        f"/api/library/libraries/{library_id + 9}/entries/{file_id}/remote-probes",
        headers=headers, json={"version_uuid": "cur1", "target_role": "current"},
    ).status_code == 404
    client.cookies.clear()
    assert client.post(
        url, headers=headers, json={"version_uuid": "cur1", "target_role": "current"}
    ).status_code == 401


def test_remote_probe_rejects_legacy_missing_identity(client, admin):
    library_id, file_id, account_id = _seed(client)
    headers = {"x-csrf-token": admin}
    async def drop_identity():
        async with client.app.state.db.write() as session:
            from sqlalchemy import update
            await session.execute(
                update(LibraryPart).where(
                    LibraryPart.file_id == file_id,
                    LibraryPart.version_uuid == "cur1",
                    LibraryPart.idx == 0,
                ).values(document_id=None, remote_account_id=None)
            )
            await session.execute(
                update(LibraryFileVersion).where(
                    LibraryFileVersion.file_id == file_id,
                    LibraryFileVersion.version_uuid == "cur1",
                ).values(parts_json=[{
                    "idx": 0, "offset": 0, "length": 10, "message_id": 101,
                    "channel_id": 880058, "remote_account_id": 0,
                    "document_id": 0, "document_size": 0,
                }])
            )
    client.portal.call(drop_identity)
    url = f"/api/library/libraries/{library_id}/entries/{file_id}/remote-probes"
    response = client.post(url, headers=headers, json={"version_uuid": "cur1", "target_role": "current"})
    assert response.status_code == 422
    assert "远端" in response.json()["detail"] or "文档" in response.json()["detail"]
    latest = client.get(url + "/latest", params={"version_uuid": "cur1"})
    assert latest.status_code == 200 and latest.json()["probe"] is None
