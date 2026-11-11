"""Keep the application log on the data volume, not only in the container.

The container is recreated on every deploy, so `docker logs` only ever shows the run
that is happening right now: an error from yesterday is gone by the time anyone asks
whether anything broke. A rotating file on /data survives the container, and it is the
only way an audit can look further back than the current process.

Deliberately small: 2 MB per file and five files, so the whole history costs 12 MB of a
volume that already holds gigabytes of media.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.obs import logfilter

NAME = "tgcopy.log"
MAX_BYTES = 2 * 1024 * 1024
BACKUPS = 5
FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

_handler: RotatingFileHandler | None = None
_path: Path | None = None


def path_for(data_dir: str | Path) -> Path:
    return Path(data_dir) / "logs" / NAME


def install(data_dir: str | Path) -> Path | None:
    """Attach a rotating handler for `data_dir`, replacing any previous one."""
    global _handler, _path
    target = path_for(data_dir)
    if _handler is not None and _path == target:
        return target
    detach()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(target, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    except OSError as exc:
        # A read-only volume must not stop the app from starting.
        logging.getLogger("tgcopy").warning("cannot write %s: %s", target, exc)
        return None
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(FORMAT))
    logfilter.install(handler)
    logging.getLogger().addHandler(handler)
    _handler, _path = handler, target
    return target


def detach() -> None:
    global _handler, _path
    if _handler is not None:
        logging.getLogger().removeHandler(_handler)
        _handler.close()
    _handler, _path = None, None
