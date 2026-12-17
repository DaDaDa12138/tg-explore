#!/usr/bin/env python3
"""Synthetic read-path benchmark for the library cache and ranged reads.

No Telegram account, network, or production database is used.  The fake
client models Telethon's iter_download byte-range iterator and counts RPC
calls and bytes actually yielded, so the numbers are a reproducible baseline
for cache/chunk sizing rather than a claim about Telegram latency.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import resource
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from app.library.cache import ChunkCache
from app.pipeline.deliver import fetch_range

FILE_BYTES = 8 * 1024 * 1024
SHA = "a" * 64
VERSION = "size:8388608:mtime:1"


class CountingClient:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.rpc_calls = 0
        self.wire_bytes = 0

    async def iter_download(self, message, offset=0, request_size=512 * 1024, limit=None, **kwargs):
        self.rpc_calls += 1
        end = min(len(self.payload), int(offset) + int(request_size))
        data = self.payload[int(offset):end]
        self.wire_bytes += len(data)
        yield data


def message_for(size: int):
    return SimpleNamespace(
        id=7,
        chat_id=100,
        document=SimpleNamespace(id=99, size=size, access_hash=1, dc_id=2),
    )


async def read_through_cache(cache: ChunkCache, client: CountingClient, message, offset: int, length: int, *, cache_dir: Path):
    """Read exactly [offset, offset+length) through the cache in cache-sized slices."""
    out = bytearray()
    end = offset + length
    cursor = offset
    while cursor < end:
        chunk_idx = cursor // cache.chunk_bytes
        chunk_start = chunk_idx * cache.chunk_bytes
        part_offset = chunk_start
        part_length = min(cache.chunk_bytes, FILE_BYTES - chunk_start)
        within = cursor - chunk_start
        want = min(end - cursor, cache.chunk_bytes - within)

        async def loader(off=part_offset, ln=part_length):
            return await fetch_range(client, message, off, ln)

        data = await cache.get(
            library_id=1,
            sha256=SHA,
            part_idx=0,
            chunk_idx=chunk_idx,
            loader=loader,
            expected=part_length,
            version=VERSION,
            message_id=message.id,
            channel_id=100,
            document_id="99",
            offset=0,
            part_length=FILE_BYTES,
        )
        out.extend(data[within:within + want])
        cursor += want
    assert len(out) == length
    return bytes(out)


async def one_case(chunk_bytes: int, scratch: str) -> dict:
    payload = (bytes(range(251)) * ((FILE_BYTES // 251) + 1))[:FILE_BYTES]
    message = message_for(FILE_BYTES)
    with tempfile.TemporaryDirectory(dir=scratch, prefix=f"bench-{chunk_bytes}-") as tmp:
        root = Path(tmp)
        client = CountingClient(payload)
        cache = ChunkCache(root, max_bytes=512 * 1024 * 1024, chunk_bytes=chunk_bytes, min_free_bytes=0)

        # Cold sequential read of the whole file.
        before = (client.rpc_calls, client.wire_bytes)
        started = time.perf_counter()
        await read_through_cache(cache, client, message, 0, FILE_BYTES, cache_dir=root)
        cold_seconds = time.perf_counter() - started
        cold_rpc = client.rpc_calls - before[0]
        cold_wire = client.wire_bytes - before[1]

        # Warm sequential read; all chunks should be cache hits.
        before = (client.rpc_calls, client.wire_bytes)
        started = time.perf_counter()
        await read_through_cache(cache, client, message, 0, FILE_BYTES, cache_dir=root)
        hot_seconds = time.perf_counter() - started
        hot_rpc = client.rpc_calls - before[0]
        hot_wire = client.wire_bytes - before[1]

        # Cold seek workload: three 4 KiB reads across a fresh cache.
        seek_root = root / "seek"
        seek_client = CountingClient(payload)
        seek_cache = ChunkCache(
            seek_root, max_bytes=512 * 1024 * 1024, chunk_bytes=chunk_bytes, min_free_bytes=0
        )
        seek_offsets = [0, FILE_BYTES // 2, FILE_BYTES - 4096]
        before = (seek_client.rpc_calls, seek_client.wire_bytes)
        started = time.perf_counter()
        for offset in seek_offsets:
            got = await read_through_cache(
                seek_cache, seek_client, message, offset, 4096, cache_dir=seek_root
            )
            assert got == payload[offset:offset + 4096]
        seek_seconds = time.perf_counter() - started
        seek_rpc = seek_client.rpc_calls - before[0]
        seek_wire = seek_client.wire_bytes - before[1]

        disk_bytes = sum(p.stat().st_size for p in root.rglob("*.bin"))
        return {
            "chunk_bytes": chunk_bytes,
            "file_bytes": FILE_BYTES,
            "cold_seconds": round(cold_seconds, 4),
            "cold_rpc_calls": cold_rpc,
            "cold_wire_bytes": cold_wire,
            "cold_effective_mib_s": round((FILE_BYTES / (1024 * 1024)) / max(cold_seconds, 1e-9), 2),
            "hot_seconds": round(hot_seconds, 4),
            "hot_rpc_calls": hot_rpc,
            "hot_wire_bytes": hot_wire,
            "seek_seconds": round(seek_seconds, 4),
            "seek_rpc_calls": seek_rpc,
            "seek_wire_bytes": seek_wire,
            "rpc_per_gib_cold": round(cold_rpc / (FILE_BYTES / (1024 ** 3)), 1),
            "cache_hit_ratio_hot": 1.0 if hot_rpc == 0 else 0.0,
            "cache_disk_bytes": disk_bytes,
            "rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "cpu_seconds": round(
                resource.getrusage(resource.RUSAGE_SELF).ru_utime
                + resource.getrusage(resource.RUSAGE_SELF).ru_stime,
                4,
            ),
        }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", default=".tmp")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    Path(args.scratch).mkdir(parents=True, exist_ok=True)
    rows = []
    for chunk in (64 * 1024, 512 * 1024, 1024 * 1024, 4 * 1024 * 1024):
        rows.append(await one_case(chunk, args.scratch))
    payload = {"file_bytes": FILE_BYTES, "runs": rows}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")


if __name__ == "__main__":
    asyncio.run(main())
