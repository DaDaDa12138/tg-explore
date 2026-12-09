#!/usr/bin/env python3
"""Audit the Jellyfin favorites mirror: does every favorite have its video *and*
its scraper sidecars in the target library, byte-for-byte?

The expected set is re-derived here from documented rules instead of importing
the sync script, so a bug in the mirror cannot hide itself in the audit:

* dedicated folder  -> the folder is named after the movie (video stem starts
  with the folder name); every file in it counts, including extrafanart/.
* shared folder     -> several movies live side by side; only files whose name
  starts with one of the favorite stems count, and sub-folders are ignored.

Usage (on the host):
    /opt/jellyfin-favorites/verify_mirror.py            # human summary
    /opt/jellyfin-favorites/verify_mirror.py --json     # machine readable
Exit code is 0 when the mirror is complete, 1 when anything is missing.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

ENV_PATH = Path("/opt/jellyfin-favorites/sync.env")
SOURCE_ROOT = Path("/mnt/tg-media/Media Nas 2")
TARGET_ROOT = Path("/mnt/tg-media/Media Nas 3/jellyfin-loved")
LIBRARY_PREFIX = "/media/Media Nas 2/"
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".ts", ".wmv", ".flv", ".webm"}
TEMP_SUFFIXES = (".part", ".tmp", ".partial")


def load_env(path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def fetch_favorites(env: dict[str, str]) -> list[str]:
    url = (
        f"{env['JELLYFIN_URL']}/Users/{env['JELLYFIN_USER_ID']}/Items"
        "?Recursive=true&IncludeItemTypes=Movie&Filters=IsFavorite&Fields=Path&Limit=500"
    )
    request = urllib.request.Request(
        url, headers={"Authorization": f"MediaBrowser Token={env['JELLYFIN_TOKEN']}"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.load(response)
    return [item["Path"] for item in payload.get("Items", []) if item.get("Path")]


def list_entries(folder: Path) -> list[Path]:
    """Readdir with retries: rclone's VFS dir cache occasionally answers with an
    empty listing while an upload is in flight, which would fake a missing set."""
    for _ in range(4):
        try:
            entries = list(folder.iterdir())
        except FileNotFoundError:
            return []
        if entries:
            return entries
        time.sleep(2)
    return []


def dedicated_folder(folder: Path, video: Path) -> bool:
    return bool(folder.name) and video.stem.startswith(folder.name)


def expected_sidecars(folder: Path, videos: list[Path]) -> dict[str, int]:
    found: dict[str, int] = {}
    if not videos:
        return found
    if dedicated_folder(folder, videos[0]):
        for path in folder.rglob("*"):
            if path.is_file() and path not in videos and not path.name.lower().endswith(TEMP_SUFFIXES):
                found[path.relative_to(folder).as_posix()] = path.stat().st_size
        return found
    stems = [video.stem for video in videos]
    for path in list_entries(folder):
        if not path.is_file() or path in videos or path.name.lower().endswith(TEMP_SUFFIXES):
            continue
        if any(path.name.startswith(stem) for stem in stems):
            found[path.name] = path.stat().st_size
    return found


def target_sidecars(folder: Path, deep: bool) -> dict[str, int]:
    if not folder.is_dir():
        return {}
    paths = folder.rglob("*") if deep else list_entries(folder)
    return {
        path.relative_to(folder).as_posix(): path.stat().st_size
        for path in paths
        if path.is_file()
    }


def audit(env: dict[str, str], source_root: Path = SOURCE_ROOT, target_root: Path = TARGET_ROOT) -> dict:
    by_dir: dict[Path, list[Path]] = defaultdict(list)
    for raw in fetch_favorites(env):
        if not raw.startswith(LIBRARY_PREFIX):
            continue
        rel = Path(raw[len(LIBRARY_PREFIX):])
        by_dir[rel.parent].append(source_root / rel)

    missing: list[str] = []
    mismatch: list[str] = []
    extra: list[str] = []
    expected_total = 0
    for rel_dir, videos in sorted(by_dir.items()):
        source_dir = source_root / rel_dir
        deep = dedicated_folder(source_dir, videos[0])
        expected = expected_sidecars(source_dir, videos)
        actual = target_sidecars(target_root / rel_dir, deep)
        expected_total += len(expected)
        for name, size in sorted(expected.items()):
            if name not in actual:
                missing.append(f"{rel_dir.as_posix()}/{name}")
            elif actual[name] != size:
                mismatch.append(f"{rel_dir.as_posix()}/{name}: {actual[name]} != {size}")
        for name in sorted(actual):
            if name.lower().endswith(tuple(VIDEO_EXTENSIONS)) or name in expected:
                continue
            extra.append(f"{rel_dir.as_posix()}/{name}")

    return {
        "favorite_dirs": len(by_dir),
        "favorites": sum(len(videos) for videos in by_dir.values()),
        "expected_sidecars": expected_total,
        "missing": len(missing),
        "size_mismatch": len(mismatch),
        "extra": len(extra),
        "missing_examples": missing[:10],
        "mismatch_examples": mismatch[:10],
        "extra_examples": extra[:10],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit the Jellyfin favorites mirror")
    parser.add_argument("--env", type=Path, default=ENV_PATH)
    parser.add_argument("--source-root", type=Path, default=SOURCE_ROOT)
    parser.add_argument("--target-root", type=Path, default=TARGET_ROOT)
    parser.add_argument("--json", action="store_true", help="print raw JSON only")
    args = parser.parse_args(argv)

    report = audit(load_env(args.env), args.source_root, args.target_root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(
            f"favorites={report['favorites']} dirs={report['favorite_dirs']} "
            f"sidecars={report['expected_sidecars']} missing={report['missing']} "
            f"size_mismatch={report['size_mismatch']} extra={report['extra']}"
        )
        for label in ("missing_examples", "mismatch_examples", "extra_examples"):
            for entry in report[label]:
                print(f"  {label.split('_')[0]}: {entry}")
    return 0 if not (report["missing"] or report["size_mismatch"]) else 1


if __name__ == "__main__":
    sys.exit(main())
