"""Single-instance guard.

Every running process polls every source channel and owns its own delivery queue.
Two of them against the same data directory means duplicated posts and, with
SQLite, a real chance of corruption. An exclusive `flock` on a file inside the data
volume makes the second start fail loudly instead.
"""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


class InstanceLock:
    def __init__(self, path: Path, enabled: bool = True) -> None:
        self.path = Path(path)
        self.enabled = enabled
        self.owner = ""
        self._handle = None

    def acquire(self) -> bool:
        if not self.enabled:
            log.warning("single-instance lock disabled (ALLOW_MULTI_INSTANCE is on)")
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.seek(0)
            self.owner = handle.read().strip()
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\n")
        handle.flush()
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None
