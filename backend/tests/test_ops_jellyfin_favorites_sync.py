from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "jellyfin_favorites_sync.py"
SPEC = importlib.util.spec_from_file_location("jellyfin_favorites_sync", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


def make_config(**overrides):
    values = {
        "source_library_dir": "Media Nas 2",
        "target_prefix": "jellyfin-loved",
        "flatten": False,
        "order": "size_asc",
        "integrity_check": "mp4",
        "reserve_bytes": 12 * 1024**3,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def favorite(item_id: str, path: str, size: int, created: str = "") -> object:
    return sync.Favorite(item_id=item_id, name=item_id, path=path, size=size, date_created=created)


def test_target_rel_preserves_layout() -> None:
    assert sync.target_rel("/media/Media Nas 2/Movies/2022/a.mp4", "Media Nas 2") == "Movies/2022/a.mp4"


def test_target_rel_rejects_other_library_and_escape() -> None:
    assert sync.target_rel("/media/Media Nas 3/Movies/a.mp4", "Media Nas 2") is None
    assert sync.target_rel("/media/Media Nas 2/../x", "Media Nas 2") is None
    assert sync.target_rel("/media/Media Nas 2/", "Media Nas 2") is None


def test_target_rel_flatten() -> None:
    assert sync.target_rel("/media/Media Nas 2/Movies/a.mp4", "Media Nas 2", flatten=True) == "a.mp4"


def test_resume_offset() -> None:
    assert sync.resume_offset(100, 0) == 0
    assert sync.resume_offset(100, 40) == 40
    assert sync.resume_offset(100, 100) == 100
    assert sync.resume_offset(100, 101) == 0
    assert sync.resume_offset(100, -1) == 0


def test_needed_bytes_and_disk_guard() -> None:
    assert sync.needed_bytes(100, 0) == 100
    assert sync.needed_bytes(100, 40) == 60
    assert sync.needed_bytes(100, 100) == 0
    assert sync.needed_bytes(100, 200) == 0
    assert sync.disk_ok(100, 50, 50) is True
    assert sync.disk_ok(99, 50, 50) is False


def test_temp_names() -> None:
    for name in ("a.mp4.part", "a.mp4.!qb", "a.mp4.tmp", "a.mp4.crdownload", "a.mp4.upload"):
        assert sync.is_temp_name(name) is True
    assert sync.is_temp_name("a.mp4") is False


def test_content_range_start() -> None:
    assert sync.content_range_start("bytes 0-0/4341112196") == 0
    assert sync.content_range_start("bytes 123-456/789") == 123
    assert sync.content_range_start("garbage") is None


def test_parse_dt_treats_naive_as_utc() -> None:
    parsed = sync.parse_dt("2026-11-21 14:00:00.000000")
    assert parsed is not None
    assert parsed.tzinfo == timezone.utc
    assert parsed.hour == 14
    assert sync.parse_dt(None) is None


def test_done_same_size_is_skipped() -> None:
    cfg = make_config()
    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    row = sync.TargetRow("jellyfin-loved/Movies/a.mp4", "done", size=100)
    candidate, manual = sync.select_candidate([fav], {row.rel_path: row}, cfg, datetime.now(timezone.utc))
    assert candidate is None
    assert manual == []


def test_done_size_mismatch_needs_manual() -> None:
    cfg = make_config()
    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    row = sync.TargetRow("jellyfin-loved/Movies/a.mp4", "done", size=99)
    candidate, manual = sync.select_candidate([fav], {row.rel_path: row}, cfg, datetime.now(timezone.utc))
    assert candidate is None
    assert manual == ["jellyfin-loved/Movies/a.mp4"]


def test_active_row_is_skipped() -> None:
    cfg = make_config()
    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    row = sync.TargetRow("jellyfin-loved/Movies/a.mp4", "uploading", size=100)
    candidate, manual = sync.select_candidate([fav], {row.rel_path: row}, cfg, datetime.now(timezone.utc))
    assert candidate is None
    assert manual == []


def test_failed_row_waits_for_next_attempt_then_retries() -> None:
    cfg = make_config()
    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    now = datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc)
    future = sync.TargetRow(
        "jellyfin-loved/Movies/a.mp4",
        "failed",
        size=100,
        next_attempt_at="2026-11-21 15:00:00.000000",
    )
    candidate, _ = sync.select_candidate([fav], {future.rel_path: future}, cfg, now)
    assert candidate is None
    past = sync.TargetRow(
        "jellyfin-loved/Movies/a.mp4",
        "failed",
        size=100,
        next_attempt_at="2026-11-21 13:00:00.000000",
    )
    candidate, _ = sync.select_candidate([fav], {past.rel_path: past}, cfg, now)
    assert candidate is not None
    assert candidate[1] == "Movies/a.mp4"


def test_size_asc_order() -> None:
    cfg = make_config(order="size_asc")
    big = favorite("1", "/media/Media Nas 2/Movies/big.mp4", 200)
    small = favorite("2", "/media/Media Nas 2/Movies/small.mp4", 100)
    candidate, _ = sync.select_candidate([big, small], {}, cfg, datetime.now(timezone.utc))
    assert candidate is not None
    assert candidate[0].item_id == "2"


def test_flatten_uses_basename() -> None:
    cfg = make_config(flatten=True)
    fav = favorite("1", "/media/Media Nas 2/Movies/2022/a.mp4", 100)
    candidate, _ = sync.select_candidate([fav], {}, cfg, datetime.now(timezone.utc))
    assert candidate is not None
    assert candidate[1] == "a.mp4"


def test_write_status_keeps_previous_counters(tmp_path: Path) -> None:
    cfg = make_config(status_path=tmp_path / "status.json")
    sync.write_status(cfg, favorites=7, done=6, last_error="")
    sync.write_status(cfg, last_error="boom")

    payload = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert payload["favorites"] == 7
    assert payload["done"] == 6
    assert payload["last_error"] == "boom"
    assert payload["pid"] > 0
    # The reserve is restated from the live config, never inherited from the
    # previous process, so a raised RESERVE_BYTES shows up immediately.
    assert payload["reserve_bytes"] == cfg.reserve_bytes


def test_load_config_rejects_tiny_error_retry(monkeypatch) -> None:
    monkeypatch.setenv("JELLYFIN_USER_ID", "user")
    monkeypatch.setenv("JELLYFIN_TOKEN", "token")
    monkeypatch.setenv("ERROR_RETRY_SECONDS", "1")

    try:
        sync.load_config()
    except sync.SyncError as exc:
        assert "ERROR_RETRY_SECONDS" in str(exc)
    else:  # pragma: no cover - the guard must fire
        raise AssertionError("load_config accepted ERROR_RETRY_SECONDS=1")


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def test_mp4_integrity_accepts_faststart(tmp_path: Path) -> None:
    path = tmp_path / "ok.mp4"
    path.write_bytes(box(b"ftyp", b"isom") + box(b"moov", b"\x00" * 16) + box(b"mdat", b"\x00" * 32))
    assert sync.mp4_integrity_problem(path) is None


def test_mp4_integrity_flags_mdat_past_eof(tmp_path: Path) -> None:
    path = tmp_path / "truncated.mp4"
    header = (1).to_bytes(4, "big") + b"mdat" + (10_000_000).to_bytes(8, "big")
    path.write_bytes(box(b"ftyp", b"isom") + header + b"\x00" * 100)
    problem = sync.mp4_integrity_problem(path)
    assert problem is not None
    assert "mdat" in problem
    assert "past EOF" in problem


def test_mp4_integrity_flags_missing_moov(tmp_path: Path) -> None:
    path = tmp_path / "nomov.mp4"
    path.write_bytes(box(b"ftyp", b"isom") + box(b"mdat", b"\x00" * 64))
    problem = sync.mp4_integrity_problem(path)
    assert problem is not None
    assert "moov" in problem


def test_integrity_problem_honours_mode_and_extension(tmp_path: Path) -> None:
    path = tmp_path / "broken.mp4"
    path.write_bytes(box(b"ftyp", b"isom"))
    assert sync.integrity_problem(make_config(integrity_check="off"), path) is None

    other = tmp_path / "broken.mkv"
    other.write_bytes(b"not an mp4")
    assert sync.integrity_problem(make_config(integrity_check="mp4"), other) is None


def test_quarantine_and_skip_registry(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    staged = inbox / "Movies" / "a.mp4"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(box(b"ftyp", b"isom"))
    cfg = make_config(
        inbox=inbox,
        quarantine=tmp_path / "failed",
        state_dir=tmp_path / "state",
    )
    cfg.state_dir.mkdir()

    target = sync.quarantine_staged(cfg, staged, "Movies/a.mp4")
    assert target == cfg.quarantine / "Movies" / "a.mp4.bad"
    assert target.exists()
    assert not staged.exists()

    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    sync.record_skip(cfg, fav, "Movies/a.mp4", "no moov")
    entries = sync.load_skipped(cfg)
    assert entries["1"]["size"] == 100
    assert entries["1"]["reason"] == "no moov"


def test_select_candidate_skips_quarantined_size(tmp_path: Path) -> None:
    cfg = make_config(order="size_asc")
    fav = favorite("1", "/media/Media Nas 2/Movies/a.mp4", 100)
    skipped = {"1": {"path": "jellyfin-loved/Movies/a.mp4", "size": 100}}
    candidate, manual = sync.select_candidate([fav], {}, cfg, datetime.now(timezone.utc), skipped)
    assert candidate is None
    assert manual == []

    replaced = {"1": {"path": "jellyfin-loved/Movies/a.mp4", "size": 99}}
    candidate, _ = sync.select_candidate([fav], {}, cfg, datetime.now(timezone.utc), replaced)
    assert candidate is not None


def test_load_config_rejects_unknown_integrity_mode(monkeypatch) -> None:
    monkeypatch.setenv("JELLYFIN_USER_ID", "user")
    monkeypatch.setenv("JELLYFIN_TOKEN", "token")
    monkeypatch.setenv("INTEGRITY_CHECK", "paranoid")

    try:
        sync.load_config()
    except sync.SyncError as exc:
        assert "INTEGRITY_CHECK" in str(exc)
    else:  # pragma: no cover - the guard must fire
        raise AssertionError("load_config accepted INTEGRITY_CHECK=paranoid")


def test_write_status_overrides_an_inherited_reserve(tmp_path: Path) -> None:
    cfg = make_config(status_path=tmp_path / "status.json")
    cfg.status_path.write_text(
        json.dumps({"reserve_bytes": 12 * 1024**3, "done": 3}), encoding="utf-8"
    )
    sync.write_status(cfg, favorites=9)

    payload = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    # Counters are inherited, live settings are not: a raised RESERVE_BYTES must
    # not keep advertising the value the previous process wrote.
    assert payload["done"] == 3
    assert payload["favorites"] == 9
    assert payload["reserve_bytes"] == 12 * 1024**3
    cfg2 = make_config(status_path=tmp_path / "status.json", reserve_bytes=16 * 1024**3)
    sync.write_status(cfg2, favorites=9)
    payload = json.loads(cfg2.status_path.read_text(encoding="utf-8"))
    assert payload["reserve_bytes"] == 16 * 1024**3
    assert payload["done"] == 3


def test_mp4_integrity_ignores_trailing_padding(tmp_path: Path) -> None:
    """Aggregator filler after mdat must not read as a truncated box.

    Ten of sixty real 6 GB files were reported as truncated before this: the
    110 filler bytes after mdat parsed as a header declaring ~900 MB.
    """
    path = tmp_path / "padded.mp4"
    padding = b"i" * 90 + b"x363676655841836806979753954128628826933577600707"
    body = box(b"ftyp", b"isom") + box(b"moov", b"\x00" * 16) + box(b"mdat", b"\x00" * 4096)
    path.write_bytes(body + padding)
    assert sync.mp4_integrity_problem(path) is None


def test_mp4_integrity_flags_oversized_trailing_block(tmp_path: Path) -> None:
    path = tmp_path / "junk.mp4"
    body = box(b"ftyp", b"isom") + box(b"moov", b"\x00" * 16) + box(b"mdat", b"\x00" * 4096)
    path.write_bytes(body + b"Z" * (sync.TRAILING_LIMIT + 1))
    problem = sync.mp4_integrity_problem(path)
    assert problem is not None
    assert "trailing data" in problem


def _write(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_sidecar_files_collects_scraper_artifacts(tmp_path: Path) -> None:
    folder = tmp_path / "Movies" / "2022" / "ABC-001"
    _write(folder / "ABC-001.mp4")
    _write(folder / "ABC-001.nfo")
    _write(folder / "poster.jpg")
    _write(folder / "extrafanart" / "1.jpg")
    _write(folder / "junk.txt")
    _write(folder / ".hidden.jpg")
    _write(folder / "empty.nfo", b"")

    found = {path.name for path in sync.sidecar_files(folder, "ABC-001.mp4")}

    assert found == {"ABC-001.nfo", "poster.jpg", "1.jpg"}


def test_sidecar_files_treats_an_unrelated_folder_as_shared(tmp_path: Path) -> None:
    folder = tmp_path / "Movies" / "Misc"
    _write(folder / "ABC-001.mp4")
    _write(folder / "ABC-001.nfo")
    _write(folder / "poster.jpg")
    _write(folder / "extrafanart" / "1.jpg")

    found = {path.name for path in sync.sidecar_files(folder, "ABC-001.mp4")}

    # One video in a folder called "Misc": the folder is not this movie's own,
    # so shared-folder rules apply and the art tree stays behind.
    assert found == {"ABC-001.nfo"}


def test_sidecar_files_ignores_neighbours_in_a_shared_folder(tmp_path: Path) -> None:
    folder = tmp_path / "Movies" / "2026"
    _write(folder / "ABC-001.mp4")
    _write(folder / "ABC-001.nfo")
    _write(folder / "ABC-001-thumb.jpg")
    _write(folder / "DEF-002.mp4")
    _write(folder / "DEF-002.nfo")
    _write(folder / "poster.jpg")
    _write(folder / "extrafanart" / "1.jpg")

    found = {path.name for path in sync.sidecar_files(folder, "ABC-001.mp4")}

    # The folder holds sixteen neighbours on the real host: only the files that
    # carry this movie's name are its own, and the shared art tree stays out.
    assert found == {"ABC-001.nfo", "ABC-001-thumb.jpg"}


def test_missing_sidecars_only_considers_mirrored_videos(tmp_path: Path) -> None:
    root = tmp_path / "Media Nas 2"
    folder = root / "Movies" / "2022" / "ABC-001"
    _write(folder / "ABC-001.mp4")
    _write(folder / "ABC-001.nfo")
    _write(folder / "poster.jpg")
    other = root / "Movies" / "2023" / "DEF-002"
    _write(other / "DEF-002.mp4")
    _write(other / "DEF-002.nfo")
    cfg = make_config(
        inbox=tmp_path / "inbox",
        mirror_sidecars=True,
        sidecar_root=root,
        sidecar_max_files=40,
        sidecar_max_bytes=1000,
    )
    rows = {
        "jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4", status="done"
        ),
        "jellyfin-loved/Movies/2022/ABC-001/ABC-001.nfo": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/ABC-001.nfo", status="done"
        ),
    }
    favorites = [
        favorite("a", "/media/Media Nas 2/Movies/2022/ABC-001/ABC-001.mp4", 10),
        favorite("b", "/media/Media Nas 2/Movies/2023/DEF-002/DEF-002.mp4", 10),
    ]

    pending = sync.missing_sidecars(cfg, rows, favorites)

    # DEF-002 is not mirrored yet (no done video row) and the nfo of ABC-001 is
    # already there; only the artwork is left.
    assert pending == [("Movies/2022/ABC-001/poster.jpg", folder / "poster.jpg")]


def test_run_once_polls_fast_while_the_inbox_drains(tmp_path: Path, monkeypatch) -> None:
    cfg = make_config(inbox=tmp_path / "inbox")
    (cfg.inbox / "Movies").mkdir(parents=True)
    (cfg.inbox / "Movies" / "poster.jpg").write_bytes(b"x")

    monkeypatch.setattr(sync, "load_rows", lambda cfg: {})
    monkeypatch.setattr(sync, "load_watch_source", lambda cfg: None)
    monkeypatch.setattr(sync, "fetch_favorites", lambda cfg: [])
    monkeypatch.setattr(sync, "load_skipped", lambda cfg: {})
    monkeypatch.setattr(sync, "cleanup_stale_parts", lambda cfg: None)
    monkeypatch.setattr(sync, "cleanup_stuck_done", lambda cfg, rows: None)
    monkeypatch.setattr(sync, "cleanup_stuck_failed", lambda cfg, rows: None)
    monkeypatch.setattr(sync, "partial_paths", lambda cfg: [])
    monkeypatch.setattr(sync, "write_status", lambda cfg, **fields: None)

    # True means "poll again in POLL_ACTIVE_SECONDS": the batch is still being
    # uploaded, and a backlog of 700 sidecars must not wait five minutes a batch.
    assert sync.run_once(cfg) is True


def test_note_inbox_logs_once_per_size_change(monkeypatch) -> None:
    lines: list[str] = []
    monkeypatch.setattr(sync.LOG, "info", lambda fmt, *args: lines.append(fmt % args))

    sync.note_inbox(3, "a.jpg")
    sync.note_inbox(3, "a.jpg")
    sync.note_inbox(2, "b.jpg")

    assert len(lines) == 2


def test_target_stats_counts_videos_and_sidecars_separately() -> None:
    cfg = make_config()
    rows = {
        "jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4", status="done"
        ),
        "jellyfin-loved/Movies/2022/ABC-001/ABC-001.nfo": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/ABC-001.nfo", status="done"
        ),
        "jellyfin-loved/Movies/2022/ABC-001/poster.jpg": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/poster.jpg", status="done"
        ),
        "jellyfin-loved/Movies/2023/DEF-002/DEF-002.mp4": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2023/DEF-002/DEF-002.mp4", status="done"
        ),
    }
    favorites = [
        favorite("a", "/media/Media Nas 2/Movies/2022/ABC-001/ABC-001.mp4", 10),
        favorite("b", "/media/Media Nas 2/Movies/2023/DEF-002/DEF-002.mp4", 10),
        favorite("c", "/media/Media Nas 2/Movies/2024/GHI-003/GHI-003.mp4", 10),
    ]

    stats = sync.target_stats(cfg, rows, favorites)

    # Three done rows belong to one favorite, so the video counter must not
    # swallow the artwork: the operator reads "done" as "favorites mirrored".
    assert stats == {"videos": 2, "sidecars": 2}


