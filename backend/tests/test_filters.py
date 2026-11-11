"""Content filters: media kind, size, time window, regex and their validation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.pipeline.transform import (
    matches,
    media_kind,
    mirrors_media,
    post_video_reason,
    validate_filter,
    video_cap_reason,
    video_skip_reason,
)
from telethon.tl import types


def _photo(size: int = 0, text: str = "caption", when: datetime | None = None) -> SimpleNamespace:
    photo = types.Photo(id=11, access_hash=1, file_reference=b"", date=None, sizes=[], dc_id=2)
    return SimpleNamespace(
        id=1,
        message=text,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        action=None,
        grouped_id=None,
        date=when or datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )


def _video(
    size: int = 5_000_000,
    text: str = "",
    when: datetime | None = None,
    *,
    width: int = 640,
    height: int = 360,
    animated: bool = False,
) -> SimpleNamespace:
    attributes: list[object] = [types.DocumentAttributeVideo(duration=12, w=width, h=height)]
    if animated:
        attributes.append(types.DocumentAttributeAnimated())
    document = types.Document(
        id=22,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=attributes,
    )
    return SimpleNamespace(
        id=2,
        message=text,
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        action=None,
        grouped_id=None,
        date=when or datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )


def _text(text: str = "hello", when: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=3,
        message=text,
        media=None,
        photo=None,
        document=None,
        action=None,
        grouped_id=None,
        date=when or datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )


def _preview(size: int = 900) -> SimpleNamespace:
    """A text post whose link preview carries a picture.

    Message.photo answers for that picture, which is exactly the trap: asking for the
    attribute says "photo" while there is no file to download.
    """
    photo = types.Photo(
        id=11,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=100, h=100, size=size)],
        dc_id=2,
    )
    return SimpleNamespace(
        id=4,
        message="首列普速综合检测列车投入运用 InstantView",
        media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
        photo=photo,
        document=None,
        entities=[types.MessageEntityTextUrl(offset=0, length=4, url="https://example.com/a")],
        action=None,
        grouped_id=None,
        date=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )


def test_a_link_preview_is_not_an_attachment():
    # require_media used to pass these through, so a text post with a preview was
    # forwarded as if it carried a file.
    assert media_kind(_preview()) == "link"
    assert not matches(_preview(), {"require_media": True})
    assert not matches(_preview(), {"media_types": ["photo"]})


def test_no_filter_matches_everything():
    assert matches(_text(), None)
    assert matches(_video(), {})


def test_media_kind_classifies_the_three_families():
    assert media_kind(_photo()) == "photo"
    assert media_kind(_video()) == "video"
    assert media_kind(_text()) == "text"


def test_media_types_whitelist():
    only_video = {"media_types": ["video"]}
    assert matches(_video(), only_video)
    assert not matches(_photo(), only_video)
    assert not matches(_text(), only_video)


def test_require_media_drops_text_posts():
    assert matches(_video(), {"require_media": True})
    assert not matches(_text(), {"require_media": True})


def test_size_window_uses_the_document_size():
    assert matches(_video(size=5_000_000), {"min_bytes": 1_000_000, "max_bytes": 10_000_000})
    assert not matches(_video(size=500_000), {"min_bytes": 1_000_000})
    assert not matches(_video(size=50_000_000), {"max_bytes": 10_000_000})
    # A photo has no document size, so a size floor never matches it.
    assert not matches(_photo(), {"min_bytes": 1})


def test_time_window_bounds_are_inclusive():
    day = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)
    message = _text(when=day + timedelta(hours=9))
    assert matches(message, {"since": "2026-03-02", "until": "2026-03-02"})
    assert not matches(message, {"since": "2026-03-03"})
    assert not matches(message, {"until": "2026-03-01"})


def test_regex_matches_the_body():
    assert matches(_text("促销价 199 元"), {"regex": r"\d{3}\s*元"})
    assert not matches(_text("没有数字"), {"regex": r"\d{3}"})
    # A broken pattern must not blow up the delivery pipeline.
    assert not matches(_text("anything"), {"regex": "([unclosed"})


def test_validate_filter_accepts_a_sane_filter():
    assert validate_filter({"media_types": ["video", "photo"], "min_bytes": 1024, "regex": "ok"}) == []


def test_validate_filter_reports_each_problem():
    problems = validate_filter(
        {
            "media_types": ["video", "hologram"],
            "min_bytes": 10,
            "max_bytes": 5,
            "min_length": -1,
            "since": "not-a-date",
        }
    )
    assert any("未知的内容类型" in problem for problem in problems)
    assert any("最小文件不能大于最大文件" in problem for problem in problems)
    assert any("最短长度" in problem for problem in problems)
    assert any("起始时间格式不正确" in problem for problem in problems)


def test_validate_filter_rejects_empty_keyword_entries():
    assert validate_filter({"keywords": ["ok", "  "]})

def test_a_video_below_the_short_side_floor_is_skipped():
    floor = {"min_video_short_side": 720}
    assert not matches(_video(width=640, height=360), floor)
    assert matches(_video(width=1280, height=720), floor)


def test_a_portrait_clip_is_judged_by_its_short_side():
    floor = {"min_video_short_side": 720}
    # 720x1280 is a 720p portrait clip, not a 1280p one: the short side decides.
    assert matches(_video(width=720, height=1280), floor)
    assert not matches(_video(width=480, height=854), floor)


def test_a_video_below_the_byte_floor_is_skipped():
    floor = {"min_video_bytes": 20 * 1024 * 1024}
    assert not matches(_video(size=5_000_000), floor)
    assert matches(_video(size=21 * 1024 * 1024), floor)


def test_the_video_floor_never_touches_photos_text_or_gifs():
    floor = {"min_video_short_side": 720, "min_video_bytes": 20 * 1024 * 1024}
    assert matches(_photo(), floor)
    assert matches(_text(), floor)
    assert matches(_video(size=1024, animated=True), floor)


def test_a_video_telegram_does_not_measure_is_let_through():
    assert matches(_video(width=0, height=0), {"min_video_short_side": 720})


def test_a_one_pixel_report_is_not_a_resolution():
    """A bot that could not read the file header says 1x1; that is not a 1 pixel film.

    A 448.9 MB, twenty minute film arrived that way and the 1080p floor dropped the
    whole post: the cover photo, the caption and the film itself.
    """
    tiny = _video(width=1, height=1, size=470 * 1024 * 1024)
    floor = {"min_video_short_side": 1080}
    assert video_skip_reason(tiny, floor) is None
    assert post_video_reason([_photo(), tiny], floor) is None
    # From the plausible minimum upwards the floor judges the number it was given.
    assert video_skip_reason(_video(width=32, height=32), floor) == "视频短边 32px 低于 1080px"


def test_the_video_floor_says_why_it_dropped_a_clip():
    reason = video_skip_reason(_video(width=640, height=360), {"min_video_short_side": 720})
    assert reason == "视频短边 360px 低于 720px"
    reason = video_skip_reason(_video(size=5_000_000), {"min_video_bytes": 20 * 1024 * 1024})
    assert reason == "视频 4.8 MB 小于 20.0 MB"


def test_a_video_above_the_byte_cap_is_skipped():
    cap = {"max_video_bytes": 200 * 1024 * 1024}
    assert not matches(_video(size=201 * 1024 * 1024), cap)
    assert matches(_video(size=199 * 1024 * 1024), cap)


def test_the_cap_says_why_it_dropped_a_clip():
    reason = video_skip_reason(_video(size=500 * 1024 * 1024), {"max_video_bytes": 200 * 1024 * 1024})
    assert reason == "视频 500.0 MB 超过 200.0 MB"


def test_a_forward_route_is_not_shown_a_bill_it_never_pays():
    """Forwarding moves the bytes between Telegram's own datacentres, for free."""
    big = _video(size=3 * 1024**3)
    cap = {"max_video_bytes": 2 * 1024**3}
    assert video_skip_reason(big, cap) == "视频 3072.0 MB 超过 2048.0 MB"
    assert video_skip_reason(big, cap, mirrors=False) is None
    # The floor is taste, not budget: it holds whether or not we pay for the bytes.
    assert video_skip_reason(_video(width=640, height=360), {"min_video_short_side": 720}, mirrors=False)


