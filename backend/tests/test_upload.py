"""Parallel upload: parts must land exactly once, over several streams."""

from __future__ import annotations

import asyncio
import os

import pytest
from app.telegram import upload as uploader
from telethon.errors import FloodPremiumWaitError, FloodWaitError
from telethon.tl import types
from telethon.tl.functions.upload import SaveBigFilePartRequest


class FakeClient:
    """Records SaveBigFilePart calls and tracks how many run at once."""

    def __init__(
        self,
        fail_once: int | None = None,
        flood_once: int | None = None,
        premium_floods: int = 0,
        premium_part: int = 0,
        refuse_part: int | None = None,
        refuse_times: int = 0,
        unsuccessful_part: int | None = None,
        unsuccessful_times: int = 0,
    ) -> None:
        self.requests: list[SaveBigFilePartRequest] = []
        self.active = 0
        self.peak = 0
        self.fail_once = fail_once
        self.flood_once = flood_once
        self.premium_floods = premium_floods
        self.premium_part = premium_part
        self.premium_hits = 0
        self.refuse_part = refuse_part
        self.refuse_times = refuse_times
        self.unsuccessful_part = unsuccessful_part
        self.unsuccessful_times = unsuccessful_times
        self.uploaded_paths: list[str] = []

    async def __call__(self, request):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            if self.fail_once is not None and request.file_part == self.fail_once:
                self.fail_once = None
                raise ConnectionError("transient")
            if self.flood_once is not None and request.file_part == self.flood_once:
                self.flood_once = None
                raise FloodWaitError(request=None)
            if self.premium_floods and request.file_part == self.premium_part:
                # What a non-premium account gets when it asks for too many parts.
                self.premium_floods -= 1
                self.premium_hits += 1
                raise FloodPremiumWaitError(request=None, capture=3)
            if self.refuse_part is not None and request.file_part == self.refuse_part and self.refuse_times:
                self.refuse_times -= 1
                return False
            if self.unsuccessful_part is not None and request.file_part == self.unsuccessful_part and self.unsuccessful_times:
                # What Telethon raises after its own internal retries run out.
                self.unsuccessful_times -= 1
                raise ValueError("Request was unsuccessful 6 time(s)")
            self.requests.append(request)
            return True
        finally:
            self.active -= 1

    async def upload_file(self, path, *, progress_callback=None):
        self.uploaded_paths.append(path)
        return types.InputFile(id=1, parts=1, name="small", md5_checksum="")


def _write(path, size: int) -> bytes:
    data = bytes(range(256)) * (size // 256) + b"x" * (size % 256)
    with open(path, "wb") as handle:
        handle.write(data)
    return data


async def test_big_file_is_split_and_reassembled(tmp_path):
    path = tmp_path / "video.mp4"
    data = _write(path, 12 * 1024 * 1024)
    client = FakeClient()

    result = await uploader.upload_file(client, str(path), streams=4)

    assert isinstance(result, types.InputFileBig)
    assert result.name == "video.mp4"
    assert result.parts == len(client.requests)
    # Every part exactly once, in the right order, with the original bytes.
    ordered = sorted(client.requests, key=lambda request: request.file_part)
    assert [request.file_part for request in ordered] == list(range(result.parts))
    assert b"".join(request.bytes for request in ordered) == data
    assert all(request.file_total_parts == result.parts for request in ordered)


async def test_parts_are_sent_concurrently(tmp_path):
    path = tmp_path / "video.mp4"
    _write(path, 12 * 1024 * 1024)
    client = FakeClient()

    await uploader.upload_file(client, str(path), streams=4)

    assert client.peak > 1
    assert client.peak <= 4


async def test_progress_reports_every_byte_once(tmp_path):
    path = tmp_path / "video.mp4"
    data = _write(path, 11 * 1024 * 1024)
    seen: list[tuple[int, int]] = []

    await uploader.upload_file(FakeClient(), str(path), streams=2, progress=lambda sent, total: seen.append((sent, total)))

    assert seen[-1] == (len(data), len(data))
    assert all(total == len(data) for _, total in seen)


async def test_small_file_is_left_to_telethon(tmp_path):
    path = tmp_path / "note.txt"
    _write(path, 1024)
    client = FakeClient()

    result = await uploader.upload_file(client, str(path), streams=4)

    assert isinstance(result, types.InputFile)
    assert client.uploaded_paths == [str(path)]
    assert client.requests == []


async def test_a_failed_part_is_retried(tmp_path):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(fail_once=3)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)


async def test_a_refused_part_is_retried_not_fatal(tmp_path, monkeypatch):
    """stored=False is one part declined, not the whole file: retry it."""
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(refuse_part=3, refuse_times=2)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)


