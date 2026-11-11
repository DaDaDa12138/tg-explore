"""Disk accounting: what this project keeps, and what the host has left."""
from __future__ import annotations

import os
from pathlib import Path

from app.obs import disk


def _write(path: Path, size: int, *, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_the_walk_buckets_files_by_their_top_level_name(tmp_path):
    _write(tmp_path / "tgcopy.db", 100)
    _write(tmp_path / "tgcopy.db-wal", 50)
    _write(tmp_path / "tgcopy.db-shm", 25)
    _write(tmp_path / "thumbs" / "1" / "2" / "3.jpg", 10)
    _write(tmp_path / "thumbs" / "1" / "4.jpg", 5)
    _write(tmp_path / "media" / "2" / "clip.mp4", 1000)
    _write(tmp_path / "rss" / "objects" / "ab" / "abcdef.jpg", 40)
    _write(tmp_path / "logs" / "app.log", 7)
    _write(tmp_path / "secret.key", 3)

    tree = disk._walk(tmp_path)

    assert tree["by"]["database"] == {"bytes": 175, "files": 3}, "the WAL and shared memory belong to the database"
    assert tree["by"]["thumbs"] == {"bytes": 15, "files": 2}
    assert tree["by"]["media"] == {"bytes": 1000, "files": 1}
    assert tree["by"]["rss"] == {"bytes": 40, "files": 1}, "the feed store is not the thumbnail cache"
    assert tree["by"]["logs"] == {"bytes": 7, "files": 1}, "the rotating log is not lumped in with the key file"
    assert tree["by"]["other"] == {"bytes": 3, "files": 1}
    assert (tree["bytes"], tree["files"]) == (1240, 9)
    assert tree["partial"] is False
    assert tree["errors"] == 0


def test_the_oldest_thumbnail_is_reported(tmp_path):
    _write(tmp_path / "thumbs" / "a.jpg", 1, mtime=1_600_000_000)
    _write(tmp_path / "thumbs" / "b.jpg", 1, mtime=1_700_000_000)

    tree = disk._walk(tmp_path)

    assert tree["oldest_thumbs"] == 1_600_000_000


def test_a_walk_that_hits_the_cap_says_it_is_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(disk, "MAX_FILES", 2)
    for index in range(5):
        _write(tmp_path / "media" / (str(index) + ".bin"), 4)

    tree = disk._walk(tmp_path)

    assert tree["partial"] is True, "a truncated walk must not look complete"
    assert tree["files"] == 2


def test_a_missing_directory_is_empty_not_an_error(tmp_path):
    tree = disk._walk(tmp_path / "nope")

    assert (tree["bytes"], tree["files"], tree["errors"]) == (0, 0, 0)


def test_the_volume_reports_a_share_and_a_tone(tmp_path):
    space = disk.volume(tmp_path)

    assert space["total"] > 0
    assert 0 <= space["percent"] <= 1
    assert space["tone"] in {"ok", "warn", "danger"}
    assert space["used"] + space["free"] <= space["total"] + 1, "reserved blocks are neither used nor free"


async def test_usage_is_cached_between_polls(settings, monkeypatch):
    (settings.data_dir / "tgcopy.db").write_bytes(b"x" * 10)
    calls: list[Path] = []
    original = disk._walk

    def counting(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(disk, "_walk", counting)

    first = await disk.usage(settings)
    second = await disk.usage(settings)
    assert second is first, "the traffic page and Prometheus share one walk"
    assert len(calls) == 1

    refreshed = await disk.usage(settings, refresh=True)
    assert len(calls) == 2
    assert refreshed["project"]["bytes"] == 10
    assert refreshed["retention"]["thumbs_days"] == settings.thumb_retention_days
    assert refreshed["thresholds"] == {"warn": disk.WARN_RATIO, "danger": disk.DANGER_RATIO}
    assert [item["key"] for item in refreshed["project"]["categories"]] == ["database", "backups", "thumbs", "media", "rss", "logs", "other"]
