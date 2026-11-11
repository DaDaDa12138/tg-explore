"""Per-route content filters and caption transforms."""
from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from telethon.tl import types

from app.pipeline import spam

# Media buckets a route can allow or block. "link" means "a text post that
# contains a URL" and is only reported for messages without media of their own.
MEDIA_KINDS = ("photo", "video", "audio", "voice", "gif", "document", "text", "link")

DEFAULT_TZ = "Asia/Shanghai"

# Placeholders understood in the prefix/suffix templates. The last three describe the
# post's video and are empty on a post that has none, so a template can be written for
# videos only and stay invisible everywhere else.
PLACEHOLDERS = ("source", "source_username", "date", "time", "msg_id", "msg_link", "size", "duration", "resolution")

# Below this the dimensions in a DocumentAttributeVideo are a placeholder, not a
# resolution. One 448.9 MB, twenty minute film arrived as 1x1 and the 1080p floor
# threw away its whole post -- cover photo, caption and all -- over a number that
# said nothing about the picture. A real clip never goes this low: 144p is 176x144.
MIN_PLAUSIBLE_SIDE = 32


@dataclass(slots=True)
class Transform:
    prefix: str = ""
    suffix: str = ""
    silent: bool = False
    # Appended on its own line, e.g. the "source: <channel>" credit.
    footer: str = ""
    # When set, part of the footer (footer_link) becomes a clickable t.me link.
    footer_url: str = ""
    footer_link: str = ""

    @property
    def active(self) -> bool:
        return bool(self.prefix or self.suffix or self.footer)

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> "Transform":
        data = data or {}
        return cls(
            prefix=str(data.get("prefix") or ""),
            suffix=str(data.get("suffix") or ""),
            silent=bool(data.get("silent") or False),
        )


def utf16_len(text: str) -> int:
    """Telegram counts entity offsets in UTF-16 code units, not code points."""
    return len(text.encode("utf-16-le")) // 2


def clamp_text(
    text: str, entities: list[types.TypeMessageEntity] | None, limit: int
) -> tuple[str, list[types.TypeMessageEntity]]:
    """Trim a caption to what Telegram accepts, keeping its formatting entities.

    A source channel can hold a caption longer than the 1024 characters Telegram
    allows on media (Premium clients, or text edited after posting).  Sending it
    unchanged fails the whole delivery with MediaCaptionTooLong, so the tail is cut
    and entities are clipped to the surviving text instead.
    """
    entities = list(entities or [])
    if utf16_len(text) <= limit:
        return text, entities
    ellipsis = "…"
    budget = max(1, limit - utf16_len(ellipsis))
    kept: list[str] = []
    used = 0
    for char in text:
        width = utf16_len(char)
        if used + width > budget:
            break
        kept.append(char)
        used += width
    trimmed = "".join(kept).rstrip() + ellipsis
    end = utf16_len(trimmed)
    clipped: list[types.TypeMessageEntity] = []
    for entity in entities:
        if entity.offset >= end:
            continue
        length = min(entity.length, end - entity.offset)
        if length <= 0:
            continue
        shorter = copy.copy(entity)
        shorter.length = length
        clipped.append(shorter)
    return trimmed, clipped


def shift_entities(entities: list[types.TypeMessageEntity] | None, delta: int):
    if not entities or not delta:
        return entities
    for entity in entities:
        entity.offset += delta
    return entities


def _document_kind(document: types.Document) -> str:
    for attribute in document.attributes:
        if isinstance(attribute, types.DocumentAttributeAnimated):
            return "gif"
        if isinstance(attribute, types.DocumentAttributeVideo):
            return "video"
        if isinstance(attribute, types.DocumentAttributeAudio):
            return "voice" if getattr(attribute, "voice", False) else "audio"
    return "document"


def attachment(message: types.Message) -> tuple[str, Any] | None:
    """The file this message really carries, as ("photo"|"document", object).

    Telethon's Message.photo also answers for the picture inside a link preview, so
    asking for the attribute is not the same question as "does this post carry a
    file". A preview is not an attachment: treating it as one made a text post pass
    require_media, and made the RSS feed announce a picture whose URL is a 404.

    Falls back to the attributes for message shapes that have no media object (tests,
    older callers), which keeps every existing caller working.
    """
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPhoto):
        return ("photo", media.photo) if media.photo is not None else None
    if isinstance(media, types.MessageMediaDocument):
        return ("document", media.document) if media.document is not None else None
    if isinstance(
        media, (types.MessageMediaWebPage, types.MessageMediaEmpty, types.MessageMediaUnsupported)
    ):
        return None
    photo = getattr(message, "photo", None)
    if photo is not None:
        return ("photo", photo)
    document = getattr(message, "document", None)
    if document is not None:
        return ("document", document)
    return None


