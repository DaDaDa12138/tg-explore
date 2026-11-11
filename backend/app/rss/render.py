"""RSS rendering: post -> HTML -> XML.

Pure functions only, so the whole feed format is testable without a database, a
network or a Telegram client.
"""
from __future__ import annotations

import hashlib
import html as html_lib
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any
from xml.etree import ElementTree as ET

from telethon.tl import types

from app.pipeline import transform
from app.utils import human_bytes

CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
MEDIA_NS = "http://search.yahoo.com/mrss/"
ATOM_NS = "http://www.w3.org/2005/Atom"

ET.register_namespace("content", CONTENT_NS)
ET.register_namespace("media", MEDIA_NS)
ET.register_namespace("atom", ATOM_NS)

# Inline markup that needs no attributes. Spoilers have no RSS equivalent, so they
# keep the text and only lose the "tap to reveal" behaviour.
_SIMPLE = {
    types.MessageEntityBold: ("<strong>", "</strong>"),
    types.MessageEntityItalic: ("<em>", "</em>"),
    types.MessageEntityUnderline: ("<u>", "</u>"),
    types.MessageEntityStrike: ("<s>", "</s>"),
    types.MessageEntityCode: ("<code>", "</code>"),
    types.MessageEntityPre: ("<pre>", "</pre>"),
    types.MessageEntityBlockquote: ("<blockquote>", "</blockquote>"),
    types.MessageEntitySpoiler: ('<span class="tg-spoiler">', "</span>"),
}


def utf16_map(text: str) -> list[int]:
    """UTF-16 code-unit offset -> index in the Python string.

    Telegram entity offsets count UTF-16 units, so an emoji shifts every following
    offset by one. Without this map a caption with one emoji loses its formatting from
    that point on.
    """
    mapping: list[int] = []
    index = 0
    for char in text:
        mapping.append(index)
        if ord(char) > 0xFFFF:
            mapping.append(index)
        index += 1
    mapping.append(index)
    return mapping


def _escape(text: str) -> str:
    return html_lib.escape(text, quote=False)


def _tag_for(entity, text: str, start: int, end: int) -> tuple[str, str] | None:
    simple = _SIMPLE.get(type(entity))
    if simple is not None:
        return simple
    if isinstance(entity, types.MessageEntityTextUrl):
        return f'<a href="{html_lib.escape(entity.url or "", quote=True)}" rel="nofollow">', "</a>"
    if isinstance(entity, types.MessageEntityUrl):
        href = html_lib.escape(text[start:end], quote=True)
        return f'<a href="{href}" rel="nofollow">', "</a>"
    if isinstance(entity, types.MessageEntityEmail):
        href = html_lib.escape(text[start:end], quote=True)
        return f'<a href="mailto:{href}">', "</a>"
    if isinstance(entity, types.MessageEntityMention):
        name = text[start:end].lstrip("@")
        return f'<a href="https://t.me/{html_lib.escape(name, quote=True)}">', "</a>"
    return None


def _render(text: str, marks: list[tuple[int, int, str, str]], start: int, end: int) -> str:
    live = [mark for mark in marks if mark[0] < end and mark[1] > start]
    if not live:
        return _escape(text[start:end])
    first = min(live, key=lambda mark: (mark[0], -mark[1]))
    s, e, open_tag, close_tag = first
    s = max(s, start)
    e = min(e, end)
    inner = [mark for mark in live if mark is not first and mark[0] >= s and mark[1] <= e]
    rest = [mark for mark in live if mark is not first and mark not in inner]
    out = _escape(text[start:s]) + open_tag + _render(text, inner, s, e) + close_tag
    return out + _render(text, rest, e, end)


def html_text(message: Any) -> str:
    """The message body as HTML, without any media element.

    Media is appended at request time (see `item_html`), because those URLs depend on
    the public base URL, which an operator may change after the post was stored.
    """
    text = getattr(message, "message", "") or ""
    if not text.strip():
        return ""
    entities = list(getattr(message, "entities", None) or [])
    if not entities:
        return "<p>" + _escape(text).replace("\n", "<br/>") + "</p>"
    mapping = utf16_map(text)
    marks: list[tuple[int, int, str, str]] = []
    for entity in entities:
        try:
            start = mapping[entity.offset]
            end = mapping[min(entity.offset + entity.length, len(mapping) - 1)]
        except (AttributeError, IndexError):
            continue
        if start >= end:
            continue
        tag = _tag_for(entity, text, start, end)
        if tag is None:
            continue
        marks.append((start, end, tag[0], tag[1]))
    body = _render(text, marks, 0, len(text))
    return "<p>" + body.replace("\n", "<br/>") + "</p>"


