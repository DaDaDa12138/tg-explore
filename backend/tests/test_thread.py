"""Post + comment-thread deliveries: order, de-duplication and resume."""
from __future__ import annotations

import types as pytypes
from pathlib import Path

import pytest
from app.pipeline.deliver import Sender, SendFailure, _media_key, _pack_albums
from telethon import errors
from telethon.tl import types

POST = types.Channel(id=111, title="Source", photo=None, date=None, megagroup=False, broadcast=True, access_hash=222)
GROUP = types.Channel(id=999, title="Comments", photo=None, date=None, megagroup=True, broadcast=False, access_hash=888)


def _photo(msg_id: int, photo_id: int, text: str = "", grouped_id=None, date=None) -> pytypes.SimpleNamespace:
    photo = types.Photo(id=photo_id, access_hash=1, file_reference=b"ref", date=None, sizes=[], dc_id=2)
    return pytypes.SimpleNamespace(
        id=msg_id,
        date=date,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        message=text,
        entities=None,
        grouped_id=grouped_id,
        action=None,
    )


class ThreadClient:
    """Serves an album, a discussion group and its replies, and records forwards."""

    def __init__(self, album, replies, *, has_discussion=True, page=100):
        self.album = {message.id: message for message in album}
        self.replies = sorted(replies, key=lambda message: message.id, reverse=True)
        self.has_discussion = has_discussion
        self.page = page
        self.forwards: list[tuple[str, list[int]]] = []
        # Every cursor the sender asked for, so a test can tell "read the window
        # again" from "read on from where the last batch stopped".
        self.min_ids: list[int] = []

    async def get_messages(self, entity, ids=None):
        return [self.album[value] for value in (ids or []) if value in self.album]

    async def forward_messages(self, entity, ids, **kwargs):
        self.forwards.append((getattr(kwargs.get("from_peer"), "channel_id", None), list(ids)))
        return [pytypes.SimpleNamespace(id=1000 + index) for index, _ in enumerate(ids)]

    async def __call__(self, request):
        name = type(request).__name__
        if name == "GetDiscussionMessageRequest":
            if not self.has_discussion:
                raise errors.MsgIdInvalidError(request=None)
            return pytypes.SimpleNamespace(chats=[GROUP], messages=[pytypes.SimpleNamespace(id=1)])
        if name == "GetRepliesRequest":
            self.min_ids.append(int(request.min_id or 0))
            floor = int(request.min_id or 0)
            replies = [message for message in self.replies if message.id > floor]
            offset = request.offset_id or 0
            start = 0
            if offset:
                newer = [index for index, message in enumerate(replies) if message.id < offset]
                start = newer[0] if newer else len(replies)
            limit = min(request.limit or self.page, self.page)
            return pytypes.SimpleNamespace(messages=replies[start : start + limit])
        raise AssertionError(f"unexpected request {name}")


def _source(noforwards: bool = False):
    return pytypes.SimpleNamespace(
        channel_id=111, access_hash=222, noforwards=noforwards, title="测试源", username="src"
    )


def _destination():
    return pytypes.SimpleNamespace(channel_id=333, access_hash=444, title="Target")


async def _send_thread(
    client, thread, *, mode="forward", attribution=False, filter_json=None, noforwards=False
):
    sender = Sender(client, __import__("pathlib").Path("/tmp"))
    ids = await sender.send_thread(
        mode=mode,
        auto_reupload=True,
        transform_json=None,
        source=_source(noforwards),
        destination=_destination(),
        thread=thread,
        attribution=attribution,
        filter_json=filter_json,
    )
    return sender, ids


