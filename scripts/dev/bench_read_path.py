#!/usr/bin/env python3
"""Synthetic read-path benchmark for the library cache and ranged reads.

No Telegram account, network, or production database is used.  A fake client
models Telethon's iter_download byte-range iterator and counts RPC calls and
bytes actually yielded, so the numbers are a reproducible baseline for
cache/chunk sizing rather than a claim about Telegram latency.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import resource
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from app.library.cache import ChunkCache
from app.pipeline.deliver import fetch_range

FILE_BYTES = 8 * 1024 * 1024
HALF = FILE_BYTES // 2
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


def message_for(size: int, message_id: int = 7):
    return SimpleNamespace(
        id=message_id,
        chat_id=100,
        document=SimpleNamespace(id=99 + message_id, size=size, access_hash=1, dc_id=2),
    )


async def read_through_cache(
    cache: ChunkCache,
    client: CountingClient,
    message,
    offset: int,
    length: int,
    *,
    cache_dir: Path,
    version: str = VERSION,
    part_offset: int = 0,
    part_length: int = FILE_BYTES,
    part_idx: int = 0,
    channel_id: int = 100,
    on_first_chunk=None,
):
    """Read exactly [offset, offset+length) in cache-sized slices.

    Offsets are relative to one application part.  The fake reader counts the
    logical bytes requested and the transport bytes yielded separately.
    """
    out = bytearray()
    end = offset + length
    cursor = offset
    logical = 0
    first = True
    while cursor < end:
        chunk_idx = cursor // cache.chunk_bytes
        local_start = chunk_idx * cache.chunk_bytes
        block_len = min(cache.chunk_bytes, part_length - local_start)
        within = cursor - local_start
        want = min(end - cursor, block_len - within)
        message_offset = part_offset + local_start

        async def loader(off=message_offset, ln=block_len):
            return await fetch_range(client, message, off, ln)

        data = await cache.get(
            library_id=1,
            sha256=SHA,
            part_idx=part_idx,
            chunk_idx=chunk_idx,
            loader=loader,
            expected=block_len,
            version=version,
            message_id=message.id,
            channel_id=channel_id,
            document_id=str(message.document.id),
            offset=part_offset,
            part_length=part_length,
        )
        if first:
            first = False
            if on_first_chunk is not None:
                on_first_chunk()
        out.extend(data[within:within + want])
        logical += want
        cursor += want
    assert logical == length
    assert len(out) == length
    return bytes(out)


def dir_stats(root: Path) -> tuple[int, int]:
    files = [p for p in root.rglob("*") if p.is_file()]
    return len(files), len({p.parent for p in files})


async def one_case(chunk_bytes: int, scratch: str, seed: int = 53) -> dict:
    payload = (bytes(range(251)) * ((FILE_BYTES // 251) + 1))[:FILE_BYTES]
    message = message_for(FILE_BYTES)
    message_two = message_for(HALF, 8)
    with tempfile.TemporaryDirectory(dir=scratch, prefix=f"bench-{chunk_bytes}-") as tmp:
        root = Path(tmp)
        clients: dict[str, CountingClient] = {}

        def make_cache(name: str) -> tuple[ChunkCache, CountingClient]:
            client = CountingClient(payload)
            clients[name] = client
            cache = ChunkCache(
                root / name,
                max_bytes=512 * 1024 * 1024,
                chunk_bytes=chunk_bytes,
                min_free_bytes=0,
            )
            return cache, client

        # Cold/hot sequential read of the whole file.
        cache, client = make_cache("seq")
        before = (client.rpc_calls, client.wire_bytes)
        started = time.perf_counter()
        await read_through_cache(cache, client, message, 0, FILE_BYTES, cache_dir=root, part_length=FILE_BYTES)
        cold_seconds = time.perf_counter() - started
        cold_rpc = client.rpc_calls - before[0]
        cold_wire = client.wire_bytes - before[1]
        before = (client.rpc_calls, client.wire_bytes)
        started = time.perf_counter()
        await read_through_cache(cache, client, message, 0, FILE_BYTES, cache_dir=root, part_length=FILE_BYTES)
        hot_seconds = time.perf_counter() - started
        hot_rpc = client.rpc_calls - before[0]
        hot_wire = client.wire_bytes - before[1]
        cache_hits_after = cache.hits
        cache_misses_after = cache.misses

        # Fresh-cache non-aligned short seek and alternating first/tail reads.
        seek_cache, seek_client = make_cache("seek")
        before = (seek_client.rpc_calls, seek_client.wire_bytes)
        started = time.perf_counter()
        for offset in [0, HALF, FILE_BYTES - 4096]:
            got = await read_through_cache(
                seek_cache, seek_client, message, offset, 4096, cache_dir=root, part_length=FILE_BYTES
            )
            assert got == payload[offset:offset + 4096]
        seek_seconds = time.perf_counter() - started
        seek_rpc = seek_client.rpc_calls - before[0]
        seek_wire = seek_client.wire_bytes - before[1]

        short_cache, short_client = make_cache("short")
        before = (short_client.rpc_calls, short_client.wire_bytes)
        short_offset = 12345  # deliberately not aligned to any chunk size
        got = await read_through_cache(
            short_cache, short_client, message, short_offset, 4099,
            cache_dir=root, part_length=FILE_BYTES,
        )
        assert got == payload[short_offset:short_offset + 4099]
        short_rpc = short_client.rpc_calls - before[0]
        short_wire = short_client.wire_bytes - before[1]

        alt_cache, alt_client = make_cache("alternate")
        before = (alt_client.rpc_calls, alt_client.wire_bytes)
        for offset in [0, FILE_BYTES - 4096, 0, FILE_BYTES - 4096]:
            got = await read_through_cache(
                alt_cache, alt_client, message, offset, 4096, cache_dir=root, part_length=FILE_BYTES
            )
            assert got == payload[offset:offset + 4096]
        alt_rpc = alt_client.rpc_calls - before[0]
        alt_wire = alt_client.wire_bytes - before[1]

        # Deterministic random offset/length reads, including EOF, with local
        # first-byte latency percentiles.  These are local cache/transport
        # timings, not Telegram or WebDAV TTFB.
        rng = random.Random(seed)
        random_cache, random_client = make_cache("random")
        ttfb_ms: list[float] = []
        random_rpc_before = random_client.rpc_calls
        random_wire_before = random_client.wire_bytes
        lengths = [4096, 512 * 1024, 1024 * 1024]
        for index in range(24):
            length = lengths[index % len(lengths)]
            offset = rng.randrange(0, FILE_BYTES - length + 1)
            started = time.perf_counter()
            first_at = [0.0]

            def first_chunk(started=started, first_at=first_at):
                first_at[0] = (time.perf_counter() - started) * 1000.0

            got = await read_through_cache(
                random_cache, random_client, message, offset, length,
                cache_dir=root, part_length=FILE_BYTES, on_first_chunk=first_chunk,
            )
            assert got == payload[offset:offset + length]
            ttfb_ms.append(first_at[0])
        eof_cache, eof_client = make_cache("eof")
        eof_offset = FILE_BYTES - 4096
        started = time.perf_counter()
        eof_first = [0.0]

        def eof_first_chunk():
            eof_first[0] = (time.perf_counter() - started) * 1000.0

        eof_data = await read_through_cache(
            eof_cache, eof_client, message, eof_offset, 4096,
            cache_dir=root, part_length=FILE_BYTES, on_first_chunk=eof_first_chunk,
        )
        assert eof_data == payload[eof_offset:]
        ttfb_ms.append(eof_first[0])
        ttfb_ms.sort()

        def percentile(values: list[float], fraction: float) -> float:
            position = min(len(values) - 1, max(0, int(round((len(values) - 1) * fraction))))
            return round(values[position], 3)

        # Two application parts (two documents), read across the boundary.
        cross_cache, cross_client = make_cache("cross")
        cross_client_right = CountingClient(payload[HALF:])
        left = await read_through_cache(
            cross_cache, cross_client, message, HALF - 2048, 2048,
            cache_dir=root, part_length=HALF, part_idx=0, part_offset=0, channel_id=100,
        )
        right = await read_through_cache(
            cross_cache, cross_client_right, message_two, 0, 2048,
            cache_dir=root, part_length=HALF, part_idx=1, part_offset=0,
            channel_id=100, version=VERSION + ":part2",
        )
        combined = left + right
        assert combined == payload[HALF - 2048:HALF + 2048]
        cross_rpc = cross_client.rpc_calls + cross_client_right.rpc_calls
        cross_wire = cross_client.wire_bytes + cross_client_right.wire_bytes

        # Different source version must not hit the old namespace.
        version_cache, version_client = make_cache("version")
        await read_through_cache(
            version_cache, version_client, message, 0, 4096,
            cache_dir=root, part_length=FILE_BYTES, version="v1",
        )
        before = version_client.rpc_calls
        await read_through_cache(
            version_cache, version_client, message, 0, 4096,
            cache_dir=root, part_length=FILE_BYTES, version="v2",
        )
        version_isolation_rpc = version_client.rpc_calls - before

        # 8 concurrent gets of one chunk must issue one upstream load.
        concurrent_cache, concurrent_client = make_cache("concurrent")
        concurrent_loads = 0

        async def slow_loader():
            nonlocal concurrent_loads
            concurrent_loads += 1
            await asyncio.sleep(0.02)
            return b"x"

        results = await asyncio.gather(
            *[
                concurrent_cache.get(
                    library_id=1, sha256=SHA, part_idx=0, chunk_idx=0,
                    loader=slow_loader, expected=1, version="v1", message_id=7,
                    channel_id=100, document_id="99", offset=0, part_length=1,
                )
                for _ in range(8)
            ]
        )
        assert results == [b"x"] * 8
        assert concurrent_loads == 1

        # Cancel one waiter while the owner completes: the owner still succeeds.
        cancel_cache, _cancel_client = make_cache("cancel")
        started_owner = asyncio.Event()
        release_owner = asyncio.Event()

        async def gated_loader():
            started_owner.set()
            await release_owner.wait()
            return b"y"

        async def owner():
            return await cancel_cache.get(
                library_id=1, sha256=SHA, part_idx=0, chunk_idx=0,
                loader=gated_loader, expected=1, version="v1", message_id=7,
                channel_id=100, document_id="99", offset=0, part_length=1,
            )

        owner_task = asyncio.create_task(owner())
        await started_owner.wait()
        waiter_task = asyncio.create_task(
            cancel_cache.get(
                library_id=1, sha256=SHA, part_idx=0, chunk_idx=0,
                loader=gated_loader, expected=1, version="v1", message_id=7,
                channel_id=100, document_id="99", offset=0, part_length=1,
            )
        )
        await asyncio.sleep(0)
        waiter_task.cancel()
        cancelled = False
        try:
            await waiter_task
        except asyncio.CancelledError:
            cancelled = True
        release_owner.set()
        owner_value = await owner_task
        assert owner_value == b"y" and cancelled

        # Low free space bypasses disk writes but still returns bytes.
        low_cache = ChunkCache(
            root / "low", max_bytes=1024 * 1024, chunk_bytes=64 * 1024, min_free_bytes=10**18
        )
        low_client = CountingClient(payload)
        low_result = await read_through_cache(
            low_cache, low_client, message, 0, 4099, cache_dir=root, part_length=FILE_BYTES
        )
        assert low_result == payload[:4099]
        low_disk_bytes = sum(p.stat().st_size for p in (root / "low").rglob("*.bin"))

        disk_bytes = sum(p.stat().st_size for p in root.rglob("*.bin"))
        inode_count, dir_count = dir_stats(root)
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
            "hot_logical_bytes": FILE_BYTES,
            "cache_hits": cache_hits_after,
            "cache_misses": cache_misses_after,
            "seek_seconds": round(seek_seconds, 4),
            "seek_rpc_calls": seek_rpc,
            "seek_wire_bytes": seek_wire,
            "seek_logical_bytes": 3 * 4096,
            "short_seek_requested_bytes": 4099,
            "short_seek_rpc_calls": short_rpc,
            "short_seek_wire_bytes": short_wire,
            "short_seek_read_amplification": round(short_wire / 4099, 2),
            "alternate_rpc_calls": alt_rpc,
            "alternate_wire_bytes": alt_wire,
            "random_read_seed": seed,
            "random_read_count": 25,
            "random_read_rpc_calls": random_client.rpc_calls - random_rpc_before,
            "random_read_wire_bytes": random_client.wire_bytes - random_wire_before,
            "random_read_ttfb_p50_ms": percentile(ttfb_ms, 0.50),
            "random_read_ttfb_p95_ms": percentile(ttfb_ms, 0.95),
            "eof_requested_bytes": 4096,
            "eof_rpc_calls": eof_client.rpc_calls,
            "cross_part_rpc_calls": cross_rpc,
            "cross_part_wire_bytes": cross_wire,
            "cross_part_requested_bytes": 4096,
            "version_isolation_rpc_calls": version_isolation_rpc,
            "singleflight_concurrent_readers": 8,
            "singleflight_upstream_loads": concurrent_loads,
            "waiter_cancel_owner_survived": True,
            "low_disk_requested_bytes": 4099,
            "low_disk_rpc_calls": low_client.rpc_calls,
            "low_disk_cache_bytes": low_disk_bytes,
            "cache_evictions": cache.evictions,
            "cache_disk_bytes_all": disk_bytes,
            "cache_files": inode_count,
            "cache_documents": dir_count,
            "metadata_requests": 0,
            "rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "cpu_seconds": round(
                resource.getrusage(resource.RUSAGE_SELF).ru_utime
                + resource.getrusage(resource.RUSAGE_SELF).ru_stime,
                4,
            ),
        }


async def planner_case(iterations: int = 2000) -> dict:
    """Profile the pure local range-planning step used before any Telegram call."""
    from app.library.stream import LibraryStreamer

    part_bytes = 64 * 1024
    parts = [
        {
            "idx": index,
            "offset": index * part_bytes,
            "length": part_bytes,
            "message_id": 1000 + index,
            "channel_id": 100,
            "document_id": 5000 + index,
            "document_size": part_bytes,
            "remote_account_id": 1,
        }
        for index in range(FILE_BYTES // part_bytes)
    ]
    library = SimpleNamespace(id=1, account_id=1, channel_id=100)
    file_row = SimpleNamespace(size=FILE_BYTES, mtime_ns=1)
    streamer = LibraryStreamer(db=None, runtimes={}, cache=None, messages=None)
    samples: list[float] = []
    rng = random.Random(63)
    for _ in range(iterations):
        start = rng.randrange(0, FILE_BYTES - 1)
        length = min(rng.choice((4096, 512 * 1024, 1024 * 1024)), FILE_BYTES - start)
        started = time.perf_counter_ns()
        _version, segments = await streamer.plan_read(library, file_row, start, length, parts=parts)
        samples.append((time.perf_counter_ns() - started) / 1000.0)
        assert segments
    samples.sort()
    rejected: list[float] = []
    for _ in range(iterations // 4):
        started = time.perf_counter_ns()
        try:
            await streamer.plan_read(library, file_row, -1, 10, parts=parts)
        except Exception:
            pass
        rejected.append((time.perf_counter_ns() - started) / 1000.0)
    rejected.sort()
    return {
        "iterations": iterations,
        "parts": len(parts),
        "file_bytes": FILE_BYTES,
        "valid_plan_p50_us": round(samples[len(samples) // 2], 2),
        "valid_plan_p95_us": round(samples[int(len(samples) * 0.95)], 2),
        "valid_plan_max_us": round(samples[-1], 2),
        "rejected_plan_p50_us": round(rejected[len(rejected) // 2], 2),
        "metadata_requests": 0,
        "payload_requests": 0,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", default=".tmp")
    parser.add_argument("--out", default="")
    parser.add_argument("--chunk-sizes", default="65536,524288,1048576,4194304")
    parser.add_argument("--seed", type=int, default=53)
    args = parser.parse_args()
    Path(args.scratch).mkdir(parents=True, exist_ok=True)
    rows = []
    for chunk in (int(value) for value in args.chunk_sizes.split(",")):
        rows.append(await one_case(chunk, args.scratch, args.seed))
    payload = {
        "file_bytes": FILE_BYTES,
        "seed": args.seed,
        "runs": rows,
        "planner": await planner_case(),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")


if __name__ == "__main__":
    asyncio.run(main())