def _document_meta(document: types.Document) -> tuple[str | None, int, int, int]:
    """(filename, width, height, duration) for a document."""
    name: str | None = None
    width = height = duration = 0
    for attribute in getattr(document, "attributes", None) or []:
        if isinstance(attribute, types.DocumentAttributeFilename):
            name = attribute.file_name
        elif isinstance(attribute, types.DocumentAttributeVideo):
            width = int(getattr(attribute, "w", 0) or 0)
            height = int(getattr(attribute, "h", 0) or 0)
            duration = int(getattr(attribute, "duration", 0) or 0)
        elif isinstance(attribute, types.DocumentAttributeAudio):
            duration = int(getattr(attribute, "duration", 0) or 0)
    return name, width, height, duration


def _message_size(message: Any) -> int:
    # The same number the download will produce: `file.size` answers with the biggest
    # variant, which can be larger than the bytes Telegram actually serves.
    return transform.media_size(message)


def media_entries(message: Any) -> list[dict]:
    """Everything the feed needs to describe this message's attachment.

    Only a real file counts. A link preview carries a picture that Message.photo
    happily answers for, and recording it as an attachment published an item whose
    media URL could only ever answer 404 - the reader showed a broken image.
    """
    found = transform.attachment(message)
    if found is None:
        return []
    photo = found[1] if found[0] == "photo" else None
    if photo is not None:
        width = height = 0
        for size in getattr(photo, "sizes", None) or []:
            width = int(getattr(size, "w", width) or width)
            height = int(getattr(size, "h", height) or height)
        return [
            {
                "kind": "photo",
                "mime": "image/jpeg",
                "size": _message_size(message),
                "w": width,
                "h": height,
                "name": None,
                "duration": 0,
                "thumb": True,
            }
        ]
    document = found[1]
    kind = transform.media_kind(message)
    name, width, height, duration = _document_meta(document)
    return [
        {
            "kind": kind,
            "mime": getattr(document, "mime_type", None) or "application/octet-stream",
            "size": int(getattr(document, "size", 0) or 0),
            "w": width,
            "h": height,
            "name": name,
            "duration": duration,
            "thumb": bool(getattr(document, "thumbs", None)),
        }
    ]


def _kind_label(entry: dict) -> str:
    return {
        "photo": "图片",
        "video": "视频",
        "gif": "动图",
        "audio": "音频",
        "voice": "语音",
        "document": "文件",
    }.get(entry.get("kind") or "", "媒体")


def item_title(text: str, media: list[dict], published: datetime) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:80]
    label = _kind_label(media[0]) if media else "消息"
    return f"[{label}] {published.strftime('%m-%d %H:%M')}"


def summary(text: str, limit: int = 280) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def media_summary(media: list[dict]) -> str:
    """Plain text for a post that is nothing but an attachment.

    A reader that shows only the description (and never renders content:encoded) used
    to get an empty line for every album and every video; counting the attachments is
    more useful than saying nothing.
    """
    counts: dict[str, int] = {}
    for entry in media:
        label = _kind_label(entry)
        counts[label] = counts.get(label, 0) + 1
    return "、".join(
        f"{count} 张{label}" if label in ("图片", "动图") else f"{count} 个{label}"
        for label, count in counts.items()
    )


def object_url(base: str, token: str, sha1: str, ext: str) -> str:
    """The canonical, content-addressed address of one stored file.

    Content addressing is what makes a year-long cache header honest: the bytes behind
    a URL can never change, so a reader never has to ask again.
    """
    return f"{base}/rss/{token}/f/{sha1}.{ext}"


def slot_url(base: str, token: str, item_id: int, index: int, variant: str) -> str:
    """The stable per-slot address, used until the object is known (and as a fallback)."""
    if variant == "thumb":
        return f"{base}/rss/{token}/thumb/{item_id}/{index}"
    return f"{base}/rss/{token}/media/{item_id}/{index}"


