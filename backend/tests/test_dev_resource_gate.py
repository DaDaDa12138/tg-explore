from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("resource_gate", ROOT / "scripts/dev/resource_gate.py")
assert SPEC and SPEC.loader
resource_gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resource_gate)


def _mem(monkeypatch, total: int, available: int) -> None:
    monkeypatch.setattr(resource_gate, "_meminfo", lambda: (total, available))
    monkeypatch.setattr(resource_gate, "_load1", lambda: 0.1)
    monkeypatch.setattr(resource_gate.os, "cpu_count", lambda: 4)


def _disk(monkeypatch, free_mib: int = 20_000, inode_pct: float = 80.0) -> None:
    monkeypatch.setattr(
        resource_gate,
        "_disk_stats",
        lambda path: {
            "path": str(path),
            "free_mib": free_mib,
            "total_mib": 100_000,
            "inode_free_pct": inode_pct,
        },
    )


def test_admits_when_memory_and_scratch_are_sufficient(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch)
    result = resource_gate.evaluate("test", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "LOCAL_HEAVY_ALLOWED"
    assert result["allowed"] is True


def test_blocks_below_memory_reserve(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 3916, 680)
    _disk(monkeypatch)
    result = resource_gate.evaluate("test", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "BLOCKED_RESOURCE"
    assert result["allowed"] is False
    assert any("below reserve" in reason for reason in result["reasons"])


def test_blocks_small_scratch(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch, free_mib=1000)
    result = resource_gate.evaluate("test", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "BLOCKED_RESOURCE"
    assert any("scratch" in reason for reason in result["reasons"])


def test_blocks_low_inodes(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch, inode_pct=3.0)
    result = resource_gate.evaluate("test", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "BLOCKED_RESOURCE"
    assert any("inode" in reason for reason in result["reasons"])


def test_pre_push_requires_remote_ci_without_opt_in(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch)
    monkeypatch.delenv("TGCOPY_LOCAL_HEAVY", raising=False)
    result = resource_gate.evaluate("pre-push", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "REMOTE_CI_REQUIRED"
    assert result["allowed"] is False


def test_pre_push_can_opt_in_when_resources_fit(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch)
    monkeypatch.setenv("TGCOPY_LOCAL_HEAVY", "1")
    result = resource_gate.evaluate("pre-push", tmp_path, tmp_path / ".tmp" / "pytest")
    assert result["decision"] == "LOCAL_HEAVY_ALLOWED"
    assert result["allowed"] is True


def test_rejects_scratch_outside_project(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch)
    rc = resource_gate.main(["--mode", "test", "--project", str(tmp_path), "--scratch", "/tmp/elsewhere"])
    assert rc == 3


def test_force_is_explicit_and_reported(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 3916, 680)
    _disk(monkeypatch)
    result = resource_gate.evaluate("test", tmp_path, tmp_path / ".tmp" / "pytest", force=True)
    assert result["allowed"] is True
    assert any("overridden" in warning for warning in result["warnings"])


def test_rejects_a_symlink_scratch_before_resolving(monkeypatch, tmp_path: Path) -> None:
    _mem(monkeypatch, 8000, 6000)
    _disk(monkeypatch)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    rc = resource_gate.main(["--mode", "test", "--project", str(tmp_path), "--scratch", str(link)])
    assert rc == 3