def test_mirrors_media_follows_the_mode_and_the_source():
    forward = SimpleNamespace(mode="forward")
    assert mirrors_media(forward) is False
    # A route in forward mode still re-uploads the sources that refuse forwarding.
    assert mirrors_media(forward, refuses_forwarding=True) is True
    assert mirrors_media(SimpleNamespace(mode="reupload")) is True
    assert mirrors_media(SimpleNamespace(mode="copy")) is True


def test_the_cap_and_the_floor_are_told_apart():
    big = _video(size=500 * 1024 * 1024)
    cap_only = {"max_video_bytes": 200 * 1024 * 1024}
    floor_only = {"min_video_bytes": 20 * 1024 * 1024}
    assert video_cap_reason(big, cap_only) == "视频 500.0 MB 超过 200.0 MB"
    assert video_cap_reason(big, floor_only) is None
    # The generic verdict still reports the cap, it just cannot say which one it was.
    assert video_skip_reason(big, cap_only) == video_cap_reason(big, cap_only)


def test_validate_filter_checks_the_caps():
    assert validate_filter({"max_video_bytes": 200 * 1024 * 1024, "max_thread_bytes": 5 * 1024**3}) == []
    assert any("视频体积上限" in problem for problem in validate_filter({"max_video_bytes": 21 * 1024**3}))
    assert any("单帖流量上限" in problem for problem in validate_filter({"max_thread_bytes": 3 * 1024**4}))