def media_url(
    base: str,
    token: str,
    item_id: int,
    index: int,
    variant: str,
    objects: dict[tuple[int, int], dict[str, tuple[str, str]]] | None = None,
) -> str:
    """Prefer the stored object's address, fall back to the slot.

    The slot URL stays valid forever: it either serves the object or redirects to it,
    so an entry that was published before a file was stored never breaks.
    """
    known = (objects or {}).get((int(item_id), int(index)), {}).get(variant)
    if known:
        return object_url(base, token, known[0], known[1])
    return slot_url(base, token, item_id, index, variant)


def item_html(
    item: Any,
    *,
    base: str,
    token: str,
    max_bytes: int,
    objects: dict[tuple[int, int], dict[str, tuple[str, str]]] | None = None,
) -> str:
    """The `content:encoded` body: the post text plus one block per attachment.

    Pictures point their `<img>` at the small copy and their link at the original, so a
    reader that never downloads anything still shows the post, while a click gets the
    full-size file.
    """
    parts: list[str] = []
    if item.html:
        parts.append(item.html)
    if item.text and not item.html:
        parts.append("<p>" + _escape(item.text).replace("\n", "<br/>") + "</p>")
    for index, entry in enumerate(item.media_json or []):
        kind = entry.get("kind") or "document"
        size = int(entry.get("size") or 0)
        if size > max_bytes:
            parts.append(
                f"<p><em>{_kind_label(entry)} {human_bytes(size)} 超出订阅上限"
                f"（{human_bytes(max_bytes)}），未嵌入</em></p>"
            )
            continue
        full = media_url(base, token, item.id, index, "orig", objects)
        small = media_url(base, token, item.id, index, "thumb", objects)
        width = int(entry.get("w") or 0)
        height = int(entry.get("h") or 0)
        dims = f' width="{width}" height="{height}"' if width and height else ""
        if kind == "photo":
            parts.append(f'<p><a href="{full}"><img src="{small}" alt=""{dims}></a></p>')
        elif kind in ("video", "gif"):
            poster = f'<img src="{small}" alt=""{dims}>' if entry.get("thumb") else ""
            link = f'<a href="{full}">{poster or _kind_label(entry)}</a>'
            label = _kind_label(entry)
            extra = f" · {width}x{height}" if width and height else ""
            parts.append(
                f"<p>{link}<br/>{label}{extra} · {human_bytes(size)} · "
                f'<a href="{full}">播放/下载</a></p>'
            )
        elif kind in ("audio", "voice"):
            parts.append(
                f'<p><audio controls preload="none" src="{full}"></audio><br/>'
                f"{_kind_label(entry)} · {human_bytes(size)}</p>"
            )
        else:
            name = entry.get("name") or _kind_label(entry)
            parts.append(f'<p><a href="{full}">{_escape(str(name))}</a> · {human_bytes(size)}</p>')
    return "".join(parts)


def rfc822(value: datetime | None) -> str:
    """RFC 822 as the RSS spec asks for it (`Sun, 19 May 2002 15:21:36 GMT`)."""
    stamp = value or datetime.now(timezone.utc).replace(tzinfo=None)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return format_datetime(stamp.astimezone(timezone.utc), usegmt=True)


def guid(item: Any) -> str:
    """Stable identity of one Telegram message inside this feed."""
    return f"tgcopy:{item.src_channel_id}:{item.src_msg_id}"


def _medium(entry: dict) -> str:
    return {"photo": "image", "video": "video", "gif": "image", "audio": "audio", "voice": "audio"}.get(
        entry.get("kind") or "", "document"
    )


def etag(feed: Any, items: list[Any]) -> str:
    """A tag that only moves when the feed's content actually moves.

    feed.updated_at is deliberately not used: bumping fetch_count on every poll
    touches it, so every revalidation would look like a change and 304 would
    never happen.
    """
    newest = max((item.id for item in items), default=0)
    # An edit must move the tag even though the item count and the newest id do not.
    edits = sum(1 for item in items if getattr(item, "edited_at", None))
    edited = max((getattr(item, "edited_at", None) or item.published_at for item in items), default=None)
    shape = "|".join(
        str(part)
        for part in (
            feed.title,
            feed.description,
            feed.language,
            feed.max_items,
            int(bool(feed.include_media)),
            edits,
            int(edited.timestamp()) if edited else 0,
        )
    )
    stamp = hashlib.sha1(shape.encode("utf-8")).hexdigest()[:12]
    return f'"{feed.id}-{len(items)}-{newest}-{stamp}"'


