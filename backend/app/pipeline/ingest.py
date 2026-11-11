"""Turn observed source messages into queued deliveries (with de-duplication)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import and_, or_, select, update
from telethon.tl import types

from app.db.models import D_PENDING, D_SKIPPED, Dedupe, Delivery, FolderSource, Route, Source
from app.db.session import Database
from app.db.upsert import insert_ignore
from app.pipeline import spam
from app.pipeline.dedupe import fingerprints
from app.pipeline.transform import (
    filter_reason,
    item_filter_reason,
    media_kind,
    mirrors_media,
    post_video_reason,
    text_filter_reason,
)
from app.rss import store as rss_store
from app.rss import warm as rss_warm
from app.utils import now

log = logging.getLogger(__name__)


def _posts(messages: Sequence[types.Message]) -> list[list[types.Message]]:
    """Split a batch into albums, in source order.

    A channel post and its album are one unit of content; the comment thread hangs off
    the album, so they have to be enqueued together.
    """
    posts: list[list[types.Message]] = []
    current: list[types.Message] = []
    key: object = None
    for message in sorted(messages, key=lambda m: m.id):
        own = getattr(message, "grouped_id", None) or ("solo", message.id)
        if current and own != key:
            posts.append(current)
            current = []
        key = own
        current.append(message)
    if current:
        posts.append(current)
    return posts


def preview(message: types.Message, limit: int = 200) -> str | None:
    """A copy of what the post said, short enough to keep on the queue row.

    The delivery list could only be searched by channel name, which answers "where
    did this come from" and never "which post was that". Telegram still holds the
    text, but searching it would mean a network call per keystroke, so the row keeps
    the first line or two. Whitespace is collapsed: a caption is often many lines and
    the list shows one.
    """
    text = " ".join((getattr(message, "message", "") or "").split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _has_comments(root: types.Message) -> bool:
    """Whether the post is likely to have a discussion thread worth waiting for."""
    return bool(getattr(getattr(root, "replies", None), "replies", 0))


def _thread_due(root: types.Message, delay: float) -> datetime:
    """When a post's comment thread may be read.

    The discussion group of a channel is filled *after* the post: measured on this
    deployment, the media comments of a post arrived between two and nine minutes
    later, and a rule that sent the post right away posted the teaser album only.
    Waiting is therefore part of the delivery, not an optimisation -- but only for
    posts that are still young; a catch-up of yesterday's history is due at once.
    """
    if delay <= 0:
        return now()
    stamp = getattr(root, "date", None)
    if not isinstance(stamp, datetime):
        return now()
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return max(now(), stamp + timedelta(seconds=delay))


def _root(post: Sequence[types.Message]) -> types.Message:
    """The message that carries the post's text (the album's caption holder)."""
    for message in post:
        if (message.message or "").strip():
            return message
    return post[0]


class Ingestor:
    def __init__(self, db: Database, account_id: int, settings, bus=None) -> None:
        self.db = db
        self.account_id = account_id
        self.settings = settings
        self.bus = bus

    async def routes_for(self, session, source: Source) -> list[Route]:
        folder_ids = select(FolderSource.folder_id).where(FolderSource.source_id == source.id)
        stmt = select(Route).where(
            Route.account_id == self.account_id,
            Route.enabled.is_(True),
            or_(
                Route.source_id == source.id,
                and_(Route.source_id.is_(None), Route.folder_id.in_(folder_ids)),
            ),
        )
        routes = list((await session.scalars(stmt)).unique())
        # A source-specific route wins over a folder route for the same destination.
        # Two folder routes that both cover this source are ambiguous; the API rejects
        # new overlaps, and the id order makes the remaining legacy pairs stable.
        routes.sort(key=lambda route: (route.source_id is None, route.id))
        by_destination: dict[int, Route] = {}
        for route in routes:
            current = by_destination.get(route.destination_id)
            if current is not None and current.source_id is None and route.source_id is None:
                log.warning(
                    "source %s: routes %s and %s both cover it for destination %s; using %s",
                    source.id,
                    current.id,
                    route.id,
                    route.destination_id,
                    current.id,
                )
            if current is None or (current.source_id is None and route.source_id == source.id):
                by_destination[route.destination_id] = route
        return list(by_destination.values())

    async def enqueue(self, source: Source, messages: Sequence[types.Message], origin: str = "live") -> dict:
        messages = [m for m in messages if m is not None]
        if not messages:
            return {"created": 0, "skipped": 0, "routes": 0}
        created = skipped = 0
        route_count = 0
        fresh: list[tuple[int, int, Any, list[Any]]] = []
        async with self.db.write() as session:
            routes = await self.routes_for(session, source)
            route_count = len(routes)
            feeds = await rss_store.feeds_for_source(session, source.id)
            for post in _posts(messages):
                root = _root(post)
                for route in routes:
                    verdict = self._ad_verdict(root, route)
                    if verdict is not None:
                        skipped += await self._record_ad(session, route, source, root, verdict, origin)
                        continue
                    if route.include_comments:
                        made, lost, _ = await self._enqueue_post(session, route, source, post, root, origin)
                    else:
                        made, lost, _ = await self._enqueue_messages(session, route, source, post, origin)
                    created += made
                    skipped += lost
                # A subscription is not a view of a rule: it is recorded here, in the
                # same transaction as the deliveries, for every feed that follows the
                # channel — and for none at all when nobody subscribed.
                if feeds:
                    fresh.extend(await self._record_feeds(session, source, post, root, origin, feeds))
            if origin in ("live", "catchup"):
                highest = max(m.id for m in messages)
                if not source.last_msg_id or highest > source.last_msg_id:
                    await session.execute(
                        update(Source)
                        .where(Source.id == source.id, Source.last_msg_id < highest)
                        .values(last_msg_id=highest, last_synced_at=now(), baselined=True, last_error=None)
                    )
        # Media is captured outside the transaction: reading it means talking to
        # Telegram, which must never happen while the single writer lock is held.
        for account_id, route_id, feed, stored in fresh:
            rss_warm.submit_items(account_id, route_id, feed, stored)
        if created and self.bus is not None:
            self.bus.publish(
                {"type": "queued", "account_id": self.account_id, "created": created, "source": source.title}
            )
        if created or skipped:
            log.debug("queued %s deliveries from %s (%s skipped)", created, source.title, skipped)
        return {"created": created, "skipped": skipped, "routes": route_count}

    async def _record_feeds(self, session, source, post, root, origin: str, feeds) -> list:
        """One item per subscription that follows this channel.

        The feed has no rule to inherit a filter from, so it keeps every message of the
        post except service actions and decides advertising on its own switch.
        """
        kept = [message for message in post if getattr(message, "action", None) is None]
        if not kept:
            return []
        fresh: list[tuple[int, int, Any, list[Any]]] = []
        for feed in feeds:
            if self._feed_ad(root, feed) is not None:
                continue
            stored = await rss_store.record_post(session, source, kept, root, origin, feed, url=self.db.url)
            if stored:
                fresh.append((self.account_id, feed.route_id or 0, feed, stored))
        return fresh

    def _feed_ad(self, root: types.Message, feed) -> spam.Verdict | None:
        default = bool(getattr(self.settings, "ad_filter", True))
        if not spam.enabled({"block_ads": bool(getattr(feed, "block_ads", True))}, default):
            return None
        verdict = spam.classify(
            getattr(root, "message", "") or "",
            entities=getattr(root, "entities", None) or [],
            kind=media_kind(root),
        )
        return verdict if verdict.blocked else None

    def _ad_verdict(self, root: types.Message, route: Route) -> spam.Verdict | None:
        """Advertising is stopped here, before it ever becomes a delivery.

        The check sits on the post root because that is where an album's caption
        lives: dropping the root drops the whole post, instead of leaving half an
        album behind with the advert's text missing.
        """
        default = bool(getattr(self.settings, "ad_filter", True))
        if not spam.enabled(route.filter_json, default):
            return None
        verdict = spam.classify(
            getattr(root, "message", "") or "",
            entities=getattr(root, "entities", None) or [],
            kind=media_kind(root),
            off=spam.off_rules(route.filter_json),
            allow=spam.allow_domains(route.filter_json),
        )
        return verdict if verdict.blocked_at(spam.threshold(route.filter_json)) else None

    async def _record_ad(self, session, route, source, root, verdict: spam.Verdict, origin) -> int:
        """Keep the advert as a skipped row, so the operator can audit the filter.

        Silently dropping it would leave "why is this post missing?" unanswerable;
        a skipped row costs one insert and shows up in the delivery list with the
        rule that fired.
        """
        stmt = insert_ignore(
            self.db.url,
            Delivery,
            {
                "route_id": route.id,
                "source_id": source.id,
                "src_channel_id": source.channel_id,
                "src_msg_id": root.id,
                "grouped_id": getattr(root, "grouped_id", None),
                "strategy": route.mode,
                "status": D_SKIPPED,
                "origin": origin,
                "attempts": 0,
                "next_attempt_at": now(),
                "dst_channel_id": route.destination.channel_id,
                "received_at": now(),
                "media_kind": media_kind(root),
                "preview": preview(root),
                "error": f"AD: {verdict.label}",
            },
        ).returning(Delivery.id)
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        if inserted is None:
            return 0
        log.info("dropped an advert from %s on route %s: %s", source.title, route.id, verdict.label)
        return 1

    async def _record_filtered(
        self, session, route, source, message: types.Message, reason: str, origin: str
    ) -> int:
        """Keep a video the filter refused as a skipped row, the way an advert is kept.

        The floor is the busiest filter in the pipeline -- 173 posts in two days on one
        route -- and until now it left no trace at all: no row, only a log line that
        rotates away. A skipped row costs one insert and answers "why is this post
        missing?" in the delivery list, next to the rule that fired.
        """
        stmt = insert_ignore(
            self.db.url,
            Delivery,
            {
                "route_id": route.id,
                "source_id": source.id,
                "src_channel_id": source.channel_id,
                "src_msg_id": message.id,
                "grouped_id": getattr(message, "grouped_id", None),
                "strategy": route.mode,
                "status": D_SKIPPED,
                "origin": origin,
                "attempts": 0,
                "next_attempt_at": now(),
                "dst_channel_id": route.destination.channel_id,
                "received_at": now(),
                "media_kind": media_kind(message),
                "preview": preview(message),
                "error": f"FILTERED: {reason}",
            },
        ).returning(Delivery.id)
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        return 0 if inserted is None else 1

    def keep(self, post: Sequence[types.Message], route: Route) -> list[types.Message]:
        """The messages of a post this route actually wants."""
        return self.keep_or_drop(post, route)[0]

    def keep_or_drop(
        self, post: Sequence[types.Message], route: Route, source: Source | None = None
    ) -> tuple[list[types.Message], list[tuple[types.Message, str]]]:
        """The messages of a post this route wants, and the videos it refused with why.

        One implementation for both consumers: what becomes a delivery and what becomes
        an RSS item must be the same set, or a subscriber sees posts the destination
        never received.

        The refusals come back rather than being logged and forgotten: the video floor
        is the busiest filter in the pipeline and it used to leave no row behind, so an
        operator could not tell "the rule is not running" from "the rule is running and
        refusing everything".
        """
        mirrors = mirrors_media(route, bool(getattr(source, "noforwards", False)))
        reason = post_video_reason(post, route.filter_json)
        if reason:
            # The caption of a post lives on its cover photo, not on the video, so
            # dropping only the video items publishes the text of a film that never
            # arrives. A post whose videos are all below the floor goes as a whole, and
            # the cover photo carries the row: one decision, one line in the list.
            log.info(
                "route %s: post %s has no video above the quality floor (%s); the whole post is dropped",
                route.id,
                getattr(post[0], "id", "?") if post else "?",
                reason,
            )
            return [], [(post[0], reason)] if post else []
        root = _root(post) if post else None
        if root is not None:
            text_reason = text_filter_reason(root, route.filter_json)
            if text_reason:
                log.info("route %s: post %s was refused by the text filter (%s)", route.id, root.id, text_reason)
                return [], [(root, text_reason)]
        kept: list[types.Message] = []
        refused: list[tuple[types.Message, str]] = []
        for message in post:
            if getattr(message, "action", None) is not None:
                continue
            skipped = item_filter_reason(message, route.filter_json, mirrors=mirrors)
            if skipped:
                refused.append((message, skipped))
                continue
            kept.append(message)
        if refused:
            log.info("route %s: %s message(s) did not pass the item filter and were not queued", route.id, len(refused))
        return kept, refused

    async def _enqueue_messages(self, session, route, source, post, origin) -> tuple[int, int, list]:
        """One delivery per message — the classic album/forward path."""
        created = skipped = 0
        kept: list[types.Message] = []
        destination_id = route.destination.channel_id
        wanted, refused = self.keep_or_drop(post, route, source)
        for message, reason in refused:
            skipped += await self._record_filtered(session, route, source, message, reason, origin)
        for message in wanted:
            fps = fingerprints(message)
            if fps and route.dedupe and not await self._claim(
                session, destination_id, fps, source.channel_id, message.id
            ):
                skipped += 1
                continue
            stmt = insert_ignore(
                self.db.url,
                Delivery,
                {
                    "route_id": route.id,
                    "source_id": source.id,
                    "src_channel_id": source.channel_id,
                    "src_msg_id": message.id,
                    "grouped_id": getattr(message, "grouped_id", None),
                    "strategy": route.mode,
                    "status": D_PENDING,
                    "origin": origin,
                    "attempts": 0,
                    "next_attempt_at": now(),
                    "dst_channel_id": destination_id,
                    "received_at": now(),
                    "media_kind": media_kind(message),
                    "preview": preview(message),
                },
            ).returning(Delivery.id)
            inserted = (await session.execute(stmt)).scalar_one_or_none()
            if inserted is None:
                skipped += 1
                continue
            created += 1
            kept.append(message)
        return created, skipped, kept

    async def _enqueue_post(self, session, route, source, post, root, origin) -> tuple[int, int, list]:
        """One delivery for a whole post plus its comment thread.

        The thread is resolved at send time (it keeps growing while the post is young),
        but the album is recorded here so the worker knows what belongs to this post.
        """
        if getattr(root, "action", None) is not None:
            return 0, 0, []
        root_reason = filter_reason(root, route.filter_json, check_video=False)
        if root_reason:
            log.info("route %s: post %s was refused by the filter (%s)", route.id, root.id, root_reason)
            return 0, await self._record_filtered(session, route, source, root, root_reason, origin), []
        # A post is one unit: the caption lives on the cover photo, so sending the rest
        # of an album whose videos all failed the floor would post the text of a film
        # that is not there. A post with at least one video above the floor keeps its
        # items and only the small ones go.
        mirrors = mirrors_media(route, bool(getattr(source, "noforwards", False)))
        reason = post_video_reason(post, route.filter_json)
        album: list[types.Message] = []
        refused: list[tuple[types.Message, str]] = []
        for message in post:
            skipped = item_filter_reason(message, route.filter_json, mirrors=mirrors)
            if skipped is None:
                album.append(message)
            else:
                refused.append((message, skipped))
        if reason:
            if not _has_comments(root):
                log.info("route %s: post %s is below the video floor, not queued", route.id, root.id)
                # One row on the cover photo for the whole post, the same shape the advert
                # filter leaves: the decision was about the post, not about one item.
                return 0, await self._record_filtered(session, route, source, root, reason, origin), []
            # The post itself is not worth publishing, but its comment thread may carry
            # the media this route exists for, so the row is still queued.
            log.info("route %s: post %s is below the video floor, only its comments are queued", route.id, root.id)
            album = []
            refused = []
        elif not album:
            # Every item was refused (a post whose only film is above the cap, say):
            # the rows are the whole record of it, and nothing is queued.
            filtered = 0
            for message, item_reason in refused:
                filtered += await self._record_filtered(session, route, source, message, item_reason, origin)
            return 0, filtered, []
        filtered = 0
        for message, item_reason in refused:
            filtered += await self._record_filtered(session, route, source, message, item_reason, origin)
        destination_id = route.destination.channel_id
        fps = fingerprints(root)
        if fps and route.dedupe and not await self._claim(session, destination_id, fps, source.channel_id, root.id):
            return 0, 1, []
        thread = {"root": root.id, "album": [message.id for message in album], "done": 0}
        # The delay exists to let early comments arrive before the thread is mirrored.
        # A post with no comment section has nothing to wait for.
        delay = float(getattr(self.settings, "thread_delay_seconds", 0) or 0) if _has_comments(root) else 0.0
        stmt = insert_ignore(
            self.db.url,
            Delivery,
            {
                "route_id": route.id,
                "source_id": source.id,
                "src_channel_id": source.channel_id,
                "src_msg_id": root.id,
                "grouped_id": None,
                "strategy": route.mode,
                "status": D_PENDING,
                "origin": origin,
                "attempts": 0,
                "next_attempt_at": _thread_due(root, delay),
                "dst_channel_id": destination_id,
                "received_at": now(),
                "media_kind": media_kind(album[0] if album else root),
                "preview": preview(root),
                "thread_json": thread,
            },
        ).returning(Delivery.id)
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        return (0, 1, []) if inserted is None else (1, filtered, album)

    async def _claim(self, session, destination_id: int, fps: Iterable[str], src_channel_id: int, msg_id: int) -> bool:
        """Claim the content fingerprint for this destination.

        The point is to post a file once when two *different* channels carry it. A
        channel that posts the same file twice is publishing two messages (a daily
        chart, a re-sent PDF), so its own claim is refreshed instead of rejected —
        otherwise every copy after the first would be silently dropped, which is the
        one thing this project must not do.
        """
        keys = [f"{destination_id}:{fingerprint}"[:160] for fingerprint in fps]
        if not keys:
            return True
        # Read every fingerprint before writing any of them. A message can carry a
        # photo id and a file hash; if the second one belongs to another channel the
        # claim fails, and the first one must not be left behind as a reservation for
        # a delivery that never happens.
        claimed = (
            await session.scalars(
                select(Dedupe).where(
                    Dedupe.account_id == self.account_id,
                    Dedupe.fingerprint.in_(keys),
                )
            )
        ).all()
        for row in claimed:
            if row.src_channel_id != src_channel_id:
                return False

        primary = None
        for key in keys:
            existing = await session.scalar(
                select(Dedupe).where(
                    Dedupe.account_id == self.account_id,
                    Dedupe.fingerprint == key,
                )
            )
            if existing is not None:
                if existing.src_channel_id != src_channel_id:
                    return False
                existing.src_msg_id = msg_id
                existing.created_at = now()
                session.add(existing)
                if primary is None:
                    primary = existing.id
                continue
            stmt = insert_ignore(
                self.db.url,
                Dedupe,
                {
                    "account_id": self.account_id,
                    "fingerprint": key,
                    "src_channel_id": src_channel_id,
                    "src_msg_id": msg_id,
                    "created_at": now(),
                },
            ).returning(Dedupe.id)
            inserted = (await session.execute(stmt)).scalar_one_or_none()
            if primary is None:
                if inserted is None:
                    # Lost a race with the same fingerprint: re-read and apply the
                    # same-channel rule instead of assuming a duplicate.
                    winner = await session.scalar(
                        select(Dedupe).where(
                            Dedupe.account_id == self.account_id,
                            Dedupe.fingerprint == key,
                        )
                    )
                    if winner is None or winner.src_channel_id != src_channel_id:
                        return False
                    winner.src_msg_id = msg_id
                    winner.created_at = now()
                    session.add(winner)
                    primary = winner.id
                else:
                    primary = inserted
        return True
