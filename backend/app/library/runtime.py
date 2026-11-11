"""Account isolation for library work.

A library is bound to exactly one Telegram account.  Every upload, read,
verify and delete must run inside that account's runtime; a mismatch is a
programming error, not something to paper over by using whichever runtime
happens to be available.
"""

from __future__ import annotations

from typing import Any


class AccountMismatch(RuntimeError):
    """The runtime returned for a library belongs to another account."""


def library_runtime(runtimes: Any, account_id: int) -> Any:
    runtime = runtimes.get(int(account_id))
    if runtime is None:
        return None
    actual = getattr(runtime, "account_id", None)
    if actual is not None and int(actual) != int(account_id):
        raise AccountMismatch(
            f"runtime account {int(actual)} does not match library account {int(account_id)}"
        )
    return runtime
