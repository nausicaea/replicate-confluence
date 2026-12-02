"""Run replicate --execute with the fake ssh, and audit each command per host (rules 1 and 2)."""

from __future__ import annotations

import base64
import pathlib
import re
import shlex
from typing import Any

import pytest
from conftest import DEV, DEV_DB, PROD, PROD_DB, FakeSsh, RemoteDirs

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

HOSTS = [PROD, PROD_DB, DEV, DEV_DB]
RSYNC_OPTIONS = {"--archive", "--delete", "--partial", "--times", "--stats", "--human-readable", "--dry-run"}
FULL_OPTIONS = ["replicate", "-A", "-K", "-D", "--delete-dump", "--execute", "--yes"]


@pytest.fixture
def full(remote_dirs: RemoteDirs) -> list[str]:
    """Return the command line of a full run, with the local remote directory."""
    return [*FULL_OPTIONS, "--remote-dir", str(remote_dirs.base), *HOSTS]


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
    """Return True for a read-only check (marker file, identity, definer account, tools)."""
    return (
        "machine-id" in entry["command"]
        or "replication-target" in entry["command"]
        or "command -v" in entry["command"]
        or entry["stdin"].lstrip().startswith(("SELECT Host FROM mysql.user", "SHOW GRANTS"))
    )


def assert_allowed_rsync(host: str, words: list[str]) -> None:
    """Stop if the rsync command is not an allowed copy from production to the test host."""
    prod_opts = shlex.join(["ssh", *PROD_SSH_OPTIONS])
    assert words[0] == "rsync", words
    src, dst = words[-2], words[-1]
    options = words[1:-2]
    assert f"--rsh={prod_opts}" in options, words
    # Only these options: nothing that deletes or changes files on the sender (production).
    for option in options:
        if option.startswith("--rsync-path="):
            # The receiver (on the test host) runs under flock, with a lock in the run directory.
            lock = shlex.split(option.removeprefix("--rsync-path="))
            assert lock[0] == "flock" and lock[2] == "rsync" and lock[1].endswith(".lock"), option
        else:
            assert option in RSYNC_OPTIONS or option.startswith("--rsh="), option
    if host == PROD:
        assert src in (f"{CONFLUENCE_HOME}/attachments/", f"{CONFLUENCE_HOME}/keys/"), src
        assert dst == f"root@{DEV}:{src}", dst  # the destination is the test host
    else:
        assert host == PROD_DB
        assert src.startswith(str(BACKUP_DIR)) and dst == f"root@{DEV_DB}:{REPLICA_DUMP}", words


def classify_production_command(entry: dict[str, Any], remote_dir: str) -> str:
    """Return the kind of an allowed command on production. Stop for all other commands.

    Copy method A: rsync runs as a tmux job in a temporary run directory on
    production. The only changes on production are in <remote dir>/<run ID>
    (job script, log, status, claim, flock lock, tmux socket) and the
    base directory <remote dir>.
    """
    host = host_of(entry)
    assert entry["stdin"] == "", ("no input to production", entry)
    words = remote_words(entry)
    if words[0] == "rsync":  # only an rsync dry run runs directly
        assert "--dry-run" in words, words
        assert_allowed_rsync(host, words)
        return "rsync-dry-run"
    assert words[:5] == ["bash", "-o", "errexit", "-o", "pipefail"] and words[5] == "-c", words
    script = words[-1]
    run_dir = re.escape(remote_dir) + r"/[0-9]{8}-[0-9]{6}-[0-9a-f]{4}"
    if script == f"if [ -e {TARGET_MARKER_FILE} ]; then echo present; else echo absent; fi":
        return "role-check"
    if script.startswith(IDENTITY_COMMAND):
        assert f"root@{DEV}" in script or f"root@{DEV_DB}" in script, script
        return "identity-check"
    if script.startswith("missing=; for t in "):
        return "tools-check"
    if script.startswith("test -s ") and " && ls -l " in script:
        return "dump-check"
    if re.fullmatch(rf"umask 077; mkdir -p {re.escape(remote_dir)}; mkdir -p {run_dir}", script):
        return "run-dir"
    if "new-session" in script:
        assert re.match(rf"trap '' HUP PIPE; umask 077; cd {run_dir}; ", script), script
        encoded = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", script)
        assert encoded, script
        job = base64.b64decode(encoded.group(1)).decode().splitlines()
        assert job[0] == "set -o errexit -o pipefail" and len(job) == 2, job
        assert_allowed_rsync(host, shlex.split(job[1]))
        return "rsync-job"
    if "has-session" in script:
        assert re.match(rf"cd {run_dir} 2>/dev/null \|\| ", script), script
        assert " rm " not in script and " mv " not in script, script
        return "job-status"
    if re.match(rf"if cd {run_dir} 2>/dev/null; then ", script):
        assert re.search(rf"; rm -rf -- {run_dir}; ", script), script
        return "cleanup"
    raise AssertionError(f"unexpected command on production: {entry}")


