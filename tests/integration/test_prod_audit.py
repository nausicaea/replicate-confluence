"""Run replicate --execute with the fake ssh, and audit each command per host (rules 1 and 2)."""

from __future__ import annotations

import shlex
from typing import Any

import pytest
from conftest import DEV, DEV_DB, PROD, PROD_DB, FakeSsh

from replicate_confluence import cli
from replicate_confluence.constants import (
    BACKUP_DIR,
    CONFLUENCE_HOME,
    IDENTITY_COMMAND,
    LOCAL_SSH_OPTIONS,
    PROD_SSH_OPTIONS,
    REMOTE_EXIT_GUARD,
    REPLICA_DUMP,
    TARGET_MARKER_FILE,
)

FULL = ["replicate", "-A", "-K", "-D", "--delete-dump", "--execute", "--yes", PROD, PROD_DB, DEV, DEV_DB]
ROLES = {PROD: "PROD", PROD_DB: "PROD_DB", DEV: "DEV", DEV_DB: "DEV_DB"}


def run(fake_ssh: FakeSsh, argv: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    """Run the command line. Return the recorded ssh calls and the error (or None)."""
    fake_ssh.reset()
    try:
        cli.main(argv)
        error = None
    except SystemExit as exc:
        error = str(exc.code)
    return fake_ssh.entries(), error


def host_of(entry: dict[str, Any]) -> str:
    """Return the host of the ssh target user@host."""
    return str(entry["target"]).split("@")[1]


def remote_words(entry: dict[str, Any]) -> list[str]:
    """Return the words of the remote command, without the exit code guard."""
    command = entry["command"]
    assert command.endswith(REMOTE_EXIT_GUARD), command
    return shlex.split(command.removesuffix(REMOTE_EXIT_GUARD))


def is_check(entry: dict[str, Any]) -> bool:
    """Return True for a read-only check (marker file, identity, definer account)."""
    return (
        "machine-id" in entry["command"]
        or "replication-target" in entry["command"]
        or entry["stdin"].lstrip().startswith(("SELECT Host FROM mysql.user", "SHOW GRANTS"))
    )


def assert_production_read_only(entries: list[dict[str, Any]]) -> int:
    """Stop if a command on a production host is not one of the allowed read-only forms."""
    prod_opts = shlex.join(["ssh", *PROD_SSH_OPTIONS])
    count = 0
    for e in entries:
        host = host_of(e)
        if host not in (PROD, PROD_DB):
            continue
        count += 1
        assert e["stdin"] == "", ("no input to production", e)
        words = remote_words(e)
        if words[0] == "rsync":
            assert host == PROD
            src, dst = words[-2], words[-1]
            assert src in (f"{CONFLUENCE_HOME}/attachments/", f"{CONFLUENCE_HOME}/keys/"), src
            assert dst == f"root@{DEV}:{src}", dst  # the destination is the test host
            assert f"--rsh={prod_opts}" in words, words
            assert not any(w.startswith(("--remove-source", "--delete-before-transfer")) for w in words)
        elif words[0] == "scp":
            assert host == PROD_DB
            assert words[1:-2] == PROD_SSH_OPTIONS and words[-1] == f"root@{DEV_DB}:{REPLICA_DUMP}", words
            assert words[-2].startswith(str(BACKUP_DIR)), words
        elif words[:5] == ["bash", "-o", "errexit", "-o", "pipefail"]:
            script = words[-1]
            ok_identity = script.startswith(IDENTITY_COMMAND) and (
                f"root@{DEV}" in script or f"root@{DEV_DB}" in script
            )
            ok_test = script.startswith("test -s ") and " && ls -l " in script
            ok_role = script == f"if [ -e {TARGET_MARKER_FILE} ]; then echo present; else echo absent; fi"
            assert ok_identity or ok_test or ok_role, script
        else:
            raise AssertionError(f"unexpected command on production: {e}")
    return count


def test_full_run_production_read_only(fake_ssh: FakeSsh) -> None:
    """A full run sends only read-only commands to production."""
    entries, error = run(fake_ssh, FULL)
    assert error is None, error
    assert assert_production_read_only(entries) > 0
    assert {host_of(e) for e in entries} == {PROD, PROD_DB, DEV, DEV_DB}
    assert all(e["options"] == LOCAL_SSH_OPTIONS for e in entries)


def test_checks_before_first_change(fake_ssh: FakeSsh) -> None:
    """All safety checks run before the first change on a test host (rule 2)."""
    entries, error = run(fake_ssh, FULL)
    assert error is None, error
    first_change = next(i for i, e in enumerate(entries) if "systemctl stop" in e["command"])
    checks = [i for i, e in enumerate(entries) if is_check(e)]
    assert len(checks) == 8 and max(checks) < first_change, checks


def test_same_host_stops_before_change(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch) -> None:
    """If production sees the test host as itself, the script stops with no change."""
    monkeypatch.setenv("FAKE_SAME_HOST", "1")
    entries, error = run(fake_ssh, FULL)
    assert error and "same host" in error, error
    assert all(is_check(e) for e in entries), [e["command"] for e in entries]


@pytest.mark.parametrize("bad", ["dev:/etc", "root@dev", "dev/x", "-oProxyCommand=x"])
def test_invalid_host_names(fake_ssh: FakeSsh, bad: str) -> None:
    """Invalid host names are refused before anything runs."""
    entries, error = run(fake_ssh, ["replicate", "-A", "--execute", "--yes", PROD, PROD_DB, bad, DEV_DB])
    assert error and not entries, (bad, error)


def test_cross_hosts(fake_ssh: FakeSsh) -> None:
    """The test DB host must not be the production Confluence host."""
    entries, error = run(fake_ssh, ["replicate", "-D", "--execute", "--yes", PROD, PROD_DB, DEV, PROD])
    assert error and "is the production host" in error and not entries, error


def test_swapped_arguments(fake_ssh: FakeSsh) -> None:
    """Fully swapped arguments (the "test" hosts are production) stop before any change."""
    entries, error = run(fake_ssh, ["replicate", "-A", "-K", "-D", "--execute", "--yes", DEV, DEV_DB, PROD, PROD_DB])
    assert error and "Are the arguments in the correct order" in error, error
    assert all(is_check(e) for e in entries), [e["command"] for e in entries]


def test_partly_swapped_arguments(fake_ssh: FakeSsh) -> None:
    """Only the application hosts swapped: also stopped before any change."""
    entries, error = run(fake_ssh, ["replicate", "-A", "--execute", "--yes", DEV, PROD_DB, PROD, DEV_DB])
    assert error
    assert not any("systemctl" in e["command"] or e["command"].startswith("rsync") for e in entries)
    assert all(is_check(e) for e in entries), [e["command"] for e in entries]


def test_missing_marker_file(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch) -> None:
    """A test host without the marker file stops the script, with a hint."""
    monkeypatch.setenv("FAKE_TEST_HOSTS", DEV_DB)
    entries, error = run(fake_ssh, FULL)
    assert error and "touch /etc/confluence-replication-target" in error, error
    assert all(is_check(e) for e in entries)


def test_dry_run_runs_nothing(fake_ssh: FakeSsh, capsys: pytest.CaptureFixture[str]) -> None:
    """The default is a dry run: no ssh command runs (rule 6)."""
    entries, error = run(fake_ssh, [a for a in FULL if a != "--execute"])
    assert error is None and entries == []
    out = capsys.readouterr().out
    assert "Dry run complete" in out and "systemctl stop" in out
