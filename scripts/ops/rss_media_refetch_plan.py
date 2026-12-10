#!/usr/bin/env python3
"""Build a dry-run plan to re-fetch missing RSS thumbnails from Telegram.

This tool never talks to Telegram. It reads the SQLite index, finds `thumb`
rows whose object file is gone, groups them by source message and emits a
rate-limited, resumable plan. Turning the plan into downloads requires an
explicit operator decision (AUD-015): the November objects have no local
original left, so only the source channel can supply the bytes again.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="/opt/tg-copy/data/tgcopy.db")
    p.add_argument("--objects", default="/opt/tg-copy/data/rss/objects")
    p.add_argument("--out", default="rss-refetch-plan.json")
    p.add_argument("--limit", type=int, default=0, help="max missing rows to plan (0 = all)")
    p.add_argument("--start-id", type=int, default=0, help="resume after this rss_media id")
    p.add_argument("--batch", type=int, default=50, help="messages per fetch batch")
    p.add_argument("--rate", type=float, default=20.0, help="messages per minute")
    p.add_argument("--min-free-gb", type=float, default=1.0)
    p.add_argument("--apply", action="store_true", help="reserved; not enabled in this iteration")
    p.add_argument("--checkpoint", default="", help="write/continue a checkpoint JSON")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.apply:
        print(
            "refusing --apply: Telegram re-fetch needs explicit authorization and a "
            "separate rate-limited worker; this iteration only produces a plan",
            file=sys.stderr,
        )
        return 3
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 2
    objects = Path(args.objects)
    # Accept both the object root and its parent (`data/rss`). The wrong
    # parent silently makes every indexed object look missing.
    if objects.name != "objects" and (objects / "objects").is_dir():
        objects = objects / "objects"
    if not objects.is_dir():
        print(f"object directory not found: {objects}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    sql = (
        "SELECT id, feed_id, item_id, src_channel_id, src_msg_id, idx, sha1, ext, size "
        "FROM rss_media WHERE variant='thumb' AND id > ? ORDER BY id"
    )
    rows = conn.execute(sql, (int(args.start_id),)).fetchall()
    missing = []
    for row in rows:
        sha1 = str(row["sha1"])
        name = f"{sha1}.{row['ext'] or 'jpg'}"
        path = objects / sha1[:2] / name
        if not path.is_file():
            missing.append(dict(row))
            if args.limit and len(missing) >= args.limit:
                break

    # One Telegram message can expose several indexed thumbs; one object can
    # also be referenced by more than one row. Download each object once, but
    # keep every row slot so the apply worker can repoint all of them.
    groups: dict[tuple[int, int], dict[str, dict]] = {}
    for row in missing:
        key = (int(row["src_channel_id"]), int(row["src_msg_id"]))
        objects_for_message = groups.setdefault(key, {})
        digest = str(row["sha1"])
        slot = objects_for_message.setdefault(
            digest,
            {"sha1": digest, "ext": row["ext"] or "jpg", "size": int(row["size"] or 0), "slots": []},
        )
        slot["slots"].append(
            {
                "rss_media_id": int(row["id"]),
                "feed_id": int(row["feed_id"]),
                "item_id": int(row["item_id"]),
                "idx": int(row["idx"]),
                "sha1": digest,
                "ext": row["ext"] or "jpg",
                "size": int(row["size"] or 0),
            }
        )
    messages = [
        {
            "channel_id": channel,
            "message_id": message,
            "objects": list(items.values()),
        }
        for (channel, message), items in sorted(groups.items())
    ]
    batches = [
        messages[start : start + max(1, args.batch)]
        for start in range(0, len(messages), max(1, args.batch))
    ]
    interval = 60.0 / max(0.1, args.rate)
    plan = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "dry_run": True,
        "requires_authorization": True,
        "db": str(db_path),
        "objects": str(objects),
        "missing_rows": len(missing),
        "distinct_messages": len(messages),
        "distinct_objects": len({row["sha1"] for row in missing}),
        "batches": len(batches),
        "rate_per_minute": args.rate,
        "estimated_seconds": round(len(messages) * interval, 1),
        "min_free_gb": args.min_free_gb,
        "free_gb": round(shutil.disk_usage(objects).free / 1_000_000_000, 2),
        "checkpoint": args.checkpoint or None,
        "messages": messages,
    }
    Path(args.out).write_text(json.dumps(plan, ensure_ascii=False, indent=2))
    if args.checkpoint:
        Path(args.checkpoint).write_text(
            json.dumps({"last_rss_media_id": missing[-1]["id"] if missing else args.start_id})
        )
    print(
        f"planned {len(missing)} missing thumb(s) in {len(messages)} message(s), "
        f"{plan['distinct_objects']} object(s), {len(batches)} batch(es), "
        f"~{plan['estimated_seconds']}s at {args.rate}/min -> {args.out}"
    )
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