def test_full_run_production_commands(fake_ssh: FakeSsh, remote_dirs: RemoteDirs, full: list[str]) -> None:
    """A full run sends only the allowed commands to production (rule 1, copy method A)."""
    entries, error = run(fake_ssh, full)
    assert error is None, error
    kinds = [classify_production_command(e, str(remote_dirs.base)) for e in entries if host_of(e) in (PROD, PROD_DB)]
    assert kinds.count("rsync-job") == 3 and kinds.count("cleanup") == 2 and "rsync-dry-run" not in kinds
    assert {host_of(e) for e in entries} == {PROD, PROD_DB, DEV, DEV_DB}
    assert all(e["options"] == LOCAL_SSH_OPTIONS for e in entries)
    copies = [t for t in remote_dirs.tools() if t["tool"] == "rsync"]
    assert sorted(t["host"] for t in copies) == [PROD, PROD, PROD_DB]
    # After success, nothing of the run stays on production.
    for host in (PROD, PROD_DB):
        assert remote_dirs.is_clean(host)


def test_rsync_dry_run_makes_no_file_on_production(fake_ssh: FakeSsh, remote_dirs: RemoteDirs) -> None:
    """An rsync dry run (without -D) runs rsync directly: no run directory and no job on production."""
    entries, error = run(
        fake_ssh,
        ["replicate", "-A", "-K", "--rsync-dry-run", "--execute", "--remote-dir", str(remote_dirs.base), *HOSTS],
    )
    assert error is None, error
    kinds = [classify_production_command(e, str(remote_dirs.base)) for e in entries if host_of(e) in (PROD, PROD_DB)]
    assert kinds.count("rsync-dry-run") == 2 and not {"run-dir", "rsync-job", "cleanup"} & set(kinds), kinds
    assert not remote_dirs.host(PROD).exists()


def test_checks_before_first_change(fake_ssh: FakeSsh, full: list[str]) -> None:
    """All safety checks run before the first change on a test host (rule 2). The lock is the first change."""
    entries, error = run(fake_ssh, full)
    assert error is None, error
    first_change = next(i for i, e in enumerate(entries) if not is_check(e))
    assert "ln -sn" in entries[first_change]["command"], entries[first_change]
    checks = [i for i, e in enumerate(entries) if is_check(e)]
    assert len(checks) == 12 and max(checks) < first_change, checks


def test_same_host_stops_before_change(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch, full: list[str]) -> None:
    """If production sees the test host as itself, the script stops with no change."""
    monkeypatch.setenv("FAKE_SAME_HOST", "1")
    entries, error = run(fake_ssh, full)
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


def test_missing_marker_file(fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch, full: list[str]) -> None:
    """A test host without the marker file stops the script, with a hint."""
    monkeypatch.setenv("FAKE_TEST_HOSTS", DEV_DB)
    entries, error = run(fake_ssh, full)
    assert error and "touch /etc/confluence-replication-target" in error, error
    assert all(is_check(e) for e in entries)


