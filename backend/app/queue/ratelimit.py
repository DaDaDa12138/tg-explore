"""Per-destination spacing plus an account-wide token bucket."""
from __future__ import annotations

import asyncio
import time
from collections import deque


class RateLimiter:
    def __init__(self, per_dest_rate: float = 0.5, per_account_rate: float = 20 / 60) -> None:
        self.per_dest_rate = max(per_dest_rate, 0.05)
        self.per_account_rate = max(per_account_rate, 0.01)
        self._next_allowed: dict[int, float] = {}
        self._account_events: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self, dst_channel_id: int) -> None:
        interval = 1.0 / self.per_dest_rate
        async with self._lock:
            now = time.monotonic()
            start = max(now, self._next_allowed.get(dst_channel_id, 0.0))
            self._next_allowed[dst_channel_id] = start + interval

            # Account-wide sliding window.
            window = 60.0
            while self._account_events and now - self._account_events[0] > window:
                self._account_events.popleft()
            if len(self._account_events) >= max(1, int(self.per_account_rate * 60)):
                wait_until = self._account_events[0] + window
                start = max(start, wait_until)
            self._account_events.append(start)
        delay = start - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    def penalise(self, dst_channel_id: int, seconds: float) -> None:
        """Push the destination's next slot after a FloodWait/SlowMode."""
        self._next_allowed[dst_channel_id] = max(
            self._next_allowed.get(dst_channel_id, 0.0), time.monotonic() + seconds
        )
