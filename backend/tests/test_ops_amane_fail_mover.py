from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("AMANE_TOKEN", "test-token")
SPEC = importlib.util.spec_from_file_location(
    "amane_fail_mover", ROOT / "scripts" / "ops" / "amane_fail_mover.py"
)
assert SPEC and SPEC.loader
fail_mover = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fail_mover)


def test_media_age_prefers_amane_registration_over_old_mtime(tmp_path: Path) -> None:
    src = tmp_path / "video.mp4"
    src.write_bytes(b"v")
    os.utime(src, (1_000_000, 1_000_000))
    media = {"created_at": datetime.now(timezone.utc).isoformat()}

    assert fail_mover.media_age(media, src) < 60


def test_media_age_falls_back_to_mtime_without_media_timestamps(
    tmp_path: Path,
) -> None:
    src = tmp_path / "video.mp4"
    src.write_bytes(b"v")
    os.utime(src, (1_000_000, 1_000_000))

    assert fail_mover.media_age({}, src) > 1_000


def test_arrival_age_uses_fresh_parent_directory(tmp_path: Path) -> None:
    folder = tmp_path / "ready-entry"
    folder.mkdir()
    src = folder / "old-download.mp4"
    src.write_bytes(b"v")
    os.utime(src, (1_000_000, 1_000_000))

    assert fail_mover.arrival_age(src) < 60
