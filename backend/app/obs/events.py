"""Tiny in-process pub/sub used to fan events out to WebSocket clients.

Every event carries a monotonically increasing seq.  A reconnecting client can
pass since and receive only the events it missed instead of replaying the whole
history.  seq is per-process, so it restarts from zero when the application
restarts; clients treat a lower seq as a new stream.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Any

log = logging.getLogger(__name__)


class EventBus:
    def __init__(self, history: int = 200) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._history: deque[dict[str, Any]] = deque(maxlen=history)
        self._seq = 0
        self._dropped = 0

    def publish(self, event: dict[str, Any]) -> None:
        self._seq += 1
        stamped = {**event, "seq": self._seq}
        self._history.append(stamped)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(stamped)
            except asyncio.QueueFull:  # pragma: no cover - slow client
                self._dropped += 1
                if self._dropped == 1 or self._dropped % 100 == 0:
                    log.warning(
                        "dropping events for slow websocket subscriber (total=%d, seq=%d)",
                        self._dropped,
                        self._seq,
                    )

    def recent(self) -> list[dict[str, Any]]:
        return list(self._history)

    async def stream(self, since: int | None = None):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        try:
            history = list(self._history)
            if since is not None:
                history = [event for event in history if event["seq"] > since]
            for event in history:
                yield event
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)
