"""RSS media store: content addressing, thumbnails and the two retention rules."""
from __future__ import annotations

import io
import os
import time
from datetime import datetime, timedelta

from app.db.models import RssMedia
from app.rss import assets
from PIL import Image
from sqlalchemy import delete, select


def _jpeg(width: int = 1200, height: int = 800) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


async def _register(db, settings, *, item_id=1, idx=0, variant=assets.THUMB, data=b"x" * 100, expires_at=None):
    async with db.write() as session:
        return await assets.register(
            session,
            url=settings.db_url,
            settings=settings,
            feed_id=1,
            item_id=item_id,
            channel_id=555,
            msg_id=item_id,
            idx=idx,
            variant=variant,
            data=data,
            ext="jpg",
            mime="image/jpeg",
            expires_at=expires_at,
        )


async def test_the_same_picture_is_stored_once(db, settings):
    first = await _register(db, settings, item_id=1, data=b"same-bytes")
    second = await _register(db, settings, item_id=2, data=b"same-bytes")

    assert first.sha1 == second.sha1
    assert assets.path_of(settings, first) == assets.path_of(settings, second)
    on_disk = [path for path in assets.objects_root(settings).rglob("*") if path.is_file()]
    assert len(on_disk) == 1

    async with db.read() as session:
        usage = await assets.usage(session)
    # Two entries, one file: the panel reports the disk, not the row count.
    assert usage["thumbs"] == 1
    assert usage["files"] == 1
    assert usage["bytes"] == len(b"same-bytes")


async def test_prune_drops_expired_originals_and_keeps_the_thumb(db, settings):
    await _register(db, settings, item_id=1, variant=assets.THUMB, data=b"thumb")
    original = await _register(
        db, settings, item_id=1, variant=assets.ORIG, data=b"original", expires_at=datetime(2026, 1, 1)
    )
    path = assets.path_of(settings, original)
    assert path.exists()
    # Real originals are captured well before they expire; the sweep only touches
    # objects older than ORPHAN_GRACE so a concurrent capture is never unlinked.
    old = time.time() - assets.ORPHAN_GRACE - 60
    os.utime(path, (old, old))

    async with db.write() as session:
        stats = await assets.prune(session, settings, at=datetime(2026, 1, 2))

    assert stats["expired"] == 1
    assert not path.exists()
    async with db.read() as session:
        rows = (await session.scalars(select(RssMedia))).all()
        usage = await assets.usage(session)
    # The entry keeps showing its picture: the small copy is never pruned by age.
    assert [row.variant for row in rows] == [assets.THUMB]
    assert usage["thumbs"] == 1


async def test_prune_keeps_the_store_within_its_original_budget(db, settings):
    settings.rss_original_max_bytes = 2000
    for item_id in (1, 2, 3):
        await _register(
            db, settings, item_id=item_id, variant=assets.ORIG, data=b"o" * 1000, expires_at=datetime(2030, 1, 1)
        )

    async with db.write() as session:
        stats = await assets.prune(session, settings, at=datetime(2026, 1, 2))

    assert stats["capped"] == 1
    async with db.read() as session:
        rows = (await session.scalars(select(RssMedia).order_by(RssMedia.id))).all()
    # The oldest goes first, the newest stay reachable.
    assert [row.item_id for row in rows] == [2, 3]


async def test_sweep_orphans_only_touches_files_nothing_points_at(db, settings):
    row = await _register(db, settings, data=b"kept")
    kept = assets.path_of(settings, row)
    digest, orphan = assets.write_object(settings, b"nobody-points-at-this", "jpg")
    old = time.time() - assets.ORPHAN_GRACE - 60
    os.utime(orphan, (old, old))

    async with db.write() as session:
        stats = await assets.sweep_orphans(session, settings)

    assert stats["files"] == 1
    assert kept.exists()
    assert not orphan.exists()


async def test_a_big_photo_gets_a_small_copy_and_a_small_one_is_left_alone(settings):
    big = _jpeg(1200, 800)
    data, ext, mime, width, height = assets.make_thumb(big, side=480, quality=82)
    assert (ext, mime) == ("jpg", "image/jpeg")
    assert max(width, height) <= 480
    assert len(data) < len(big)

    small = _jpeg(400, 300)
    data, _ext, _mime, width, height = assets.make_thumb(small, side=480, quality=82)
    # Re-encoding a picture that already fits only loses quality.
    assert data == small
    assert (width, height) == (400, 300)


async def test_a_file_that_is_not_an_image_yields_no_thumb(settings):
    assert assets.make_thumb(b"not an image", side=480, quality=82) is None


def test_the_original_expiry_follows_the_configured_days(settings):
    settings.rss_original_days = 15
    at = datetime(2026, 1, 1, 12, 0)
    assert assets.original_expiry(settings, at) == at + timedelta(days=15)
    settings.rss_original_days = 0
    assert assets.original_expiry(settings, at) is None

async def test_a_thumbnail_that_is_the_original_counts_as_one_file(db, settings):
    # A picture small enough to skip re-encoding is stored once and referenced by
    # both variants; the panel must not bill it twice.
    data = _jpeg(400, 300)
    await _register(db, settings, item_id=1, variant=assets.THUMB, data=data)
    await _register(db, settings, item_id=1, variant=assets.ORIG, data=data)

    async with db.read() as session:
        usage = await assets.usage(session)
    on_disk = [path for path in assets.objects_root(settings).rglob('*') if path.is_file()]
    assert len(on_disk) == 1
    assert usage == {
        'files': 1,
        'bytes': len(data),
        'thumbs': 1,
        'originals': 1,
        'original_bytes': len(data),
    }


async def test_prune_never_unlinks_an_object_a_capture_has_not_committed(db, settings):
    """AUD-015: the row count cannot see an uncommitted capture; the mtime can."""
    data = b"just-captured"
    digest, path = assets.write_object(settings, data, "jpg")
    assert path.exists()

    async with db.write() as pending:
        pending.add(
            RssMedia(
                feed_id=1,
                item_id=1,
                idx=0,
                variant=assets.THUMB,
                sha1=digest,
                ext="jpg",
                mime="image/jpeg",
                size=len(data),
            )
        )
        await pending.flush()
        async with db.read() as reader:
            removed, freed = await assets._sweep(reader, settings, [digest])
        assert (removed, freed) == (0, 0)
        assert path.exists()

    # Once the row is gone and the file is older than the grace window, the same
    # sweep must still collect it: the guard delays deletion, it does not disable it.
    async with db.write() as session:
        await session.execute(delete(RssMedia))
    old = time.time() - assets.ORPHAN_GRACE - 60
    os.utime(path, (old, old))
    async with db.write() as session:
        removed, freed = await assets._sweep(session, settings, [digest])
    assert removed == 1
    assert freed == len(data)
    assert not path.exists()
