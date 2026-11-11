from __future__ import annotations

import asyncio

from app.obs.events import EventBus


def test_publish_stamps_sequence_and_keeps_history_window():
    bus = EventBus(history=2)
    bus.publish({"type": "a"})
    bus.publish({"type": "b"})
    bus.publish({"type": "c"})

    recent = bus.recent()
    assert [event["seq"] for event in recent] == [2, 3]
    assert [event["type"] for event in recent] == ["b", "c"]


async def test_stream_since_replays_only_missed_events():
    bus = EventBus()
    bus.publish({"type": "a"})
    bus.publish({"type": "b"})

    stream = bus.stream(since=1)
    assert await anext(stream) == {"type": "b", "seq": 2}
    await stream.aclose()


async def test_stream_since_zero_sends_all_history():
    bus = EventBus()
    bus.publish({"type": "a"})

    stream = bus.stream(since=0)
    assert await anext(stream) == {"type": "a", "seq": 1}
    await stream.aclose()


async def test_stream_receives_live_event_after_history():
    bus = EventBus()
    stream = bus.stream()
    waiter = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    bus.publish({"type": "live"})

    assert await waiter == {"type": "live", "seq": 1}
    await stream.aclose()
