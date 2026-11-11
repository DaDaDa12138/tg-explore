"""Rule preview: the same three decisions the pipeline makes, without sending."""
from __future__ import annotations

from types import SimpleNamespace

from app.pipeline.preview import preview_route
from telethon.tl import types


class FakeClient:
    def __init__(self, messages, album_failures: int = 0):
        self.messages = {message.id: message for message in messages}
        self.reads: list[int] = []
        # How many album reads should raise, to model a FloodWait on a history request.
        self.album_failures = album_failures

    async def get_messages(self, peer, ids):
        if isinstance(ids, (list, tuple)):
            self.reads.extend(int(value) for value in ids)
            if self.album_failures > 0:
                self.album_failures -= 1
                raise RuntimeError("flood wait")
            return [self.messages[value] for value in ids if value in self.messages]
        self.reads.append(int(ids))
        return self.messages.get(int(ids))


def _message(message_id: int, text: str, *, entities=None, photo=None):
    return SimpleNamespace(
        id=message_id,
        message=text,
        media=photo,
        photo=photo,
        document=None,
        web_preview=None,
        entities=entities,
        date=None,
        action=None,
        grouped_id=None,
    )


def _photo(message_id: int, *, grouped_id=None, text: str = "caption"):
    photo = types.Photo(id=message_id + 700, access_hash=1, file_reference=b"", date=None, sizes=[], dc_id=2)
    return SimpleNamespace(
        id=message_id,
        message=text,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        web_preview=None,
        entities=None,
        date=None,
        action=None,
        grouped_id=grouped_id,
    )


def _video(
    message_id: int,
    *,
    width: int = 480,
    height: int = 270,
    size: int = 2_000_000,
    text: str = "",
    grouped_id=None,
):
    document = types.Document(
        id=message_id + 400,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=12, w=width, h=height)],
    )
    return SimpleNamespace(
        id=message_id,
        message=text,
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        web_preview=None,
        entities=None,
        date=None,
        action=None,
        grouped_id=grouped_id,
    )


def _row(msg_id: int, channel_id: int = 555):
    return SimpleNamespace(src_channel_id=channel_id, src_msg_id=msg_id)


def _route(filter_json=None, transform_json=None, mode="reupload"):
    return SimpleNamespace(
        filter_json=filter_json, transform_json=transform_json, account_id=1, mode=mode
    )


PEERS = {555: SimpleNamespace(access_hash=1234)}


async def test_a_post_that_passes_everything_is_marked_for_sending():
    client = FakeClient([_message(1, "一条普通的技术分享，带 https://example.com 链接")])
    body = await preview_route(client, _route(), [_row(1)], PEERS)
    assert body["counts"] == {"send": 1, "filtered": 0, "ad": 0, "unknown": 0}
    assert body["items"][0]["action"] == "send"
    assert body["sampled"] == 1


async def test_a_message_that_misses_a_keyword_explains_which_one():
    client = FakeClient([_message(2, "只有普通文字")])
    body = await preview_route(client, _route({"keywords": ["Linux"]}), [_row(2)], PEERS)
    item = body["items"][0]
    assert item["action"] == "filtered"
    assert item["reason"] == "缺少关键词「Linux」"


async def test_an_advert_is_shown_as_dropped_with_its_score():
    client = FakeClient([_message(3, "https://t.me/YAdaohang")])
    body = await preview_route(client, _route(), [_row(3)], PEERS)
    item = body["items"][0]
    assert item["action"] == "ad"
    assert item["score"] >= body["threshold"]
    assert "只有频道链接" in item["reason"]


async def test_a_route_can_switch_the_advert_filter_off_in_the_preview_too():
    client = FakeClient([_message(4, "https://t.me/YAdaohang")])
    body = await preview_route(client, _route({"block_ads": False}), [_row(4)], PEERS)
    assert body["enabled"] is False
    assert body["items"][0]["action"] == "send"


async def test_a_message_deleted_at_the_source_is_left_out():
    client = FakeClient([])
    body = await preview_route(client, _route(), [_row(5)], PEERS)
    assert body["sampled"] == 0
    assert body["counts"] == {"send": 0, "filtered": 0, "ad": 0, "unknown": 0}


