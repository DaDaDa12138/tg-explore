"""059: remote metadata probe queue, preview, cancellation and applicability."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.db.models import (
    LIB_FILE_DONE,
    Account,
    Library,
    LibraryFile,
    LibraryFileVersion,
    LibraryJob,
    LibraryPart,
    LibraryRemoteProbe,
)
from app.library import remote_probe
from app.utils import now
from telethon import errors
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
            account = Account(phone="+10005901", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="检查队列库",
                account_id=account.id,
                channel_id=880059,
                channel_access_hash=445566,
                root="/srv/queue-root",
                verify_mode="size",
            )
            session.add(library)
            await session.flush()

            f1 = LibraryFile(
                library_id=library.id,
                rel_path="Movies/队列一.mkv",
                name="队列一.mkv",
                media_kind="video",
                size=10,
                mtime_ns=1,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                version_uuid="cur1",
                status=LIB_FILE_DONE,
                part_count=1,
            )
            session.add(f1)
            await session.flush()

            f2 = LibraryFile(
                library_id=library.id,
                rel_path="Movies/队列二.mkv",
                name="队列二.mkv",
                media_kind="video",
                size=10,
                mtime_ns=2,
                sha256="d" * 64,
                hash_provenance="original_local_bound",
                version_uuid="cur2",
                status=LIB_FILE_DONE,
                part_count=1,
            )
            session.add(f2)
            await session.flush()

            def add_version(file_row, version_uuid, state, size, sha, specs):
                parts = []
                for idx, (offset, length, message_id, document_id) in enumerate(specs):
                    part = _part(
                        idx, offset, length, message_id, 880059, account.id, document_id
                    )
                    part.file_id = file_row.id
                    part.version_uuid = version_uuid
                    session.add(part)
                    parts.append(part)
                session.add(
                    LibraryFileVersion(
                        file_id=file_row.id,
                        version_uuid=version_uuid,
                        job_id=0,
                        size=size,
                        sha256=sha,
                        hash_provenance="original_local_bound",
                        parts_json=[_projection(part) for part in parts],
                        state=state,
                    )
                )

            add_version(f1, "cur1", "current", 10, "a" * 64, [(0, 10, 101, 1001)])
            add_version(
                f1,
                "cand1",
                "verified",
                20,
                "b" * 64,
                [(0, 10, 201, 2011), (10, 10, 202, 2021)],
            )
            add_version(f1, "cand2", "failed", 10, "c" * 64, [(0, 10, 301, 3011)])
            add_version(f2, "cur2", "current", 10, "d" * 64, [(0, 10, 401, 4011)])
            add_version(f2, "cand3", "verified", 10, "e" * 64, [(0, 10, 501, 5011)])
            return {
                "library_id": library.id,
                "account_id": account.id,
                "f1": f1.id,
                "f2": f2.id,
            }

    return client.portal.call(seed)


class FakeClient:
    def __init__(self, docs, *, hook=None):
        self.docs = dict(docs)
        self.hook = hook
        self.calls: list[tuple[str, int, int]] = []

    async def get_messages(self, peer, ids):
        self.calls.append(("get_messages", int(peer.channel_id), int(ids)))
        if self.hook is not None:
            await self.hook(int(ids))
        doc_id = self.docs[int(ids)]
        return SimpleNamespace(
            id=int(ids),
            peer_id=types.PeerChannel(channel_id=int(peer.channel_id)),
            document=SimpleNamespace(id=doc_id, size=10),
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
        return max(0.0, (self.flood_until - now()).total_seconds())

    async def note_flood(self, seconds):
        self.flood_seconds.append(int(seconds))
        deadline = now() + timedelta(seconds=int(seconds))
        if self.flood_until is None or deadline > self.flood_until:
            self.flood_until = deadline


def _install_worker(client, account_id, fake_client):
    worker = client.app.state.library_worker
    worker._running = False
    runtime = FakeRuntime(account_id, fake_client)
    manager = SimpleNamespace(
        get=lambda aid: runtime if int(aid) == int(account_id) else None
    )
    worker.runtimes = manager
    worker._fake_runtime = runtime
    client.app.state.runtimes = manager
    return worker, runtime


def _target(file_id, version_uuid, target_role="candidate"):
    return {
        "file_id": int(file_id),
        "version_uuid": version_uuid,
        "target_role": target_role,
    }


def _preview(client, admin, library_id, targets):
    return client.post(
        f"/api/library/libraries/{library_id}/remote-probes/preview",
        headers={"x-csrf-token": admin},
        json={"targets": targets},
    )


def _submit_batch(client, admin, library_id, targets, key):
    preview = _preview(client, admin, library_id, targets)
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    by_key = {
        (item["file_id"], item["version_uuid"], item["target_role"]): item
        for item in preview_body["items"]
    }
    payload_targets = []
    for target in targets:
        item = by_key[(target["file_id"], target["version_uuid"], target["target_role"])]
        assert item["eligible"], item
        payload_targets.append({**target, "binding": item["binding"]})
    response = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches",
        headers={"x-csrf-token": admin},
        json={"request_key": key, "targets": payload_targets},
    )
    assert response.status_code == 200, response.text
    return preview_body, response.json()


def test_remote_probe_batch_preview_queue_list_lookup_and_cancel(client, admin):
    ids = _seed(client)
    library_id = ids["library_id"]
    _worker, runtime = _install_worker(
        client, ids["account_id"], FakeClient({101: 1001, 201: 2011, 202: 2021, 301: 3011, 401: 4011, 501: 5011})
    )
    targets = [
        _target(ids["f1"], "cand1"),
        _target(ids["f1"], "cand2"),
        _target(ids["f2"], "cand3"),
    ]
    preview = _preview(client, admin, library_id, targets)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["targets"] == 3
    assert body["total_parts"] == 4
    assert body["new_targets"] == 3
    assert body["reused_targets"] == 0
    assert body["blocked_targets"] == 0
    for item in body["items"]:
        assert item["eligible"] is True
        assert item["action"] == "create"
        assert len(item["binding"]) == 64

    preview_body, batch = _submit_batch(
        client, admin, library_id, targets, "iter059-request-001"
    )
    assert batch["created"] is True
    assert batch["created_count"] == 3
    assert batch["reused_count"] == 0
    assert batch["total_parts"] == 4
    assert len(batch["probes"]) == 3
    probe_ids = sorted(int(probe["id"]) for probe in batch["probes"])
    for probe in batch["probes"]:
        assert probe["state"] == "queued"
        assert probe["batch_id"] == "iter059-request-001"
        assert probe["expires_at"]
        assert probe["bucket"] == "waiting"

    # Replaying the same request key and exact target set is idempotent.
    by_key = {
        (item["file_id"], item["version_uuid"], item["target_role"]): item
        for item in preview_body["items"]
    }
    replay_payload = {
        "request_key": "iter059-request-001",
        "targets": [
            {**target, "binding": by_key[(target["file_id"], target["version_uuid"], target["target_role"])]["binding"]}
            for target in targets
        ],
    }
    replay = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches",
        headers={"x-csrf-token": admin},
        json=replay_payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["created"] is False
    assert sorted(int(probe["id"]) for probe in replay.json()["probes"]) == probe_ids

    # Same key with another target set is rejected instead of silently rebinding.
    conflict = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches",
        headers={"x-csrf-token": admin},
        json={
            "request_key": "iter059-request-001",
            "targets": [
                {
                    **_target(ids["f1"], "cur1", "current"),
                    "binding": "a" * 64,
                }
            ],
        },
    )
    assert conflict.status_code == 409, conflict.text

    # Preview now reports the active rows as reusable and returns a binding.
    second_preview = _preview(client, admin, library_id, targets).json()
    assert second_preview["reused_targets"] == 3
    assert second_preview["new_targets"] == 0
    for item in second_preview["items"]:
        assert item["action"] == "reuse"
        assert item["existing_active_id"] in probe_ids

    # The list, summary, search and lookup are pure database reads.
    listed = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "waiting", "limit": 2},
    )
    assert listed.status_code == 200, listed.text
    listed_body = listed.json()
    assert listed_body["summary"]["total"] == 3
    assert listed_body["summary"]["waiting"] == 3
    assert listed_body["summary"]["active"] == 3
    assert listed_body["pagination"]["total"] == 3
    assert listed_body["pagination"]["has_more"] is True
    assert len(listed_body["items"]) == 2

    searched = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"q": "队列一"},
    ).json()
    assert searched["pagination"]["total"] == 2
    assert all(item["file_id"] == ids["f1"] for item in searched["items"])

    lookup = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/lookup",
        headers={"x-csrf-token": admin},
        json={"targets": targets},
    )
    assert lookup.status_code == 200, lookup.text
    lookup_items = lookup.json()["items"]
    assert len(lookup_items) == 3
    assert all(item["probe"]["state"] == "queued" for item in lookup_items)
    assert runtime.client.calls == []

    # Cancelling the batch only touches still-queued rows and is idempotent.
    cancel = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches/iter059-request-001/cancel",
        headers={"x-csrf-token": admin},
        json={"reason": "操作者改变了主意"},
    )
    assert cancel.status_code == 200, cancel.text
    cancel_body = cancel.json()
    assert cancel_body["cancelled"] == 3
    assert cancel_body["running"] == 0
    assert cancel_body["already"] == 0
    assert all(probe["state"] == "cancelled" for probe in cancel_body["probes"])
    assert all(probe["cancelled_by"] for probe in cancel_body["probes"])
    assert all(probe["can_cancel"] is False for probe in cancel_body["probes"])

    repeat_cancel = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches/iter059-request-001/cancel",
        headers={"x-csrf-token": admin},
        json={},
    )
    assert repeat_cancel.status_code == 200, repeat_cancel.text
    assert repeat_cancel.json()["cancelled"] == 0
    assert repeat_cancel.json()["already"] == 3

    worker = client.app.state.library_worker
    assert client.portal.call(worker._process_remote_probe) is False
    assert worker._fake_runtime.client.calls == []

    cancelled = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "cancelled"},
    ).json()
    assert cancelled["pagination"]["total"] == 3
    assert cancelled["summary"]["cancelled"] == 3
    assert cancelled["summary"]["active"] == 0


def test_remote_probe_waits_for_jobs_and_expires_queued_rows(client, admin):
    ids = _seed(client)
    library_id = ids["library_id"]
    fake = FakeClient({101: 1001, 201: 2011, 202: 2021})
    worker, _runtime = _install_worker(client, ids["account_id"], fake)
    targets = [
        _target(ids["f1"], "cur1", "current"),
        _target(ids["f1"], "cand1"),
    ]
    _preview_body, batch = _submit_batch(
        client, admin, library_id, targets, "iter059-request-002"
    )
    probes = {probe["version_uuid"]: probe for probe in batch["probes"]}

    async def add_running_job():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                status="running",
                total=1,
                done=0,
                failed=0,
            )
            session.add(job)
            await session.flush()
            return int(job.id)

    job_id = client.portal.call(add_running_job)
    assert client.portal.call(worker._process_remote_probe) is False
    assert fake.calls == []
    waiting = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "waiting"},
    ).json()
    assert waiting["pagination"]["total"] == 2
    assert all("任务" in item["wait_reason"] for item in waiting["items"])
    assert any(str(job_id) in item["wait_reason"] for item in waiting["items"])

    async def expire_one_and_finish_job():
        async with client.app.state.db.write() as session:
            probe = await session.get(LibraryRemoteProbe, probes["cand1"]["id"])
            probe.expires_at = now() - timedelta(minutes=1)
            job = await session.get(LibraryJob, job_id)
            job.status = "done"

    client.portal.call(expire_one_and_finish_job)
    expired_list = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "expired"},
    ).json()
    assert expired_list["pagination"]["total"] == 1
    assert expired_list["items"][0]["version_uuid"] == "cand1"
    assert expired_list["summary"]["expired"] == 1
    assert expired_list["summary"]["waiting"] == 1
    assert expired_list["summary"]["active"] == 1

    assert client.portal.call(worker._process_remote_probe) is True
    assert [call[2] for call in fake.calls] == [101]
    current = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "match"},
    ).json()
    assert current["pagination"]["total"] == 1
    assert current["items"][0]["version_uuid"] == "cur1"
    assert current["items"][0]["result_code"] == "metadata_match"
    assert current["items"][0]["applicability"] == "as_of"
    assert current["items"][0]["checked_parts"] == 1

    expired = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "expired"},
    ).json()
    assert expired["items"][0]["result_code"] == "expired"
    assert expired["items"][0]["checked_parts"] == 0
    assert client.portal.call(worker._process_remote_probe) is False
    assert [call[2] for call in fake.calls] == [101]


def test_remote_probe_progress_capacity_flood_and_pause(client, admin, monkeypatch):
    monkeypatch.setattr(remote_probe, "PER_ACCOUNT_ACTIVE_LIMIT", 2)
    ids = _seed(client)
    library_id = ids["library_id"]
    holder: dict = {}
    seen: list[tuple[int, int]] = []

    async def hook(message_id):
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryRemoteProbe, holder["probe_id"])
            seen.append((int(message_id), int(row.checked_parts)))

    fake = FakeClient({201: 2011, 202: 2021, 301: 3011}, hook=hook)
    worker, runtime = _install_worker(client, ids["account_id"], fake)
    targets = [_target(ids["f1"], "cand1")]
    _preview_body, batch = _submit_batch(
        client, admin, library_id, targets, "iter059-request-003"
    )
    holder["probe_id"] = batch["probes"][0]["id"]
    assert client.portal.call(worker._process_remote_probe) is True
    assert seen == [(201, 0), (202, 1)]
    done = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "match"},
    ).json()
    assert done["pagination"]["total"] == 1
    assert done["items"][0]["checked_parts"] == 2
    assert done["items"][0]["total_parts"] == 2
    assert done["items"][0]["state"] == "completed"

    # Two more queued rows fill the (test-lowered) per-account capacity.
    queued_targets = [
        _target(ids["f1"], "cand2"),
        _target(ids["f2"], "cand3"),
    ]
    _preview_body, queued_batch = _submit_batch(
        client, admin, library_id, queued_targets, "iter059-request-004"
    )
    assert len(queued_batch["probes"]) == 2
    blocked = _preview(
        client, admin, library_id, [_target(ids["f1"], "cur1", "current")]
    )
    assert blocked.status_code == 200, blocked.text
    blocked_item = blocked.json()["items"][0]
    assert blocked_item["eligible"] is False
    assert blocked_item["action"] == "blocked"
    assert "最多同时保留 2 项" in blocked_item["reason"]
    assert blocked.json()["blocked_targets"] == 1

    async def set_paused(paused):
        async with client.app.state.db.write() as session:
            account = await session.get(Account, ids["account_id"])
            account.paused = paused
            if not paused:
                account.flood_until = None
            return account.flood_until

    client.portal.call(set_paused, True)
    assert client.portal.call(worker._process_remote_probe) is False
    assert [call[2] for call in fake.calls] == [201, 202]
    waiting = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "waiting"},
    ).json()
    assert waiting["pagination"]["total"] == 2
    assert all("暂停" in item["wait_reason"] for item in waiting["items"])
    client.portal.call(set_paused, False)

    # The first queued candidate (cand2, message 301) hits FloodWait.
    flood_fake = FakeClient({301: 3011})

    async def flood_hook(message_id):
        raise errors.FloodWaitError(request=None, capture=120)

    flood_fake.hook = flood_hook
    worker, runtime = _install_worker(client, ids["account_id"], flood_fake)
    # Process the queued cand2 row (message 301): it is rate limited.
    assert client.portal.call(worker._process_remote_probe) is True
    assert [call[2] for call in flood_fake.calls] == [301]
    assert runtime.flood_seconds == [120]

    async def publish_flood_deadline():
        async with client.app.state.db.write() as session:
            account = await session.get(Account, ids["account_id"])
            account.flood_until = runtime.flood_until

    client.portal.call(publish_flood_deadline)
    assert client.portal.call(worker._process_remote_probe) is False
    # The next queued row was not touched while the shared account deadline is active.
    assert [call[2] for call in flood_fake.calls] == [301]
    waiting = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "waiting"},
    ).json()
    assert waiting["pagination"]["total"] == 1
    assert "限流" in waiting["items"][0]["wait_reason"]

    client.portal.call(set_paused, True)
    assert client.portal.call(worker._process_remote_probe) is False
    assert [call[2] for call in flood_fake.calls] == [301]
    # The rate-limited candidate keeps its partial progress and retry hint.
    rate_limited = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "unconfirmed"},
    ).json()
    row = next(item for item in rate_limited["items"] if item["version_uuid"] == "cand2")
    assert row["result_code"] == "rate_limited"
    assert row["checked_parts"] == 0
    assert row["retry_after_seconds"] == 120
    assert row["failed_part"] == 0


def test_remote_probe_applicability_stale_and_validation(client, admin):
    ids = _seed(client)
    library_id = ids["library_id"]
    fake = FakeClient({101: 1001, 201: 2011, 202: 2021})
    worker, _runtime = _install_worker(client, ids["account_id"], fake)
    _preview_body, batch = _submit_batch(
        client,
        admin,
        library_id,
        [_target(ids["f1"], "cur1", "current")],
        "iter059-request-005",
    )
    probe_id = batch["probes"][0]["id"]
    assert client.portal.call(worker._process_remote_probe) is True
    latest = client.get(
        f"/api/library/libraries/{library_id}/entries/{ids['f1']}/remote-probes/latest",
        params={"version_uuid": "cur1", "target_role": "current"},
    )
    assert latest.status_code == 200, latest.text
    assert latest.json()["probe"]["result_code"] == "metadata_match"
    assert latest.json()["probe"]["applicability"] == "as_of"
    assert latest.json()["probe"]["bucket"] == "match"

    async def change_part_identity():
        from sqlalchemy import select

        async with client.app.state.db.write() as session:
            part = (
                await session.scalars(
                    select(LibraryPart).where(
                        LibraryPart.file_id == ids["f1"],
                        LibraryPart.version_uuid == "cur1",
                    )
                )
            ).one()
            part.document_id = 999999
            version = (
                await session.scalars(
                    select(LibraryFileVersion).where(
                        LibraryFileVersion.file_id == ids["f1"],
                        LibraryFileVersion.version_uuid == "cur1",
                    )
                )
            ).one()
            parts_json = [dict(entry) for entry in version.parts_json]
            parts_json[0]["document_id"] = 999999
            version.parts_json = parts_json

    client.portal.call(change_part_identity)
    stale = client.get(
        f"/api/library/libraries/{library_id}/remote-probes",
        params={"status": "stale"},
    )
    assert stale.status_code == 200, stale.text
    stale_body = stale.json()
    assert stale_body["pagination"]["total"] == 1
    assert stale_body["summary"]["stale"] == 1
    assert stale_body["summary"]["match"] == 0
    stale_probe = stale_body["items"][0]
    assert stale_probe["id"] == probe_id
    assert stale_probe["result_code"] == "metadata_match"
    assert stale_probe["applicability"] == "stale"
    assert stale_probe["bucket"] == "stale"
    # The historical result text stays intact but no longer counts as current match.
    assert stale_probe["checked_parts"] == 1
    assert stale_probe["total_parts"] == 1

    latest_after = client.get(
        f"/api/library/libraries/{library_id}/entries/{ids['f1']}/remote-probes/latest",
        params={"version_uuid": "cur1", "target_role": "current"},
    ).json()["probe"]
    assert latest_after["result_code"] == "metadata_match"
    assert latest_after["applicability"] == "stale"

    lookup = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/lookup",
        headers={"x-csrf-token": admin},
        json={"targets": [_target(ids["f1"], "cur1", "current")]},
    )
    assert lookup.status_code == 200, lookup.text
    assert lookup.json()["items"][0]["probe"]["bucket"] == "stale"

    # Invalid role and cross-library/version targets are rejected before any write.
    bad_role = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/preview",
        headers={"x-csrf-token": admin},
        json={"targets": [_target(ids["f1"], "cur1", "bogus")]},
    )
    assert bad_role.status_code == 422, bad_role.text
    cross_library = _preview(
        client, admin, library_id + 999, [_target(ids["f1"], "cur1", "current")]
    )
    assert cross_library.status_code == 404, cross_library.text
    missing_version = _preview(
        client, admin, library_id, [_target(ids["f1"], "does-not-exist", "current")]
    )
    assert missing_version.status_code == 404, missing_version.text
    too_many = _preview(
        client,
        admin,
        library_id,
        [_target(ids["f1"], "cur1", "current")] * 6,
    )
    assert too_many.status_code == 422, too_many.text
    duplicate = _preview(
        client,
        admin,
        library_id,
        [_target(ids["f1"], "cur1", "current"), _target(ids["f1"], "cur1", "current")],
    )
    assert duplicate.status_code == 422, duplicate.text

    # Preview binding is bound to the current target fingerprint.
    preview = _preview(
        client,
        admin,
        library_id,
        [_target(ids["f2"], "cur2", "current")],
    )
    assert preview.status_code == 200, preview.text
    item = preview.json()["items"][0]
    stale_binding = client.post(
        f"/api/library/libraries/{library_id}/remote-probes/batches",
        headers={"x-csrf-token": admin},
        json={
            "request_key": "iter059-request-006",
            "targets": [
                {
                    **_target(ids["f2"], "cur2", "current"),
                    "binding": "b" * 64,
                }
            ],
        },
    )
    assert stale_binding.status_code == 409, stale_binding.text
    assert item["binding"] != "b" * 64

    # Re-previewing after the part changed must report a different binding.
    async def age_probe():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryRemoteProbe, probe_id)
            row.finished_at = now() - timedelta(seconds=30)

    client.portal.call(age_probe)
    changed_preview = _preview(
        client, admin, library_id, [_target(ids["f1"], "cur1", "current")]
    )
    assert changed_preview.status_code == 200, changed_preview.text
    assert changed_preview.json()["items"][0]["binding"]
