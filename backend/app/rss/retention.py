"""Scheduled upkeep of the RSS store.

Three separate questions, answered in this order so nothing is deleted while it is
still reachable:

1. items past rss_item_retention_days are dropped (the window is a view, this is
   the real deletion);
2. media rows whose item just went away are dropped - their URLs cannot resolve any
   more, so keeping the file would only fill the disk;
3. originals past rss_original_days, or over the original budget, are dropped - the
   small copy stays, so an entry keeps its picture;
4. files no row points at any more are unlinked.
"""
from __future__ import annotations

import logging
from typing import Any

from app.rss import assets
from app.rss import store as rss_store

log = logging.getLogger(__name__)


async def prune_once(db: Any, settings: Any) -> dict[str, int]:
    """One upkeep round. Returns what it removed, for the maintenance panel."""
    stats = {"items": 0, "orphans": 0, "expired": 0, "capped": 0, "files": 0, "bytes": 0}
    if not getattr(settings, "rss_enabled", True):
        return stats
    async with db.write() as session:
        stats["items"] = await rss_store.prune_items(session, int(settings.rss_item_retention_days))
        stats["orphans"] = await assets.drop_orphan_rows(session)
        media = await assets.prune(session, settings)
        swept = await assets.sweep_orphans(session, settings)
    stats["expired"] = int(media.get("expired", 0))
    stats["capped"] = int(media.get("capped", 0))
    stats["files"] = int(media.get("files", 0)) + int(swept.get("files", 0))
    stats["bytes"] = int(media.get("bytes", 0)) + int(swept.get("bytes", 0))
    return stats