async def test_the_same_post_is_only_read_once():
    client = FakeClient([_message(6, "重复投递的同一帖")])
    body = await preview_route(client, _route(), [_row(6), _row(6)], PEERS)
    assert body["sampled"] == 1
    assert client.reads == [6]


async def test_a_channel_that_is_no_longer_watched_is_skipped():
    client = FakeClient([_message(7, "某个来源的帖子")])
    body = await preview_route(client, _route(), [_row(7, channel_id=999)], PEERS)
    assert body["sampled"] == 0
    assert client.reads == []


async def test_the_caption_template_is_applied_to_the_preview():
    client = FakeClient([_message(8, "正文")])
    body = await preview_route(
        client, _route(transform_json={"template": "{source}｜{text}"}), [_row(8)], PEERS
    )
    # Without a resolved source title the placeholder is dropped, not left raw.
    assert "{" not in body["items"][0]["caption"]
    assert body["items"][0]["caption"].endswith("正文")


async def test_a_video_under_the_floor_is_reported_with_its_geometry():
    client = FakeClient([_video(9, width=480, height=270, size=2_000_000)])
    body = await preview_route(client, _route({"min_video_short_side": 720}), [_row(9)], PEERS)

    item = body["items"][0]
    assert item["action"] == "filtered"
    assert item["reason"] == "视频短边 270px 低于 720px"
    assert (item["width"], item["height"], item["size"]) == (480, 270, 2_000_000)
    assert body["counts"] == {"send": 0, "filtered": 1, "ad": 0, "unknown": 0}


async def test_a_forward_rule_is_not_shown_a_size_cap_it_never_pays():
    """The cap guards a mirroring bill, and a rule that forwards pays none of it."""
    film = _video(31, width=1920, height=1080, size=3 * 1024**3)
    cap = {"max_video_bytes": 2 * 1024**3}

    free = await preview_route(
        FakeClient([film]), _route(cap, mode="forward"), [_row(31)], PEERS, 30, {555: False}
    )
    assert free["items"][0]["action"] == "send"

    # This source refuses forwarding, so the same rule does re-upload the film.
    paid = await preview_route(
        FakeClient([film]), _route(cap, mode="forward"), [_row(31)], PEERS, 30, {555: True}
    )
    assert paid["items"][0]["action"] == "filtered"
    assert paid["items"][0]["reason"] == "视频 3072.0 MB 超过 2048.0 MB"


async def test_a_cover_photo_is_filtered_when_every_video_of_its_post_fails_the_floor():
    """The caption rides on the cover photo, so the preview must judge the whole post."""
    client = FakeClient(
        [
            _photo(20, grouped_id=7),
            _video(21, width=1280, height=720, grouped_id=7),
        ]
    )
    body = await preview_route(client, _route({"min_video_short_side": 1080}), [_row(20)], PEERS)

    item = body["items"][0]
    assert item["action"] == "filtered"
    assert item["reason"] == "视频短边 720px 低于 1080px（整帖跳过）"


async def test_a_cover_photo_is_sent_when_another_video_of_its_post_clears_the_floor():
    client = FakeClient(
        [
            _photo(20, grouped_id=7),
            _video(21, width=1920, height=1080, grouped_id=7),
        ]
    )
    body = await preview_route(client, _route({"min_video_short_side": 1080}), [_row(20)], PEERS)

    assert body["items"][0]["action"] == "send"


async def test_an_album_that_cannot_be_read_is_not_reported_as_sendable():
    """A failed history request used to look like "this post is a single photo"."""
    client = FakeClient([_photo(20, grouped_id=7)], album_failures=5)
    body = await preview_route(client, _route({"min_video_short_side": 1080}), [_row(20)], PEERS)

    item = body["items"][0]
    assert item["action"] == "unknown"
    assert "无法判断" in item["reason"]
    assert body["counts"]["unknown"] == 1
    # One read of the message itself plus two album attempts, then it is reported
    # instead of guessed at.
    assert len(client.reads) == 1 + 19 * 2


async def test_the_album_is_read_again_when_the_first_attempt_fails():
    client = FakeClient(
        [
            _photo(20, grouped_id=7),
            _video(21, width=1280, height=720, grouped_id=7),
        ],
        album_failures=1,
    )
    body = await preview_route(client, _route({"min_video_short_side": 1080}), [_row(20)], PEERS)

    assert body["items"][0]["action"] == "filtered"
    assert "720px" in body["items"][0]["reason"]
