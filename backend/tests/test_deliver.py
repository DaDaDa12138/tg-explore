"""Delivery strategies: forward -> copy -> reupload fallback, without a network."""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import time
import types as pytypes
from pathlib import Path

import pytest
from app.library import uploader as library_uploader
from app.pipeline import deliver as deliver_module
from app.pipeline.deliver import MAX_UPLOAD_BYTES, Sender, SendFailure, attribution_footer
from app.pipeline.transform import Transform, utf16_len
from app.telegram import pacing
from app.telegram import upload as uploader
from telethon import errors
from telethon.errors import ChatForwardsRestrictedError, MediaEmptyError, PhotoInvalidDimensionsError
from telethon.tl import types


def _free_pacers(sender) -> None:
    """Take pacing out of the picture: these tests are about the gate or the window."""
    sender.download_pacer = deliver_module.RequestPacer(10_000.0)
    sender._pacer_for = lambda dc_id: sender.download_pacer


class FakeClient:
    """Records what the sender asked Telegram to do."""

    def __init__(self, fail_forward=False, fail_copy=False, fail_download=False, fail_photo=False, fail_copy_restricted=False):
        self.fail_forward = fail_forward
        self.fail_copy = fail_copy
        self.fail_copy_restricted = fail_copy_restricted
        self.fail_download = fail_download
        self.fail_photo = fail_photo
        self.calls: list[tuple[str, object]] = []
        self.file_kwargs: list[dict] = []
        self.thumbs: list[object] = []
        self.requests: list[object] = []
        self.expire_times = 0
        self.refreshed: list[tuple[int, list[int]]] = []
        self._next_id = 900

    async def forward_messages(self, entity, ids, **kwargs):
        self.calls.append(("forward", list(ids)))
        if self.fail_forward:
            raise ChatForwardsRestrictedError(request=None)
        return [pytypes.SimpleNamespace(id=self._new_id()) for _ in ids]

    async def send_message(self, entity, text, **kwargs):
        self.calls.append(("send_message", text))
        return pytypes.SimpleNamespace(id=self._new_id())

    async def send_file(self, entity, file, **kwargs):
        self.calls.append(("send_file", file))
        self.file_kwargs.append(kwargs)
        if self.fail_photo and isinstance(file, str) and not kwargs.get("force_document"):
            raise PhotoInvalidDimensionsError(request=None)
        if self.fail_copy_restricted and not isinstance(file, (str, Path)):
            raise ChatForwardsRestrictedError(request=None)
        if self.fail_copy and not isinstance(file, (str, Path)):
            raise MediaEmptyError(request=None)
        if isinstance(file, list):
            return [pytypes.SimpleNamespace(id=self._new_id()) for _ in file]
        return pytypes.SimpleNamespace(id=self._new_id())

    async def upload_file(self, file, **kwargs):
        self.calls.append(("upload_file", str(file)))
        return types.InputFile(id=1, parts=1, name="blob", md5_checksum="")

    async def __call__(self, request):
        self.calls.append(("request", type(request).__name__))
        self.requests.append(request)
        return pytypes.SimpleNamespace(document=_document(size=4096))

    def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        """Model Telethon's byte-range iterator: hand back exactly what was asked."""
        self.calls.append(("chunk", message.id))

        async def generate():
            if self.expire_times > 0:
                self.expire_times -= 1
                raise errors.FileReferenceExpiredError(request=None)
            size = message.document.size if message.document is not None else message.photo.sizes[-1].size
            yield b"p" * min(int(request_size or size), max(0, size - offset))

        return generate()

    async def get_messages(self, peer, ids=None, **kwargs):
        """Hand back the same message with a new reference, as Telegram does."""
        self.refreshed.append((int(peer), list(ids or [])))
        fresh = _message(int((ids or [1])[0]), size=4096)
        fresh.chat_id = int(peer)
        return [fresh]

    async def download_media(self, message, file=None, thumb=None, progress_callback=None):
        self.calls.append(("download", message.id))
        self.thumbs.append(thumb)
        if self.fail_download:
            raise OSError("network down")
        Path(file).write_bytes(b"thumb-bytes" if thumb is not None else b"payload")
        return file

    def _new_id(self):
        self._next_id += 1
        return self._next_id


def _document(size=1024, mime="video/mp4", name="clip.mp4"):
    return types.Document(
        id=555,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        mime_type=mime,
        size=size,
        dc_id=2,
        attributes=[
            types.DocumentAttributeFilename(file_name=name),
            types.DocumentAttributeVideo(duration=12, w=640, h=360, supports_streaming=True),
        ],
    )


def _message(msg_id=1, *, media=True, text="hello", grouped_id=None, size=1024, chat_id=111):
    media_obj = None
    if media:
        doc = _document(size=size)
        media_obj = types.MessageMediaDocument(document=doc)
    return pytypes.SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        media=media_obj,
        document=media_obj.document if media_obj else None,
        message=text,
        entities=None,
        grouped_id=grouped_id,
        web_preview=None,
    )


def _photo_message(msg_id=1, *, text="pic"):
    photo = types.Photo(
        id=777,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        sizes=[types.PhotoSize(type="x", w=1280, h=720, size=9999)],
        dc_id=2,
    )
    return pytypes.SimpleNamespace(
        id=msg_id,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        message=text,
        entities=None,
        grouped_id=None,
        web_preview=None,
    )


def _source(noforwards=False, title="测试源频道", username="test_src"):
    return pytypes.SimpleNamespace(
        channel_id=111, access_hash=222, noforwards=noforwards, title=title, username=username
    )


def _destination():
    return pytypes.SimpleNamespace(channel_id=333, access_hash=444)


async def _send(
    client,
    messages,
    *,
    mode="forward",
    auto_reupload=True,
    transform=None,
    tmp=Path("/tmp"),
    source=None,
    attribution=False,
):
    sender = Sender(client, tmp)
    ids = await sender.send(
        mode=mode,
        auto_reupload=auto_reupload,
        transform_json=transform,
        source=source or _source(),
        destination=_destination(),
        messages=messages,
        attribution=attribution,
    )
    return sender, ids


async def test_forward_is_used_when_allowed(tmp_path):
    client = FakeClient()
    sender, ids = await _send(client, [_message()], tmp=tmp_path)
    assert sender.last_strategy == "forward"
    assert client.calls == [("forward", [1])]
    assert len(ids) == 1


async def test_a_route_that_writes_a_caption_copies_instead_of_forwarding(tmp_path):
    # A forward carries the original text and nothing else, so a suffix written by the
    # rule would be dropped without a word. A copy moves no bytes and keeps it.
    client = FakeClient()
    sender, _ = await _send(
        client,
        [_message(size=5_000_000)],
        transform={"suffix": "\n\n📦 {size} · ⏱ {duration}"},
        tmp=tmp_path,
    )
    assert sender.last_strategy == "copy"
    assert [c[0] for c in client.calls] == ["send_file"]
    assert client.file_kwargs[0]["caption"] == "hello\n\n📦 4.8 MB · ⏱ 0:12"


async def test_a_photo_post_is_still_forwarded_when_the_template_says_nothing(tmp_path):
    # The size and duration line describes a video. On a photo post it renders to
    # nothing and the emptied line is dropped, so the caption is unchanged -- and a
    # forward is both free and keeps the source header.
    client = FakeClient()
    sender, _ = await _send(
        client,
        [_photo_message()],
        transform={"suffix": "\n\n📦 {size} · ⏱ {duration}"},
        tmp=tmp_path,
    )
    assert sender.last_strategy == "forward"
    assert [c[0] for c in client.calls] == ["forward"]


async def test_an_album_caption_keeps_the_line_the_template_rendered(tmp_path):
    """The credit line rides on the carrier, but it must not overwrite what was rendered there.

    A real post put a photo as the cover with the film beside it: the carrier is the photo,
    the video is its neighbour, and the label has to describe the neighbour -- the raw
    "📦 {size}" reaching the channel is what this guards against.
    """
    client = FakeClient()
    cover, film = _photo_message(msg_id=51, text="图集"), _message(msg_id=52, text="", size=5_000_000)
    await _send(
        client,
        [cover, film],
        mode="copy",
        transform={"suffix": "\n\n📦 {size} · ⏱ {duration}"},
        tmp=tmp_path,
        attribution=True,
    )
    captions = client.file_kwargs[0]["caption"]
    assert captions[0] == f"图集\n\n📦 4.8 MB · ⏱ 0:12\n\n{FOOTER}"
    assert all("{size}" not in caption for caption in captions), "a raw placeholder never reaches the channel"


async def test_album_forward_passes_every_id(tmp_path):
    client = FakeClient()
    messages = [_message(1, grouped_id=77), _message(2, grouped_id=77)]
    sender, ids = await _send(client, messages, tmp=tmp_path)
    assert sender.last_strategy == "forward"
    assert client.calls == [("forward", [1, 2])]
    assert len(ids) == 2


async def test_restricted_forward_falls_back_to_copy(tmp_path):
    client = FakeClient(fail_forward=True)
    sender, _ = await _send(client, [_message()], tmp=tmp_path)
    assert sender.last_strategy == "copy"
    assert [c[0] for c in client.calls] == ["forward", "send_file"]
    # copy reuses the existing media object instead of uploading bytes
    assert isinstance(client.calls[1][1], types.MessageMediaDocument)


