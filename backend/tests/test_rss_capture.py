"""RSS capture: one download feeds both the small copy and the original."""
from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from app.rss import assets, capture
from app.rss import media as rss_media
from app.telegram import thumbs
from PIL import Image
from telethon.tl import types


def _jpeg(width: int = 1200, height: int = 800) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def _photo_message(size: int):
    photo = types.Photo(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=1200, h=800, size=size)],
        dc_id=1,
    )
    return types.Message(
        id=100,
        peer_id=types.PeerChannel(555),
        date=None,
        message="",
        media=types.MessageMediaPhoto(photo=photo),
    )


class _Sender:
    def __init__(self, data: bytes, *, short: bool = False):
        self.data = data
        self.short = short
        self.reads = 0

    async def read_range(self, message, offset, length):
        self.reads += 1
        if self.short and offset > 0:
            # The file ends early: Telegram answered, just not with everything.
            return b""
        chunk = self.data[offset : offset + length]
        if self.short:
            return chunk[: max(1, len(chunk) // 2)]
        return chunk


def _runtime(data: bytes, *, short: bool = False):
    message = _photo_message(len(data))

    class _Client:
        async def get_messages(self, peer, ids):
            return message

    return SimpleNamespace(
        account_id=1,
        client=_Client(),
        sender=_Sender(data, short=short),
        sources={555: SimpleNamespace(access_hash=1)},
    )


def _item(**over):
    base = dict(id=7, src_channel_id=555, src_msg_id=100)
    base.update(over)
    return SimpleNamespace(**base)


def _feed():
    return SimpleNamespace(id=1)


def _entry(size: int, **over):
    base = dict(kind="photo", size=size, mime="image/jpeg", msg=100, w=1200, h=800)
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _clear_resolve_cache():
    rss_media.forget()
    yield
    rss_media.forget()


async def test_one_read_stores_both_the_small_copy_and_the_original(db, settings):
    data = _jpeg(1200, 800)
    runtime = _runtime(data)

    ok = await capture.capture_attachment(
        db,
            runtime=runtime,
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(len(data)),
            settings=settings,
        )

    assert ok is True
    assert runtime.sender.reads == 1
    async with db.read() as session:
        thumb = await assets.slot(session, 1, 7, 0, assets.THUMB)
        orig = await assets.slot(session, 1, 7, 0, assets.ORIG)
        original = assets.read(orig, settings)
        small = assets.read(thumb, settings)
    assert original == data
    assert orig.expires_at is not None
    assert max(thumb.width, thumb.height) <= settings.rss_thumb_side
    assert len(small) < len(data)


async def test_the_original_is_skipped_when_the_operator_does_not_want_it(db, settings):
    settings.rss_keep_originals = False
    data = _jpeg(600, 400)

    ok = await capture.capture_attachment(
        db,
            runtime=_runtime(data),
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(len(data)),
            settings=settings,
        )

    assert ok is True
    async with db.read() as session:
        assert await assets.slot(session, 1, 7, 0, assets.THUMB) is not None
        assert await assets.slot(session, 1, 7, 0, assets.ORIG) is None


async def test_an_attachment_above_the_per_file_limit_keeps_only_the_small_copy(db, settings):
    data = _jpeg(1200, 800)
    settings.rss_original_max_bytes_per_file = 100

    ok = await capture.capture_attachment(
        db,
            runtime=_runtime(data),
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(len(data)),
            settings=settings,
        )

    assert ok is True
    async with db.read() as session:
        assert await assets.slot(session, 1, 7, 0, assets.THUMB) is not None
        assert await assets.slot(session, 1, 7, 0, assets.ORIG) is None


async def test_a_video_poster_comes_from_telegrams_own_thumbnail(db, settings, monkeypatch):
    calls: list[tuple[int, int]] = []

    async def fake_fetch(runtime, channel_id, msg_id):
        calls.append((channel_id, msg_id))
        return b"poster-bytes"

    monkeypatch.setattr(thumbs, "fetch", fake_fetch)
    runtime = _runtime(b"")

    ok = await capture.capture_attachment(
        db,
            runtime=runtime,
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(1_500_000_000, kind="video", mime="video/mp4"),
            settings=settings,
        )

    assert ok is True
    # Pulling a 1.5 GB video to make a still frame would be absurd.
    assert runtime.sender.reads == 0
    assert calls == [(555, 100)]
    async with db.read() as session:
        assert await assets.slot(session, 1, 7, 0, assets.THUMB) is not None


async def test_a_short_read_stores_nothing(db, settings):
    data = _jpeg(1200, 800)

    ok = await capture.capture_attachment(
        db,
            runtime=_runtime(data, short=True),
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(len(data)),
            settings=settings,
        )

    assert ok is False
    async with db.read() as session:
        assert await assets.slot(session, 1, 7, 0, assets.THUMB) is None
        assert await assets.slot(session, 1, 7, 0, assets.ORIG) is None


async def test_an_attachment_the_feed_will_not_embed_is_not_downloaded(db, settings):
    runtime = _runtime(b"x" * 100)
    settings.rss_media_max_bytes = 10

    ok = await capture.capture_attachment(
        db,
            runtime=runtime,
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(1000),
            settings=settings,
        )

    assert ok is False
    assert runtime.sender.reads == 0


async def test_a_read_that_stops_early_is_asked_again(db, settings):
    data = _jpeg(600, 400)

    class _Flaky(_Sender):
        """Ends the file early on the first pass, then behaves."""

        def __init__(self, payload):
            super().__init__(payload)
            self.passes = 0

        async def read_range(self, message, offset, length):
            if offset == 0:
                self.passes += 1
            if self.passes == 1 and offset > 0:
                return b""
            return self.data[offset : offset + length]

    runtime = _runtime(data)
    runtime.sender = _Flaky(data)

    assert await capture.capture_attachment(
        db,
        runtime=runtime,
        feed=_feed(),
        item=_item(),
        index=0,
        entry=_entry(len(data)),
        settings=settings,
    )
    async with db.read() as session:
        thumb = await assets.slot(session, 1, 7, 0, assets.THUMB)
        orig = await assets.slot(session, 1, 7, 0, assets.ORIG)
    assert thumb is not None and orig is not None
    assert orig.size == len(data)


async def test_a_second_pass_costs_nothing(db, settings):
    data = _jpeg(600, 400)
    runtime = _runtime(data)
    for _ in range(2):
        assert await capture.capture_attachment(
            db,
            runtime=runtime,
            feed=_feed(),
            item=_item(),
            index=0,
            entry=_entry(len(data)),
            settings=settings,
        )
    assert runtime.sender.reads == 1

async def test_a_document_keeps_its_own_extension_and_gets_no_thumbnail(db, settings):
    # A 2.7 KB 7z archive was stored as <sha1>.jpg with a content type of
    # application/x-7z-compressed, and Pillow answered "cannot identify image file"
    # once per capture for the privilege.
    data = b"7z\xbc\xaf\x27\x1c" + b"x" * 2000
    runtime = _runtime(data)

    ok = await capture.capture_attachment(
        db,
        runtime=runtime,
        feed=_feed(),
        item=_item(),
        index=0,
        entry=_entry(len(data), kind="document", mime="application/x-7z-compressed", name="打包.7z"),
        settings=settings,
    )

    assert ok is True
    async with db.read() as session:
        orig = await assets.slot(session, 1, 7, 0, assets.ORIG)
        thumb = await assets.slot(session, 1, 7, 0, assets.THUMB)
    assert (orig.ext, orig.mime) == ("7z", "application/x-7z-compressed")
    assert thumb is None


async def test_a_document_with_a_preview_takes_it_from_telegram(db, settings, monkeypatch):
    calls: list[tuple[int, int]] = []

    async def fake_fetch(runtime, channel_id, msg_id):
        calls.append((channel_id, msg_id))
        return _jpeg(320, 180)

    monkeypatch.setattr(thumbs, "fetch", fake_fetch)
    data = b"%PDF-1.4" + b"x" * 2000

    ok = await capture.capture_attachment(
        db,
        runtime=_runtime(data),
        feed=_feed(),
        item=_item(),
        index=0,
        entry=_entry(len(data), kind="document", mime="application/pdf", name="a.pdf", thumb=True),
        settings=settings,
    )

    assert ok is True
    assert calls == [(555, 100)]
    async with db.read() as session:
        thumb = await assets.slot(session, 1, 7, 0, assets.THUMB)
        orig = await assets.slot(session, 1, 7, 0, assets.ORIG)
    assert thumb is not None and thumb.mime == "image/jpeg"
    assert (orig.ext, orig.mime) == ("pdf", "application/pdf")
