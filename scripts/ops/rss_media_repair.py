#!/usr/bin/env python3
"""Rebuild RSS thumbnail objects that are referenced by a row but missing on disk.

Default is a dry run: it reports what it would rebuild and touches nothing. The
only write mode is ``--apply``. Rebuilding reads the original object that the same
feed item still has, makes the configured small copy, stores it under its own
sha1 and repoints that one row. Rows whose original is gone are reported, never
invented: an upscaled thumbnail is not the picture the channel published.

The tool is idempotent and resumable: a rebuilt row points at an existing object,
so a second run counts it as present, and ``--checkpoint`` records the last id.

Usage:
    python3 scripts/ops/rss_media_repair.py --db data/tgcopy.db --objects data/rss/objects
    python3 scripts/ops/rss_media_repair.py ... --apply --checkpoint /tmp/rss-repair.json
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

THUMB = "thumb"
ORIG = "orig"


def object_path(root: Path, sha1: str, ext: str) -> Path:
    return root / sha1[:2] / f"{sha1}.{ext}"


def write_object(root: Path, data: bytes, ext: str) -> tuple[str, Path]:
    digest = hashlib.sha1(data).hexdigest()
    path = object_path(root, digest, ext)
    if path.is_file() and path.stat().st_size == len(data):
        return digest, path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest, path


def make_thumb(data: bytes, *, side: int, quality: int) -> tuple[bytes, str, str, int, int] | None:
    """Same contract as app.rss.assets.make_thumb (kept standalone for ops use)."""
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            width, height = probe.size
            if max(width, height) <= side and fmt in ("JPEG", "MPO"):
                return data, "jpg", "image/jpeg", width, height
            image = ImageOps.exif_transpose(probe)
            image.load()
    except Exception:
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


def _checkpoint_load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _checkpoint_save(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _orig_for(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, sha1, ext, size FROM rss_media"
        " WHERE feed_id=? AND item_id=? AND idx=? AND variant=? AND sha1<>?"
        " LIMIT 1",
        (row["feed_id"], row["item_id"], row["idx"], ORIG, row["sha1"]),
    ).fetchone()


def repair(
    db_path: Path,
    objects: Path,
    *,
    apply: bool = False,
    side: int = 480,
    quality: int = 82,
    batch: int = 500,
    limit: int | None = None,
    min_free_bytes: int = 0,
    checkpoint: Path | None = None,
    start_id: int = 0,
) -> dict[str, int]:
    """Walk rss_media rows and repair missing thumbs. Returns counters."""
    stats = {
        "checked": 0,
        "present": 0,
        "missing": 0,
        "rebuilt": 0,
        "would_rebuild": 0,
        "unrecoverable": 0,
        "failed": 0,
    }
    last_id = start_id
    if checkpoint is not None:
        saved = _checkpoint_load(checkpoint)
        last_id = max(last_id, int(saved.get("last_id") or 0))
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rss_media'"
        ).fetchone() is None:
            raise SystemExit(f"{db_path}: no rss_media table")
        while True:
            if min_free_bytes:
                free = shutil.disk_usage(objects if objects.exists() else objects.parent).free
                if free < min_free_bytes:
                    raise SystemExit(
                        f"free space {free} is below the {min_free_bytes} byte floor; stopping"
                    )
            take = batch if limit is None else min(batch, max(0, limit - stats["checked"]))
            if take <= 0:
                break
            rows = conn.execute(
                "SELECT id, feed_id, item_id, idx, variant, sha1, ext, size"
                " FROM rss_media WHERE id>? ORDER BY id LIMIT ?",
                (last_id, take),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                stats["checked"] += 1
                last_id = int(row["id"])
                path = object_path(objects, row["sha1"], row["ext"])
                try:
                    present = path.is_file() and path.stat().st_size == int(row["size"] or 0)
                except OSError:
                    present = False
                if present:
                    stats["present"] += 1
                    continue
                stats["missing"] += 1
                if row["variant"] != THUMB:
                    stats["unrecoverable"] += 1
                    continue
                orig = _orig_for(conn, row)
                if orig is None:
                    stats["unrecoverable"] += 1
                    continue
                orig_path = object_path(objects, orig["sha1"], orig["ext"])
                try:
                    data = orig_path.read_bytes()
                except OSError:
                    stats["unrecoverable"] += 1
                    continue
                made = make_thumb(data, side=side, quality=quality)
                if made is None:
                    stats["failed"] += 1
                    continue
                thumb, ext, mime, width, height = made
                if not apply:
                    stats["would_rebuild"] += 1
                    continue
                digest, _ = write_object(objects, thumb, ext)
                conn.execute(
                    "UPDATE rss_media SET sha1=?, ext=?, mime=?, size=?, width=?, height=?"
                    " WHERE id=?",
                    (digest, ext, mime, len(thumb), width, height, row["id"]),
                )
                stats["rebuilt"] += 1
            if apply:
                conn.commit()
            if checkpoint is not None:
                _checkpoint_save(
                    checkpoint,
                    {"last_id": last_id, "at": int(time.time()), **stats},
                )
            if len(rows) < take:
                break
    finally:
        conn.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="path to tgcopy.db")
    parser.add_argument("--objects", required=True, type=Path, help="rss/objects directory")
    parser.add_argument("--apply", action="store_true", help="write repairs (default: dry run)")
    parser.add_argument("--side", type=int, default=480)
    parser.add_argument("--quality", type=int, default=82)
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--min-free-gb", type=float, default=1.0)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--start-id", type=int, default=0)
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print(f"{args.db}: not a file", file=sys.stderr)
        return 2
    stats = repair(
        args.db,
        args.objects,
        apply=args.apply,
        side=args.side,
        quality=args.quality,
        batch=max(1, args.batch),
        limit=args.limit,
        min_free_bytes=int(args.min_free_gb * 1024**3),
        checkpoint=args.checkpoint,
        start_id=args.start_id,
    )
    print(json.dumps({"apply": args.apply, **stats}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