async def test_copy_failure_falls_back_to_reupload(tmp_path):
    client = FakeClient(fail_forward=True, fail_copy=True)
    sender, _ = await _send(client, [_message()], tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    assert [c[0] for c in client.calls] == ["forward", "send_file", "chunk", "send_file"]
    # the temp file is cleaned up
    assert list(tmp_path.iterdir()) == []


async def test_no_reupload_when_disabled(tmp_path):
    client = FakeClient(fail_forward=True, fail_copy=True)
    with pytest.raises(SendFailure) as info:
        await _send(client, [_message()], auto_reupload=False, tmp=tmp_path)
    assert info.value.code == "MEDIA_EMPTY"
    assert [c[0] for c in client.calls] == ["forward", "send_file"]


async def test_a_protected_channel_without_reupload_says_so(tmp_path):
    # Forward and copy both refuse; the rule may not re-upload, so nothing can ever
    # deliver this post. Reporting PROTECTED keeps the queue from retrying ten times.
    client = FakeClient(fail_forward=True, fail_copy_restricted=True)
    with pytest.raises(SendFailure) as info:
        await _send(client, [_message()], auto_reupload=False, tmp=tmp_path)
    assert info.value.code == "PROTECTED"
    assert info.value.fatal is True
    assert [c[0] for c in client.calls] == ["forward", "send_file"]


async def test_reupload_mode_skips_forward(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message()], mode="reupload", tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    assert [c[0] for c in client.calls] == ["chunk", "send_file"]


async def test_too_big_file_is_rejected_before_download(tmp_path):
    client = FakeClient()
    big = _message(size=MAX_UPLOAD_BYTES + 1)
    with pytest.raises(SendFailure) as info:
        await _send(client, [big], mode="reupload", tmp=tmp_path)
    assert info.value.code == "TOO_BIG"
    assert info.value.fatal is True
    assert client.calls == []


async def test_plain_text_uses_send_message(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message(media=False, text="just text")], mode="copy", tmp=tmp_path)
    assert sender.last_strategy == "copy"
    assert client.calls == [("send_message", "just text")]


async def test_transform_prefix_is_applied(tmp_path):
    client = FakeClient()
    await _send(
        client,
        [_message(media=False, text="body")],
        mode="copy",
        transform={"prefix": "[src] "},
        tmp=tmp_path,
    )
    assert client.calls == [("send_message", "[src] body")]


async def test_empty_batch_is_rejected(tmp_path):
    with pytest.raises(SendFailure) as info:
        await _send(FakeClient(), [], tmp=tmp_path)
    assert info.value.code == "EMPTY"


async def test_reupload_reports_what_it_freed(tmp_path, caplog):
    client = FakeClient()
    with caplog.at_level(logging.INFO, logger="app.pipeline.deliver"):
        await _send(client, [_photo_message()], mode="reupload", tmp=tmp_path)
    assert list(tmp_path.iterdir()) == [], "the downloaded copy must not survive the send"
    lines = [record.getMessage() for record in caplog.records]
    assert "temp cleaned: 1 file(s), 9.8 KB freed" in lines


async def test_photo_reupload_keeps_it_a_photo(tmp_path):
    client = FakeClient(fail_forward=True, fail_copy=True)
    sender, _ = await _send(client, [_photo_message()], tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    path = [call[1] for call in client.calls if call[0] == "send_file"][-1]
    assert isinstance(path, str) and path.endswith(".jpg")
    assert client.file_kwargs[-1].get("force_document") is False
    assert "attributes" not in client.file_kwargs[-1]
    assert not list(tmp_path.glob("*.jpg")), "temp file should be removed"


async def test_protected_media_goes_straight_to_reupload(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_photo_message()], tmp=tmp_path, source=_source(noforwards=True))
    assert sender.last_strategy == "reupload"
    assert [call[0] for call in client.calls] == ["chunk", "send_file"]


async def test_protected_text_still_copies_for_free(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message(media=False)], tmp=tmp_path, source=_source(noforwards=True))
    assert sender.last_strategy == "copy"
    assert [call[0] for call in client.calls] == ["send_message"]


