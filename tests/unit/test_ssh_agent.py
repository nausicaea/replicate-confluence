"""Authentication failures and the SSH agent: no blind retries (fail2ban)."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from replicate_confluence.remote import Remote, is_ssh_connection_error
from replicate_confluence.retry import RetryPolicy
from replicate_confluence.ssh_agent import SshAgent, SshAuthFailed, is_auth_failure

DENIED = subprocess.CalledProcessError(255, ["ssh"], "", "root@h: Permission denied (publickey).\n")
TIMEOUT = subprocess.CalledProcessError(255, ["ssh"], "", "ssh: connect to host h port 22: Connection timed out\n")


def runner_with(results: list[Any]) -> tuple[Any, list[int]]:
    """Return a runner that raises or returns the next result, and the list of its calls."""
    calls: list[int] = []

    def run(args: Any, **_: Any) -> str:
        """Give the next result."""
        calls.append(1)
        result = results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return str(result)

    return run, calls


def agent(states: list[bool], had_keys: bool = True) -> SshAgent:
    """Return an agent whose check gives the states (the last state stays)."""

    def check() -> bool:
        """Give the next state."""
        return states.pop(0) if len(states) > 1 else states[0]

    return SshAgent(had_keys=had_keys, check=check, sleep=lambda _s: None)


def test_classification() -> None:
    """Permission denied is an authentication failure, not a connection error."""
    assert is_auth_failure(DENIED) and not is_ssh_connection_error(DENIED)
    assert is_ssh_connection_error(TIMEOUT) and not is_auth_failure(TIMEOUT)
    assert not is_auth_failure(subprocess.CalledProcessError(1, ["ssh"], "", "Permission denied ("))


def test_locked_agent_waits_without_connection(capsys: pytest.CaptureFixture[str]) -> None:
    """The agent is locked before the call: the script waits locally, then connects one time."""
    run, calls = runner_with(["ok"])
    remote = Remote("h", "root", run, retry_policy=RetryPolicy(), agent=agent([False, False, True]))
    assert remote.run(["true"]) == "ok"
    assert len(calls) == 1
    assert "the SSH agent has no keys" in capsys.readouterr().err


def test_agent_locks_during_the_call() -> None:
    """One authentication failure, the agent is locked: wait, then one more attempt."""
    run, calls = runner_with([DENIED, "ok"])
    remote = Remote("h", "root", run, retry_policy=RetryPolicy(), agent=agent([True, False, True]))
    assert remote.run(["true"]) == "ok"
    assert len(calls) == 2


@pytest.mark.parametrize("ssh_agent", [None, "unlocked", "no-keys-at-start"])
def test_auth_failure_stops_at_once(ssh_agent: str | None) -> None:
    """An authentication failure with an unlocked agent (or without an agent) stops after one attempt."""
    run, calls = runner_with([DENIED, "ok"])
    the_agent = {"unlocked": agent([True]), "no-keys-at-start": agent([False], had_keys=False), None: None}[ssh_agent]
    remote = Remote("h", "root", run, retry_policy=RetryPolicy(sleep=lambda _s: None), agent=the_agent)
    with pytest.raises(SshAuthFailed, match=r"Permission denied \(publickey\).*does not try again.*fail2ban"):
        remote.run(["true"])
    assert len(calls) == 1


def test_connection_errors_still_retry() -> None:
    """A connection error (timeout) still makes the script try again."""
    run, calls = runner_with([TIMEOUT, TIMEOUT, "ok"])
    remote = Remote("h", "root", run, retry_policy=RetryPolicy(sleep=lambda _s: None), agent=agent([True]))
    assert remote.run(["true"]) == "ok"
    assert len(calls) == 3


def test_subprocess_runner_keeps_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    """The runner shows the standard error and puts it in the error."""
    from replicate_confluence.runner import subprocess_runner

    with pytest.raises(subprocess.CalledProcessError) as info:
        subprocess_runner(["bash", "-c", "echo 'Permission denied (publickey).' >&2; exit 255"], quiet=True)
    assert is_auth_failure(info.value)
    assert "Permission denied" in capsys.readouterr().err