def test_dry_run_runs_nothing(fake_ssh: FakeSsh, capsys: pytest.CaptureFixture[str], full: list[str]) -> None:
    """The default is a dry run: no ssh command runs (rule 6)."""
    entries, error = run(fake_ssh, [a for a in full if a != "--execute"])
    assert error is None and entries == []
    out = capsys.readouterr().out
    assert "Dry run complete" in out and "systemctl stop" in out


def test_full_run_jobs_and_cleanup(fake_ssh: FakeSsh, remote_dirs: RemoteDirs, full: list[str]) -> None:
    """The changing steps run as jobs on the test hosts, each one time; after success, nothing stays."""
    entries, error = run(fake_ssh, full)
    assert error is None, error
    starts = [e for e in entries if "new-session" in e["command"]]
    assert {host_of(e) for e in starts} == {PROD, PROD_DB, DEV, DEV_DB}
    tools = remote_dirs.tools()
    sql = [t["stdin"] for t in tools if t["tool"] == "mysql" and t["host"] == DEV_DB]
    assert any("DROP DATABASE IF EXISTS `confluence`" in s for s in sql)
    assert any("CREATE DEFINER = `confluence`@`10.0.0.3` PROCEDURE" in s for s in sql)
    assert any("DEFINER=`confluence`@`10.0.0.3`" in s and "TRIGGER" in s for s in sql)
    assert any("UPDATE `PLUGIN_SETTING`" in s for s in sql)
    assert [t["tool"] for t in tools if t["host"] == DEV] == ["pgrep"]
    for host in (DEV, DEV_DB):
        assert remote_dirs.is_clean(host)


def test_second_run_stops_at_lock(fake_ssh: FakeSsh, remote_dirs: RemoteDirs, full: list[str]) -> None:
    """A second run stops at the lock of an active run, before any change."""
    for host in (DEV, DEV_DB):
        remote_dirs.host(host).mkdir(parents=True, exist_ok=True)
        (remote_dirs.host(host) / "lock").symlink_to("other-run")
    entries, error = run(fake_ssh, full)
    assert error and "has the lock of the run other-run" in error, error
    assert not any("systemctl" in e["command"] or "new-session" in e["command"] for e in entries)


def test_failed_job_keeps_logs_and_lock(
    fake_ssh: FakeSsh,
    remote_dirs: RemoteDirs,
    full: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a failure, the run directory, the logs and the lock stay, and the script shows them."""
    monkeypatch.setenv("FAKE_TOOL_FAIL", "gunzip:1")
    _, error = run(fake_ssh, full)
    assert error and "db-import" in error and "failed with exit code 1" in error, error
    err = capsys.readouterr().err
    assert "The lock stays on the test hosts" in err and "/lock" in err
    run_dirs = [d for d in remote_dirs.host(DEV_DB).iterdir() if d.is_dir() and not d.is_symlink()]
    assert len(run_dirs) == 1 and (run_dirs[0] / "db-import.log").exists()
    assert (remote_dirs.host(DEV_DB) / "lock").is_symlink()


def test_lock_on_one_host_only(fake_ssh: FakeSsh, remote_dirs: RemoteDirs, full: list[str]) -> None:
    """If only DEV_DB has the lock of another run, the script removes its new lock on DEV again."""
    remote_dirs.host(DEV_DB).mkdir(parents=True)
    (remote_dirs.host(DEV_DB) / "lock").symlink_to("other-run")
    _, error = run(fake_ssh, full)
    assert error and f"{DEV_DB} has the lock of the run other-run" in error, error
    assert list(remote_dirs.host(DEV).iterdir()) == []
    assert (remote_dirs.host(DEV_DB) / "lock").readlink() == pathlib.Path("other-run")