async def test_rejected_photo_falls_back_to_document(tmp_path):
    client = FakeClient(fail_forward=True, fail_copy=True, fail_photo=True)
    sender, _ = await _send(client, [_photo_message()], tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    assert client.file_kwargs[-1].get("force_document") is True
    assert len([call for call in client.calls if call[0] == "send_file"]) == 3


async def test_album_reupload_passes_entity_lists(tmp_path):
    client = FakeClient()
    messages = [_photo_message(1), _photo_message(2)]
    for message in messages:
        message.grouped_id = 4242
    sender, _ = await _send(client, messages, mode="reupload", tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    album = [kwargs for kwargs in client.file_kwargs if isinstance(kwargs.get("caption"), list)][-1]
    assert album["formatting_entities"] == [[], []], "empty entity lists must not be None"


async def test_album_video_is_preuploaded_with_its_thumbnail(tmp_path):
    """Albums are assembled without a thumb argument, so the video is uploaded up front."""
    thumbs = [types.PhotoSize(type="m", w=320, h=180, size=1200)]
    photo = _photo_message(1)
    video = _video_message(2, thumbs=thumbs)
    photo.grouped_id = video.grouped_id = 777
    client = FakeClient()
    sender, _ = await _send(client, [photo, video], mode="reupload", tmp=tmp_path)
    assert sender.last_strategy == "reupload"
    files = [call[1] for call in client.calls if call[0] == "send_file"][-1]
    assert isinstance(files[0], str), "photos still go through the normal upload path"
    assert isinstance(files[1], types.InputMediaDocument), "the video is referenced after pre-upload"
    upload = client.requests[-1]
    assert upload.media.thumb is not None, "the stored document must carry the cover"
    assert client.thumbs[-1] is thumbs[0], "the source frame is reused as the cover"


async def test_album_streams_a_big_document_instead_of_staging_it(tmp_path, monkeypatch):
    """A big video inside an album is piped to the server, not downloaded first."""
    monkeypatch.setattr(deliver_module, "PIPELINE_BYTES", 1024)
    photo = _photo_message(1)
    video = _video_message(2, thumbs=[types.PhotoSize(type="m", w=320, h=180, size=1200)])
    photo.grouped_id = video.grouped_id = 888
    client = FakeClient()
    streamed: list[int] = []
    downloaded: list[int] = []

    async def fake_stream(sender, message):
        streamed.append(message.id)
        return types.InputFileBig(id=1, parts=1, name="clip.mp4")

    async def fake_download(sender, message):
        downloaded.append(message.id)
        path = tmp_path / f"{message.id}.bin"
        path.write_bytes(b"x")
        return str(path)

    monkeypatch.setattr(Sender, "_stream_upload", fake_stream)
    monkeypatch.setattr(Sender, "_download", fake_download)

    sender, _ = await _send(client, [photo, video], mode="reupload", tmp=tmp_path)

    assert sender.last_strategy == "reupload"
    assert streamed == [2], "the video never lands on disk"
    assert downloaded == [1], "only the photo is staged"
    files = [call[1] for call in client.calls if call[0] == "send_file"][-1]
    assert isinstance(files[0], str)
    assert isinstance(files[1], types.InputMediaDocument)


def _video_message(msg_id=1, *, mime="video/mp4", name="clip.mp4", thumbs=None):
    doc = _document(size=2048, mime=mime, name=name)
    if thumbs:
        doc.thumbs = thumbs
    media_obj = types.MessageMediaDocument(document=doc)
    return pytypes.SimpleNamespace(
        id=msg_id,
        media=media_obj,
        document=doc,
        photo=None,
        message="",
        entities=None,
        grouped_id=None,
        web_preview=None,
    )


def test_video_reupload_keeps_it_playable():
    kwargs = Sender._media_kwargs(_video_message())
    assert kwargs["force_document"] is False, "force_document would turn the video into a file"
    assert any(isinstance(attr, types.DocumentAttributeVideo) for attr in kwargs["attributes"])
    assert kwargs["supports_streaming"] is True


async def test_reupload_uploads_the_source_video_thumbnail(tmp_path):
    """A fresh upload has no server-side cover, so the source frame must be re-sent."""
    thumbs = [
        types.PhotoSize(type="m", w=320, h=180, size=1200),
        types.PhotoSize(type="x", w=800, h=450, size=9000),
    ]
    client = FakeClient()
    await _send(client, [_video_message(thumbs=thumbs)], mode="reupload", tmp=tmp_path)
    kwargs = client.file_kwargs[-1]
    assert kwargs["thumb"], "the video would show a blank cover without one"
    assert kwargs["thumb"].endswith(".jpg")
    assert client.thumbs[-1] is thumbs[1], "the largest static thumbnail should be reused"
    assert not list(tmp_path.iterdir()), "the temporary thumbnail must be removed"


async def test_no_thumbnail_is_uploaded_for_documents_without_one(tmp_path):
    client = FakeClient()
    await _send(client, [_video_message()], mode="reupload", tmp=tmp_path)
    assert "thumb" not in client.file_kwargs[-1]
    assert [call[0] for call in client.calls] == ["chunk", "send_file"]


async def test_library_single_part_video_is_sent_as_playable_video(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    await sender.send_library_document(
        "peer",
        "uploaded-handle",
        name="movie.mp4",
        caption="movie",
        mime="video/mp4",
        playable=True,
        duration=125,
        width=1920,
        height=1080,
    )
    kwargs = client.file_kwargs[-1]
    assert kwargs["force_document"] is False
    assert kwargs["mime_type"] == "video/mp4"
    assert kwargs["supports_streaming"] is True
    attrs = {type(attr): attr for attr in kwargs["attributes"]}
    assert attrs[types.DocumentAttributeFilename].file_name == "movie.mp4"
    video = attrs[types.DocumentAttributeVideo]
    assert (video.duration, video.w, video.h) == (125, 1920, 1080)
    assert video.supports_streaming is True


async def test_library_split_part_and_image_stay_documents(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    for name, mime in (("movie.mp4.part001", "application/octet-stream"), ("photo.jpg", "image/jpeg")):
        await sender.send_library_document("peer", "handle", name=name, caption=name, mime=mime)
        kwargs = client.file_kwargs[-1]
        assert kwargs["force_document"] is True
        assert kwargs["mime_type"] == mime
        assert not any(isinstance(attr, types.DocumentAttributeVideo) for attr in kwargs["attributes"])


def test_probe_video_reads_mp4_metadata_without_ffmpeg():
    fixture = Path(__file__).parent / "fixtures" / "sample.mp4"
    meta = library_uploader.probe_video(str(fixture))
    assert meta is not None
    assert (meta.duration, meta.width, meta.height) == (2, 320, 240)


def test_video_candidate_rejects_split_parts_and_images():
    assert library_uploader.can_send_as_video("video", 1, "mp4") is True
    assert library_uploader.can_send_as_video("video", 2, "mp4") is False
    assert library_uploader.can_send_as_video("video", 1, "mkv") is False
    assert library_uploader.can_send_as_video("image", 1, "mp4") is False


def test_image_document_stays_a_file():
    message = _video_message(mime="image/jpeg", name="photo.jpg")
    message.document = _document(size=900, mime="image/jpeg", name="photo.jpg")
    message.document.attributes = [types.DocumentAttributeFilename(file_name="photo.jpg")]
    kwargs = Sender._media_kwargs(message)
    assert kwargs["force_document"] is True


FOOTER = "📎 来源：测试源频道"


def test_attribution_footer_links_to_the_source_message():
    footer = attribution_footer(_source(), _message(msg_id=42))
    assert footer.text == FOOTER
    assert footer.label == "测试源频道"
    assert footer.url == "https://t.me/test_src/42"


def test_attribution_footer_without_username_uses_the_internal_link():
    footer = attribution_footer(_source(username=None), _message(msg_id=42))
    assert footer.text == FOOTER
    assert footer.url == "https://t.me/c/111/42"


def test_attribution_footer_without_a_source_title_is_empty():
    assert attribution_footer(pytypes.SimpleNamespace(channel_id=1)).text == ""
    assert attribution_footer(_source(), _message(msg_id=None)).url == "https://t.me/test_src"


async def test_copy_appends_attribution_footer(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message(text="hello")], mode="copy", tmp=tmp_path, attribution=True)
    assert sender.last_strategy == "copy"
    caption = client.file_kwargs[0]["caption"]
    assert caption == f"hello\n\n{FOOTER}"
    entity = client.file_kwargs[0]["formatting_entities"][0]
    assert isinstance(entity, types.MessageEntityTextUrl), "the credit line must be clickable"
    assert entity.url == "https://t.me/test_src/1"
    assert entity.offset == utf16_len("hello\n\n📎 来源：")
    assert entity.length == utf16_len("测试源频道")


async def test_album_credits_only_the_item_that_carries_the_text(tmp_path):
    """Telegram shows one caption block per album, so the credit rides on the text item."""
    client = FakeClient()
    first, second = _message(msg_id=11, text="hello"), _photo_message(msg_id=12, text="")
    await _send(client, [first, second], mode="copy", tmp=tmp_path, attribution=True)
    kwargs = client.file_kwargs[0]
    assert kwargs["caption"] == [f"hello\n\n{FOOTER}", ""]
    assert kwargs["formatting_entities"][1] == [], "a photo without text must stay caption-less"
    assert kwargs["formatting_entities"][0][0].url == "https://t.me/test_src/11"


async def test_album_without_any_text_credits_its_first_item(tmp_path):
    client = FakeClient()
    first, second = _message(msg_id=21, text=""), _photo_message(msg_id=22, text="")
    await _send(client, [first, second], mode="copy", tmp=tmp_path, attribution=True)
    kwargs = client.file_kwargs[0]
    assert kwargs["caption"] == [FOOTER, ""]
    assert kwargs["formatting_entities"][0][0].url == "https://t.me/test_src/21"


async def test_album_keeps_every_items_own_text(tmp_path):
    client = FakeClient()
    first, second = _message(msg_id=31, text="one"), _message(msg_id=32, text="two")
    await _send(client, [first, second], mode="copy", tmp=tmp_path, attribution=True)
    assert client.file_kwargs[0]["caption"] == [f"one\n\n{FOOTER}", "two"], "no caption is ever dropped"


async def test_reupload_album_credits_only_the_text_item(tmp_path):
    client = FakeClient()
    first, second = _message(msg_id=41, text="hello"), _photo_message(msg_id=42, text="")
    await _send(client, [first, second], mode="reupload", tmp=tmp_path, attribution=True)
    album = [kwargs for kwargs in client.file_kwargs if isinstance(kwargs.get("caption"), list)][-1]
    assert album["caption"] == [f"hello\n\n{FOOTER}", ""]


async def test_reupload_appends_attribution_footer(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message(text="hello")], mode="reupload", tmp=tmp_path, attribution=True)
    assert sender.last_strategy == "reupload"
    caption = client.file_kwargs[0]["caption"]
    assert caption.startswith("hello")
    assert FOOTER in caption
    assert client.file_kwargs[0]["formatting_entities"][0].url == "https://t.me/test_src/1"


async def test_forward_never_gets_a_footer(tmp_path):
    client = FakeClient()
    sender, _ = await _send(client, [_message(text="hello")], tmp=tmp_path, attribution=True)
    assert sender.last_strategy == "forward"
    assert client.calls == [("forward", [1])], "forwarding already shows the source, so no caption is rewritten"


async def test_credit_line_is_dropped_when_the_caption_is_full(tmp_path):
    client = FakeClient()
    message = _message(msg_id=5, text="字" * 1020)
    await _send(client, [message], mode="copy", tmp=tmp_path, attribution=True)
    assert client.file_kwargs[0]["caption"] == "字" * 1020
    assert client.file_kwargs[0]["formatting_entities"] == []


async def test_a_caption_over_the_media_limit_is_trimmed_not_failed(tmp_path):
    """Media captions cap at 1024 characters; a longer source post used to fail forever."""
    client = FakeClient()
    message = _message(msg_id=7, text="字" * 1500)
    await _send(client, [message], mode="copy", tmp=tmp_path)
    caption = client.file_kwargs[0]["caption"]
    assert utf16_len(caption) == 1024, "the caption must be cut to Telegram's limit"
    assert caption.endswith("…")


async def test_trimmed_caption_keeps_the_entities_that_survive(tmp_path):
    client = FakeClient()
    message = _message(msg_id=8, text="a" * 1500)
    message.entities = [
        types.MessageEntityBold(offset=0, length=10),
        types.MessageEntityItalic(offset=1000, length=400),
        types.MessageEntityTextUrl(offset=1490, length=10, url="https://example.com"),
    ]
    await _send(client, [message], mode="copy", tmp=tmp_path)
    entities = client.file_kwargs[0]["formatting_entities"]
    assert [type(entity).__name__ for entity in entities] == ["MessageEntityBold", "MessageEntityItalic"]
    assert entities[1].offset + entities[1].length <= 1024
    assert message.entities[1].length == 400, "the source message is never mutated"


async def test_attribution_is_off_unless_requested(tmp_path):
    client = FakeClient()
    await _send(client, [_message(text="hello")], mode="copy", tmp=tmp_path)
    assert client.file_kwargs[0]["caption"] == "hello"


async def test_text_copy_appends_footer_to_the_body(tmp_path):
    client = FakeClient()
    message = _message(media=False, text="plain body")
    await _send(client, [message], mode="copy", tmp=tmp_path, attribution=True)
    assert client.calls == [("send_message", f"plain body\n\n{FOOTER}")]


class _StreamingClient:
    """Serves iter_download the way Telethon does: chunk i lives at offset + i * stride."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.requests = 0

    async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        self.requests += 1
        size = len(self.payload)
        position = offset
        sent = 0
        while position < size and (limit is None or sent < limit):
            yield self.payload[position : position + request_size]
            position += stride if stride is not None else request_size
            sent += 1


async def test_parallel_download_reassembles_chunks_in_order(tmp_path, monkeypatch):
    from app.pipeline import deliver as deliver_module

    monkeypatch.setattr(deliver_module, "DOWNLOAD_CHUNK", 2048)
    payload = bytes(range(256)) * 40  # 10240 bytes over five 2048-byte chunks
    client = _StreamingClient(payload)
    sender = Sender(client, tmp_path)
    message = types.Message(id=1, peer_id=types.PeerChannel(2), date=None, message="")
    path = tmp_path / "out.bin"

    await sender._download_parallel(message, str(path), len(payload), streams=3)

    assert path.read_bytes() == payload
    # Each range is fetched on its own now, so the count is the chunk count.
    assert client.requests == 5


class _ThrottledClient:
    """Raises a non-premium flood once, then serves the range."""

    def __init__(self, payload: bytes, failures: int = 1):
        self.payload = payload
        self.failures = failures
        self.calls = 0

    async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise errors.FloodPremiumWaitError(request=None, capture=3)
        yield self.payload[offset : offset + request_size]


async def test_chunk_waits_out_a_premium_flood(tmp_path, monkeypatch):
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    client = _ThrottledClient(b"x" * 4096)
    sender = Sender(client, tmp_path)
    message = types.Message(id=7, peer_id=types.PeerChannel(2), date=None, message="")

    data = await sender._chunk(message, 0, 4096)

    assert data == b"x" * 4096
    assert client.calls == 2
    assert sleeps == [3.5]


async def test_a_flood_does_not_spend_the_connection_retry_budget(tmp_path, monkeypatch):
    """Six floods in a row must not abandon a range five connection errors would."""
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    client = _ThrottledClient(b"z" * 32, failures=6)
    sender = Sender(client, tmp_path)
    message = types.Message(id=9, peer_id=types.PeerChannel(2), date=None, message="")

    assert await sender._chunk(message, 0, 32) == b"z" * 32
    assert client.calls == 7


async def test_a_throttled_account_holds_every_stream_back(tmp_path, monkeypatch):
    """One stream being told to wait must stop the others from hammering too."""
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    client = _ThrottledClient(b"y" * 32, failures=0)
    sender = Sender(client, tmp_path)
    message = types.Message(id=8, peer_id=types.PeerChannel(2), date=None, message="")

    sender._throttle_until = clock["now"] + 5.0
    assert await sender._chunk(message, 0, 32) == b"y" * 32
    assert sleeps == [5.0]
    assert client.calls == 1

    # A shorter penalty from another stream must never shorten the window.
    sender._throttle_until = clock["now"] + 10.0
    before = sender._throttle_until
    sender.client = _ThrottledClient(b"y" * 32, failures=1)
    await sender._chunk(message, 0, 32)
    assert sender._throttle_until >= before


async def test_chunk_requests_are_capped_by_the_gate(tmp_path):
    peak = {"now": 0, "max": 0}

    class SlowClient:
        async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            peak["now"] += 1
            peak["max"] = max(peak["max"], peak["now"])
            await asyncio.sleep(0.01)
            peak["now"] -= 1
            yield b"z" * 16

    sender = Sender(SlowClient(), tmp_path, download_gate=2)
    # Take the pacer out of the picture: this test is about the gate alone.
    _free_pacers(sender)
    message = types.Message(id=8, peer_id=types.PeerChannel(2), date=None, message="")

    await asyncio.gather(*(sender._chunk(message, index * 16, 16) for index in range(8)))

    assert peak["max"] == 2


def test_a_progressive_photo_reports_its_size():
    """Telegram sends most photos as PhotoSizeProgressive, which has no plain size."""
    photo = types.Photo(
        id=778,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        sizes=[
            types.PhotoStrippedSize(type="i", bytes=b"tiny"),
            types.PhotoSizeProgressive(type="x", w=1280, h=720, sizes=[1200, 3400, 9900]),
        ],
        dc_id=2,
    )
    message = pytypes.SimpleNamespace(document=None, photo=photo, media=types.MessageMediaPhoto(photo=photo))

    assert Sender._file_size(message) == 9900


async def test_a_small_file_also_goes_through_the_gate(tmp_path):
    """Anything under 8 MB used to bypass the gate, the pacer and the throttle window."""
    peak = {"now": 0, "max": 0}

    class SlowClient:
        def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            async def generate():
                peak["now"] += 1
                peak["max"] = max(peak["max"], peak["now"])
                await asyncio.sleep(0.01)
                peak["now"] -= 1
                yield b"z" * int(request_size or 1)

            return generate()

    sender = Sender(SlowClient(), tmp_path, download_gate=1)
    # Take the pacer out of the picture: this test is about the gate alone.
    _free_pacers(sender)
    size = 3 * deliver_module.DOWNLOAD_CHUNK
    message = _message(9, size=size)

    path = await sender._download(message)

    assert os.path.getsize(path) == size
    assert peak["max"] == 1
    os.unlink(path)


async def test_a_stream_keeps_more_than_one_chunk_in_flight(tmp_path):
    """Depth 2 fills the round trip: two requests per stream travel at once."""
    peak = {"now": 0, "max": 0}

    class SlowClient:
        def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            async def generate():
                peak["now"] += 1
                peak["max"] = max(peak["max"], peak["now"])
                await asyncio.sleep(0.01)
                peak["now"] -= 1
                yield b"z" * int(request_size or 1)

            return generate()

    size = 4 * deliver_module.DOWNLOAD_CHUNK
    message = _message(9, size=size)

    shallow = Sender(SlowClient(), tmp_path, download_streams=2, download_gate=16, download_depth=1)
    _free_pacers(shallow)
    await shallow._download_parallel(message, str(tmp_path / "shallow.bin"), size, streams=2)
    assert peak["max"] == 2

    peak["max"] = 0
    deep = Sender(SlowClient(), tmp_path, download_streams=2, download_gate=16, download_depth=2)
    _free_pacers(deep)
    await deep._download_parallel(message, str(tmp_path / "deep.bin"), size, streams=2)
    assert peak["max"] == 4
    assert os.path.getsize(tmp_path / "deep.bin") == size


def test_streams_are_split_between_the_files_in_flight(tmp_path):
    """Five threads streaming at once must not queue eighty requests behind sixteen slots."""
    sender = Sender(object(), tmp_path, download_streams=16, download_gate=16)
    size = 512 * 1024 * 1024

    assert sender._stream_budget(size) == 16  # alone it may use the whole gate
    assert sender._stream_budget(200 * 1024 * 1024) == 13  # a smaller file needs fewer
    for _ in range(5):
        sender._enter_file()
    assert sender._stream_budget(size) == 3  # five files share sixteen slots
    for _ in range(5):
        sender._leave_file()
    assert sender._active_files == 0
    assert sender._stream_budget(size) == 16


async def test_pacer_spaces_requests_instead_of_bursting(tmp_path, monkeypatch):
    """Eight streams must not open eight GetFile requests in the same instant."""
    sleeps: list[float] = []
    clock = {"now": 0.0}

    async def fake_sleep(seconds):
        sleeps.append(round(seconds, 4))
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(4.0)

    await asyncio.gather(*(pacer.wait() for _ in range(4)))

    # The first request goes out at once, the rest wait for their slot.
    assert sleeps == [0.25, 0.25, 0.25]


def test_pacer_ignores_a_lone_penalty(monkeypatch):
    """One unlucky file is not proof that the account is over its budget."""
    clock = {"now": 100.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(16.0)

    pacer.on_throttled()
    assert pacer.rate == pytest.approx(16.0)

    # A minute later, another lone penalty: still not a burst.
    clock["now"] += 60.0
    pacer.on_throttled()
    assert pacer.rate == pytest.approx(16.0)

    # Two inside the window is a burst and does shrink the rate.
    clock["now"] += 0.5
    pacer.on_throttled()
    assert pacer.rate == pytest.approx(16.0 * pacing.PACER_SHRINK)


def test_pacer_backs_off_once_per_burst(monkeypatch):
    """Sixteen streams get the same penalty; it must not count sixteen times."""
    clock = {"now": 100.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(16.0)

    for _ in range(16):
        pacer.on_throttled()
    assert pacer.rate == pytest.approx(16.0 * pacing.PACER_SHRINK)

    # A burst after the cooldown is a new event and does shrink it again.
    clock["now"] += 5.0
    for _ in range(4):
        pacer.on_throttled()
    assert pacer.rate == pytest.approx(16.0 * pacing.PACER_SHRINK**2)

    # But it never crawls below the floor, or the line would sit idle.
    for _ in range(50):
        clock["now"] += 5.0
        pacer.on_throttled()
    assert pacer.rate == pytest.approx(pacing.MIN_DOWNLOAD_RATE)


def test_pacer_creeps_back_after_a_clean_run(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(4.0)
    pacer.on_throttled()
    pacer.on_throttled()
    low = pacer.rate
    assert low < 4.0

    for _ in range(pacing.PACER_GROW_AFTER):
        pacer.on_clean()
    assert pacer.rate == low, "a burst of clean requests inside one second is not proof"

    clock["now"] += pacing.PACER_GROW_SECONDS
    pacer.on_clean()
    assert pacer.rate > low

    for _ in range(200):
        clock["now"] += pacing.PACER_GROW_SECONDS
        for _ in range(pacing.PACER_GROW_AFTER):
            pacer.on_clean()
    assert pacer.rate == pytest.approx(4.0)


async def test_upload_governor_holds_every_stream_back(monkeypatch):
    """One penalty stops the whole account, not just the stream that saw it."""
    sleeps: list[float] = []
    clock = {"now": 0.0}

    async def fake_sleep(seconds):
        sleeps.append(round(seconds, 4))
        clock["now"] += seconds

    monkeypatch.setattr(pacing.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["now"])
    governor = pacing.UploadGovernor(16.0)
    governor.pacer = pacing.RequestPacer(10_000.0)  # isolate the window from the spacing

    governor.on_flood(5)
    await governor.wait()
    assert sleeps == [5.0]

    # A shorter penalty arriving while the window runs must not open it early.
    before = governor.until
    assert governor.on_flood(1) is False
    assert governor.until >= before


async def test_save_part_waits_out_the_account_window(monkeypatch):
    """Eight streams collect one penalty, not eight: they retry after the window."""
    clock = {"now": 0.0}
    calls: list[float] = []

    async def fake_sleep(seconds):
        clock["now"] += seconds

    class OnceThrottled:
        def __init__(self):
            self.hits = 0

        async def __call__(self, request):
            calls.append(clock["now"])
            self.hits += 1
            if self.hits == 1:
                raise errors.FloodPremiumWaitError(request=None, capture=3)
            return True

    monkeypatch.setattr(pacing.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["now"])
    client = OnceThrottled()
    governor = pacing.UploadGovernor(16.0)
    governor.pacer = pacing.RequestPacer(10_000.0)

    waits = await asyncio.gather(
        *(uploader.save_part(client, 7, index, 8, b"p" * 16, name="clip.mp4", governor=governor) for index in range(8))
    )

    # One stream saw the penalty; the other seven were held by the same window
    # instead of collecting seven penalties of their own.
    assert sum(waits) == 1
    # Every retry waited out the same 3 second window instead of re-asking at once.
    assert calls[0] == 0.0
    assert all(when >= 3.0 for when in calls[1:])


class _ClosingIterator:
    """A download iterator that records being closed, like Telethon's own."""

    def __init__(self, payload: bytes, client: "_ClosingClient") -> None:
        self._payload = payload
        self._client = client
        self._sent = False

    def __aiter__(self) -> "_ClosingIterator":
        return self

    async def __anext__(self) -> bytes:
        if self._sent:
            raise StopAsyncIteration
        self._sent = True
        return self._payload

    async def close(self) -> None:
        self._client.closed += 1


class _ClosingClient:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.closed = 0

    def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        return _ClosingIterator(self.payload[offset : offset + request_size], self)


async def test_chunk_releases_the_download_iterator(tmp_path):
    """A byte-range fetch must hand the borrowed sender back to Telethon."""
    client = _ClosingClient(b"abc")
    sender = Sender(client, tmp_path)
    message = types.Message(id=9, peer_id=types.PeerChannel(2), date=None, message="")

    data = await sender._chunk(message, 0, 3)

    assert data == b"abc"
    assert client.closed == 1


@pytest.mark.parametrize(
    ("size", "streams"),
    [
        (1 * 1024**2, 1),
        (20 * 1024**2, 2),
        (48 * 1024**2, 3),
        (200 * 1024**2, 8),
        (2 * 1024**3, 8),
    ],
)
def test_download_streams_scale_with_file_size(size, streams):
    from app.pipeline.deliver import download_streams_for

    assert download_streams_for(size) == streams


class _PipingClient:
    """Serves iter_download and records the file parts that get uploaded."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.parts: list = []

    async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        position = offset
        sent = 0
        while position < len(self.payload) and (limit is None or sent < limit):
            yield self.payload[position : position + request_size]
            position += stride if stride is not None else request_size
            sent += 1

    async def __call__(self, request):
        self.parts.append(request)
        return True


async def test_stream_upload_pipes_download_into_upload(tmp_path):
    payload = bytes(range(256)) * (6 * 1024)  # 1.5 MiB, so three 512 KB parts
    client = _PipingClient(payload)
    sender = Sender(client, tmp_path, upload_streams=3, download_streams=3)
    message = _message(size=len(payload))

    handle = await sender._stream_upload(message)

    assert isinstance(handle, types.InputFileBig)
    assert handle.parts == 3
    ordered = sorted(client.parts, key=lambda request: request.file_part)
    assert [request.file_part for request in ordered] == [0, 1, 2]
    assert b"".join(request.bytes for request in ordered) == payload


class _ThrottledPipingClient(_PipingClient):
    """Rejects the first upload part the way a non-premium account is rejected."""

    def __init__(self, payload: bytes):
        super().__init__(payload)
        self.refused = 0

    async def __call__(self, request):
        if self.refused == 0:
            self.refused = 1
            raise errors.FloodPremiumWaitError(request=None, capture=3)
        return await super().__call__(request)


async def test_stream_upload_counts_the_flood_waits_it_absorbs(tmp_path, monkeypatch, caplog):
    payload = b"q" * (1024 * 1024)  # two 512 KB parts
    client = _ThrottledPipingClient(payload)
    sender = Sender(client, tmp_path, upload_streams=1, download_streams=1)
    message = _message(size=len(payload))
    sleeps: list[float] = []
    clock = {"now": 0.0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])

    with caplog.at_level(logging.INFO):
        handle = await sender._stream_upload(message)

    assert isinstance(handle, types.InputFileBig)
    # The pacer sleeps a fraction between its GetFile requests; the only whole
    # second pause is the account window the penalty opened.
    assert [round(seconds, 1) for seconds in sleeps if seconds >= 1.0] == [3.0]
    assert "holding every stream back" in caplog.text
    assert b"".join(
        sorted(client.parts, key=lambda request: request.file_part)[index].bytes for index in range(handle.parts)
    ) == payload
    # The summary line now also says where the wall clock went, so match the tail only.
    assert "1 flood waits)" in caplog.text
    assert "straight to the server" in caplog.text


async def test_stream_upload_survives_a_partial_last_chunk(tmp_path):
    payload = b"z" * (1024 * 1024 + 77)
    client = _PipingClient(payload)
    sender = Sender(client, tmp_path, upload_streams=2, download_streams=2)
    message = _message(size=len(payload))

    handle = await sender._stream_upload(message)

    assert handle.parts == 3
    ordered = sorted(client.parts, key=lambda request: request.file_part)
    assert b"".join(request.bytes for request in ordered) == payload


async def test_reupload_streams_large_documents_instead_of_downloading(tmp_path, monkeypatch):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    streamed: list[int] = []

    async def fake_stream(message):
        streamed.append(message.id)
        return types.InputFileBig(id=11, parts=2, name="big.mp4")

    async def refuse(message):
        raise AssertionError("a streamed file must not be written to disk")

    monkeypatch.setattr(sender, "_stream_upload", fake_stream)
    monkeypatch.setattr(sender, "_download", refuse)

    await sender._reupload(types.PeerChannel(2), [_message(size=64 * 1024 * 1024)], Transform())

    assert streamed == [1]
    assert client.calls[0][0] == "send_file"
    assert isinstance(client.calls[0][1], types.InputFileBig)


async def test_parallel_download_uses_one_stream_for_small_files(tmp_path):
    payload = b"x" * 100
    client = _StreamingClient(payload)
    sender = Sender(client, tmp_path)
    message = types.Message(id=1, peer_id=types.PeerChannel(2), date=None, message="")
    path = tmp_path / "out.bin"

    await sender._download_parallel(message, str(path), len(payload))

    assert path.read_bytes() == payload
    assert client.requests == 1

async def test_send_path_uploads_big_files_over_several_streams(tmp_path, monkeypatch):
    from app.pipeline import deliver as deliver_module

    uploaded: list[tuple[str, int]] = []

    async def fake_upload(client, path, *, streams=4, progress=None, governor=None, meter=None, gate=None):
        uploaded.append((str(path), streams))
        if meter is not None:
            meter(1024)
        return types.InputFileBig(id=7, parts=3, name="clip.mp4")

    monkeypatch.setattr(deliver_module.uploader, "BIG_FILE_BYTES", 0)
    monkeypatch.setattr(deliver_module.uploader, "upload_file", fake_upload)
    client = FakeClient()
    sender = Sender(client, tmp_path, upload_streams=6)
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x" * 1024)

    await sender._send_path(None, str(path), message=_message(size=1024), caption="hi", entities=[], silent=False)

    assert uploaded == [(str(path), 6)]
    sent_file = next(item for kind, item in client.calls if kind == "send_file")
    assert isinstance(sent_file, types.InputFileBig)


async def test_send_path_keeps_small_files_as_paths(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x" * 1024)

    await sender._send_path(None, str(path), message=_message(size=1024), caption="hi", entities=[], silent=False)

    sent_file = next(item for kind, item in client.calls if kind == "send_file")
    assert sent_file == str(path)

async def test_a_file_that_keeps_flooding_waits_on_its_own(tmp_path, monkeypatch):
    """One attachment that will not come down does not spend its DC's budget for the rest."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_ThrottledClient(b"w" * 32, failures=0), tmp_path, download_gate=16)
    stuck = _message(5147)
    other = _message(5148)
    sender._active_files = 3
    penalty = errors.FloodPremiumWaitError(request=None, capture=3)

    for _ in range(deliver_module.FILE_FLOOD_BUDGET):
        assert sender._pause_for_flood(stuck, penalty, 4) == 0.0
        clock["now"] += 10.0

    assert sender._pause_for_flood(stuck, penalty, 4) == pytest.approx(3.5)

    # A second file of the same datacenter being refused changes the answer: now the
    # whole DC is over its budget, so the pacer holds it and no file sleeps alone.
    assert sender._pause_for_flood(other, penalty, 4) == 0.0
    assert sender._pause_for_flood(stuck, penalty, 4) == 0.0


async def test_a_lone_file_holds_its_datacenter(tmp_path, monkeypatch):
    """With nothing else downloading, the penalty parks the DC's next slot, not the account."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_ThrottledClient(b"w" * 32, failures=0), tmp_path, download_gate=16)
    message = _message(31)
    sender._active_files = 1
    penalty = errors.FloodPremiumWaitError(request=None, capture=3)

    for _ in range(deliver_module.FILE_FLOOD_BUDGET + 2):
        assert sender._pause_for_flood(message, penalty, 4) == 0.0
        clock["now"] += 10.0

    assert sender._pacer_for(4)._next == pytest.approx(clock["now"] - 10.0 + 3.5)
    assert sender._throttle_until == 0.0, "one DC's budget does not pause the account"


async def test_an_album_drops_the_file_telegram_will_not_hand_over(tmp_path, caplog, monkeypatch):
    sender = Sender(FakeClient(), tmp_path)
    good = _message(11)
    bad = _message(12)
    kept = str(tmp_path / "good.bin")

    async def download(message):
        if message.id == 12:
            raise SendFailure("FILE_STUCK", "Telegram kept throttling this file", retryable=True)
        return kept

    monkeypatch.setattr(sender, "_download", download)
    with caplog.at_level(logging.WARNING):
        paths = await sender._download_album([good, bad])

    assert paths == [kept, None]
    assert "sending the rest without it" in caplog.text


async def test_an_album_that_loses_every_file_is_still_a_failure(tmp_path, caplog, monkeypatch):
    sender = Sender(FakeClient(), tmp_path)

    async def download(message):
        raise SendFailure("FILE_STUCK", "Telegram kept throttling this file", retryable=True)

    monkeypatch.setattr(sender, "_download", download)
    with caplog.at_level(logging.WARNING), pytest.raises(SendFailure) as caught:
        await sender._download_album([_message(11), _message(12)])

    assert caught.value.code == "FILE_STUCK"


async def test_a_file_that_never_stops_flooding_gives_up_on_its_own(tmp_path, monkeypatch):
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    client = _ThrottledClient(b"v" * 8, failures=10_000)
    sender = Sender(client, tmp_path)
    sender._active_files = 2
    message = types.Message(id=21, peer_id=types.PeerChannel(2), date=None, message="")

    with pytest.raises(SendFailure) as caught:
        await sender._chunk(message, 0, 8)

    assert caught.value.code == "FILE_STUCK"
    assert client.calls == deliver_module.FLOOD_CHUNK_RETRIES

class _PickyClient(_ThrottledClient):
    """Serves every file except the one Telegram will not hand over."""

    def __init__(self, payload: bytes, stuck_id: int):
        super().__init__(payload, failures=0)
        self.stuck_id = stuck_id

    async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        self.calls += 1
        if message.id == self.stuck_id:
            raise errors.FloodPremiumWaitError(request=None, capture=3)
        yield self.payload[offset : offset + request_size]


async def test_a_stuck_file_reaches_the_album_as_a_dropped_item(tmp_path, monkeypatch):
    """The whole path, not a stub: _chunk gives up and the album sends the rest."""
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_PickyClient(b"q" * 8, stuck_id=41), tmp_path)

    paths = await sender._download_album([_message(41, size=8), _message(42, size=8)])

    assert paths[0] is None
    assert isinstance(paths[1], str)
    assert Path(paths[1]).read_bytes() == b"q" * 8


@pytest.mark.parametrize("length", [1, 4095, 4096, 57321, 98304, 122880, 299008, 512 * 1024, 900 * 1024])
def test_chunk_length_is_a_limit_telegram_accepts(length):
    """Telegram only takes a power-of-two multiple of 4 KB, so a tail is rounded down."""
    limit = deliver_module.chunk_length(length)

    assert limit % deliver_module.DOWNLOAD_CHUNK_MIN == 0
    assert limit & (limit - 1) == 0
    assert deliver_module.DOWNLOAD_CHUNK_MIN <= limit <= deliver_module.DOWNLOAD_CHUNK
    assert limit <= max(deliver_module.DOWNLOAD_CHUNK_MIN, length)


class _LimitCheckingClient:
    """Behaves like upload.getFile: a limit that is not a power-of-two multiple of 4 KB is refused."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.limits: list[int] = []

    def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        async def generate():
            asked = int(request_size or 1)
            self.limits.append(asked)
            if asked % deliver_module.DOWNLOAD_CHUNK_MIN or asked & (asked - 1):
                raise errors.LimitInvalidError(request=None)
            yield self.payload[offset : offset + asked]

        return generate()


async def test_a_photo_tail_is_asked_for_in_a_limit_telegram_accepts(tmp_path):
    """A 57321-byte photo used to end with a 53248-byte request, which Telegram refuses."""
    payload = b"p" * 57321
    client = _LimitCheckingClient(payload)
    sender = Sender(client, tmp_path)
    _free_pacers(sender)

    path = await sender._download(_message(55, size=len(payload)))

    assert Path(path).read_bytes() == payload
    assert client.limits == [deliver_module.DOWNLOAD_CHUNK]
    os.unlink(path)


async def test_a_rejected_chunk_says_which_range_it_was(tmp_path, caplog):
    class Broken:
        def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            async def generate():
                raise errors.LimitInvalidError(request=None)
                yield b""  # pragma: no cover - keeps this an async generator

            return generate()

    sender = Sender(Broken(), tmp_path)
    _free_pacers(sender)

    with caplog.at_level(logging.WARNING), pytest.raises(errors.RPCError):
        await sender._chunk(_message(56, size=57321), 0, 57321)

    assert "download 56 chunk at 0 (57321 bytes) failed" in caplog.text


class _BrokenStreamClient:
    """Serves every range except one, which Telegram refuses outright."""

    def __init__(self, payload: bytes, bad_offset: int):
        self.payload = payload
        self.bad_offset = bad_offset

    def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        async def generate():
            if offset == self.bad_offset:
                raise errors.LimitInvalidError(request=None)
            yield self.payload[offset : offset + int(request_size or 1)]

        return generate()


async def test_a_failed_stream_leaves_no_exception_behind(tmp_path):
    """The finished task that raised must be awaited, not left to the garbage collector."""
    loop = asyncio.get_running_loop()
    seen: list[dict] = []
    loop.set_exception_handler(seen.append)
    chunk = deliver_module.DOWNLOAD_CHUNK
    try:
        sender = Sender(_BrokenStreamClient(b"z" * (4 * chunk), bad_offset=chunk), tmp_path)
        _free_pacers(sender)
        sender.download_gate = asyncio.Semaphore(8)

        with pytest.raises(errors.RPCError):
            await sender._download_parallel(_message(57, size=4 * chunk), str(tmp_path / "x.bin"), 4 * chunk, streams=2)

        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0.01)
    finally:
        loop.set_exception_handler(None)

    assert [entry.get("message") for entry in seen] == []


class _EmptyDownloadClient(FakeClient):
    """download_media hands the path back but never writes a byte."""

    async def download_media(self, message, file=None, thumb=None, progress_callback=None):
        self.calls.append(("download", message.id))
        Path(file).write_bytes(b"")
        return file


async def test_a_download_that_returns_nothing_is_an_empty_media_failure(tmp_path):
    """An empty file used to be uploaded, and the destination refused the album.

    MediaInvalidError on SendMultiMediaRequest is what a zero-byte upload looks like
    from the other end, so the sender has to notice before it uploads.
    """
    sender = Sender(_EmptyDownloadClient(), tmp_path)

    with pytest.raises(SendFailure) as caught:
        await sender._download_unmetered(pytypes.SimpleNamespace(id=99), str(tmp_path / "empty.bin"))

    assert caught.value.code == "MEDIA_EMPTY"
    assert caught.value.fatal


class _AlbumRefusingClient(FakeClient):
    """Refuses the album as a whole, then every item except the bad one."""

    async def send_file(self, entity, file, **kwargs):
        items = file if isinstance(file, list) else [file]
        self.calls.append(("send_file", file))
        self.file_kwargs.append(kwargs)
        if len(items) > 1:
            raise errors.MediaInvalidError(request=None)
        if any(str(item).endswith("bad.bin") for item in items):
            raise errors.MediaInvalidError(request=None)
        return [pytypes.SimpleNamespace(id=self._new_id()) for _ in items]


async def test_an_album_sends_the_rest_when_telegram_refuses_one_item(tmp_path, caplog, monkeypatch):
    """One refused picture must not cost the other nine their delivery."""
    messages = [_photo_message(1), _photo_message(2), _photo_message(3)]
    for message in messages:
        message.grouped_id = 4242
    sender = Sender(_AlbumRefusingClient(), tmp_path)
    names = {1: "one.bin", 2: "bad.bin", 3: "three.bin"}

    async def download(message):
        path = str(tmp_path / names[message.id])
        Path(path).write_bytes(b"x")
        return path

    monkeypatch.setattr(sender, "_download", download)
    with caplog.at_level(logging.WARNING):
        ids = await sender.send(
            mode="reupload",
            auto_reupload=True,
            transform_json=None,
            source=_source(),
            destination=_destination(),
            messages=messages,
            attribution=False,
        )

    assert len(ids) == 2, "the two good pictures still arrive"
    assert "sending its 3 item(s) one by one" in caplog.text
    assert "album item 2 will not upload (MediaInvalidError)" in caplog.text


async def test_a_penalty_sleeps_outside_the_gate(tmp_path):
    """A file sitting out a penalty must not park the account's only permit."""
    started = {"at": 0.0}
    seen: list[float] = []

    class SlowClient:
        def __init__(self):
            self.penalised = False

        def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            async def generate():
                seen.append(time.monotonic())
                if message.id == 1 and not self.penalised:
                    self.penalised = True
                    raise errors.FloodWaitError(request=None, capture=1)
                yield b"z" * 16

            return generate()

    sender = Sender(SlowClient(), tmp_path, download_gate=1)
    _free_pacers(sender)
    # One permit: a penalty that kept it would serialise the two files.
    sender._pause_for_flood = lambda message, exc, dc_id=0: 1.0
    started["at"] = time.monotonic()
    await asyncio.gather(
        sender._chunk(_message(1, size=16), 0, 16),
        sender._chunk(_message(2, size=16), 0, 16),
    )

    assert len(seen) == 3, "the second file asked while the first one slept"
    assert seen[1] - started["at"] < 0.5, "the second request waited for the penalty"


async def test_a_penalty_only_slows_the_datacenter_that_gave_it(tmp_path):
    sender = Sender(FakeClient(), tmp_path, download_gate=16)
    before = sender.download_pacer.rate
    ceiling = sender._pacer_for(4).rate

    for _ in range(2):
        sender._pause_for_flood(_message(1), errors.FloodWaitError(request=None, capture=25), 4)

    assert sender._pacer_for(4).rate < ceiling
    assert sender.download_pacer.rate == before, "the account pacer is the shared ceiling"
    assert sender._pacer_for(2) is not sender._pacer_for(4)


async def test_a_penalty_pushes_the_datacenter_clock_not_every_sleeper(tmp_path, monkeypatch):
    """The pause lives in the pacer, so a stream never sleeps while holding a permit."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(FakeClient(), tmp_path, download_gate=16)

    assert sender._pause_for_flood(_message(1), errors.FloodWaitError(request=None, capture=4), 4) == 0.0

    assert sender._pacer_for(4)._next == pytest.approx(1004.5)


async def test_a_peer_that_refused_a_forward_is_not_asked_again(tmp_path):
    # A post from an open channel still lives in a discussion group once the rule
    # follows its comments, and that group is the protected one. Every batch used to
    # spend a forward and a copy on finding that out: 138 rejected requests in eight
    # hours of production.
    client = FakeClient(fail_forward=True)
    sender = Sender(client, tmp_path)
    kwargs = dict(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        messages=[_message()],
        attribution=False,
    )

    await sender.send(**kwargs)
    assert sender.last_strategy == "copy"
    client.calls.clear()

    await sender.send(**kwargs)

    # The peer is remembered, so the next batch goes straight to the re-upload.
    assert [call[0] for call in client.calls] == ["chunk", "send_file"]
    assert sender._protected_peers == {111}


async def test_the_memo_is_per_peer_not_per_account(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    sender._protected_peers.add(111)
    other = pytypes.SimpleNamespace(
        channel_id=999, access_hash=1, noforwards=False, title="其他频道", username="other"
    )
    kwargs = dict(
        mode="forward",
        auto_reupload=False,
        transform_json=None,
        destination=_destination(),
        messages=[_message()],
        attribution=False,
    )

    await sender.send(source=_source(), **kwargs)
    await sender.send(source=other, **kwargs)

    assert [call[0] for call in client.calls] == ["send_file", "forward"]


def test_progress_is_logged_four_times_less_often_than_it_is_drawn(tmp_path, monkeypatch, caplog):
    """The console follows every five seconds, the log only every twenty.

    Both used to share one five-second clock, which made every transfer print about
    twenty lines and buried the rest of the log (2322 of 2694 lines over six hours).
    """
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    drawn: list[int] = []
    sender = Sender(object(), tmp_path, on_progress=lambda label, pct, sent, total: drawn.append(pct))
    progress = sender._progress("download 7")
    caplog.set_level(logging.INFO, logger="app.pipeline.deliver")

    progress(10, 1000)  # 1% -> both speak
    clock["now"] += 19.0
    progress(20, 1000)  # 2% at t=19 -> only the console
    clock["now"] += 1.5
    progress(30, 1000)  # 3% at t=20.5 -> the log again, the console is still inside 5s
    progress(1000, 1000)  # the end always speaks

    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("download 7:")]
    assert [line.split(": ", 1)[1] for line in lines] == ["1% of 1000 B", "3% of 1000 B", "100% of 1000 B"]
    assert drawn == [1, 2, 100]

def test_a_transfer_that_stops_moving_still_says_so(tmp_path, monkeypatch, caplog):
    clock = {"now": 5000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(object(), tmp_path)
    progress = sender._progress("download 9")
    caplog.set_level(logging.INFO, logger="app.pipeline.deliver")

    progress(400, 1000)  # 40% -> logged
    clock["now"] += 30.0
    progress(400, 1000)  # unchanged, inside the stall window -> silence
    clock["now"] += 91.0
    progress(400, 1000)  # 121s at the same percentage -> the heartbeat

    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("download 9:")]
    assert lines == ["download 9: 40% of 1000 B", "download 9: still 40% of 1000 B"]
def test_an_expired_file_reference_is_renewed_not_restarted(tmp_path):
    client = FakeClient()
    client.expire_times = 1
    sender = Sender(client, tmp_path)
    _free_pacers(sender)
    message = _message(1, size=4096)

    data = asyncio.run(sender._chunk(message, 0, 4096))

    assert len(data) == 4096
    assert client.refreshed == [(111, [1])]
    # The caller still holds the old object; the next chunk must use the renewed one.
    asyncio.run(sender._chunk(message, 0, 4096))
    assert client.refreshed == [(111, [1])]


def test_a_flood_wait_during_reference_refresh_is_not_swallowed(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    _free_pacers(sender)
    message = _message(1, size=4096)

    async def flood(*args, **kwargs):
        raise errors.FloodWaitError(request=None, capture=42)

    client.get_messages = flood

    with pytest.raises(errors.FloodWaitError) as caught:
        asyncio.run(sender._refresh_reference(message))

    assert caught.value.seconds == 42





def test_reference_cache_is_ttl_bound(tmp_path):
    client = FakeClient()
    sender = Sender(client, tmp_path)
    _free_pacers(sender)
    message = _message(1, size=4096)

    client.expire_times = 1
    asyncio.run(sender._chunk(message, 0, 4096))
    assert client.refreshed == [(111, [1])]

    key = sender._reference_identity(message)
    stored_at, fresh = sender._refreshed[key]
    sender._refreshed[key] = (
        stored_at - deliver_module.REFERENCE_TTL - 1,
        fresh,
    )
    client.expire_times = 1
    asyncio.run(sender._chunk(message, 0, 4096))
    assert len(client.refreshed) == 2

def test_a_reference_that_keeps_expiring_gives_the_delivery_up(tmp_path):
    client = FakeClient()
    client.expire_times = 99
    sender = Sender(client, tmp_path)
    _free_pacers(sender)

    with pytest.raises(SendFailure) as caught:
        asyncio.run(sender._chunk(_message(1, size=4096), 0, 4096))

    assert caught.value.code == "FILE_REFERENCE_EXPIRED"
    assert caught.value.retryable is True
    assert len(client.refreshed) == deliver_module.REFERENCE_REFRESHES


class _RangeClient:
    """Serves one range per request and remembers which ranges were asked for."""

    def __init__(self, payload: bytes, die_at: int | None = None):
        self.payload = payload
        self.die_at = die_at
        self.offsets: list[int] = []

    async def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        self.offsets.append(int(offset))
        if self.die_at is not None and offset >= self.die_at:
            raise OSError("link down")
        yield self.payload[offset : offset + request_size]


async def test_a_retry_only_asks_for_the_chunks_it_is_missing(tmp_path, monkeypatch):
    """A half-finished parallel download resumes from its bitmap, not from zero."""
    monkeypatch.setattr(deliver_module, "DOWNLOAD_CHUNK", 2048)
    payload = bytes(range(256)) * 40  # 10240 bytes over five chunks
    path = tmp_path / "out.bin"
    path.write_bytes(payload[:4096] + b"\x00" * (len(payload) - 4096))
    Path(str(path) + ".map").write_bytes(b"\x01\x01\x00\x00\x00")
    client = _RangeClient(payload)
    sender = Sender(client, tmp_path)
    message = types.Message(id=1, peer_id=types.PeerChannel(2), date=None, message="")

    await sender._download_parallel(message, str(path), len(payload), streams=2, resumable=True)

    assert path.read_bytes() == payload
    assert sorted(client.offsets) == [4096, 4096, 8192]


async def test_a_failed_download_keeps_its_chunks_and_resumes(tmp_path, monkeypatch):
    """A network failure leaves the bytes on disk and the next attempt picks them up."""
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(deliver_module.asyncio, "sleep", no_sleep)
    # Four 512 KB chunks: the first one lands, the second one dies on the wire.
    payload = bytes(range(256)) * 8192
    message = _message(7, size=len(payload))
    token = deliver_module.traffic.CURRENT_DELIVERY.set(42)
    try:
        sender = Sender(_RangeClient(payload, die_at=524288), tmp_path)
        with pytest.raises(SendFailure):
            await sender._download(message)
        path = tmp_path / "d42_111_7.mp4"
        assert path.read_bytes() == payload[:524288]

        client = _RangeClient(payload)
        got = await Sender(client, tmp_path)._download(message)
    finally:
        deliver_module.traffic.CURRENT_DELIVERY.reset(token)

    assert got == str(path)
    assert path.read_bytes() == payload
    assert client.offsets == [524288, 1048576, 1572864]


async def test_a_finished_download_is_not_fetched_again(tmp_path):
    """A file whose last attempt completed is reused even if the row was reset."""
    client = FakeClient()
    sender = Sender(client, tmp_path)
    message = _message(7, size=4096)
    token = deliver_module.traffic.CURRENT_DELIVERY.set(42)
    try:
        path = tmp_path / "d42_111_7.mp4"
        path.write_bytes(b"q" * 4096)
        Path(str(path) + ".done").write_bytes(b"")
        got = await sender._download(message)
    finally:
        deliver_module.traffic.CURRENT_DELIVERY.reset(token)

    assert got == str(path)
    assert not [call for call in client.calls if call[0] == "chunk"]


def test_a_failed_attempt_can_keep_its_temp_file(tmp_path):
    sender = Sender(FakeClient(), tmp_path)
    path = tmp_path / "keep.bin"
    path.write_bytes(b"x")
    sender._discard([str(path)], keep=True)
    assert path.exists()
    sender._discard([str(path)])
    assert not path.exists()


def test_discarding_a_file_takes_its_resume_sidecars_with_it(tmp_path):
    sender = Sender(FakeClient(), tmp_path)
    path = tmp_path / "done.bin"
    path.write_bytes(b"x")
    (tmp_path / "done.bin.map").write_bytes(b"\x01")
    (tmp_path / "done.bin.parts").write_bytes(b"\x01")
    (tmp_path / "done.bin.done").write_bytes(b"")

    sender._discard([str(path)])

    assert not path.exists()
    assert not (tmp_path / "done.bin.map").exists()
    assert not (tmp_path / "done.bin.parts").exists()
    assert not (tmp_path / "done.bin.done").exists()

async def test_a_partial_file_is_dropped_when_the_disk_is_short(tmp_path):
    """Keeping a half file is only worth it while the volume has room for it."""
    client = FakeClient()
    sender = Sender(client, tmp_path)
    stale = tmp_path / "d42_111_7.mp4"
    stale.write_bytes(b"old")
    Path(str(stale) + ".done").write_bytes(b"")
    sender._room_for = lambda size: False
    token = deliver_module.traffic.CURRENT_DELIVERY.set(42)
    try:
        path = await sender._download(_message(7, size=1024))
    finally:
        deliver_module.traffic.CURRENT_DELIVERY.reset(token)

    assert path == str(stale)
    assert client.calls
    # The stale bytes were thrown away before the download, not appended to.
    assert Path(path).stat().st_size == 1024

async def test_reading_an_album_takes_the_pacing_slot_first(tmp_path):
    """A history read is one request; a backfill of two hundred posts is a burst."""
    order: list[str] = []

    class CountingClient(FakeClient):
        async def get_messages(self, peer, ids=None, **kwargs):
            order.append("get")
            return await super().get_messages(peer, ids=ids)

    async def pace() -> None:
        order.append("pace")

    sender = Sender(CountingClient(), tmp_path, pace_history=pace)
    await sender._album_messages(111, [5])

    assert order == ["pace", "get"]


async def test_every_refusal_of_the_same_range_waits_longer(tmp_path, monkeypatch):
    """Twenty refusals in fifty seconds is what earns a longer penalty, not a file."""
    sleeps: list[float] = []
    clock = {'now': 1000.0}

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock['now'] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_ThrottledClient(b"v" * 8, failures=10_000), tmp_path)
    sender._active_files = 2
    message = types.Message(id=21, peer_id=types.PeerChannel(2), date=None, message="")

    with pytest.raises(SendFailure):
        await sender._chunk(message, 0, 8)

    assert sleeps[:4] == [pytest.approx(3.5), pytest.approx(7.0), pytest.approx(14.0), pytest.approx(28.0)]
    assert max(sleeps) <= deliver_module.MAX_THROTTLE_SLEEP
    assert sleeps == sorted(sleeps), "the wait must never shrink between refusals"
    assert len(sleeps) == deliver_module.FLOOD_CHUNK_RETRIES


async def test_one_stuck_file_does_not_slow_the_whole_account(tmp_path, monkeypatch):
    """A file Telegram will not hand over is that file's problem, not the account's.

    Every penalty used to reach the account pacer, so one stuck attachment walked DC4
    to the floor and then held DC1 and DC5 -- which had never been refused at all --
    at a quarter of their rate for the rest of the day.
    """
    clock = {'now': 1000.0}

    async def fake_sleep(seconds):
        clock['now'] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_ThrottledClient(b"v" * 8, failures=10_000), tmp_path)
    sender._active_files = 2
    message = types.Message(id=21, peer_id=types.PeerChannel(2), date=None, message="")

    with pytest.raises(SendFailure):
        await sender._chunk(message, 0, 8)

    assert sender.download_pacer.rate == sender.download_pacer.ceiling
    assert sender._pacer_for(0).rate < sender._pacer_for(0).ceiling, "the datacenter still backs off"


def test_a_datacenter_opens_below_the_account_budget(monkeypatch):
    """A cold DC pacer starts where DC4 saturates, not at the account's 64 req/s.

    Opening at the ceiling cost six penalties in the first thirty seconds of every
    restart (64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8 -> 8.0), and each of those
    bursts used to shrink the shared account pacer as well.
    """
    clock = {"now": 1000.0}
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(64.0, floor=8.0, start=pacing.DC_PACER_START)
    assert pacer.rate == pytest.approx(pacing.DC_PACER_START)

    # Nothing refused it, so it grows by half of itself: 12 -> 18 -> 27 -> 40.5 ->
    # 60.75 -> 64. Doubling used to get there in three steps and leap four times over
    # DC4's ~16 req/s wall, which cost five refusals in sixteen seconds.
    for _ in range(5):
        clock["now"] += pacing.DC_PACER_GROW_SECONDS
        for _ in range(pacing.PACER_GROW_AFTER):
            pacer.on_clean()
    assert pacer.rate == pytest.approx(64.0)

    # The first rate it tries above DC4's ~16 req/s wall is 18, not 64: one refusal
    # to learn the wall instead of five.
    slow = deliver_module.RequestPacer(64.0, floor=8.0, start=pacing.DC_PACER_START)
    clock["now"] += pacing.DC_PACER_GROW_SECONDS
    for _ in range(pacing.PACER_GROW_AFTER):
        slow.on_clean()
    assert slow.rate == pytest.approx(18.0)


def test_the_account_pacer_waits_for_a_second_datacenter(monkeypatch):
    """One datacenter's refusals are its own problem; two mean the account is over budget."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(64.0)

    pacer.on_throttled(4)
    pacer.on_throttled(4)
    assert pacer.rate == 64.0, "the same datacenter twice is one problem"

    pacer.on_throttled(2)
    assert pacer.rate == pytest.approx(64.0 * pacing.PACER_SHRINK)


async def test_the_give_up_line_says_which_file_and_how_big(tmp_path, monkeypatch):
    clock = {'now': 1000.0}

    async def fake_sleep(seconds):
        clock['now'] += seconds

    monkeypatch.setattr(deliver_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    sender = Sender(_ThrottledClient(b"v" * 8, failures=10_000), tmp_path)
    message = _message(5147)

    with pytest.raises(SendFailure) as caught:
        await sender._chunk(message, 0, 8)

    assert "penalties" in str(caught.value)
    assert "dc" in str(caught.value)
    assert "1.0 KB" in str(caught.value)



def test_pacer_stops_just_under_the_rate_that_was_refused(monkeypatch):
    """DC4 backed off 88 times a day because growth walked straight back into the wall."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(
        64.0, floor=8.0, shrink=pacing.DC_PACER_SHRINK, grow_seconds=pacing.DC_PACER_GROW_SECONDS
    )
    pacer.rate = 15.3
    pacer.on_throttled()
    pacer.on_throttled()  # a burst at ~15 req/s is what DC4 kept doing
    assert pacer.rate == pytest.approx(15.3 * pacing.DC_PACER_SHRINK)

    for _ in range(20):
        clock["now"] += pacing.DC_PACER_GROW_SECONDS
        for _ in range(pacing.PACER_GROW_AFTER):
            pacer.on_clean()

    assert pacer.rate == pytest.approx(15.3 * pacing.PACER_WALL_MARGIN, abs=0.01)


def test_the_remembered_wall_fades_after_ten_quiet_minutes(monkeypatch):
    """A datacenter that got faster must not stay pinned at an old refusal."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(64.0, floor=8.0)
    pacer.rate = 15.3
    pacer.on_throttled()
    pacer.on_throttled()

    clock["now"] += 3 * pacing.PACER_WALL_RELAX_SECONDS
    for _ in range(4):
        for _ in range(pacing.PACER_GROW_AFTER):
            pacer.on_clean()
        clock["now"] += pacing.DC_PACER_GROW_SECONDS

    assert pacer.rate > 15.3 * pacing.PACER_WALL_MARGIN


def test_a_wall_does_not_fade_while_the_datacenter_is_idle(monkeypatch):
    """Eight idle hours are not eight proofs that DC4 got faster overnight."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(deliver_module.time, "monotonic", lambda: clock["now"])
    pacer = deliver_module.RequestPacer(
        64.0, floor=8.0, shrink=pacing.DC_PACER_SHRINK, grow_seconds=pacing.DC_PACER_GROW_SECONDS
    )
    pacer.rate = 12.7
    pacer.on_throttled()
    pacer.on_throttled()

    clock["now"] += 8 * 3600
    for _ in range(pacing.PACER_GROW_AFTER):
        pacer.on_clean()

    assert pacer._wall == pytest.approx(12.7 * pacing.PACER_WALL_RELAX_STEP), "one step, not forty"
    assert pacer.rate < 13.0, "the file after a quiet night must not open at 27 req/s"



async def test_library_send_with_random_id_reuses_uploaded_handle(tmp_path):
    class HandleClient:
        def __init__(self):
            self.uploaded = 0
            self.requests = []

        async def upload_file(self, file, **kwargs):
            self.uploaded += 1
            raise AssertionError("an already uploaded library handle must not be uploaded again")

        async def __call__(self, request):
            self.requests.append(request)
            message = pytypes.SimpleNamespace(
                id=777,
                message="caption",
                peer_id=types.PeerChannel(777001),
                document=pytypes.SimpleNamespace(id=888, size=123, access_hash=1, dc_id=2),
            )
            return pytypes.SimpleNamespace(
                updates=[
                    types.UpdateMessageID(random_id=42, id=777),
                    pytypes.SimpleNamespace(message=message),
                ]
            )

    client = HandleClient()
    sender = Sender(client, tmp_path)
    handle = types.InputFile(id=123, parts=1, name="part.bin", md5_checksum="")
    message = await sender.send_library_document(
        types.InputPeerChannel(777001, 1),
        handle,
        name="part.bin",
        caption="caption",
        mime="application/octet-stream",
        random_id=42,
    )
    assert message.id == 777
    assert client.uploaded == 0
    request = client.requests[0]
    assert request.random_id == 42
    assert request.media.file is handle


class _OverreadingClient:
    """Telethon may return a whole transport chunk for a shorter request."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.calls: list[tuple[int, int]] = []

    def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
        async def generate():
            self.calls.append((int(offset), int(request_size or 0)))
            # Deliberately return one transport-sized chunk even for a 100 byte ask.
            yield self.payload[int(offset) : int(offset) + 4096]

        return generate()


def test_fetch_range_trims_oversized_transport_chunks():
    payload = bytes(range(256)) * 40
    client = _OverreadingClient(payload)
    got = asyncio.run(deliver_module.fetch_range(client, object(), 100, 100))
    assert got == payload[100:200]
    assert client.calls == [(0, 4096)]


def test_fetch_range_loops_until_exact_range_is_covered():
    payload = bytes(range(256)) * 40
    client = _OverreadingClient(payload)
    got = asyncio.run(deliver_module.fetch_range(client, object(), 0, 5000))
    assert got == payload[:5000]
    assert sum(size for _offset, size in client.calls) >= 5000
    assert all(offset % size == 0 for offset, size in client.calls)


def test_fetch_range_aligns_unaligned_middle_sample():
    payload = bytes(range(256)) * 40
    client = _OverreadingClient(payload)
    got = asyncio.run(deliver_module.fetch_range(client, object(), 1000, 600))
    assert got == payload[1000:1600]
    assert all(offset % 4096 == 0 and size % 4096 == 0 for offset, size in client.calls)
    assert client.calls[0][0] == 0


def test_fetch_range_empty_and_invalid_requests():
    client = _OverreadingClient(b"abcdef")
    assert asyncio.run(deliver_module.fetch_range(client, object(), 0, 0)) == b""
    assert asyncio.run(deliver_module.fetch_range(client, object(), 2, 3)) == b"cde"
    with pytest.raises(ValueError):
        asyncio.run(deliver_module.fetch_range(client, object(), -1, 3))


def test_fetch_range_rejects_a_short_transport_reply():
    class _Short:
        def __init__(self):
            self.calls = 0

        def iter_download(self, message, offset=0, stride=None, request_size=None, limit=None):
            async def generate():
                self.calls += 1
                if self.calls == 1:
                    yield b"x"
                # Later requests return nothing, so the range cannot complete.

            return generate()

    with pytest.raises(OSError, match="short read"):
        asyncio.run(deliver_module.fetch_range(_Short(), object(), 0, 100))
