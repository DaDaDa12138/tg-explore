"""Read diagnostics: bounded process-local counters and scoped API."""
from __future__ import annotations

from app.db.models import Account, Destination, Library
from app.library.cache import MissingPart
from app.library.read_diagnostics import (
    ReadDiagnostics,
    classify_read_error,
)


def test_diagnostics_are_bounded_and_percentiles_need_enough_samples():
    diagnostics = ReadDiagnostics(max_scopes=2, max_recent=2, max_age_seconds=3600)
    for index in range(4):
        obs = diagnostics.begin_media(1, 2, range_start=index * 10, range_end=index * 10 + 10)
        obs.mark_server_first_body()
        obs.mark_reader_first_chunk()
        obs.note_upstream(5)
        obs.cache_hit()
        obs.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["media_requests"] == 4
    assert snap["summary"]["completed"] == 4
    assert snap["summary"]["first_byte_ms"]["samples"] == 4
    assert snap["summary"]["first_byte_ms"]["p50"] is None
    assert snap["summary"]["first_byte_ms"]["p95"] is None
    assert snap["summary"]["first_byte_ms"]["method"] == "fixed-histogram-upper-bound"
    assert len(snap["recent"]) == 2
    assert [item["id"] for item in snap["recent"]] == [3, 4]

    for _ in range(21):
        obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
        obs.mark_server_first_body()
        obs.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["first_byte_ms"]["samples"] == 25
    assert snap["summary"]["first_byte_ms"]["p50"] == 1.0
    assert snap["summary"]["first_byte_ms"]["p95"] == 1.0
    assert snap["summary"]["reader_first_chunk_ms"]["samples"] == 4
    assert len(snap["recent"]) == 2
    assert set(snap["summary"]["cache"]) == {"hits", "misses", "coalesced", "bypasses"}


def test_diagnostics_scope_isolation_and_rejections():
    diagnostics = ReadDiagnostics()
    diagnostics.record_metadata(1, 2, "PROPFIND")
    diagnostics.record_rejected(1, 2, error_code="invalid_range", range_start=0, range_end=10)
    diagnostics.record_metadata(3, 4, "HEAD")
    one = diagnostics.snapshot(1, 2)
    two = diagnostics.snapshot(3, 4)
    empty = diagnostics.snapshot(9, 9)
    assert one["summary"]["metadata_only_requests"] == 1
    assert one["summary"]["rejected_requests"] == 1
    assert one["summary"]["media_requests"] == 0
    assert one["summary"]["last_error"] == "invalid_range"
    assert two["summary"]["metadata_only_requests"] == 1
    assert two["summary"]["rejected_requests"] == 0
    assert empty["summary"]["media_requests"] == 0
    assert empty["summary"]["metadata_only_requests"] == 0
    assert "path" not in str(one["recent"]).lower()


def test_diagnostics_finish_is_idempotent_and_rolling_window_prunes_old_buckets():
    now = [1_700_000_000.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.fail("cancelled")
    obs.finish("cancelled", sent_bytes=0, expected_bytes=10)
    obs.finish("failed", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["cancelled"] == 1
    assert snap["summary"]["failed"] == 0
    assert snap["summary"]["active"] == 0

    # The scope is still alive (and could keep receiving requests), but the
    # old bucket must age out on its own.
    now[0] += 601
    pruned = diagnostics.snapshot(1, 2)
    assert pruned["summary"]["media_requests"] == 0
    assert pruned["recent"] == []


def test_diagnostics_never_store_tokens_paths_or_bodies():
    diagnostics = ReadDiagnostics()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=100)
    obs.note_upstream(100)
    obs.finish("complete", sent_bytes=100, expected_bytes=100)
    snap = diagnostics.snapshot(1, 2)
    rendered = repr(snap)
    for forbidden in ("token", "secret", "/movies/", "response_body", "payload"):
        assert forbidden not in rendered.lower()
    assert snap["process_local"] is True
    assert snap["shared_across_workers"] is False
    assert snap["technical"]["planner_engine"] == "python"


def test_classify_read_error_categories():
    assert classify_read_error(TimeoutError("upstream timed out")) == "upstream_timeout"
    assert classify_read_error(MissingPart("part 0 belongs to another account")) == "scope_mismatch"
    assert classify_read_error(MissingPart("gap at 10 before part 1")) == "invalid_range"
    assert classify_read_error(MissingPart("message 1 has no document")) == "identity_changed"
    assert (
        classify_read_error(MissingPart("part 0 document size does not match its range"))
        == "invalid_range"
    )
    assert (
        classify_read_error(MissingPart("message 1 document size changed"))
        == "identity_changed"
    )
    assert classify_read_error(MissingPart("short chunk at part 0 offset 0")) == "short_read"
    assert classify_read_error(MissingPart("part 0 ends at 10, before 11")) == "invalid_range"
    assert classify_read_error(MissingPart("account is not connected")) == "account_unavailable"
    assert classify_read_error(MissingPart("file has no uploaded parts")) == "invalid_range"


def _seed_library(client, account_id: int = 1) -> int:
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone=f"+1555{account_id:04d}", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777100 + account.id,
                access_hash=123,
                title="Diagnostics channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Diagnostics library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=destination.channel_id,
                channel_access_hash=123,
                channel_title=destination.title,
            )
            session.add(library)
            await session.flush()
            return int(library.id), int(account.id)

    return client.portal.call(seed)


