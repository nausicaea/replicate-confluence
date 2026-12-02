"""Connection errors (ssh exit code 255) during a replicate run."""

from __future__ import annotations

import json

import pytest
from conftest import DEV, DEV_DB, PROD, PROD_DB, FakeSsh, RemoteDirs

from replicate_confluence import cli

OPTIONS = ["replicate", "-A", "-K", "-D", "--execute", "--yes"]
HOSTS = [PROD, PROD_DB, DEV, DEV_DB]


@pytest.fixture
def instant_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the waits between the attempts zero."""
    import time

    monkeypatch.setattr(time, "sleep", lambda _s: None)


def test_read_only_checks_retry(
    fake_ssh: FakeSsh, remote_dirs: RemoteDirs, monkeypatch: pytest.MonkeyPatch, instant_retry: None
) -> None:
    """Connection errors in the checks: the script tries again and completes."""
    faults = [
        {"match": "confluence-replication-target", "times": 3},
        {"match": "machine-id", "times": 2, "when": "after"},
        {"match": "rsync", "times": 2, "when": "after"},
    ]
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps(faults))
    cli.main([*OPTIONS, "--remote-dir", str(remote_dirs.base), *HOSTS])
    entries = fake_ssh.entries()
    assert sum(1 for e in entries if e.get("fault")) == 7
    assert entries[-1]["exit"] == 0


def test_retry_limit(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch, instant_retry: None) -> None:
    """If the connection errors continue, the script stops with a clear error and no change."""
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps([{"match": "machine-id", "times": 1000}]))
    clock = iter(range(0, 100000, 100))
    import time

    monkeypatch.setattr(time, "monotonic", lambda: float(next(clock)))
    with pytest.raises(SystemExit, match="connection error for more than 600 s"):
        cli.main([*OPTIONS, "--retry-limit", "600", *HOSTS])
    assert not any("systemctl" in e["command"] for e in fake_ssh.entries())


def test_remote_error_is_not_retried(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote exit code other than 255 stops the script at once."""
    monkeypatch.setenv("FAKE_TEST_HOSTS", "")
    with pytest.raises(SystemExit, match="does not have"):
        cli.main([*OPTIONS, *HOSTS])


def test_auth_failure_does_not_hammer_the_server(
    fake_ssh: FakeSsh, remote_dirs: RemoteDirs, monkeypatch: pytest.MonkeyPatch, instant_retry: None
) -> None:
    """Authentication failures (no agent): one attempt only, then the script stops with the --resume hint."""
    from replicate_confluence.ssh_agent import SshAgent

    monkeypatch.setattr(SshAgent, "detect", classmethod(lambda cls: cls(had_keys=False)))
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps([{"match": "has-session", "times": 100, "when": "auth"}]))
    with pytest.raises(SystemExit, match="does not try again"):
        cli.main([*OPTIONS, "--remote-dir", str(remote_dirs.base), *HOSTS])
    assert sum(1 for e in fake_ssh.entries() if e.get("fault") == "auth") == 1


def test_locked_agent_during_run(
    fake_ssh: FakeSsh, remote_dirs: RemoteDirs, monkeypatch: pytest.MonkeyPatch, instant_retry: None
) -> None:
    """The agent locks during a poll: one failure, the script waits for the agent, then the run completes."""
    from replicate_confluence.ssh_agent import SshAgent

    # Unlocked, then locked after the first authentication failure, then unlocked again.
    states = iter([True] * 1000)
    locked = {"polls": 0}

    def check() -> bool:
        """Report a locked agent two times after the first authentication failure."""
        if any(e.get("fault") == "auth" for e in fake_ssh.entries()) and locked["polls"] < 2:
            locked["polls"] += 1
            return False
        return next(states)

    monkeypatch.setattr(SshAgent, "detect", classmethod(lambda cls: cls(had_keys=True, check=check)))
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps([{"match": "has-session", "times": 1, "when": "auth"}]))
    cli.main([*OPTIONS, "--remote-dir", str(remote_dirs.base), *HOSTS])
    assert sum(1 for e in fake_ssh.entries() if e.get("fault") == "auth") == 1
    assert locked["polls"] == 2
