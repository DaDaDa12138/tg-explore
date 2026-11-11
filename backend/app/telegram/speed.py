"""Measure how fast Telegram hands one file over, using the account own budget.

The queue cannot answer "is depth 2 faster than depth 1": the number of files in
flight, the penalties already paid and the pacer state all change between samples.
This runs a single file for a fixed number of seconds at a fixed worker count, so
two settings can be compared on the same file, back to back.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from telethon.tl import types

from app.pipeline.deliver import DOWNLOAD_CHUNK, Sender

MAX_WORKERS = 64


async def measure(
    sender: Sender,
    message: types.Message,
    *,
    streams: int = 8,
    depth: int = 1,
    seconds: float = 15.0,
) -> dict[str, Any]:
    """Fetch one file for a while and report what Telegram actually delivered."""
    size = Sender._file_size(message)
    # Walk the ranges in a loop: a file small enough to finish in a second would
    # otherwise report a rate measured over a few milliseconds.
    chunks = (size + DOWNLOAD_CHUNK - 1) // DOWNLOAD_CHUNK if size else 0
    workers = max(1, min(int(streams) * int(depth), MAX_WORKERS))
    limit = max(1.0, min(float(seconds), 60.0))
    deadline = time.monotonic() + limit
    moved = 0
    requests = 0
    failures = 0
    rate_before = sender.download_pacer.rate
    started = time.monotonic()

    async def worker(index: int) -> None:
        nonlocal moved, requests, failures
        position = index
        while time.monotonic() < deadline:
            try:
                chunk = await sender._chunk(message, position * DOWNLOAD_CHUNK, DOWNLOAD_CHUNK)
            except Exception:  # a refused chunk is a data point, not a crash
                failures += 1
                return
            requests += 1
            moved += len(chunk)
            position += workers
            if chunks and position >= chunks:
                position %= chunks

    try:
        await asyncio.wait_for(
            asyncio.gather(*(worker(index) for index in range(workers))),
            timeout=limit + 15.0,
        )
    except asyncio.TimeoutError:
        pass
    elapsed = max(1e-6, time.monotonic() - started)
    return {
        "size": size,
        "streams": int(streams),
        "depth": int(depth),
        "workers": workers,
        "seconds": round(elapsed, 2),
        "requests": requests,
        "failures": failures,
        "bytes": moved,
        "mbps": round(moved / elapsed / (1024 * 1024), 2),
        "requests_per_second": round(requests / elapsed, 1),
        "pacer_before": round(rate_before, 1),
        "pacer_after": round(sender.download_pacer.rate, 1),
    }
