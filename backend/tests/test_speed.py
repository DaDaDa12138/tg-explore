"""The speed probe: fixed duration, fixed workers, numbers that can be compared."""
from __future__ import annotations

import types as pytypes

from app.telegram import speed


class _Pacer:
    def __init__(self, rate: float = 30.0) -> None:
        self.rate = rate


class FakeSender:
    def __init__(self, chunk: bytes = b"x" * 1024) -> None:
        self.download_pacer = _Pacer()
        self.chunk = chunk
        self.calls = 0

    async def _chunk(self, message, offset, length):
        self.calls += 1
        return self.chunk


def _message(size: int = 64 * 1024 * 1024):
    document = pytypes.SimpleNamespace(size=size)
    return pytypes.SimpleNamespace(id=7, document=document, photo=None, media=document)


async def test_a_probe_reports_the_rate_it_measured():
    sender = FakeSender(chunk=b"x" * (256 * 1024))
    result = await speed.measure(sender, _message(), streams=4, depth=2, seconds=1.0)

    assert result["workers"] == 8
    assert result["requests"] > 0
    assert result["failures"] == 0
    assert result["mbps"] > 0
    assert 1.0 <= result["seconds"] < 3.0
    assert result["pacer_before"] == 30.0


async def test_a_refused_chunk_is_counted_instead_of_raised():
    class AngrySender(FakeSender):
        async def _chunk(self, message, offset, length):
            raise RuntimeError("nope")

    result = await speed.measure(AngrySender(), _message(), streams=3, depth=1, seconds=1.0)

    assert result["failures"] == 3
    assert result["requests"] == 0
    assert result["mbps"] == 0


async def test_the_probe_will_not_open_more_than_sixty_four_workers():
    sender = FakeSender()
    result = await speed.measure(sender, _message(), streams=32, depth=8, seconds=1.0)

    assert result["workers"] == 64
