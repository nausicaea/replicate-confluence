"""Retries after connection errors, with an increasing wait time and a total limit."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")

DEFAULT_RETRY_LIMIT = 1800.0


class RetryLimitReached(RuntimeError):
    """The connection errors continued for longer than the retry limit."""


@dataclass
class RetryPolicy:
    """Try an operation again after a connection error.

    The wait time starts at first_wait and doubles after each error, up to
    max_wait. If the errors continue for longer than limit seconds, stop with
    RetryLimitReached. The clock is time.monotonic: on Linux and macOS, it does
    not count the time in sleep mode. Thus, sleep mode of the computer does not
    use the limit.
    """

    limit: float = DEFAULT_RETRY_LIMIT
    first_wait: float = 2.0
    max_wait: float = 60.0
    sleep: Callable[[float], None] = field(default=lambda seconds: time.sleep(seconds))
    clock: Callable[[], float] = field(default=lambda: time.monotonic())

    def call(
        self,
        func: Callable[[], T],
        *,
        is_transient: Callable[[BaseException], bool],
        what: str,
        error_name: str = "connection error",
        hint: str = "",
    ) -> T:
        """Call func. After a transient error, wait and call it again.

        Other errors go to the caller at once. "what" names the operation in
        the warnings, for example "ssh root@dev.example.com". error_name names
        the transient error, and hint (if set) comes after the first warning
        and in the final error.
        """
        start: float | None = None
        wait = self.first_wait
        while True:
            try:
                return func()
            except Exception as exc:
                if not is_transient(exc):
                    raise
                now = self.clock()
                if start is None:
                    start = now
                if now - start + wait > self.limit:
                    raise RetryLimitReached(
                        f"{what}: {error_name} for more than {self.limit:.0f} s (last error: {describe(exc)}). "
                        + (hint + " " if hint else "")
                        + "Make sure that the network is available, then try again."
                    ) from exc
                first = wait == self.first_wait
                print(
                    f"WARNING: {what}: {error_name} ({describe(exc)}). Try again in {wait:.0f} s."
                    + (f" {hint}" if hint and first else ""),
                    file=sys.stderr,
                    flush=True,
                )
                self.sleep(wait)
                wait = min(wait * 2, self.max_wait)


def describe(exc: BaseException) -> str:
    """Return a short text for a connection error."""
    returncode = getattr(exc, "returncode", None)
    if returncode is not None:
        return f"exit code {returncode}"
    return f"{type(exc).__name__}: {exc}"
