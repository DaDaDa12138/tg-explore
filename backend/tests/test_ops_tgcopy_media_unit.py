"""AUD-006: the media mount unit must gate on a real read, not Type=simple."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
UNIT = ROOT / "deploy" / "systemd" / "tgcopy-media.service"
PROBE = ROOT / "scripts" / "ops" / "tgcopy-mount-probe.sh"


def _run_probe(mount: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(PROBE)],
        env={**os.environ, "TGCOPY_MOUNT": str(mount)},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_unit_orders_the_read_probe_before_the_jellyfin_restart() -> None:
    lines = [line.strip() for line in UNIT.read_text().splitlines()]
    assert "Type=notify" in lines
    assert "Type=simple" not in lines
    probe = next(i for i, line in enumerate(lines) if line.startswith("ExecStartPost=/usr/local/bin/tgcopy-mount-probe"))
    restart = next(i for i, line in enumerate(lines) if "docker restart jellyfin" in line)
    assert probe < restart, "Jellyfin is restarted before the mount is proven readable"
    assert lines[restart].startswith("ExecStartPost=-"), "a failed restart must not fail the mount"
    joined = " ".join(lines)
    assert "--vfs-cache-max-size" in joined and "--vfs-cache-max-age" in joined
    assert "StartLimitBurst=" in joined and "StartLimitIntervalSec=" in joined


def test_probe_rejects_a_missing_directory(tmp_path: pathlib.Path) -> None:
    result = _run_probe(tmp_path / "nope")
    assert result.returncode == 1
    assert "does not exist" in result.stderr


def test_probe_rejects_a_plain_directory(tmp_path: pathlib.Path) -> None:
    result = _run_probe(tmp_path)
    assert result.returncode == 1
    assert "not a mountpoint" in result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="uses a Linux tmpfs")
def test_probe_reads_a_file_on_a_real_mount() -> None:
    if not os.path.ismount("/dev/shm"):
        pytest.skip("/dev/shm is not a mountpoint here")
    sample = pathlib.Path("/dev/shm") / "tgcopy-probe.bin"
    sample.write_bytes(b"x")
    try:
        result = _run_probe(pathlib.Path("/dev/shm"))
    finally:
        sample.unlink(missing_ok=True)
    assert result.returncode == 0, result.stderr
    assert "ready" in result.stdout