def test_validate_filter_checks_the_video_floor():
    assert validate_filter({"min_video_short_side": 720, "min_video_bytes": 10 * 1024 * 1024}) == []
    assert any("视频短边下限" in problem for problem in validate_filter({"min_video_short_side": 5000}))
    assert any("视频短边下限" in problem for problem in validate_filter({"min_video_short_side": -1}))
    assert any("视频体积下限" in problem for problem in validate_filter({"min_video_bytes": 21 * 1024**3}))


def test_text_and_item_filters_are_separate():
    """An album sibling with no caption must not fail the root's keyword rule."""
    from app.pipeline.transform import filter_reason, item_filter_reason, text_filter_reason

    root = _photo(text="今日更新：Linux 内核 6.12")
    sibling = _photo(text="")
    route_filter = {"keywords": ["linux"], "min_length": 5}
    assert text_filter_reason(root, route_filter) is None
    assert text_filter_reason(sibling, route_filter) == "缺少关键词「linux」"
    # The sibling is judged on media/size, not on the caption it does not have.
    assert item_filter_reason(sibling, route_filter) is None
    assert filter_reason(root, route_filter) is None


def test_validate_filter_rejects_unknown_keys_and_checks_the_ad_threshold():
    assert any("未知筛选字段" in problem for problem in validate_filter({"block_ad": True}))
    assert validate_filter({"ad_score": 3}) == []
    assert validate_filter({"ad_score": 8}) == []
    assert any("广告判定阈值" in problem for problem in validate_filter({"ad_score": 2}))
    assert any("广告判定阈值" in problem for problem in validate_filter({"ad_score": 9}))
    assert any("广告判定阈值" in problem for problem in validate_filter({"ad_score": "high"}))


def test_validate_filter_checks_ad_rule_toggles_and_domain_allowlist():
    assert validate_filter({"ad_off": ["tool", "ad.paid"]}) == []
    assert any("未知的广告规则" in problem for problem in validate_filter({"ad_off": ["tools"]}))
    assert any("关闭的广告规则必须是列表" in problem for problem in validate_filter({"ad_off": "tool"}))
    assert validate_filter({"ad_allow_domains": ["example.com", "mybrand.cn"]}) == []
    assert any("格式不正确" in problem for problem in validate_filter({"ad_allow_domains": ["https://example.com"]}))
    assert any("广告域名白名单必须是列表" in problem for problem in validate_filter({"ad_allow_domains": "example.com"}))
