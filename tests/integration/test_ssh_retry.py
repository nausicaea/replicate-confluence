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
    with pytest.raises(
        SystemExit, match=r"connection or authentication error for more than 600 s.*SSH agent is locked"
    ):
        cli.main([*OPTIONS, "--retry-limit", "600", *HOSTS])
    assert not any("systemctl" in e["command"] for e in fake_ssh.entries())


def test_remote_error_is_not_retried(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote exit code other than 255 stops the script at once."""
    monkeypatch.setenv("FAKE_TEST_HOSTS", "")
    with pytest.raises(SystemExit, match="does not have"):
        cli.main([*OPTIONS, *HOSTS])