def media_kind(message: types.Message) -> str:
    """Classify a message into one of MEDIA_KINDS."""
    found = attachment(message)
    if found is not None:
        return "photo" if found[0] == "photo" else _document_kind(found[1])
    if getattr(message, "web_preview", None) is not None:
        return "link"
    for entity in getattr(message, "entities", None) or []:
        if isinstance(entity, (types.MessageEntityUrl, types.MessageEntityTextUrl)):
            return "link"
    return "text"


def file_size(message: types.Message) -> int:
    document = getattr(message, "document", None)
    return int(getattr(document, "size", 0) or 0)


def media_size(message: types.Message) -> int:
    """Bytes of the file this message carries, for photos as well as documents.

    A photo arrives with several variants in `Photo.sizes` and the download takes the
    last of them. An earlier variant can be *larger* than that last one - a progressive
    JPEG of the same dimensions weighs more than its baseline copy - so answering with
    the biggest entry promises bytes the file does not have. Declaring 72 KB for a 64 KB
    picture is what truncates a response half way through, so every caller that reads or
    announces a size has to agree with the download, not with the largest variant.
    """
    document = getattr(message, "document", None)
    if document is not None and getattr(document, "size", None):
        return int(document.size)
    photo = getattr(message, "photo", None)
    for item in reversed(getattr(photo, "sizes", None) or []):
        size = int(getattr(item, "size", 0) or 0)
        if not size:
            # PhotoSizeProgressive keeps the running total in a list instead.
            progressive = getattr(item, "sizes", None)
            if progressive:
                size = int(progressive[-1] or 0)
        if size:
            return size
    media_file = getattr(message, "file", None)
    return int(getattr(media_file, "size", 0) or 0) if media_file is not None else 0


def _video_attributes(message: types.Message) -> tuple[bool, bool]:
    """Return (has a video attribute, is the animation Telegram calls a GIF)."""
    document = getattr(message, "document", None)
    video = animated = False
    for attribute in getattr(document, "attributes", None) or []:
        if isinstance(attribute, types.DocumentAttributeVideo):
            video = True
        elif isinstance(attribute, types.DocumentAttributeAnimated):
            animated = True
    return video, animated


def video_dimensions(message: types.Message) -> tuple[int, int]:
    document = getattr(message, "document", None)
    for attribute in getattr(document, "attributes", None) or []:
        if isinstance(attribute, types.DocumentAttributeVideo):
            return int(getattr(attribute, "w", 0) or 0), int(getattr(attribute, "h", 0) or 0)
    return 0, 0


def is_video(message: types.Message) -> bool:
    """A real video. An animated GIF carries both attributes and is not a video here."""
    video, animated = _video_attributes(message)
    return video and not animated


def _megabytes(value: int) -> str:
    return f"{value / (1024 * 1024):.1f} MB"


def human_size(value: int) -> str:
    """Bytes the way a reader of the caption wants them: 448.9 MB, 3.26 GB."""
    if value >= 1024**3:
        return f"{value / 1024**3:.2f} GB"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    return f"{value / 1024:.0f} KB"


def video_duration(message: types.Message) -> float:
    """Seconds Telegram reports for a video; 0.0 when it does not report any."""
    document = getattr(message, "document", None)
    for attribute in getattr(document, "attributes", None) or []:
        if isinstance(attribute, types.DocumentAttributeVideo):
            return float(getattr(attribute, "duration", 0) or 0)
    return 0.0


def format_duration(seconds: float) -> str:
    """20:22 for a clip, 1:02:03 for a film."""
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def post_video(
    message: types.Message | None, post: Sequence[types.Message] | None = None
) -> types.Message | None:
    """The one video a post carries; None when it carries none, or more than one.

    Telegram renders a single caption block per post, on the item that holds the text --
    often a cover photo, with the film sitting next to it in the album. Reading the label
    off that one message would announce the photo's weight as the film's, so the whole
    post is consulted. A post with two films answers None as well: one label cannot
    describe both, and printing the first as if it were the post is worse than silence.
    """
    items = list(post) if post is not None else ([message] if message is not None else [])
    videos = [item for item in items if item is not None and is_video(item)]
    return videos[0] if len(videos) == 1 else None


