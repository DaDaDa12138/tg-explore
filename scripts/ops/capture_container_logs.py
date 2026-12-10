#!/usr/bin/env python3
"""Capture a bounded, redacted log slice before replacing a container.

Docker's json-file logs disappear with the container. This writes one versioned
raw slice (<=20 MiB) plus a small JSON summary under the private data directory.
It is intentionally a one-shot tool, not a logging daemon.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

SECRET = re.compile(
    r"(?i)(api[_-]?hash|api[_-]?id|token|authorization|password|secret)\s*[=:]\s*[^\s,;\"']+"
)
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
PHONE = re.compile(r"\+\d{7,15}\b")
MAX_BYTES = 20 * 1024 * 1024


def redact(line: str) -> str:
    line = SECRET.sub(r"\1=<redacted>", line)
    line = IPV4.sub("<ip>", line)
    line = PHONE.sub("<phone>", line)
    return line


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", default="/opt/tg-copy/data/logs")
    parser.add_argument("--since", default="")
    parser.add_argument("--until", default="")
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stem = f"{args.version}-{args.container}-{stamp}"
    raw = out / f"{stem}.log"
    cmd = ["docker", "logs", "--timestamps"]
    if args.since:
        cmd += ["--since", args.since]
    if args.until:
        cmd += ["--until", args.until]
    cmd.append(args.container)
    # Docker writes container stdout and stderr to two different streams.
    # Reading only proc.stdout silently dropped every WARNING/Traceback line
    # and made a broken capture look like a clean log. Merge them at the child
    # process so the slice keeps both access lines and error evidence.
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        print((proc.stdout or "").strip(), file=sys.stderr)
        return 1
    lines = 0
    written = 0
    truncated = False
    counts = {"traceback": 0, "error": 0, "warning": 0, "critical": 0}
    with raw.open("w", encoding="utf-8") as handle:
        for line in (proc.stdout or "").splitlines():
            lowered = line.lower()
            if "traceback" in lowered:
                counts["traceback"] += 1
            if " error" in lowered or lowered.startswith("error"):
                counts["error"] += 1
            if " warning" in lowered or lowered.startswith("warning"):
                counts["warning"] += 1
            if "critical" in lowered:
                counts["critical"] += 1
            clean = redact(line) + "\n"
            size = len(clean.encode("utf-8"))
            if written + size > max(1, args.max_bytes):
                truncated = True
                break
            handle.write(clean)
            written += size
            lines += 1
    summary = {
        "container": args.container,
        "version": args.version,
        "captured_at": stamp,
        "since": args.since,
        "until": args.until,
        "lines": lines,
        "bytes": written,
        "truncated": truncated,
        "stderr_merged": True,
        "level_counts": counts,
        "source_returncode": proc.returncode,
        "file": raw.name,
    }
    (out / f"{stem}.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