def test_stage_sidecar_leaves_no_part_file(tmp_path: Path) -> None:
    source = _write(tmp_path / "src" / "poster.jpg", b"jpeg-bytes")
    cfg = make_config(
        inbox=tmp_path / "inbox",
        mirror_sidecars=True,
        sidecar_root=tmp_path / "src",
        sidecar_max_files=40,
        sidecar_max_bytes=1000,
    )

    size = sync.stage_sidecar(cfg, source, "Movies/2022/ABC-001/poster.jpg")

    staged = cfg.inbox / "Movies/2022/ABC-001/poster.jpg"
    assert size == len(b"jpeg-bytes")
    assert staged.read_bytes() == b"jpeg-bytes"
    assert not list(cfg.inbox.rglob("*.part"))


def test_run_sidecars_respects_the_batch_budget(tmp_path: Path) -> None:
    root = tmp_path / "Media Nas 2"
    folder = root / "Movies" / "2022" / "ABC-001"
    _write(folder / "ABC-001.mp4")
    for name in ("a.nfo", "b.jpg", "c.jpg"):
        _write(folder / name)
    cfg = make_config(
        inbox=tmp_path / "inbox",
        mirror_sidecars=True,
        sidecar_root=root,
        sidecar_max_files=2,
        sidecar_max_bytes=10_000,
        reserve_bytes=0,
    )
    rows = {
        "jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4": sync.TargetRow(
            rel_path="jellyfin-loved/Movies/2022/ABC-001/ABC-001.mp4", status="done"
        )
    }
    favorites = [favorite("a", "/media/Media Nas 2/Movies/2022/ABC-001/ABC-001.mp4", 10)]

    staged = sync.run_sidecars(cfg, rows, favorites)

    assert staged == 2
    assert len(list(cfg.inbox.rglob("*.*"))) == 2


