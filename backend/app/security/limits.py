"""Process-local brute-force guard for the admin login.

The app runs as a single uvicorn worker behind the single-instance lock (see
`app/system/lock.py`), so a plain dict is enough: there is no second worker to
share counters with, and losing them on a restart only hands an attacker one
extra window instead of permanent access.

The key is the lower-cased username rather than the client IP: the container is
only reachable through the reverse proxy, so every request carries the proxy
address in `request.client.host`, and keying on that would lock out every user
at once. Keying on the username still stops password/TOTP guessing, and the
lockout is capped so a deliberate lockout cannot last forever.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

# Failures that are remembered before the first lockout, and how long a failure
# stays relevant.
MAX_FAILURES = 5
WINDOW = 15 * 60.0
# First lockout, doubled on every further failure, capped.
FIRST_LOCKOUT = 60.0
MAX_LOCKOUT = 15 * 60.0
# Keys are usernames; a handful is all a real deployment needs. The cap keeps a
# spray of made-up usernames from growing the dict without bound.
MAX_KEYS = 1024


@dataclass
class _Entry:
    failures: list[float] = field(default_factory=list)
    until: float = 0.0


class LoginThrottle:
    """Counts failed logins per key and hands out lockout windows."""

    def __init__(
        self,
        *,
        max_failures: int = MAX_FAILURES,
        window: float = WINDOW,
        first_lockout: float = FIRST_LOCKOUT,
        max_lockout: float = MAX_LOCKOUT,
        max_keys: int = MAX_KEYS,
        clock=time.monotonic,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window = float(window)
        self.first_lockout = float(first_lockout)
        self.max_lockout = float(max_lockout)
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    # -- read -------------------------------------------------------------
    def retry_after(self, key: str) -> float:
        """Seconds the caller still has to wait, or 0 when it may try."""
        entry = self._entries.get(self._key(key))
        if entry is None:
            return 0.0
        left = entry.until - self._clock()
        return left if left > 0 else 0.0

    def failures(self, key: str) -> int:
        """Failures still inside the window (for tests and log lines)."""
        entry = self._entries.get(self._key(key))
        if entry is None:
            return 0
        self._prune(entry, self._clock())
        return len(entry.failures)

    # -- write ------------------------------------------------------------
    def record_failure(self, key: str) -> float:
        """Remember one failure; return the lockout it just triggered (0 if none)."""
        now = self._clock()
        entry = self._entries.setdefault(self._key(key), _Entry())
        self._prune(entry, now)
        entry.failures.append(now)
        over = len(entry.failures) - self.max_failures
        if over < 0:
            return 0.0
        lockout = min(self.first_lockout * (2 ** over), self.max_lockout)
        entry.until = now + lockout
        self._trim()
        return lockout

    def reset(self, key: str) -> None:
        """Forget a key entirely — a successful login proves the caller."""
        self._entries.pop(self._key(key), None)

    def clear(self) -> None:
        self._entries.clear()

    # -- internals --------------------------------------------------------
    @staticmethod
    def _key(key: str) -> str:
        return (key or "").strip().lower()

    def _prune(self, entry: _Entry, now: float) -> None:
        if not entry.failures:
            return
        cutoff = now - self.window
        entry.failures = [stamp for stamp in entry.failures if stamp >= cutoff]

    def _trim(self) -> None:
        if len(self._entries) <= self.max_keys:
            return
        now = self._clock()
        for key in [k for k, e in self._entries.items() if e.until < now and not e.failures]:
            self._entries.pop(key, None)
        if len(self._entries) <= self.max_keys:
            return
        # Still too many: drop the least recently failed keys.
        ordered = sorted(self._entries.items(), key=lambda kv: (kv[1].failures[-1] if kv[1].failures else 0.0))
        for key, _ in ordered[: len(self._entries) - self.max_keys]:
            self._entries.pop(key, None)