def last_modified(items: list[Any]) -> datetime | None:
    """The newest moment any visible item changed, in naive UTC.

    This is the feed's Last-Modified: an edit bumps it, a poll does not, so
    If-Modified-Since can answer 304 without hiding a change.
    """
    stamps: list[datetime] = []
    for item in items:
        if item.published_at:
            stamps.append(item.published_at)
        edited = getattr(item, "edited_at", None)
        if edited:
            stamps.append(edited)
    return max(stamps) if stamps else None


def build_feed(
    feed: Any,
    items: list[Any],
    *,
    base: str,
    objects: dict[tuple[int, int], dict[str, tuple[str, str]]] | None = None,
) -> bytes:
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = feed.title or "tg-copy"
    ET.SubElement(channel, "link").text = f"{base}/rss/{feed.token}.xml"
    ET.SubElement(channel, "description").text = feed.description or "由 tg-copy 从 Telegram 转发"
    ET.SubElement(channel, "language").text = feed.language or "zh-CN"
    ET.SubElement(channel, "lastBuildDate").text = rfc822(last_modified(items))
    ET.SubElement(channel, "generator").text = "tg-copy"
    ET.SubElement(channel, "ttl").text = "15"
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": f"{base}/rss/{feed.token}.xml", "rel": "self", "type": "application/rss+xml"},
    )
    for item in items:
        node = ET.SubElement(channel, "item")
        ET.SubElement(node, "title").text = item.title or "(无标题)"
        ET.SubElement(node, "link").text = item.link or f"{base}/rss/{feed.token}.xml"
        # The GUID must survive a token rotation and must not claim to be a permalink:
        # a t.me/c/... link only resolves for members of a private channel.
        ET.SubElement(node, "guid", {"isPermaLink": "false"}).text = guid(item)
        ET.SubElement(node, "pubDate").text = rfc822(item.published_at)
        if getattr(item, "edited_at", None):
            # pubDate keeps the first publication time; atom:updated carries the edit.
            ET.SubElement(node, f"{{{ATOM_NS}}}updated").text = (
                item.edited_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
            )
        media = item.media_json or []
        # A caption-less album or video still needs a description: some readers show
        # only this field and would otherwise render a blank entry.
        ET.SubElement(node, "description").text = summary(item.text) or media_summary(media)
        body = item_html(
            item, base=base, token=feed.token, max_bytes=feed.media_max_bytes, objects=objects
        )
        if body:
            ET.SubElement(node, f"{{{CONTENT_NS}}}encoded").text = body
        if item.channel_title:
            ET.SubElement(node, "category").text = item.channel_title
        if not feed.include_media:
            continue
        allowed = [
            (index, entry)
            for index, entry in enumerate(media)
            if int(entry.get("size") or 0) <= feed.media_max_bytes
        ]
        if not allowed:
            continue
        # One attachment stays a plain media:content (the shape every reader knows);
        # an album needs media:group, because RSS 2.0 itself has room for only one
        # enclosure per item and a group is the documented way to list the rest.
        holder = node if len(allowed) == 1 else ET.SubElement(node, f"{{{MEDIA_NS}}}group")
        for index, entry in allowed:
            attrs = {
                "url": media_url(base, feed.token, item.id, index, "orig", objects),
                "type": entry.get("mime") or "application/octet-stream",
                "medium": _medium(entry),
                "fileSize": str(int(entry.get("size") or 0)),
            }
            if entry.get("w") and entry.get("h"):
                attrs["width"] = str(entry["w"])
                attrs["height"] = str(entry["h"])
            if entry.get("duration"):
                attrs["duration"] = str(entry["duration"])
            ET.SubElement(holder, f"{{{MEDIA_NS}}}content", attrs)
            if entry.get("thumb"):
                ET.SubElement(
                    holder,
                    f"{{{MEDIA_NS}}}thumbnail",
                    {"url": media_url(base, feed.token, item.id, index, "thumb", objects)},
                )
        first_index, first = allowed[0]
        ET.SubElement(
            node,
            "enclosure",
            {
                "url": media_url(base, feed.token, item.id, first_index, "orig", objects),
                "length": str(int(first.get("size") or 0)),
                "type": first.get("mime") or "application/octet-stream",
            },
        )
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)
