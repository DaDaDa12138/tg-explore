"""Drop the transport warnings that are not news.

Telethon's connection layer warns every time a socket is closed under it
(`Server closed the connection: 0 bytes read on a total of 8 expected bytes`) and
reconnects by itself a second later. A handful a day is normal, and they were the
only WARNING lines in a 24 hour log apart from the ones that mattered, which makes
the warning count useless as a signal.

The records are still counted: the maintenance pass logs one line whenever the tally
is not zero, so a socket that keeps dropping shows up as a number instead of as
noise. Only warnings from telethon transport loggers are affected, and only the
known-benign prefixes.
"""
from __future__ import annotations

import logging
import threading
from typing import Iterable, Sequence

NOISE: tuple[tuple[str, str], ...] = (
    ("telethon.network.connection.connection", "Server closed the connection"),
    ("telethon.network.connection.connection", "Disconnected"),
)


class TransportNoise(logging.Filter):
    """Keep a tally of benign transport warnings instead of writing them out."""

    def __init__(self, noise: Iterable[tuple[str, str]] = NOISE) -> None:
        super().__init__()
        self.noise: Sequence[tuple[str, str]] = tuple(noise)
        self._lock = threading.Lock()
        self.dropped = 0

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING:
            return True
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not kill logging
            return True
        for name, prefix in self.noise:
            if record.name == name and message.startswith(prefix):
                with self._lock:
                    self.dropped += 1
                return False
        return True


_filter = TransportNoise()


def install(handler: logging.Handler) -> logging.Handler:
    """Attach the filter to a handler; filters on handlers see every record."""
    if _filter not in handler.filters:
        handler.addFilter(_filter)
    return handler


def take() -> int:
    """Return how many lines were dropped since the last call and reset the tally."""
    with _filter._lock:
        count, _filter.dropped = _filter.dropped, 0
    return count


class HealthCheckNoise(logging.Filter):
    """Drop the access line the container health check writes every 30 seconds.

    uvicorn.access owns a handler and does not propagate to the root logger, so
    the transport filter above never sees these records. Only /healthz is
    removed; every other request still reaches the access log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access":
            return True
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        return str(args[2]).split("?", 1)[0] != "/healthz"


_access_filter = HealthCheckNoise()


def install_access() -> logging.Logger:
    """Attach the health-check filter to uvicorn's access logger once."""
    logger = logging.getLogger("uvicorn.access")
    if _access_filter not in logger.filters:
        logger.addFilter(_access_filter)
    return logger
