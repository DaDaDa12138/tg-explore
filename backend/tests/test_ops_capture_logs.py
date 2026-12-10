from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "capture_container_logs.py"
SPEC = importlib.util.spec_from_file_location("capture_container_logs", MODULE_PATH)
assert SPEC and SPEC.loader
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)


class FakePopen:
    def __init__(self, stdout: str):
        self.stdout = io.BytesIO(stdout.encode())
        self.returncode = 0
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9


def _patch(monkeypatch, stdout: str) -> None:
    def fake_popen(cmd, **kwargs):
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stderr"] is subprocess.STDOUT
        return FakePopen(stdout)

    monkeypatch.setattr(capture.subprocess, "Popen", fake_popen)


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
    _patch(monkeypatch, stdout)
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
    _patch(monkeypatch, stdout)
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


def test_capture_stops_at_the_input_byte_budget(tmp_path, monkeypatch):
    stdout = "\n".join(f"line {index:03d} " + "x" * 40 for index in range(100))
    _patch(monkeypatch, stdout)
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
            "--max-input-bytes",
            "120",
        ],
    )
    assert capture.main() == 0
    summary = json.loads(next(out.glob("*.json")).read_text())
    assert summary["truncated"] is True
    assert summary["truncated_reason"] == "input_limit"
    assert summary["input_bytes"] == 120
    assert summary["bytes"] <= capture.MAX_BYTES
