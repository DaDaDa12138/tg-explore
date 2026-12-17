from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "qb_handoff", ROOT / "scripts" / "ops" / "qb_handoff.py"
)
assert SPEC and SPEC.loader
qb_handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qb_handoff)


def test_selected_actual_size_ignores_priority_zero_ad(tmp_path: Path) -> None:
    source = tmp_path / "NACT-205"
    source.mkdir()
    video = source / "video.mp4"
    video.write_bytes(b"v" * 100)
    (source / "ad.mp4").write_bytes(b"a" * 20)
    selected = [
        {"name": "NACT-205/video.mp4", "size": 100, "priority": 1},
        {"name": "NACT-205/ad.mp4", "size": 20, "priority": 0},
    ]

    size, newest = qb_handoff.selected_actual_size(source, selected)

    assert size == 100
    assert newest == video.stat().st_mtime_ns


def test_resolve_torrent_file_handles_nested_root_and_rejects_traversal(
    tmp_path: Path,
) -> None:
    source = tmp_path / "NACT-205"
    source.mkdir()
    video = source / "video.mp4"
    video.write_bytes(b"v")

    assert qb_handoff.resolve_torrent_file(source, "NACT-205/video.mp4") == video
    assert qb_handoff.resolve_torrent_file(source, "../outside.mp4") is None
    assert qb_handoff.resolve_torrent_file(source, "/etc/passwd") is None


def test_remove_unselected_deletes_only_priority_zero_files(tmp_path: Path) -> None:
    source = tmp_path / "NACT-205"
    source.mkdir()
    video = source / "video.mp4"
    video.write_bytes(b"v")
    ad = source / "ad.mp4"
    ad.write_bytes(b"a")
    files = [
        {"name": "NACT-205/video.mp4", "priority": 1},
        {"name": "NACT-205/ad.mp4", "priority": 0},
    ]

    removed = qb_handoff.remove_unselected(source, files)

    assert removed == 1
    assert video.exists()
    assert not ad.exists()


def test_remove_orphan_partials_keeps_active_and_removes_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    active = "a" * 40
    orphan = "b" * 40
    active_path = tmp_path / f".{active}.parts"
    orphan_path = tmp_path / f".{orphan}.parts"
    active_path.write_bytes(b"active")
    orphan_path.write_bytes(b"orphan")
    os.utime(orphan_path, (0, 0))
    monkeypatch.setattr(qb_handoff, "DOWNLOAD_ROOT", tmp_path)
    monkeypatch.setattr(qb_handoff, "ORPHAN_PARTIAL_SECONDS", 60)

    removed = qb_handoff.remove_orphan_partials({active})

    assert removed == 1
    assert active_path.exists()
    assert not orphan_path.exists()


def test_quarantine_uses_separate_ready_media_threshold(
    tmp_path: Path, monkeypatch
) -> None:
    ready = tmp_path / "ready"
    stale = tmp_path / "ready-stale"
    small = ready / "start-663"
    small.mkdir(parents=True)
    (small / "fake.mp4").write_bytes(b"a" * 2048)
    (small / "ad.url").write_bytes(b"u")
    large = ready / "REAL-001"
    large.mkdir()
    (large / "video.mp4").write_bytes(b"v" * 8192)
    os.utime(small / "fake.mp4", (1_000_000, 1_000_000))
    os.utime(small / "ad.url", (1_000_000, 1_000_000))
    os.utime(small, (1_000_000, 1_000_000))
    os.utime(large / "video.mp4", (1_000_000, 1_000_000))
    os.utime(large, (1_000_000, 1_000_000))

    monkeypatch.setattr(qb_handoff, "READY_ROOT", ready)
    monkeypatch.setattr(qb_handoff, "READY_STALE_ROOT", stale)
    monkeypatch.setattr(qb_handoff, "READY_STALE_SECONDS", 60)
    monkeypatch.setattr(qb_handoff, "READY_STALE_MIN_BYTES", 4096)
    monkeypatch.setattr(qb_handoff, "alert", lambda *args, **kwargs: None)

    qb_handoff.quarantine_stale_ready()

    assert not small.exists()
    assert large.exists()
    moved = list(stale.iterdir())
    assert len(moved) == 1
    assert moved[0].name.startswith("start-663.")


