"""Dry-run a rule against the messages it last delivered.

tdl's `--dry-run` answers one question before anything is sent: *what would this
rule do with the posts it is watching?* The rule editor here has filters, an advert
switch and a caption template, and until now the only way to see their combined
effect was to wait for a real post to be dropped or forwarded.

The preview re-reads the source messages of the rule's most recent deliveries and
runs the same three decisions the pipeline runs, in the same order: advert filter,
`matches()` filter, then the caption transform. It never writes anything.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from telethon.tl import types

from app.db.models import Delivery, Route
from app.pipeline import spam
from app.pipeline.transform import (
    Transform,
    apply,
    file_size,
    filter_reason,
    media_kind,
    mirrors_media,
    post_video_reason,
    video_dimensions,
)

log = logging.getLogger(__name__)

# Reading the source messages one by one is a history request each; the pause keeps
# a preview from looking like a burst to Telegram.
READ_PAUSE = 0.2

# Telegram caps an album at ten items, so the album of a message is somewhere in the
# ten ids before it and the ten after.
ALBUM_SPAN = 10


async def _post_of(
    client: Any,
    peer: Any,
    message: types.Message,
    cache: dict[tuple[int, int], list[types.Message]],
) -> tuple[list[types.Message], bool]:
    """The whole album a message belongs to, so the video floor is judged per post.

    The floor is a decision about a post, not about one item: a 1080p file keeps the
    cover photo and caption of its album even when a teaser next to it is 360p. One
    history request per distinct album, cached for the run.

    The second half of the result says whether the album could be read at all. A
    failed history request must not pass for "this post has a single item": the cover
    photo of a post whose videos are all below the floor would then be reported as
    sendable, which is the one answer the preview exists to give correctly.
    """
    grouped = getattr(message, "grouped_id", None)
    if not grouped:
        return [message], True
    key = (int(getattr(peer, "channel_id", 0) or 0), int(grouped))
    if key in cache:
        return cache[key], True
    ids = list(range(max(1, int(message.id) - ALBUM_SPAN + 1), int(message.id) + ALBUM_SPAN))
    for _attempt in (1, 2):
        try:
            found = await client.get_messages(peer, ids=ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("preview could not read the album of %s: %s", message.id, exc)
        else:
            album = [
                item for item in (found or []) if item is not None and getattr(item, "grouped_id", None) == grouped
            ]
            cache[key] = album or [message]
            return cache[key], True
        finally:
            await asyncio.sleep(READ_PAUSE)
    log.warning("preview could not read the album of %s/%s; the post is reported as unknown", key[0], message.id)
    return [message], False


def _reason(message: types.Message, filter_json: dict[str, Any] | None, mirrors: bool = True) -> str:
    """The exact failing clause, for display. `filter_reason` owns the rules."""
    return filter_reason(message, filter_json, mirrors=mirrors) or "不满足筛选条件"


async def preview_route(
    client: Any,
    route: Route,
    rows: list[Delivery],
    peers: dict[int, Any],
    limit: int = 30,
    noforwards: dict[int, bool] | None = None,
) -> dict[str, Any]:
    """Classify up to `limit` recent source messages of one rule.

    `peers` maps channel id -> object with `access_hash` (the runtime's source
    refs); a channel that is no longer watched is skipped rather than guessed at.
    `noforwards` maps channel id -> whether that source refuses forwarding, which
    is what decides if this route re-uploads its media and therefore pays for it.
    """
    items: list[dict[str, Any]] = []
    counts = {"send": 0, "filtered": 0, "ad": 0, "unknown": 0}
    default_ad = True
    ad_on = spam.enabled(route.filter_json, default_ad)
    ad_threshold = spam.threshold(route.filter_json)
    transform = Transform.from_json(route.transform_json)
    seen: set[tuple[int, int]] = set()
    albums: dict[tuple[int, int], list[types.Message]] = {}

    for row in rows:
        if len(items) >= limit:
            break
        key = (int(row.src_channel_id), int(row.src_msg_id))
        if key in seen:
            continue
        seen.add(key)
        peer_ref = peers.get(int(row.src_channel_id))
        if peer_ref is None:
            continue
        peer = types.InputPeerChannel(
            channel_id=int(row.src_channel_id), access_hash=int(getattr(peer_ref, "access_hash", 0) or 0)
        )
        try:
            message = await client.get_messages(peer, ids=int(row.src_msg_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("preview could not read %s/%s: %s", key[0], key[1], exc)
            continue
        finally:
            await asyncio.sleep(READ_PAUSE)
        if message is None:
            # Deleted at the source: the delivery would fail with MEDIA_EMPTY.
            continue

        text = getattr(message, "message", "") or ""
        width, height = video_dimensions(message)
        entry: dict[str, Any] = {
            "channel_id": key[0],
            "msg_id": key[1],
            "media": media_kind(message),
            "caption": text[:160],
            "caption_length": len(text),
            # Shown next to a filtered video so the rule's floor can be judged.
            "width": width or None,
            "height": height or None,
            "size": file_size(message) or None,
        }
        verdict = (
            spam.classify(
                text,
                entities=getattr(message, "entities", None) or [],
                kind=entry["media"],
                off=spam.off_rules(route.filter_json),
                allow=spam.allow_domains(route.filter_json),
            )
            if ad_on
            else None
        )
        post, resolved = await _post_of(client, peer, message, albums)
        post_reason = post_video_reason(post, route.filter_json) if resolved else None
        mirrors = mirrors_media(route, bool((noforwards or {}).get(key[0], False)))
        if verdict is not None and verdict.blocked_at(ad_threshold):
            action, reason, score = "ad", verdict.label, verdict.score
            entry["rules"] = list(verdict.rules)
        elif not resolved:
            # Saying "send" here would be a guess about a post we could not read.
            action, reason, score = "unknown", "无法读取整帖（相册读取失败），无法判断", None
        elif post_reason:
            # A cover photo or caption of a post whose videos all failed the floor: name
            # the failing video and say the whole post goes, or the preview looks wrong.
            detail = post_reason if len(post) == 1 else f"{post_reason}（整帖跳过）"
            action, reason, score = "filtered", detail, None
        elif filter_reason(message, route.filter_json, mirrors=mirrors) is not None:
            # The video rules are measured here with the route's mirrors answer, so a
            # forward route is not shown a size cap it would never pay.
            action, reason, score = "filtered", _reason(message, route.filter_json, mirrors), None
        else:
            action, reason, score = "send", "", None
            caption, _entities = apply(text, getattr(message, "entities", None), transform)
            entry["caption"] = caption[:160]
            entry["caption_length"] = len(caption)
        counts[action] += 1
        entry.update({"action": action, "reason": reason, "score": score})
        items.append(entry)

    return {
        "sampled": len(items),
        "threshold": ad_threshold,
        "enabled": ad_on,
        "counts": counts,
        "items": items,
        "estimated": True,
    }
