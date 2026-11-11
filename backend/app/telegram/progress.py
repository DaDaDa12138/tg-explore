"""Attribute a transfer byte to the delivery that caused it.

The sender reports progress through one account-wide callback, while up to
WORKER_CONCURRENCY deliveries share that sender. A comment thread's watchdog has
to know whether *its* albums are moving, not whether the account is busy, so the
queue worker tags its task with the delivery id and every callback made inside
that task -- including the tasks spawned for parallel download streams, which
inherit the context -- reads the tag back.

Lives in its own module because both the runtime and the worker import it, and
they already import each other.
"""
from __future__ import annotations

from contextvars import ContextVar

THREAD_OWNER: ContextVar[int | None] = ContextVar("thread_owner", default=None)