def video_cap_reason(message: types.Message, filter_json: dict[str, Any] | None) -> str | None:
    """Why a video is above the route's size cap; None means the cap does not apply.

    Kept apart from the floor so logs and previews can tell "too small" from "too big" --
    the two mean opposite things to the person tuning the rule.
    """
    if not filter_json or not is_video(message):
        return None
    cap_bytes = int(filter_json.get("max_video_bytes") or 0)
    if cap_bytes <= 0:
        return None
    size = file_size(message)
    if size > cap_bytes:
        return f"视频 {_megabytes(size)} 超过 {_megabytes(cap_bytes)}"
    return None


def video_floor_reason(message: types.Message, filter_json: dict[str, Any] | None) -> str | None:
    """Why a video is below the route's quality floor; None means it clears it.

    The comparison uses the short side, so 1080x1920 portrait clips count as 1080p
    instead of passing every floor on its height. A video whose dimensions or size
    Telegram does not report is kept: not being able to measure something is not a
    reason to drop it. A number too small to be a resolution counts as not reported --
    a 1x1 report is the uploader bot failing to read the file header, not a 1 pixel
    film, and reading it as one costs the post its caption and photos as well.

    This is taste, not budget: `post_video_reason` drops a whole post when every video
    of it fails *this* test. A video above `max_video_bytes` is a spending decision and
    lives in `video_cap_reason`, so one oversized film cannot take a post's photos --
    and its caption -- down with it.
    """
    if not filter_json or not is_video(message):
        return None
    floor = int(filter_json.get("min_video_short_side") or 0)
    if floor > 0:
        width, height = video_dimensions(message)
        short = min(width, height)
        if MIN_PLAUSIBLE_SIDE <= short < floor:
            return f"视频短边 {short}px 低于 {floor}px"
    floor_bytes = int(filter_json.get("min_video_bytes") or 0)
    if floor_bytes > 0:
        size = file_size(message)
        if size > 0 and size < floor_bytes:
            return f"视频 {_megabytes(size)} 小于 {_megabytes(floor_bytes)}"
    return None


def video_skip_reason(
    message: types.Message, filter_json: dict[str, Any] | None, mirrors: bool = True
) -> str | None:
    """Why a single video is left out of a delivery: below the floor, or above the cap.

    A cap is the only knob that touches a mirroring bill: the comment section of one
    post can hold 200 GB of 1080p video, and every byte of it is a download plus an
    upload when the source refuses forwarding. A route that forwards never pays that
    bill -- Telegram moves the bytes between two of its own datacentres -- so with
    `mirrors=False` the cap is not consulted at all. Dropping a 3 GB film that would
    have been forwarded for free is a rule spending content to save money it was not
    spending.
    """
    floor = video_floor_reason(message, filter_json)
    if floor is not None:
        return floor
    return video_cap_reason(message, filter_json) if mirrors else None


def mirrors_media(route: Any, refuses_forwarding: bool = False) -> bool:
    # `route` is a Route row or just its mode string: the delivery path has the mode
    # as a plain argument and should not have to build a row to ask this question.
    """Whether sending through this route reads the bytes from us and writes them back.

    Forwarding moves a file between two of Telegram's datacentres; copying reuses the
    file reference in place. Only a re-upload costs bandwidth, so only a re-upload has
    a bill for `max_video_bytes` to guard.

    A route in forward mode still re-uploads the sources that refuse forwarding, which
    is why the source is part of the answer and not just the mode: on one route with
    both kinds of source, the same 3 GB film is free from one channel and expensive
    from the next.
    """
    mode = route if isinstance(route, str) else str(getattr(route, "mode", "") or "")
    if mode != "forward":
        return True
    return bool(refuses_forwarding)