def test_read_diagnostics_api_is_scoped_and_requires_auth(client, admin):
    library_id, account_id = _seed_library(client)
    response = client.get(f"/api/library/libraries/{library_id}/read-diagnostics?account_id={account_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == {"library_id": library_id, "account_id": account_id}
    assert body["summary"]["media_requests"] == 0
    assert body["technical"]["planner_engine"] == "python"

    mismatch = client.get(f"/api/library/libraries/{library_id}/read-diagnostics?account_id={account_id + 1}")
    assert mismatch.status_code == 403, mismatch.text
    missing = client.get("/api/library/libraries/999999/read-diagnostics")
    assert missing.status_code == 404, missing.text

    diagnostics = client.app.state.read_diagnostics
    diagnostics.record_metadata(library_id, account_id, "PROPFIND")
    obs = diagnostics.begin_media(library_id, account_id, range_start=0, range_end=10)
    obs.note_upstream(10)
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    refreshed = client.get(f"/api/library/libraries/{library_id}/read-diagnostics?account_id={account_id}")
    assert refreshed.status_code == 200
    data = refreshed.json()
    assert data["summary"]["media_requests"] == 1
    assert data["summary"]["metadata_only_requests"] == 1
    assert data["summary"]["bytes_sent"] == 10
    assert data["recent"][0]["range_start"] == 0
    assert "path" not in str(data["recent"]).lower()

    client.cookies.clear()
    unauth = client.get(f"/api/library/libraries/{library_id}/read-diagnostics")
    assert unauth.status_code == 401


def test_webdav_invalid_range_and_gap_do_not_call_telegram(client, admin, tmp_path):
    import hashlib

    from app.db.models import LIB_FILE_DONE, LibraryFile, LibraryPart

    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550963", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=963001,
                access_hash=1,
                title="Diagnostics DAV",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Diagnostics DAV library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=963001,
                channel_access_hash=1,
                channel_title="Diagnostics DAV",
                root=str(tmp_path),
                writable=False,
            )
            session.add(library)
            await session.flush()
            row = LibraryFile(
                library_id=library.id,
                rel_path="gap.bin",
                name="gap.bin",
                media_kind="video",
                size=300,
                sha256=hashlib.sha256(b"x" * 300).hexdigest(),
                status=LIB_FILE_DONE,
                part_count=2,
                mime="application/octet-stream",
                parts_json=[],
            )
            session.add(row)
            await session.flush()
            session.add_all(
                [
                    LibraryPart(file_id=row.id, idx=0, offset=0, length=100, message_id=1),
                    LibraryPart(file_id=row.id, idx=1, offset=200, length=100, message_id=2),
                ]
            )
            await session.flush()
            return int(library.id), int(account.id)

    library_id, account_id = client.portal.call(seed)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    auth = ("dav", token)
    gap = client.get(f"/dav/{library_id}/gap.bin", auth=auth, headers={"range": "bytes=120-140"})
    assert gap.status_code == 500
    invalid = client.get(f"/dav/{library_id}/gap.bin", auth=auth, headers={"range": "bytes=999-1000"})
    assert invalid.status_code == 416
    head = client.head(f"/dav/{library_id}/gap.bin", auth=auth)
    assert head.status_code == 200

    data = client.get(
        f"/api/library/libraries/{library_id}/read-diagnostics?account_id={account_id}"
    ).json()
    assert data["summary"]["media_requests"] == 1
    assert data["summary"]["failed"] == 1
    assert data["summary"]["rejected_requests"] == 1
    assert data["summary"]["metadata_only_requests"] == 1
    assert data["summary"]["metadata_calls"] == 0
    assert data["summary"]["bytes_sent"] == 0
    assert data["recent"][0]["status"] == "failed"
    assert data["recent"][0]["error_code"] == "invalid_range"
