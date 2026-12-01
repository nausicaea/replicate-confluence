"""Unit tests for the retry policy and the SSH command form."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from replicate_confluence.constants import LOCAL_SSH_OPTIONS, REMOTE_EXIT_GUARD
from replicate_confluence.remote import Remote, is_ssh_connection_error
from replicate_confluence.retry import RetryLimitReached, RetryPolicy


class FakeClock:
    """A clock that moves only when the policy sleeps."""

    def __init__(self) -> None:
        """Start at 0."""
        self.now = 0.0
        self.waits: list[float] = []

    def sleep(self, seconds: float) -> None:
        """Move the clock."""
        self.waits.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        """Return the time."""
        return self.now


def flaky(failures: int, code: int = 255) -> Any:
    """Return a function that fails with the exit code for the first calls."""
    calls = {"n": 0}

    def func() -> str:
        """Fail, then succeed."""
        calls["n"] += 1
        if calls["n"] <= failures:
            raise subprocess.CalledProcessError(code, ["ssh"])
        return "ok"

    func.calls = calls  # type: ignore[attr-defined]
    return func


def test_retry_until_success() -> None:
    """The wait time doubles up to the maximum, and the call succeeds."""
    c = FakeClock()
    policy = RetryPolicy(limit=1000, first_wait=2, max_wait=10, sleep=c.sleep, clock=c.clock)
    func = flaky(5)
    assert policy.call(func, is_transient=is_ssh_connection_error, what="x") == "ok"
    assert c.waits == [2, 4, 8, 10, 10]


def test_other_errors_are_not_retried() -> None:
    """A remote exit code (not 255) is a real result."""
    c = FakeClock()
    policy = RetryPolicy(sleep=c.sleep, clock=c.clock)
    func = flaky(1, code=1)
    with pytest.raises(subprocess.CalledProcessError):
        policy.call(func, is_transient=is_ssh_connection_error, what="x")
    assert func.calls["n"] == 1 and c.waits == []


def test_limit() -> None:
    """The policy stops when the errors continue for longer than the limit."""
    c = FakeClock()
    policy = RetryPolicy(limit=30, first_wait=2, max_wait=60, sleep=c.sleep, clock=c.clock)
    with pytest.raises(RetryLimitReached, match="more than 30 s"):
        policy.call(flaky(100), is_transient=is_ssh_connection_error, what="ssh root@h")
    assert sum(c.waits) <= 30


def test_ssh_command_form() -> None:
    """Each ssh call has the timeout options and the exit code guard."""
    seen: list[list[str]] = []

    def runner(args: Any, **_: Any) -> str:
        """Record the arguments."""
        seen.append(list(args))
        return ""

    Remote("h", "root", runner).run(["echo", "a b"])
    assert seen == [["ssh", *LOCAL_SSH_OPTIONS, "root@h", "echo 'a b'" + REMOTE_EXIT_GUARD]]


@pytest.mark.parametrize(("remote_code", "local_code"), [(0, 0), (1, 1), (255, 254)])
def test_exit_guard(remote_code: int, local_code: int) -> None:
    """The guard changes a remote exit code 255 to 254, and keeps all other codes."""
    res = subprocess.run(["bash", "-c", f"(exit {remote_code})" + REMOTE_EXIT_GUARD])
    assert res.returncode == local_code