def test_quarantine_uses_largest_file_not_total_size(
    tmp_path: Path, monkeypatch
) -> None:
    ready = tmp_path / "ready"
    stale = tmp_path / "ready-stale"
    pack = ready / "AD-PACK"
    pack.mkdir(parents=True)
    for index in range(40):
        child = pack / f"ad-{index}.mp4"
        child.write_bytes(b"a" * 512)
        os.utime(child, (1_000_000, 1_000_000))
    os.utime(pack, (1_000_000, 1_000_000))
    monkeypatch.setattr(qb_handoff, "READY_ROOT", ready)
    monkeypatch.setattr(qb_handoff, "READY_STALE_ROOT", stale)
    monkeypatch.setattr(qb_handoff, "READY_STALE_SECONDS", 60)
    monkeypatch.setattr(qb_handoff, "READY_STALE_MIN_BYTES", 4096)
    monkeypatch.setattr(qb_handoff, "alert", lambda *args, **kwargs: None)

    qb_handoff.quarantine_stale_ready()

    assert not pack.exists()
    assert len(list(stale.iterdir())) == 1


def test_marker_only_ready_gets_longer_grace_and_unknown_hidden_is_protected(
    tmp_path: Path, monkeypatch
) -> None:
    ready = tmp_path / "ready"
    stale = tmp_path / "ready-stale"
    bundle = ready / "FC2-5022782"
    bundle.mkdir(parents=True)
    marker = bundle / ".tgcopy-done"
    marker.write_text(json.dumps({"kind": "qb-handoff", "hash": "a" * 40}))
    os.utime(marker, (1_000_000, 1_000_000))
    os.utime(bundle, (1_000_000, 1_000_000))
    unknown = ready / "UNKNOWN-HIDDEN"
    unknown.mkdir()
    hidden = unknown / ".partial"
    hidden.write_bytes(b"x")
    os.utime(hidden, (1_000_000, 1_000_000))
    os.utime(unknown, (1_000_000, 1_000_000))

    monkeypatch.setattr(qb_handoff, "READY_ROOT", ready)
    monkeypatch.setattr(qb_handoff, "READY_STALE_ROOT", stale)
    monkeypatch.setattr(qb_handoff, "READY_STALE_SECONDS", 60)
    monkeypatch.setattr(qb_handoff, "READY_MARKER_GRACE_SECONDS", 900)
    monkeypatch.setattr(qb_handoff, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(qb_handoff.time, "time", lambda: 1_000_000 + 120)

    qb_handoff.quarantine_stale_ready()

    assert bundle.exists()
    assert unknown.exists()
    assert not stale.exists() or not any(stale.iterdir())

    monkeypatch.setattr(qb_handoff.time, "time", lambda: 1_000_000 + 1000)
    qb_handoff.quarantine_stale_ready()

    assert not bundle.exists()
    assert unknown.exists()
    assert any(item.name.startswith("FC2-5022782.") for item in stale.iterdir())


def test_probe_selected_media_rejects_missing_video_stream(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "BROKEN-001"
    source.mkdir()
    video = source / "video.mp4"
    video.write_bytes(b"x")
    selected = [{"name": "BROKEN-001/video.mp4", "priority": 1}]
    monkeypatch.setattr(qb_handoff, "MIN_MEDIA_BYTES", 1)
    monkeypatch.setattr(
        qb_handoff.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, "", "moov atom not found"
        ),
    )

    ok, reason = qb_handoff.probe_selected_media(source, selected)

    assert not ok
    assert "moov atom not found" in reason


def test_probe_selected_media_accepts_video_stream(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "GOOD-001"
    source.mkdir()
    video = source / "video.mkv"
    video.write_bytes(b"x")
    selected = [{"name": "GOOD-001/video.mkv", "priority": 1}]
    monkeypatch.setattr(qb_handoff, "MIN_MEDIA_BYTES", 1)
    monkeypatch.setattr(
        qb_handoff.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "video\n", ""),
    )

    ok, reason = qb_handoff.probe_selected_media(source, selected)

    assert ok
    assert reason == "ok"


def test_probe_selected_media_ignores_small_ad(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "AD-001"
    source.mkdir()
    (source / "ad.mp4").write_bytes(b"a")
    selected = [{"name": "AD-001/ad.mp4", "priority": 1}]
    monkeypatch.setattr(qb_handoff, "MIN_MEDIA_BYTES", 1024)
    monkeypatch.setattr(
        qb_handoff.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not probe")),
    )

    ok, reason = qb_handoff.probe_selected_media(source, selected)

    assert ok
    assert reason == "ok"


def test_quarantine_invalid_removes_record_and_moves_media(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "download" / "BROKEN-002"
    source.mkdir(parents=True)
    (source / "video.mp4").write_bytes(b"x")
    invalid = tmp_path / "invalid"
    state = {"abc": {"size": 1}}
    client = type("Client", (), {"delete": lambda self, hash_: True})()
    monkeypatch.setattr(qb_handoff, "INVALID_ROOT", invalid)
    monkeypatch.setattr(qb_handoff, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(qb_handoff, "alert", lambda *args, **kwargs: None)

    ok, detail = qb_handoff.quarantine_invalid(
        source, "abc", client, state, "bad container"
    )

    assert ok
    assert not source.exists()
    assert Path(detail).exists()
    assert state == {}



def test_completion_marker_records_bounded_qb_origin(tmp_path: Path) -> None:
    item = tmp_path / "movie.mkv"
    item.write_bytes(b"bytes")

    files = qb_handoff.marker_file_identities(
        item, [{"name": "movie.mkv", "priority": 1}]
    )
    assert files and files[0]["size"] == 5
    qb_handoff.write_completion_marker(
        item,
        torrent_hash="a" * 40,
        torrent_name="Example.Release",
        torrent_size=5,
        added_on=1797000000,
        completed_at=1797000100,
        files=files,
    )

    claim = json.loads((tmp_path / "movie.mkv.tgcopy-done").read_text())
    assert claim["kind"] == "qb-handoff"
    assert claim["torrent_hash"] == "a" * 40
    assert claim["torrent_name"] == "Example.Release"
    assert claim["torrent_size"] == 5
    assert claim["added_on"] == 1797000000
    assert claim["completed_at"] == 1797000100
    assert claim["at"] > 0
    assert claim["files"][0]["path"] == "movie.mkv"
    assert claim["files"][0]["ino"] == item.stat().st_ino


def test_handoff_event_is_private_and_durable(tmp_path: Path, monkeypatch) -> None:
    events = tmp_path / "handoff_events.jsonl"
    monkeypatch.setattr(qb_handoff, "HANDOFF_EVENTS", events)
    marker = tmp_path / ".tgcopy-done"
    assert qb_handoff.append_handoff_event(
        torrent_hash="b" * 40,
        added_on=1797000000,
        size=123,
        completed_at=1797000100,
        marker=marker,
    )
    row = json.loads(events.read_text().splitlines()[0])
    assert row["event"] == "handoff_committed"
    assert row["hash"] == "b" * 40
    assert row["added_on"] == 1797000000
    assert row["size"] == 123
    assert row["ts"] > 0
    assert "magnet" not in row
    assert "QB_PASS" not in events.read_text()


def test_handoff_pending_event_replays_after_crash(tmp_path: Path, monkeypatch) -> None:
    events = tmp_path / "handoff_events.jsonl"
    pending = tmp_path / "handoff_pending.jsonl"
    monkeypatch.setattr(qb_handoff, "HANDOFF_EVENTS", events)
    monkeypatch.setattr(qb_handoff, "HANDOFF_PENDING", pending)
    payload = qb_handoff.handoff_event_payload(
        torrent_hash="c" * 40,
        added_on=1797000000,
        size=456,
        completed_at=1797000100,
        marker=tmp_path / ".tgcopy-done",
    )
    assert qb_handoff.queue_handoff_event(payload)
    assert pending.exists()
    assert not events.exists()
    assert qb_handoff.flush_handoff_pending() == 1
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert rows[0]["event_id"] == payload["event_id"]
    assert rows[0]["hash"] == "c" * 40
    assert pending.read_text() == ""
    # Replaying an already delivered event is safe: monitor uses setdefault.
    assert qb_handoff.flush_handoff_pending() == 0


def test_handoff_pending_event_is_acked_after_append(tmp_path: Path, monkeypatch) -> None:
    events = tmp_path / "handoff_events.jsonl"
    pending = tmp_path / "handoff_pending.jsonl"
    monkeypatch.setattr(qb_handoff, "HANDOFF_EVENTS", events)
    monkeypatch.setattr(qb_handoff, "HANDOFF_PENDING", pending)
    payload = qb_handoff.handoff_event_payload(
        torrent_hash="d" * 40,
        added_on=1797000000,
        size=789,
        completed_at=1797000100,
        marker=tmp_path / ".tgcopy-done",
    )
    assert qb_handoff.queue_handoff_event(payload)
    assert qb_handoff._append_event(payload)
    assert qb_handoff.ack_handoff_pending(payload)
    assert qb_handoff.flush_handoff_pending() == 0
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert len(rows) == 1
    assert pending.read_text() == ""
