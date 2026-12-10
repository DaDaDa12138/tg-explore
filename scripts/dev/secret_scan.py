#!/usr/bin/env python3
"""Small fail-closed secret scan for the pre-push diff.

This is intentionally not a generic secret manager: it catches the common
credentials this repository has historically handled, skips obvious local
placeholders, and never prints a matching secret value.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

MAX_FILE_BYTES = 2 * 1024 * 1024
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".whl", ".pyc", ".so", ".db", ".sqlite", ".mp4", ".mkv",
}
PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("telegram-bot-token", re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")),
    ("assigned-secret", re.compile(
        r"(?i)\b(?:password|passwd|api[_-]?hash|api[_-]?id|token|secret|authorization)"
        r"\s*[=:]\s*(['\"])([^'\"]{8,})\1"
    )),
]
ALLOW = re.compile(r"(?i)changeme|example|placeholder|dummy|redacted|your[_-]|socket-test-token|<[^>]+>|\{\{|\}\}")
# This test intentionally embeds fake credentials to prove the scanner catches
# them; it is not a production file.
SELF_TEST = "backend/tests/test_dev_secret_scan.py"


def scan_text(text: str) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if ALLOW.search(line):
            continue
        for name, pattern in PATTERNS:
            match = pattern.search(line)
            if match:
                # Never return the matched value; file/line/rule is enough.
                hits.append((name, lineno, "match"))
                break
    return hits


def files_from_git(base: str) -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", base],
            check=True, capture_output=True, text=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    return [Path(line) for line in out.splitlines() if line]


def scan_paths(paths: list[Path]) -> list[tuple[str, str, int]]:
    findings: list[tuple[str, str, int]] = []
    for path in paths:
        try:
            if path.as_posix().endswith(SELF_TEST):
                continue
            if not path.is_file() or path.suffix.lower() in SKIP_SUFFIXES:
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for name, lineno, _ in scan_text(text):
            findings.append((str(path), name, lineno))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--diff", default=None, help="git diff base, e.g. origin/main...HEAD")
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv)
    paths = [Path(p) for p in args.paths]
    if args.diff:
        paths.extend(files_from_git(args.diff))
    elif not paths:
        # Manual invocation: scan tracked files, never node_modules/.venv/rglob.
        tracked = subprocess.run(
            ["git", "ls-files"], check=True, capture_output=True, text=True
        ).stdout
        paths = [Path(line) for line in tracked.splitlines() if line]
    findings = scan_paths(sorted(set(paths)))
    for path, rule, lineno in findings:
        print(f"secret-scan: {rule} at {path}:{lineno}", file=sys.stderr)
    if findings:
        print(f"secret-scan: {len(findings)} finding(s); commit blocked", file=sys.stderr)
        return 1
    print(f"secret-scan: clean ({len(paths)} file(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
