"""RSS media objects: one file per sha1, two variants, no foreign keys.

Every byte the feed hands out is stored once under
`<data>/rss/objects/<xx>/<sha1>.<ext>` and referenced by a row in `rss_media`:

* `thumb` — the small copy a reader shows inline. Nothing expires it while its item
  is in the store, which is far longer than the feed window, so an entry that scrolled
  out of the window still shows a picture.
* `orig` — the bytes the channel published, so a subscriber can download the real
  file. This is the part that grows, so it expires.

The table deliberately has no foreign key to `rss_items`: items leave the feed after
their retention window, but `/rss/<token>/thumb/<item>/<n>` must keep answering.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from sqlalchemy import delete, func, select

from app.db.models import RssItem, RssMedia
from app.db.upsert import insert_ignore
from app.utils import now

log = logging.getLogger(__name__)

ORIG = "orig"
THUMB = "thumb"

MIME_BY_EXT = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
EXT_BY_MIME = {value: key for key, value in MIME_BY_EXT.items()}


def extension_for(mime: str | None, name: str | None) -> tuple[str, str]:
    """Extension and content type to store a file under.

    The four picture types are mapped by mime; anything else takes the suffix of its
    own filename. Falling back to "jpg" made a 2.7 KB 7z archive an object called
    <sha1>.jpg whose content type said application/x-7z-compressed, and every capture
    of a document without a picture mime earned a "cannot identify image file".
    """
    known = EXT_BY_MIME.get((mime or "").lower())
    if known:
        return known, MIME_BY_EXT[known]
    suffix = Path(str(name or "")).suffix.lower().lstrip(".")
    if suffix and suffix.isalnum() and len(suffix) <= 6:
        return suffix, (mime or MIME_BY_EXT.get(suffix) or "application/octet-stream")
    return "bin", (mime or "application/octet-stream")

#: A file younger than this is never swept as an orphan: the row that references it
#: may still be inside an uncommitted transaction.
ORPHAN_GRACE = 3600.0


def objects_root(settings: Any) -> Path:
    return Path(settings.data_dir) / "rss" / "objects"


def object_path(settings: Any, sha1: str, ext: str) -> Path:
    return objects_root(settings) / sha1[:2] / f"{sha1}.{ext}"


def write_object(settings: Any, data: bytes, ext: str) -> tuple[str, Path]:
    """Store the bytes under their own digest and return (sha1, path).

    Content addressing is what makes a picture that appears in three albums cost one
    copy, and what lets the same URL be cached forever.
    """
    digest = hashlib.sha1(data).hexdigest()
    path = object_path(settings, digest, ext)
    if path.is_file() and path.stat().st_size == len(data):
        return digest, path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Two captures of the same picture can run at once (a reader asking while the
    # warmer works); a pid-only name would let them write over each other's temp file.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest, path


def make_thumb(data: bytes, *, side: int, quality: int) -> tuple[bytes, str, str, int, int] | None:
    """The small copy of one picture: (bytes, ext, mime, width, height).

    A picture that is already small enough keeps its own bytes — re-encoding a 300px
    JPEG only makes it worse. Everything else is scaled to `side` and stored as
    baseline JPEG, which every reader can decode.
    """
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            width, height = probe.size
            if max(width, height) <= side and fmt in ("JPEG", "MPO"):
                return data, "jpg", "image/jpeg", width, height
            image = ImageOps.exif_transpose(probe)
            image.load()
    except Exception as exc:  # a broken picture must not kill the feed
        log.warning("rss media: could not decode a %s byte picture: %s", len(data), exc)
        return None
    if image.mode in ("RGBA", "LA", "P"):
        flat = Image.new("RGB", image.size, (255, 255, 255))
        rgba = image.convert("RGBA")
        flat.paste(rgba, mask=rgba.split()[-1])
        image = flat
    elif image.mode != "RGB":
        image = image.convert("RGB")
    image.thumbnail((side, side), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buffer.getvalue(), "jpg", "image/jpeg", image.width, image.height


async def slot(session, feed_id: int, item_id: int, idx: int, variant: str) -> RssMedia | None:
    return await session.scalar(
        select(RssMedia).where(
            RssMedia.feed_id == feed_id,
            RssMedia.item_id == item_id,
            RssMedia.idx == idx,
            RssMedia.variant == variant,
        )
    )


async def by_sha(session, feed_id: int, sha1: str) -> RssMedia | None:
    return await session.scalar(
        select(RssMedia).where(RssMedia.feed_id == feed_id, RssMedia.sha1 == sha1).limit(1)
    )


async def register(
    session,
    *,
    url: str,
    settings: Any,
    feed_id: int,
    item_id: int,
    channel_id: int,
    msg_id: int,
    idx: int,
    variant: str,
    data: bytes,
    ext: str,
    mime: str,
    width: int | None = None,
    height: int | None = None,
    expires_at: datetime | None = None,
) -> RssMedia | None:
    """Write the object and point a slot at it. Idempotent by unique index."""
    if not data:
        return None
    digest, _path = write_object(settings, data, ext)
    existing = await slot(session, feed_id, item_id, idx, variant)
    if existing is not None:
        if existing.sha1 != digest:
            # The same slot with different bytes: the channel replaced the picture.
            # Keep the new one, the old object is swept by prune once unreferenced.
            existing.sha1 = digest
            existing.ext = ext
            existing.mime = mime
            existing.size = len(data)
            existing.width = width
            existing.height = height
            existing.expires_at = expires_at
        return existing
    stmt = (
        insert_ignore(
            url,
            RssMedia,
            {
                "feed_id": feed_id,
                "item_id": item_id,
                "src_channel_id": int(channel_id or 0),
                "src_msg_id": int(msg_id or 0),
                "idx": int(idx),
                "variant": variant,
                "sha1": digest,
                "ext": ext,
                "mime": mime,
                "size": len(data),
                "width": width,
                "height": height,
                "expires_at": expires_at,
            },
        )
        .returning(RssMedia.id)
    )
    created = (await session.execute(stmt)).scalar_one_or_none()
    if created is not None:
        return await session.get(RssMedia, created)
    return await slot(session, feed_id, item_id, idx, variant)


def path_of(settings: Any, row: RssMedia) -> Path:
    return object_path(settings, row.sha1, row.ext)


def read(row: RssMedia, settings: Any) -> bytes | None:
    path = path_of(settings, row)
    try:
        return path.read_bytes()
    except OSError:
        return None


async def usage(session) -> dict[str, Any]:
    """What the object store holds on disk (the numbers the panel shows).

    Counting rows would lie about the disk: one picture referenced by ten entries is
    one file, and the panel is read to answer "how much space is this taking". So the
    rows are folded into objects by (sha1, ext) first; a variant counts as present when
    any row of that object carries it, which is how a thumbnail that happens to be the
    original bytes still shows up on both sides.
    """
    rows = (
        await session.execute(select(RssMedia.sha1, RssMedia.ext, RssMedia.size, RssMedia.variant))
    ).all()
    objects: dict[tuple[str, str], dict[str, Any]] = {}
    for sha1, ext, size, variant in rows:
        entry = objects.setdefault((sha1, ext), {"size": int(size or 0), "variants": set()})
        entry["variants"].add(variant)
    out: dict[str, Any] = {
        "files": len(objects),
        "bytes": sum(entry["size"] for entry in objects.values()),
        "thumbs": 0,
        "originals": 0,
        "original_bytes": 0,
    }
    for entry in objects.values():
        if THUMB in entry["variants"]:
            out["thumbs"] += 1
        if ORIG in entry["variants"]:
            out["originals"] += 1
            out["original_bytes"] += entry["size"]
    return out


async def _drop(session, rows: list[RssMedia]) -> list[str]:
    if not rows:
        return []
    digests = [row.sha1 for row in rows]
    await session.execute(delete(RssMedia).where(RssMedia.id.in_([row.id for row in rows])))
    return digests


async def _sweep(session, settings: Any, digests: list[str]) -> tuple[int, int]:
    """Unlink objects nothing points at any more."""
    removed = freed = 0
    cutoff = time.time() - ORPHAN_GRACE
    for digest in set(digests):
        left = await session.scalar(select(func.count()).select_from(RssMedia).where(RssMedia.sha1 == digest))
        if left:
            continue
        folder = objects_root(settings) / digest[:2]
        for path in folder.glob(f"{digest}.*"):
            try:
                stat = path.stat()
            except OSError as exc:  # pragma: no cover - a locked file is retried next round
                log.debug("rss media: could not stat %s: %s", path, exc)
                continue
            if stat.st_mtime > cutoff:
                # A capture may have written this object and not committed its row
                # yet. Counting rows cannot see it; the mtime can. sweep_orphans
                # already had this guard, _sweep did not.
                continue
            try:
                freed += stat.st_size
                path.unlink()
                removed += 1
            except OSError as exc:  # pragma: no cover
                log.debug("rss media: could not remove %s: %s", path, exc)
    return removed, freed


async def prune(session, settings: Any, *, at: datetime | None = None) -> dict[str, int]:
    """Drop expired originals, then the oldest ones until the store fits its budget.

    Two explicit rules, in this order: age (the operator's 15 days) and total size.
    Thumbs are never dropped here — they are what keeps an old entry readable.
    """
    at = at or now()
    stats = {"expired": 0, "capped": 0, "files": 0, "bytes": 0}
    expired = list(
        (
            await session.scalars(
                select(RssMedia).where(
                    RssMedia.variant == ORIG, RssMedia.expires_at.is_not(None), RssMedia.expires_at <= at
                )
            )
        ).all()
    )
    stats["expired"] = len(expired)
    digests = await _drop(session, expired)

    budget = int(getattr(settings, "rss_original_max_bytes", 0) or 0)
    if budget > 0:
        total = int(
            await session.scalar(
                select(func.coalesce(func.sum(RssMedia.size), 0)).where(RssMedia.variant == ORIG)
            )
            or 0
        )
        if total > budget:
            doomed: list[RssMedia] = []
            for row in (await session.scalars(select(RssMedia).where(RssMedia.variant == ORIG).order_by(RssMedia.id))).all():
                if total <= budget:
                    break
                doomed.append(row)
                total -= int(row.size or 0)
            stats["capped"] = len(doomed)
            digests.extend(await _drop(session, doomed))

    removed, freed = await _sweep(session, settings, digests)
    stats["files"], stats["bytes"] = removed, freed
    if stats["expired"] or stats["capped"] or removed:
        log.info(
            "rss media: pruned %s expired and %s over-budget original(s), %s file(s), %s bytes freed",
            stats["expired"],
            stats["capped"],
            removed,
            freed,
        )
    return stats


async def drop_orphan_rows(session) -> int:
    """Delete media rows whose item is gone.

    A row outlives the window on purpose, but not the item: once retention drops the
    item, `/rss/<token>/thumb/<item>/<n>` can no longer resolve it either, so the row
    and its file are dead weight that would otherwise grow for ever.
    """
    alive = (
        select(RssItem.id)
        .where(RssItem.id == RssMedia.item_id, RssItem.feed_id == RssMedia.feed_id)
        .exists()
    )
    result = await session.execute(delete(RssMedia).where(~alive))
    removed = int(result.rowcount or 0)
    if removed:
        log.info("rss: dropped %s media row(s) whose item is gone", removed)
    return removed


async def sweep_orphans(session, settings: Any) -> dict[str, int]:
    """Delete objects on disk that no row references (a crash between write and commit)."""
    root = objects_root(settings)
    if not root.is_dir():
        return {"files": 0, "bytes": 0}
    cutoff = time.time() - ORPHAN_GRACE
    removed = freed = 0
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file():
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            digest = path.name.split(".")[0]
            if len(digest) != 40:
                continue
            left = await session.scalar(select(func.count()).select_from(RssMedia).where(RssMedia.sha1 == digest))
            if left:
                continue
            try:
                freed += path.stat().st_size
                path.unlink()
                removed += 1
            except OSError:  # pragma: no cover - retried next round
                continue
    if removed:
        log.info("rss media: swept %s orphaned object(s), %s bytes", removed, freed)
    return {"files": removed, "bytes": freed}


def original_expiry(settings: Any, at: datetime | None = None) -> datetime | None:
    days = int(getattr(settings, "rss_original_days", 0) or 0)
    if days <= 0:
        return None
    return (at or now()) + timedelta(days=days)
