"""Isolated recovery drill: rebuild a library index from a synthetic manifest.

The test uses the temporary test database and a synthetic manifest only; it
never touches production rows, production manifests, or Telegram.
"""

from __future__ import annotations

import json

from app.db.models import (
    LIB_FILE_DONE,
    LIB_PART_SENT,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryJob,
    LibraryPart,
)
from app.library import importer
from sqlalchemy import select


def _seed(client) -> int:
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550150", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777150,
                access_hash=123456,
                title="Recovery channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Recovery library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777150,
                channel_access_hash=123456,
                channel_title="Recovery channel",
            )
            session.add(library)
            await session.flush()
            return library.id

    return client.portal.call(seed)


async def test_synthetic_manifest_rebuilds_index_in_isolated_database(client):
    library_id = _seed(client)
    payload = {
        "format": importer.MANIFEST_FORMAT,
        "library_id": library_id,
        "name": "Recovery library",
        "job_id": 9001,
        "created_at": 1797500000,
        "files": [
            {
                "rel_path": "Shows/REC-001/REC-001.mkv",
                "size": 12,
                "sha256": "a" * 64,
                "mime": "video/x-matroska",
                "part_count": 2,
                "parts": [
                    {"idx": 0, "offset": 0, "length": 5, "message_id": 11, "channel_id": 777150},
                    {"idx": 1, "offset": 5, "length": 7, "message_id": 12, "channel_id": 777150},
                ],
            }
        ],
    }
    parsed = importer.parse_manifest(json.dumps(payload).encode(), source_id=1)
    assert not parsed.errors
    assert len(parsed.files) == 1

    async def restore():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="import",
                root="",
                status="done",
                total=1,
            )
            session.add(job)
            await session.flush()
            outcome = await importer.replace_file_index(
                session,
                library_id=library_id,
                job_id=job.id,
                file=parsed.files[0],
                channel_id=777150,
            )
            await session.flush()
            row = (
                await session.execute(
                    select(LibraryFile).where(
                        LibraryFile.library_id == library_id,
                        LibraryFile.rel_path == "Shows/REC-001/REC-001.mkv",
                    )
                )
            ).scalar_one()
            parts = (
                await session.execute(
                    select(LibraryPart).where(LibraryPart.file_id == row.id).order_by(LibraryPart.idx)
                )
            ).scalars().all()
            return outcome, row, parts

    outcome, row, parts = client.portal.call(restore)
    assert outcome == "done"
    assert row.status == LIB_FILE_DONE
    assert row.size == 12
    assert row.part_count == 2
    assert row.message_ids == [11, 12]
    assert [(p.idx, p.offset, p.length, p.message_id, p.status) for p in parts] == [
        (0, 0, 5, 11, LIB_PART_SENT),
        (1, 5, 7, 12, LIB_PART_SENT),
    ]
    # Restored rows have no verified timestamp/mode: they are structurally
    # complete but must not be presented as cryptographically verified.
    assert row.verified_at is None
    assert row.uploaded_at is None
    assert row.verify_mode == ""