def test_blocked_video_does_not_hold_back_sidecars(tmp_path: Path, monkeypatch) -> None:
    cfg = make_config(inbox=tmp_path / "inbox", reserve_bytes=1 << 40)
    (cfg.inbox / "Movies").mkdir(parents=True)
    cand = favorite("a", "/media/Media Nas 2/Movies/2022/ABC-001/ABC-001.mp4", 10)

    monkeypatch.setattr(sync, "load_rows", lambda cfg: {})
    monkeypatch.setattr(sync, "load_watch_source", lambda cfg: None)
    monkeypatch.setattr(sync, "fetch_favorites", lambda cfg: [cand])
    monkeypatch.setattr(sync, "load_skipped", lambda cfg: {})
    monkeypatch.setattr(sync, "cleanup_stale_parts", lambda cfg: None)
    monkeypatch.setattr(sync, "cleanup_stuck_done", lambda cfg, rows: None)
    monkeypatch.setattr(sync, "cleanup_stuck_failed", lambda cfg, rows: None)
    monkeypatch.setattr(sync, "partial_paths", lambda cfg: [])
    monkeypatch.setattr(sync, "write_status", lambda cfg, **fields: None)
    rel = "Movies/2022/ABC-001/ABC-001.mp4"
    monkeypatch.setattr(sync, "select_candidate", lambda *args, **kwargs: ((cand, rel), []))
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda path: SimpleNamespace(free=1, used=0, total=2))
    staged: list[int] = []
    monkeypatch.setattr(sync, "run_sidecars", lambda cfg, rows, favorites: staged.append(2) or 2)

    # The video cannot start (the reserve swallows the whole disk), but nfo and
    # posters are kilobytes: a new favorite's artwork must not wait for the
    # entire video queue, and the 30-second cadence must keep running.
    assert sync.run_once(cfg) is True
    assert staged == [2]
