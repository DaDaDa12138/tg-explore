#!/usr/bin/env python3
"""Capture a bounded, redacted log slice before replacing a container.

Docker's json-file logs disappear with the container. This writes one versioned
raw slice (<=20 MiB) plus a small JSON summary under the private data directory.
It is intentionally a one-shot tool, not a logging daemon.

The reader is bounded on three axes, not just the output file: input bytes,
wall time and the line buffer. ``docker logs`` is terminated when any limit is
hit so a noisy or wedged container cannot make this tool allocate its whole
history in memory.
"""
from __future__ import annotations

import argparse
import codecs
import json
import re
import selectors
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
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 60.0
READ_CHUNK = 64 * 1024
MAX_LINE_BYTES = 1024 * 1024


def redact(line: str) -> str:
    line = SECRET.sub(r"\1=<redacted>", line)
    line = IPV4.sub("<ip>", line)
    line = PHONE.sub("<phone>", line)
    return line


def _count_line(line: str, counts: dict[str, int]) -> None:
    lowered = line.lower()
    if "traceback" in lowered:
        counts["traceback"] += 1
    if " error" in lowered or lowered.startswith("error"):
        counts["error"] += 1
    if " warning" in lowered or lowered.startswith("warning"):
        counts["warning"] += 1
    if "critical" in lowered:
        counts["critical"] += 1


def _capture(
    cmd: list[str],
    raw: Path,
    *,
    max_bytes: int,
    max_input_bytes: int,
    timeout: float,
) -> dict:
    """Stream docker logs into ``raw`` with bounded memory and time."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    assert proc.stdout is not None
    started = time.monotonic()
    input_bytes = 0
    lines = 0
    written = 0
    counts = {"traceback": 0, "error": 0, "warning": 0, "critical": 0}
    truncated = False
    reason = ""
    line_truncated = False
    pending = ""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def emit(line: str) -> bool:
        nonlocal lines, written, truncated, reason
        _count_line(line, counts)
        clean = redact(line) + "\n"
        size = len(clean.encode("utf-8"))
        if written + size > max(1, max_bytes):
            truncated = True
            reason = "output_limit"
            return False
        handle.write(clean)
        written += size
        lines += 1
        return True

    selector = selectors.DefaultSelector()
    use_selector = True
    try:
        selector.register(proc.stdout, selectors.EVENT_READ)
    except (AttributeError, OSError, ValueError):
        # Test doubles and unusual pipes may not expose a selectable fd.
        use_selector = False
    try:
        with raw.open("w", encoding="utf-8") as handle:
            while True:
                if timeout > 0 and time.monotonic() - started > timeout:
                    truncated = True
                    reason = "timeout"
                    break
                remaining = max_input_bytes - input_bytes
                if remaining <= 0:
                    truncated = True
                    reason = "input_limit"
                    break
                # A child that produces nothing must not block the capture.
                # docker logs normally exits, but a wedged daemon/container can
                # leave the pipe open forever; the wall limit has to win.
                if use_selector:
                    wait_for = max(0.0, timeout - (time.monotonic() - started)) if timeout > 0 else 0.2
                    if not selector.select(wait_for):
                        if timeout > 0:
                            truncated = True
                            reason = "timeout"
                            break
                        continue
                chunk = proc.stdout.read(min(READ_CHUNK, remaining))
                if not chunk:
                    break
                input_bytes += len(chunk)
                pending += decoder.decode(chunk)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if not emit(line):
                        break
                if reason:
                    break
                if len(pending.encode("utf-8")) > MAX_LINE_BYTES:
                    # Keep the diagnostic prefix, but do not grow without bound
                    # on a container that emits one huge line.
                    line_truncated = True
                    if not emit(pending[:MAX_LINE_BYTES]):
                        break
                    pending = ""
            if not reason:
                pending += decoder.decode(b"", final=True)
                if pending:
                    emit(pending)
    finally:
        selector.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        else:
            proc.wait()
    return {
        "lines": lines,
        "bytes": written,
        "input_bytes": input_bytes,
        "truncated": truncated,
        "truncated_reason": reason,
        "line_truncated": line_truncated,
        "stderr_merged": True,
        "level_counts": counts,
        "source_returncode": proc.returncode,
        "seconds": round(time.monotonic() - started, 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", default="/opt/tg-copy/data/logs")
    parser.add_argument("--since", default="")
    parser.add_argument("--until", default="")
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    parser.add_argument("--max-input-bytes", type=int, default=MAX_INPUT_BYTES)
    parser.add_argument("--timeout", type=float, default=MAX_SECONDS)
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
    # Reading only stdout silently dropped every WARNING/Traceback line and
    # made a broken capture look like a clean log. Merge them at the child
    # process so the slice keeps both access lines and error evidence.
    result = _capture(
        cmd,
        raw,
        max_bytes=args.max_bytes,
        max_input_bytes=max(1, args.max_input_bytes),
        timeout=args.timeout,
    )
    summary = {
        "container": args.container,
        "version": args.version,
        "captured_at": stamp,
        "since": args.since,
        "until": args.until,
        **result,
        "file": raw.name,
    }
    (out / f"{stem}.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    if result["source_returncode"] != 0 and not result["truncated"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
