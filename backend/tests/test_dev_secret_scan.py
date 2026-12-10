from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("secret_scan", ROOT / "scripts/dev/secret_scan.py")
assert SPEC and SPEC.loader
secret_scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(secret_scan)


def test_detects_private_key_and_cloud_token() -> None:
    text = "-----BEGIN OPENSSH PRIVATE KEY-----\nAKIAABCDEFGHIJKLMNOP\n"
    hits = secret_scan.scan_text(text)
    assert {name for name, _, _ in hits} >= {"private-key", "aws-access-key"}


def test_allows_documented_placeholder() -> None:
    text = 'password = "{{SECRET_PASSWORD}}"\ntoken = "example-token"\n'
    assert secret_scan.scan_text(text) == []


def test_does_not_expose_secret_value() -> None:
    hits = secret_scan.scan_text('api_hash = "0123456789abcdef0123456789abcdef"\n')
    assert hits
    # scan_text returns only (rule, line, "match"), never the matched value.
    assert all(value == "match" for _, _, value in hits)


def test_scans_only_text_files(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text('password = "hunter2hunter2"\n')
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\npassword = 'hunter2hunter2'")
    findings = secret_scan.scan_paths([tmp_path / "secret.txt", tmp_path / "image.png"])
    assert len(findings) == 1
    assert findings[0][1] == "assigned-secret"


def test_does_not_flag_code_references() -> None:
    text = "secret = settings.resolve_secret()\ntoken = settings.metrics_token\n"
    assert secret_scan.scan_text(text) == []
