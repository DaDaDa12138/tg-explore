from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "capture_container_logs.py"
SPEC = importlib.util.spec_from_file_location("capture_container_logs", MODULE_PATH)
assert SPEC and SPEC.loader
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)


def test_capture_merges_stderr_and_keeps_exception_evidence(tmp_path, monkeypatch):
    stdout = "\n".join(
        [
            "2026-12-10T06:00:00Z INFO: access line",
            "2026-12-10T06:00:01Z WARNING something odd",
            "2026-12-10T06:00:02Z ERROR upstream failed",
            "Traceback (most recent call last):",
            "RuntimeError: Response content shorter than Content-Length",
        ]
    )

    def fake_run(cmd, **kwargs):
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stderr"] is subprocess.STDOUT
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    monkeypatch.setattr(capture.subprocess, "run", fake_run)
    out = tmp_path / "logs"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "capture_container_logs.py",
            "--container",
            "tg-copy",
            "--version",
            "test",
            "--out",
            str(out),
            "--since",
            "2026-12-10T06:00:00Z",
        ],
    )
    assert capture.main() == 0
    raw = next(out.glob("*.log"))
    text = raw.read_text()
    assert "WARNING something odd" in text
    assert "Traceback (most recent call last):" in text
    assert "ERROR upstream failed" in text
    summary = json.loads(next(out.glob("*.json")).read_text())
    assert summary["stderr_merged"] is True
    assert summary["level_counts"] == {
        "traceback": 1,
        "error": 1,
        "warning": 1,
        "critical": 0,
    }
    assert summary["truncated"] is False


def test_capture_redacts_secrets_without_dropping_the_line(tmp_path, monkeypatch):
    stdout = "ERROR api_hash=abcdef token=xyz 10.1.2.3 +8613800138000"

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    monkeypatch.setattr(capture.subprocess, "run", fake_run)
    out = tmp_path / "logs"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "capture_container_logs.py",
            "--container",
            "tg-copy",
            "--version",
            "test",
            "--out",
            str(out),
        ],
    )
    assert capture.main() == 0
    text = next(out.glob("*.log")).read_text()
    assert "ERROR" in text
    assert "abcdef" not in text
    assert "xyz" not in text
    assert "10.1.2.3" not in text
    assert "+8613800138000" not in text