def post_video_reason(messages: list[types.Message], filter_json: dict[str, Any] | None) -> str | None:
    """Why a whole post falls below the video floor; None means it may go out.

    A channel post is one unit: the caption sits on the cover photo and the videos
    follow it, so dropping only the video items would publish the text of a film that
    never arrives. When *every* video of the post is below the floor the post is
    dropped whole. One video that clears the floor keeps the rest of the post alive,
    and only the small items go.

    The floor only -- not the size cap. A post that is one film above `max_video_bytes`
    still has its cover photo and caption worth sending, and the cap exists to bound a
    bill, not to judge the post.
    """
    if not filter_json:
        return None
    reason: str | None = None
    for message in messages:
        if not is_video(message):
            continue
        skipped = video_floor_reason(message, filter_json)
        if skipped is None:
            return None
        reason = reason or skipped
    return reason


def _bound(value: Any, *, end: bool) -> datetime | None:
    """Parse a date or datetime filter bound into a naive UTC datetime."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        try:
            if len(text) <= 10:
                parsed = datetime.fromisoformat(text)
                if end:
                    parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
            else:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


FILTER_KEYS = frozenset(
    {
        "keywords",
        "blocked_keywords",
        "min_length",
        "max_length",
        "require_media",
        "media_types",
        "min_video_short_side",
        "min_video_bytes",
        "max_video_bytes",
        "max_thread_bytes",
        "min_bytes",
        "max_bytes",
        "since",
        "until",
        "regex",
        "block_ads",
        "ad_score",
        "ad_off",
        "ad_allow_domains",
    }
)


def validate_filter(filter_json: dict[str, Any] | None) -> list[str]:
    """Return a list of human readable problems; empty means the filter is usable."""
    data = filter_json or {}
    problems: list[str] = []
    unknown = sorted(str(key) for key in data if str(key) not in FILTER_KEYS)
    if unknown:
        problems.append("未知筛选字段：" + "、".join(unknown))
    for key, label in (("keywords", "包含关键词"), ("blocked_keywords", "排除关键词")):
        value = data.get(key)
        if value in (None, "", []):
            continue
        if not isinstance(value, list) or any(not str(item).strip() for item in value):
            problems.append(f"{label}必须是非空的字符串列表")
    for key, label in (("min_length", "最短长度"), ("max_length", "最长长度"), ("min_bytes", "最小文件"), ("max_bytes", "最大文件")):
        value = data.get(key)
        if value in (None, ""):
            continue
        try:
            if int(value) < 0:
                raise ValueError
        except (TypeError, ValueError):
            problems.append(f"{label}必须是非负整数")
    low, high = data.get("min_bytes"), data.get("max_bytes")
    if low not in (None, "") and high not in (None, ""):
        try:
            if int(low) > int(high):
                problems.append("最小文件不能大于最大文件")
        except (TypeError, ValueError):
            pass
    for key, label, ceiling in (
        ("min_video_short_side", "视频短边下限", 4320),
        ("min_video_bytes", "视频体积下限", 20 * 1024**3),
        ("max_video_bytes", "视频体积上限", 20 * 1024**3),
        ("max_thread_bytes", "单帖流量上限", 2 * 1024**4),
    ):
        value = data.get(key)
        if value in (None, ""):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = -1
        if number < 0 or number > ceiling:
            problems.append(f"{label}必须是 0 到 {ceiling} 之间的整数")
    kinds = data.get("media_types")
    if kinds not in (None, "", []):
        if not isinstance(kinds, list):
            problems.append("内容类型必须是列表")
        else:
            unknown = [str(kind) for kind in kinds if str(kind) not in MEDIA_KINDS]
            if unknown:
                problems.append("未知的内容类型：" + "、".join(unknown))
    since, until = data.get("since"), data.get("until")
    if since not in (None, "") and _bound(since, end=False) is None:
        problems.append("起始时间格式不正确（应为 YYYY-MM-DD 或 ISO 时间）")
    if until not in (None, "") and _bound(until, end=True) is None:
        problems.append("结束时间格式不正确（应为 YYYY-MM-DD 或 ISO 时间）")
    start, finish = _bound(since, end=False), _bound(until, end=True)
    if start and finish and start > finish:
        problems.append("起始时间不能晚于结束时间")
    pattern = data.get("regex")
    if pattern not in (None, ""):
        try:
            re.compile(str(pattern))
        except re.error as exc:
            problems.append(f"正则表达式无效：{exc}")
    ads = data.get("block_ads")
    if ads is not None and not isinstance(ads, bool):
        problems.append("拦截广告必须是开关（true / false）")
    score = data.get("ad_score")
    if score not in (None, ""):
        try:
            number = int(score)
        except (TypeError, ValueError):
            number = -1
        if isinstance(score, bool) or not 3 <= number <= 8:
            problems.append("广告判定阈值必须是 3 到 8 之间的整数")
    off = data.get("ad_off")
    if off not in (None, "", []):
        if not isinstance(off, list):
            problems.append("关闭的广告规则必须是列表")
        else:
            unknown = [
                str(item)
                for item in off
                if str(item).strip().lower().removeprefix("ad.") not in spam.OFF_RULES
            ]
            if unknown:
                problems.append("未知的广告规则：" + "、".join(unknown))
    allow = data.get("ad_allow_domains")
    if allow not in (None, "", []):
        if not isinstance(allow, list):
            problems.append("广告域名白名单必须是列表")
        else:
            for item in allow:
                host = str(item).strip().lower().lstrip(".")
                if not host or len(host) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                    problems.append(f"广告域名白名单格式不正确：{item}")
                    break
    return problems


def blocked_reason(message: types.Message, filter_json: dict[str, Any] | None) -> str | None:
    """Only the blocked-word half of the filter, for comments.

    A comment rarely repeats the post's caption, so "must contain keyword" would drop
    every comment on a keyword route. A blocked word is still a reason to drop one.
    """
    if not filter_json:
        return None
    text = (getattr(message, "message", "") or "").lower()
    for word in filter_json.get("blocked_keywords") or []:
        value = str(word).strip()
        if value and value.lower() in text:
            return f"命中屏蔽词「{value}」"
    return None


def text_filter_reason(message: types.Message, filter_json: dict[str, Any] | None) -> str | None:
    """The text half of the filter: words, length, time and regex.

    A post is one unit. Its caption lives on the cover photo, so this is evaluated
    once on the post root rather than on every album member: an album member with no
    caption of its own would otherwise fail "contains keyword" and be dropped.
    """
    if not filter_json:
        return None
    text = (getattr(message, "message", "") or "").lower()
    keywords = [str(k).strip() for k in filter_json.get("keywords") or [] if str(k).strip()]
    blocked = [str(k).strip() for k in filter_json.get("blocked_keywords") or [] if str(k).strip()]
    min_length = int(filter_json.get("min_length") or 0)
    max_length = int(filter_json.get("max_length") or 0)

    for word in blocked:
        if word.lower() in text:
            return f"命中屏蔽词「{word}」"
    if keywords and not any(word.lower() in text for word in keywords):
        return f"缺少关键词「{keywords[0]}」"
    if min_length and len(text) < min_length:
        return f"正文短于 {min_length} 字"
    if max_length and len(text) > max_length:
        return f"正文超过 {max_length} 字"

    since = _bound(filter_json.get("since"), end=False)
    until = _bound(filter_json.get("until"), end=True)
    sent = getattr(message, "date", None)
    if sent is not None and (since or until):
        if sent.tzinfo is not None:
            sent = sent.astimezone(timezone.utc).replace(tzinfo=None)
        if since and sent < since:
            return "早于起始时间"
        if until and sent > until:
            return "晚于结束时间"

    pattern = filter_json.get("regex")
    if pattern not in (None, ""):
        try:
            if not re.search(str(pattern), text, re.IGNORECASE | re.MULTILINE):
                return "不匹配正则"
        except re.error:
            return "不匹配正则"
    return None


def item_filter_reason(
    message: types.Message,
    filter_json: dict[str, Any] | None,
    *,
    mirrors: bool = True,
    include_video: bool = True,
) -> str | None:
    """The per-message half of the filter: media type, size and video quality."""
    if not filter_json:
        return None
    if filter_json.get("require_media") and media_kind(message) in ("text", "link"):
        return "要求带媒体"

    kinds = [str(kind) for kind in filter_json.get("media_types") or [] if str(kind)]
    if kinds and media_kind(message) not in kinds:
        return f"媒体类型 {media_kind(message)} 不在允许列表"

    if include_video:
        reason = video_skip_reason(message, filter_json, mirrors=mirrors)
        if reason:
            return reason

    size = file_size(message)
    low = filter_json.get("min_bytes")
    high = filter_json.get("max_bytes")
    if low not in (None, "") and size < int(low):
        return f"文件小于 {human_size(int(low))}"
    if high not in (None, "") and size > int(high):
        return f"文件大于 {human_size(int(high))}"
    return None


def filter_reason(
    message: types.Message,
    filter_json: dict[str, Any] | None,
    *,
    check_video: bool = True,
    mirrors: bool = True,
) -> str | None:
    """Why this message is refused, or None when it passes every filter."""
    return text_filter_reason(message, filter_json) or item_filter_reason(
        message, filter_json, mirrors=mirrors, include_video=check_video
    )


def matches(message: types.Message, filter_json: dict[str, Any] | None, *, check_video: bool = True) -> bool:
    """Keyword, length, media, size and time filters for one source message.

    check_video=False skips the video floor. The comment-thread path uses it on the
    post root: an album whose root happens to be a small video may still carry photos
    that should go out, and each album item is measured on its own instead.
    """
    return filter_reason(message, filter_json, check_video=check_video) is None


def _drop_emptied_lines(template: str, rendered: str) -> str:
    """Drop the lines a placeholder emptied, keep the blank lines the author wrote.

    A suffix written for videos -- "\n\n📦 {size} · ⏱ {duration}" -- arrives on a photo
    post as "📦  · ⏱ ": every value was empty and only the punctuation is left. Dropping
    lines that lost every letter and digit makes that suffix invisible there, while the
    blank line above it, blank in the template too, survives as spacing.
    """
    raw = template.split("\n")
    lines = rendered.split("\n")
    if len(raw) != len(lines):  # a value brought its own newline; leave it alone
        return rendered
    kept = [line for line, before in zip(lines, raw, strict=True) if any(ch.isalnum() for ch in line) or not before.strip()]
    out = "\n".join(kept)
    # A suffix of "\n\n" with every value gone is spacing for nothing.
    return out if out.strip() else ""


def render_template(
    template: str,
    *,
    source_title: str = "",
    source_username: str = "",
    message: types.Message | None = None,
    tz: str = DEFAULT_TZ,
    post: Sequence[types.Message] | None = None,
) -> str:
    """Fill {source}/{date}/{size}/... placeholders; unknown braces stay untouched."""
    if not template or "{" not in template:
        return template
    sent = getattr(message, "date", None)
    try:
        local = sent.astimezone(ZoneInfo(tz)) if sent is not None else None
    except Exception:  # pragma: no cover - unknown tz name
        local = sent
    link = ""
    if message is not None and source_username:
        link = f"https://t.me/{source_username}/{message.id}"
    video = post_video(message, post)
    size = file_size(video) if video is not None else 0
    seconds = video_duration(video) if video is not None else 0.0
    width, height = video_dimensions(video) if video is not None else (0, 0)
    values = {
        "{source}": source_title or source_username,
        "{source_username}": f"@{source_username}" if source_username else "",
        "{date}": local.strftime("%Y-%m-%d") if local else "",
        "{time}": local.strftime("%H:%M") if local else "",
        "{msg_id}": str(getattr(message, "id", "")) if message is not None else "",
        "{msg_link}": link,
        "{size}": human_size(size) if size > 0 else "",
        "{duration}": format_duration(seconds) if seconds > 0 else "",
        "{resolution}": f"{width}×{height}" if MIN_PLAUSIBLE_SIDE <= min(width, height) else "",
    }
    out = template
    for token, value in values.items():
        out = out.replace(token, value)
    return _drop_emptied_lines(template, out)


def apply(text: str | None, entities: list[types.TypeMessageEntity] | None, transform: Transform):
    base = text or ""
    # Always hand back a list: Telethon rejects None inside per-file entity lists for albums.
    items = list(entities or [])
    if not transform.active:
        return base, items
    prefix, suffix = transform.prefix, transform.suffix
    new_text = f"{prefix}{base}{suffix}" if base else f"{prefix}{suffix}"
    if not base:
        # Without a caption of its own the template is the whole text; the newlines that
        # separate it from a caption would only make the bubble start with blank lines.
        new_text = new_text.strip()
    shifted = shift_entities(items, utf16_len(prefix))
    if transform.footer:
        new_text = f"{new_text}\n\n{transform.footer}" if new_text else transform.footer
        link = transform.footer_link or transform.footer
        if transform.footer_url and link:
            # The footer is always the tail of the caption, so rfind cannot hit the body.
            start = new_text.rfind(link)
            if start >= 0:
                shifted.append(
                    types.MessageEntityTextUrl(
                        offset=utf16_len(new_text[:start]), length=utf16_len(link), url=transform.footer_url
                    )
                )
    return new_text, shifted