async def test_a_part_telethon_gave_up_on_is_retried(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(unsuccessful_part=2, unsuccessful_times=2)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)


async def test_a_part_refused_every_time_still_fails(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(refuse_part=1, refuse_times=99)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    with pytest.raises(uploader.UploadError):
        # streams=2 keeps the parallel path; one stream means "let Telethon do it".
        await uploader.upload_file(client, str(path), streams=2)


async def test_short_flood_wait_is_absorbed(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(flood_once=2)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)


async def test_a_non_premium_flood_is_waited_out(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(premium_floods=3, premium_part=2)
    sleeps: list[float] = []

    async def record(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(uploader.asyncio, "sleep", record)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)
    assert client.premium_hits == 3
    # Telegram asked for three seconds; the part waits them out instead of coming
    # back after one second and collecting yet another penalty.
    assert sleeps.count(4) >= 3


async def test_many_flood_waits_do_not_exhaust_a_part(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    # More penalties than the three transient retries: a throttle is not a broken
    # network, so it must not give up on the part.
    client = FakeClient(premium_floods=uploader.PART_RETRIES + 2, premium_part=5)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    result = await uploader.upload_file(client, str(path), streams=2)

    assert result.parts == len(client.requests)
    assert client.premium_hits == uploader.PART_RETRIES + 2


async def test_a_flood_that_never_ends_gives_up(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    _write(path, 11 * 1024 * 1024)
    client = FakeClient(premium_floods=uploader.FLOOD_RETRIES + 5, premium_part=0)
    monkeypatch.setattr(uploader.asyncio, "sleep", _instant)

    with pytest.raises(FloodPremiumWaitError):
        await uploader.upload_file(client, str(path), streams=2)

    # The budget is spent, the queue gets the part back instead of hanging forever.
    assert client.premium_hits == uploader.FLOOD_RETRIES + 1


async def test_missing_file_raises(tmp_path):
    with pytest.raises(OSError):
        await uploader.upload_file(FakeClient(), str(tmp_path / "nope.mp4"))


async def _instant(_seconds):
    return None


def test_part_size_is_always_the_maximum():
    from telethon import utils

    # Telethon shrinks the part size for small files (128 KB up to 100 MB), which
    # quadruples the round trips; we keep the maximum 512 KB for every big file.
    assert utils.get_appropriated_part_size(2 * 1024**3) == 512
    assert utils.get_appropriated_part_size(50 * 1024**2) == 128
    assert uploader.PART_SIZE == 512 * 1024
    assert uploader.BIG_FILE_BYTES == 10 * 1024 * 1024
    assert os.path.exists(os.path.join(os.path.dirname(uploader.__file__), "upload.py"))


async def test_a_mid_size_file_uses_few_parts(tmp_path):
    path = tmp_path / "clip.mp4"
    _write(path, 12 * 1024 * 1024)
    client = FakeClient()

    result = await uploader.upload_file(client, str(path), streams=2)

    # 12 MB / 512 KB = 24 parts, not 96 as Telethon's 128 KB parts would give.
    assert result.parts == 24
    assert len(client.requests) == 24

async def test_the_account_gate_caps_parts_across_files(tmp_path):
    """Two files uploading at once share one gate, so the account keeps one file's
    worth of parts in flight instead of doubling them."""
    path = tmp_path / "video.mp4"
    _write(path, 12 * 1024 * 1024)

    free = FakeClient()
    await asyncio.gather(
        uploader.upload_file(free, str(path), streams=8),
        uploader.upload_file(free, str(path), streams=8),
    )
    assert free.peak > 2

    gate = asyncio.Semaphore(2)
    capped = FakeClient()
    await asyncio.gather(
        uploader.upload_file(capped, str(path), streams=8, gate=gate),
        uploader.upload_file(capped, str(path), streams=8, gate=gate),
    )
    assert capped.peak <= 2
    assert len(capped.requests) == len(free.requests)


async def test_big_upload_window_is_bounded():
    active = 0
    peak = 0

    async def send_part(index: int) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    await uploader._run_part_tasks(200, 3, send_part)
    assert peak <= 3
    assert active == 0


async def test_big_upload_window_cancels_pending_on_failure():
    started: list[int] = []

    async def send_part(index: int) -> None:
        started.append(index)
        if index == 1:
            raise RuntimeError("boom")
        await asyncio.sleep(10)

    with pytest.raises(RuntimeError, match="boom"):
        await uploader._run_part_tasks(20, 4, send_part)
    assert max(started) < 20
