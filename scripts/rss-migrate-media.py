#!/usr/bin/env python
"""Move the old thumbnail cache into the RSS object store.

Before this change every preview lived in data/thumbs/<account>/<channel>/<msg>.jpg and
was pruned after thumb_retention_days, which is why old feed entries lost their
pictures. The new store is content addressed and permanent, so the files that still
exist are worth keeping.

The script is safe to run twice: objects are written by digest and slots are unique, so
a second run finds everything already registered and does nothing.

    docker exec -i tg-copy python scripts/rss-migrate-media.py --dry-run
    docker exec -i tg-copy python scripts/rss-migrate-media.py

Rollback: the new rows live in rss_media and the files in data/rss/objects; deleting
both returns the instance to its previous state, and the old cache is left untouched
because this script only reads it.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db.models import RssItem  # noqa: E402
from app.db.session import Database  # noqa: E402
from app.rss import assets  # noqa: E402

log = logging.getLogger("rss-migrate")


def parse_path(path: Path, root: Path) -> tuple[int, int, int] | None:
    """data/thumbs/<account>/<channel>/<msg>.jpg -> (account, channel, msg)."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    if len(rel.parts) != 3:
        return None
    try:
        return int(rel.parts[0]), int(rel.parts[1]), int(path.stem)
    except ValueError:
        return None


def dimensions(data: bytes) -> tuple[int | None, int | None]:
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as image:
            return int(image.width), int(image.height)
    except Exception:
        return None, None


async def migrate(db: Database, settings, *, dry_run: bool) -> dict[str, int]:
    root = Path(settings.data_dir) / "thumbs"
    stats = {"scanned": 0, "matched": 0, "thumbs": 0, "originals": 0, "skipped": 0, "bytes": 0}
    if not root.is_dir():
        log.info("no thumbnail cache at %s, nothing to migrate", root)
        return stats
    files = sorted(path for path in root.rglob("*.jpg") if path.is_file())
    log.info("found %s cached thumbnail(s) under %s", len(files), root)
    for path in files:
        stats["scanned"] += 1
        parsed = parse_path(path, root)
        if parsed is None:
            stats["skipped"] += 1
            continue
        _account_id, channel_id, msg_id = parsed
        data = path.read_bytes()
        async with db.read() as session:
            items = list(
                (
                    await session.scalars(
                        select(RssItem).where(
                            RssItem.src_channel_id == channel_id, RssItem.src_msg_id == msg_id
                        )
                    )
                ).all()
            )
        if not items:
            # The post scrolled out of every feed before this change: its bytes are
            # still useful to nobody, because no item can point at them.
            stats["skipped"] += 1
            continue
        stats["matched"] += 1
        width, height = dimensions(data)
        if dry_run:
            continue
        async with db.write() as session:
            for item in items:
                for index, entry in enumerate(item.media_json or []):
                    if int(entry.get("msg") or item.src_msg_id) != msg_id:
                        continue
                    common = dict(
                        url=db.url,
                        settings=settings,
                        feed_id=item.feed_id,
                        item_id=item.id,
                        channel_id=channel_id,
                        msg_id=msg_id,
                        idx=index,
                        data=data,
                        ext="jpg",
                        mime="image/jpeg",
                        width=width,
                        height=height,
                    )
                    if await assets.register(session, variant=assets.THUMB, **common) is not None:
                        stats["thumbs"] += 1
                    # A file that is exactly the size the post recorded is not a
                    # preview but the picture itself, so it may serve /media too.
                    if int(entry.get("size") or 0) == len(data):
                        expiry = assets.original_expiry(settings)
                        made = await assets.register(
                            session, variant=assets.ORIG, expires_at=expiry, **common
                        )
                        if made is not None:
                            stats["originals"] += 1
        stats["bytes"] += len(data)
    return stats


async def main() -> int:
    parser = argparse.ArgumentParser(description="migrate cached thumbnails into the RSS store")
    parser.add_argument("--dry-run", action="store_true", help="count what would move, write nothing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = get_settings()
    db = Database(settings.db_url)
    await db.migrate()
    try:
        stats = await migrate(db, settings, dry_run=args.dry_run)
    finally:
        await db.close()
    prefix = "would move" if args.dry_run else "moved"
    log.info(
        "%s: %s scanned, %s matched, %s thumb(s), %s original(s), %s skipped, %s bytes",
        prefix,
        stats["scanned"],
        stats["matched"],
        stats["thumbs"],
        stats["originals"],
        stats["skipped"],
        stats["bytes"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