async def test_a_thread_that_had_gone_quiet_is_marked_settled():
    """The second look is only worth taking at a gallery that was still growing."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    album = [_photo(10, 7000, "post")]

    quiet = {"root": 10, "album": [10], "done": 0}
    await _send_thread(ThreadClient(album, [_photo(20, 7002, date=now - timedelta(hours=1))]), quiet)
    assert quiet["settled"] is True, "the newest reply is an hour old: nothing more is coming"

    busy = {"root": 10, "album": [10], "done": 0}
    await _send_thread(ThreadClient(album, [_photo(21, 7003, date=now - timedelta(minutes=1))]), busy)
    assert busy["settled"] is False, "a reply one minute old means the gallery is still moving"

    empty = {"root": 10, "album": [10], "done": 0}
    await _send_thread(ThreadClient(album, []), empty)
    assert empty["settled"] is True, "no comments at all is as settled as a thread gets"


async def test_thread_sends_the_post_first_then_comments_in_order():
    album = [_photo(10, 7000, "post"), _photo(11, 7001, grouped_id=5)]
    replies = [_photo(200 + index, 8000 + index) for index in range(12)]
    client = ThreadClient(album, replies)

    _, ids = await _send_thread(client, {"root": 10, "album": [10, 11]})

    assert [peer for peer, _ in client.forwards] == [111, 999, 999]
    assert client.forwards[0][1] == [10, 11]
    assert client.forwards[1][1] == list(range(200, 210))
    assert client.forwards[2][1] == list(range(210, 212))
    assert len(ids) == 14


async def test_thread_drops_the_photos_the_post_already_carries():
    album = [_photo(10, 7000, "post"), _photo(11, 7001, grouped_id=5)]
    replies = [_photo(200, 7000), _photo(201, 8001), _photo(202, 7001)]
    client = ThreadClient(album, replies)

    await _send_thread(client, {"root": 10, "album": [10, 11]})

    assert client.forwards[0][1] == [10, 11]
    assert client.forwards[1][1] == [201]


async def test_thread_resumes_after_the_albums_already_sent():
    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(3)]
    client = ThreadClient(album, replies)
    seen: list[int] = []
    carried: list[int] = []

    async def remember(done: int, batch, is_post, ids=None) -> None:
        seen.append(done)
        carried.extend(ids or [])

    sender = Sender(client, __import__("pathlib").Path("/tmp"))
    await sender.send_thread(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        thread={"root": 10, "album": [10], "done": 1},
        on_chunk=remember,
    )

    assert client.forwards == [(999, [200, 201, 202])]
    assert seen == [2]
    # The ids of the batch travel with the cursor: an interrupted thread resumes past
    # them, so the ledger can only learn about them now.
    assert len(carried) == 3


async def test_a_second_look_sends_only_the_comments_that_arrived_later():
    """The post and ids up to 209 went out; five late replies are the only new ones.

    Counting batches would resume at batch 4, which now holds ids 20-29 -- the ones
    that already went out -- and silently drop 25-29, exactly the late replies.
    """
    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(15)]
    client = ThreadClient(album, replies)

    _, ids = await _send_thread(
        client, {"root": 10, "album": [10], "posted": True, "upto": 209, "done": 2}
    )

    assert client.forwards == [(999, [210, 211, 212, 213, 214])]
    assert len(ids) == 5


async def test_a_second_look_with_nothing_new_sends_nothing():
    import pytest
    from app.pipeline.deliver import SendFailure

    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(3)]
    client = ThreadClient(album, replies)

    with pytest.raises(SendFailure) as caught:
        await _send_thread(client, {"root": 10, "album": [10], "posted": True, "upto": 202, "done": 2})

    assert caught.value.code == "EMPTY", "the worker turns this into 'nothing new', not a failure"
    assert client.forwards == []


async def test_thread_pages_through_a_long_discussion():
    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(150)]
    client = ThreadClient(album, replies, page=100)

    await _send_thread(client, {"root": 10, "album": [10]})

    flat = [message_id for _, batch in client.forwards[1:] for message_id in batch]
    assert flat == list(range(200, 350))
    assert [len(batch) for _, batch in client.forwards[1:]] == [10] * 15


async def test_thread_without_a_discussion_sends_just_the_post():
    album = [_photo(10, 7000, "post")]
    client = ThreadClient(album, [], has_discussion=False)

    await _send_thread(client, {"root": 10, "album": [10]})

    assert client.forwards == [(111, [10])]


def test_comment_batches_never_split_a_source_album():
    stream = [_photo(100 + index, 7000 + index, grouped_id=7) for index in range(6)]
    stream += [_photo(200 + index, 7100 + index, grouped_id=8) for index in range(4)]
    stream += [_photo(300, 7200)]
    stream += [_photo(400 + index, 7300 + index, grouped_id=9) for index in range(2)]

    batches = _pack_albums(stream)

    assert [len(batch) for batch in batches] == [6, 4, 1, 2]
    assert [message.id for batch in batches for message in batch] == [message.id for message in stream]


def test_media_key_identifies_photos_and_documents():
    photo = _photo(1, 7000)
    assert _media_key(photo) == "photo:7000"
    assert _media_key(pytypes.SimpleNamespace(photo=None, document=None)) is None

def _text(msg_id: int, text: str) -> pytypes.SimpleNamespace:
    return pytypes.SimpleNamespace(
        id=msg_id,
        media=None,
        photo=None,
        document=None,
        message=text,
        entities=None,
        grouped_id=None,
        action=None,
    )


async def test_thread_drops_text_only_replies():
    album = [_photo(10, 7000, "post")]
    replies = [_photo(200, 8000), _text(201, "这是文字评论"), _text(202, "")]
    client = ThreadClient(album, replies)

    await _send_thread(client, {"root": 10, "album": [10]})

    # A comment thread is mostly spam, so only media is forwarded: the text reply
    # and the bare link preview never reach the target.
    assert client.forwards == [(111, [10]), (999, [200])]


async def test_thread_keeps_a_text_only_post():
    album = [_text(10, "纯文字帖子")]
    client = ThreadClient(album, [])

    await _send_thread(client, {"root": 10, "album": [10]})

    assert client.forwards == [(111, [10])]

def _document(msg_id: int, document_id: int, size: int, grouped_id=None) -> pytypes.SimpleNamespace:
    document = types.Document(
        id=document_id,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[],
    )
    return pytypes.SimpleNamespace(
        id=msg_id,
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        message="",
        entities=None,
        grouped_id=grouped_id,
        action=None,
    )


async def test_thread_skips_a_comment_file_above_the_upload_limit(monkeypatch):
    """A 2 GB video must not cost the rest of the gallery."""
    from pathlib import Path

    from app.pipeline.deliver import SendFailure

    album = [_photo(10, 7000, "post")]
    replies = [_document(200, 5000, 2_377_884_556), _document(201, 5001, 10_000)]
    client = ThreadClient(album, replies)
    sender = Sender(client, Path("/tmp"))
    original = sender.send
    seen: list[list[int]] = []

    async def flaky(**kwargs):
        ids = [message.id for message in kwargs["messages"]]
        seen.append(ids)
        if 200 in ids:
            raise SendFailure("TOO_BIG", "file is 2377884556 bytes", fatal=True)
        return await original(**kwargs)

    monkeypatch.setattr(sender, "send", flaky)
    ids = await sender.send_thread(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        thread={"root": 10, "album": [10]},
    )

    assert seen == [[10], [200, 201], [201]], "the album is retried without the big file"
    assert len(ids) == 2, "post plus the surviving comment"


async def test_thread_reports_failure_when_every_file_is_too_big(monkeypatch):
    from pathlib import Path

    import pytest
    from app.pipeline.deliver import SendFailure

    album = [_document(10, 5000, 2_377_884_556)]
    sender = Sender(ThreadClient(album, []), Path("/tmp"))

    async def too_big(**kwargs):
        raise SendFailure("TOO_BIG", "file is 2377884556 bytes", fatal=True)

    monkeypatch.setattr(sender, "send", too_big)
    with pytest.raises(SendFailure) as caught:
        await sender.send_thread(
            mode="reupload",
            auto_reupload=True,
            transform_json=None,
            source=_source(),
            destination=_destination(),
            thread={"root": 10, "album": [10]},
        )
    assert caught.value.code == "TOO_BIG"

def _video(msg_id: int, *, width: int = 480, height: int = 270, size: int = 2_000_000, grouped_id=None):
    document = types.Document(
        id=msg_id + 500,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=12, w=width, h=height)],
    )
    return pytypes.SimpleNamespace(
        id=msg_id,
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        message="",
        entities=None,
        grouped_id=grouped_id,
        action=None,
    )


async def test_a_post_with_only_a_teaser_is_dropped_but_its_comments_still_go_out():
    """The caption lives on the cover photo, so the post may not go out on its own."""
    album = [_photo(10, 7000, "post"), _video(11)]
    replies = [_photo(200, 8000), _video(201), _photo(202, 8001)]
    client = ThreadClient(album, replies)

    await _send_thread(
        client,
        {"root": 10, "album": [10, 11]},
        filter_json={"min_video_short_side": 720},
    )

    # Nothing of the post itself: its videos are all below the floor and the caption
    # would advertise a clip that never arrives. The gallery below is its own post.
    assert [peer for peer, _ in client.forwards] == [999]
    flat = [message_id for _, batch in client.forwards for message_id in batch]
    assert flat == [200, 202]


async def test_a_post_keeps_its_cover_and_caption_when_one_video_clears_the_floor():
    album = [_photo(10, 7000, "post"), _video(11, width=1920, height=1080), _video(12)]
    client = ThreadClient(album, [])

    await _send_thread(
        client,
        {"root": 10, "album": [10, 11, 12]},
        filter_json={"min_video_short_side": 720},
    )

    # The 480x270 teaser goes, the cover photo and the caption stay with the film.
    assert client.forwards[0] == (111, [10, 11])


async def test_a_forward_route_sends_the_film_it_would_not_have_paid_for():
    """The cap bounds a bill; forwarding moves the bytes between Telegram's own
    datacentres for free, so the 3 GB film goes out with its cover photo.

    A source that refuses forwarding is the case where the rule does pay, and there
    the cap still drops the film and keeps the photo and its caption: see
    test_filters.py::test_a_forward_route_is_not_shown_a_bill_it_never_pays for the
    decision itself.
    """
    album = [_photo(10, 7000, "post"), _video(11, size=3 * 1024**3)]
    client = ThreadClient(album, [])

    await _send_thread(
        client,
        {"root": 10, "album": [10, 11]},
        filter_json={"max_video_bytes": 2 * 1024**3},
    )

    assert client.forwards[0] == (111, [10, 11])


def test_fit_budget_fills_a_part_item_by_item():
    from app.pipeline.deliver import _fit_budget

    part = [_video(200 + index, size=1024**3) for index in range(10)]
    kept, cost = _fit_budget(part, 3 * 1024**3, allow_one=False)
    assert [message.id for message in kept] == [200, 201, 202]
    assert cost == 3 * 1024**3
    # With nothing spent yet a single item is kept even when it alone blows the cap,
    # otherwise a cap smaller than the post would deliver nothing at all.
    one, cost = _fit_budget([_video(300, size=5 * 1024**3)], 1024**3, allow_one=True)
    assert [message.id for message in one] == [300]


async def test_a_thread_with_nothing_above_the_floor_is_reported_as_filtered():
    import pytest
    from app.pipeline.deliver import SendFailure

    album = [_photo(10, 7000, "post"), _video(11)]
    client = ThreadClient(album, [])

    with pytest.raises(SendFailure) as caught:
        await _send_thread(
            client,
            {"root": 10, "album": [10, 11]},
            filter_json={"min_video_short_side": 720},
        )
    assert caught.value.code == "FILTERED"
    assert "720px" in caught.value.message
    assert client.forwards == []


async def test_a_post_stops_at_the_byte_budget(monkeypatch):
    """One comment section can hold hundreds of GB; the rule may cap what it mirrors."""
    album = [_photo(10, 7000, "post")]
    # Comments go out in batches of ten, so twelve of them make two batches.
    replies = [_video(200 + index, size=1024**3) for index in range(12)]
    client = ThreadClient(album, replies)
    sender = Sender(client, __import__("pathlib").Path("/tmp"))

    async def send(**kwargs):
        # Pretend every part had to be re-uploaded: only those bytes count.
        sender.last_strategy = "reupload"
        return [900 + len(kwargs["messages"])]

    monkeypatch.setattr(sender, "send", send)
    thread = {"root": 10, "album": [10]}
    ids = await sender.send_thread(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        thread=thread,
        filter_json={"max_thread_bytes": 11 * 1024**3},
    )

    # The post and the first ten comments (10 GB) fit under 11 GB; the second batch is
    # filled down to the one gigabyte that is left, so the cap is reached exactly instead
    # of being overshot by a whole album.
    assert len(ids) == 3
    assert thread["bytes"] == 11 * 1024**3


async def test_the_last_batch_is_filled_down_to_the_remaining_budget(monkeypatch):
    """One gigabyte left must buy one gigabyte of video, not be written off because the
    next album weighs ten."""
    album = [_photo(10, 7000, "post")]
    replies = [_video(200 + index, size=1024**3) for index in range(12)]
    client = ThreadClient(album, replies)
    sender = Sender(client, __import__("pathlib").Path("/tmp"))
    sends: list[int] = []

    async def send(**kwargs):
        sender.last_strategy = "reupload"
        sends.append(len(kwargs["messages"]))
        return [900 + len(sends)]

    monkeypatch.setattr(sender, "send", send)
    thread = {"root": 10, "album": [10], "posted": True, "upto": 199, "bytes": 29 * 1024**3}
    ids = await sender.send_thread(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        thread=thread,
        filter_json={"max_thread_bytes": 30 * 1024**3},
    )

    # 1 GB of the cap is left and the batch weighs 10 GB: it is cut to the one item that
    # fits, so the post ends at exactly 30 GB instead of jumping to 39.
    assert sends == [1]
    assert len(ids) == 1
    assert thread["bytes"] == 30 * 1024**3


async def test_a_thread_that_spent_its_budget_before_anything_went_out_is_filtered():
    """Defensive: a spend recorded without a cursor must not pass for a delivery."""
    album = [_photo(10, 7000, "post")]
    client = ThreadClient(album, [])
    sender = Sender(client, __import__("pathlib").Path("/tmp"))

    with pytest.raises(SendFailure) as caught:
        await sender.send_thread(
            mode="forward",
            auto_reupload=True,
            transform_json=None,
            source=_source(),
            destination=_destination(),
            thread={"root": 10, "album": [10], "bytes": 31 * 1024**3},
            filter_json={"max_thread_bytes": 30 * 1024**3},
        )

    assert caught.value.code == "FILTERED"
    assert "30.0 GB" in caught.value.message
    assert caught.value.fatal is True
    assert client.forwards == []


async def test_forwarding_does_not_spend_the_budget():
    album = [_photo(10, 7000, "post")]
    replies = [_video(200 + index, size=1024**3) for index in range(12)]
    client = ThreadClient(album, replies)

    # Forwarded parts cost no bytes, so a 4 GB cap must not stop a 12 GB forward.
    _, ids = await _send_thread(
        client,
        {"root": 10, "album": [10]},
        filter_json={"max_thread_bytes": 4 * 1024**3},
    )

    assert len(ids) == 13


async def test_the_budget_survives_a_restart(monkeypatch):
    """A flood wait must not hand the same post a second allowance."""
    album = [_photo(10, 7000, "post")]
    replies = [_video(200 + index, size=1024**3) for index in range(12)]
    client = ThreadClient(album, replies)
    sender = Sender(client, __import__("pathlib").Path("/tmp"))
    sends: list[int] = []

    async def send(**kwargs):
        sender.last_strategy = "reupload"
        sends.append(len(kwargs["messages"]))
        return [900 + len(sends)]

    monkeypatch.setattr(sender, "send", send)
    # A row that already spent bytes has also recorded the post and its cursor.
    thread = {"root": 10, "album": [10], "posted": True, "upto": 205, "bytes": 4 * 1024**3}
    with pytest.raises(SendFailure) as caught:
        await sender.send_thread(
            mode="forward",
            auto_reupload=True,
            transform_json=None,
            source=_source(),
            destination=_destination(),
            thread=thread,
            filter_json={"max_thread_bytes": 4 * 1024**3},
        )

    # The post is done: reporting it as delivered would also schedule a second look
    # that could only run into the same cap.
    assert caught.value.code == "FILTERED"
    assert sends == []


async def test_the_comment_log_tells_the_floor_from_the_cap(caplog):
    album = [_photo(10, 7000, "post")]
    replies = [_video(200, width=480, height=270, size=1024**3), _video(201, size=4 * 1024**3)]
    client = ThreadClient(album, replies)

    with caplog.at_level("INFO"):
        await _send_thread(
            client,
            {"root": 10, "album": [10]},
            filter_json={"min_video_short_side": 1080, "max_video_bytes": 2 * 1024**3},
        )

    assert "1 comment video(s) below the quality floor, 1 above the size cap" in caplog.text


async def test_a_busy_thread_is_read_on_from_the_cursor_not_the_newest_500():
    # getReplies hands replies back newest first and the old cap read 500 of them, so
    # a burst of more than 500 comments between two looks silently dropped the oldest
    # ones: never sent, and never going to be. Reading upward from the cursor keeps the
    # cap as a guard against a runaway thread instead of a hole in the middle of one.
    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(620)]
    client = ThreadClient(album, replies)

    _, ids = await _send_thread(client, {"root": 10, "album": [10], "posted": True, "upto": 199})

    sent = [msg_id for _, batch in client.forwards for msg_id in batch]
    assert sent == list(range(200, 820))
    assert len(ids) == 620
    # Every page of the walk carries the cursor, so the server never hands back the
    # comments that already went out.
    assert set(client.min_ids) == {199}

async def test_every_history_read_of_a_thread_takes_the_pacing_slot_first():
    """Album, discussion lookup and each replies page are separate GetHistory calls."""
    order: list[str] = []

    class CountingClient(ThreadClient):
        async def get_messages(self, entity, ids=None):
            order.append("get")
            return await super().get_messages(entity, ids)

        async def __call__(self, request):
            order.append(type(request).__name__)
            return await super().__call__(request)

    async def pace() -> None:
        order.append("pace")

    album = [_photo(10, 7000, "post")]
    replies = [_photo(200 + index, 8000 + index) for index in range(3)]
    client = CountingClient(album, replies)
    sender = Sender(client, Path("/tmp"), pace_history=pace)
    await sender.send_thread(
        mode="forward",
        auto_reupload=True,
        transform_json=None,
        source=_source(),
        destination=_destination(),
        thread={"root": 10, "album": [10]},
        attribution=False,
        filter_json=None,
    )

    reads = [item for item in order if item != "pace"]
    assert reads == ["get", "GetDiscussionMessageRequest", "GetRepliesRequest"]
    # Nothing may reach Telegram without the slot being taken first.
    assert order[0] == "pace"
    assert all(order[index - 1] == "pace" for index, item in enumerate(order) if item != "pace")



async def test_an_advertising_comment_is_not_forwarded():
    album = [_photo(10, 7000, "post")]
    ad = _photo(
        20,
        7002,
        "本频道专用搜索群 https://t.me/+gW09o9nTB8c1NzBl 搜索群！！！可以加入一下！！ 点我跳转加入搜索群",
    )
    client = ThreadClient(album, [ad, _photo(21, 7003)])

    await _send_thread(client, {"root": 10, "album": [10]})

    assert client.forwards[0] == (111, [10])
    assert client.forwards[1] == (999, [21])


async def test_a_rule_can_turn_the_comment_filter_off():
    album = [_photo(10, 7000, "post")]
    ad = _photo(20, 7002, "本频道专用搜索群 https://t.me/+gW09o9nTB8c1NzBl 搜索群！！！可以加入一下！！")
    client = ThreadClient(album, [ad])

    await _send_thread(client, {"root": 10, "album": [10]}, filter_json={"block_ads": False})

    assert client.forwards[1] == (999, [20])


async def test_a_thread_root_that_now_fails_the_filter_is_not_sent():
    album = [_photo(10, 7000, "这条含广告词")]
    client = ThreadClient(album, [])
    with pytest.raises(SendFailure) as info:
        await _send_thread(client, {"root": 10, "album": [10], "done": 0}, filter_json={"blocked_keywords": ["广告"]})
    assert info.value.code == "FILTERED"
    assert "屏蔽词" in info.value.message
    assert client.forwards == []


async def test_a_thread_root_that_now_reads_like_an_ad_is_not_sent():
    album = [_photo(10, 7000, "点击下载 加速器 一键开启 稳定高速 https://example.com")]
    client = ThreadClient(album, [])
    with pytest.raises(SendFailure) as info:
        await _send_thread(client, {"root": 10, "album": [10], "done": 0}, filter_json={"block_ads": True})
    assert info.value.code == "FILTERED"
    assert info.value.message.startswith("AD: ")
    assert client.forwards == []


async def test_a_comment_with_a_blocked_word_is_dropped():
    album = [_photo(10, 7000, "post")]
    client = ThreadClient(album, [_photo(20, 7002, "加微信领取")])
    await _send_thread(client, {"root": 10, "album": [10], "done": 0}, filter_json={"blocked_keywords": ["加微信"]})
    assert client.forwards == [(111, [10])]
