"""--resume: a new local process continues a run (acceptance criteria of goal 1)."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from conftest import DEV, DEV_DB, PROD, PROD_DB, FakeSsh, RemoteDirs

from replicate_confluence import cli
from replicate_confluence.jobs import JobHost

HOSTS = [PROD, PROD_DB, DEV, DEV_DB]
OPTIONS = ["replicate", "-A", "-K", "-D", "--delete-dump", "--execute", "--yes"]


@pytest.fixture
def argv(remote_dirs: RemoteDirs) -> list[str]:
    """Return the command line of a full run."""
    return [*OPTIONS, "--remote-dir", str(remote_dirs.base), *HOSTS]


def only_run_id(journal_dir: pathlib.Path) -> str:
    """Return the run ID of the only journal."""
    journals = list(journal_dir.glob("*.json"))
    assert len(journals) == 1, journals
    return journals[0].stem


def calls(fake_ssh: FakeSsh, text: str) -> list[dict[str, Any]]:
    """Return the ssh calls whose command contains the text (without connection errors)."""
    return [e for e in fake_ssh.entries() if text in e["command"] and not e.get("fault")]


def test_resume_after_failed_import(
    fake_ssh: FakeSsh,
    remote_dirs: RemoteDirs,
    private_state_dir: pathlib.Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The import fails; --resume skips the complete steps, starts the import again, and completes."""
    monkeypatch.setenv("FAKE_TOOL_FAIL", "gunzip:1")
    with pytest.raises(SystemExit, match="db-import"):
        cli.main(argv)
    run_id = only_run_id(private_state_dir)
    journal = json.loads((private_state_dir / f"{run_id}.json").read_text())
    assert journal["completed"] == ["rsync-attachments", "rsync-keys", "dump-copy"]
    assert f"--resume {run_id}" in capsys.readouterr().err

    # A new run without --resume stops at the lock.
    fake_ssh.reset()
    monkeypatch.delenv("FAKE_TOOL_FAIL")
    with pytest.raises(SystemExit, match=f"has the lock of the run {run_id}"):
        cli.main(argv)

    fake_ssh.reset()
    cli.main([*argv[:-4], "--resume", run_id, *argv[-4:]])
    assert not [e for e in calls(fake_ssh, "new-session") if "-rsync-" in e["command"]]  # complete copies: skipped
    assert len(calls(fake_ssh, "systemctl stop")) == 1  # stop always runs again
    gunzips = [t for t in remote_dirs.tools() if t["tool"] == "gunzip"]
    assert len(gunzips) == 2  # the failed import and the new import
    assert not list(private_state_dir.glob("*.json"))  # the journal is deleted after success
    for host in (PROD, PROD_DB, DEV, DEV_DB):
        assert remote_dirs.is_clean(host)


def test_resume_finds_running_import(
    fake_ssh: FakeSsh,
    remote_dirs: RemoteDirs,
    private_state_dir: pathlib.Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: None,
) -> None:
    """The local process stops while the import runs; --resume waits for the same job. The import runs once."""
    monkeypatch.setenv("FAKE_TOOL_SLEEP", "gunzip:1.5")
    original_wait = JobHost.wait

    def stop_during_import(self: JobHost, step: str, *, found: bool = False) -> None:
        """Stop the local process (for example, a restart of the laptop) while the import runs."""
        if step == "db-import":
            raise KeyboardInterrupt
        original_wait(self, step, found=found)

    monkeypatch.setattr(JobHost, "wait", stop_during_import)
    with pytest.raises(SystemExit, match="Stopped by the operator"):
        cli.main(argv)
    monkeypatch.setattr(JobHost, "wait", original_wait)
    run_id = only_run_id(private_state_dir)

    faults = [{"match": "has-session", "times": 3}, {"match": "new-session", "times": 1, "when": "after"}]
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps(faults))
    fake_ssh.reset()
    cli.main([*argv[:-4], "--resume", run_id, *argv[-4:]])
    assert len([t for t in remote_dirs.tools() if t["tool"] == "gunzip"]) == 1  # the import started only once
    sql = [t["stdin"] for t in remote_dirs.tools() if t["tool"] == "mysql"]
    assert sum("CREATE DEFINER = `confluence`@`10.0.0.3` PROCEDURE" in s for s in sql) == 1


def test_resume_needs_same_command_line(
    fake_ssh: FakeSsh,
    remote_dirs: RemoteDirs,
    private_state_dir: pathlib.Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--resume with other hosts or actions stops before any command runs."""
    monkeypatch.setenv("FAKE_TOOL_FAIL", "gunzip:1")
    with pytest.raises(SystemExit):
        cli.main(argv)
    run_id = only_run_id(private_state_dir)
    fake_ssh.reset()
    with pytest.raises(SystemExit, match="needs the same command line"):
        cli.main(
            ["replicate", "-A", "--execute", "--yes", "--remote-dir", str(remote_dirs.base), "--resume", run_id, *HOSTS]
        )
    assert fake_ssh.entries() == []


def test_disconnects_in_every_step(
    fake_ssh: FakeSsh, remote_dirs: RemoteDirs, argv: list[str], monkeypatch: pytest.MonkeyPatch, no_sleep: None
) -> None:
    """Connection errors in many polls and starts of each step: the run completes, each job starts once."""
    faults = [
        {"match": "has-session", "times": 12},
        {"match": "has-session", "times": 6, "when": "after"},
        {"match": "new-session", "times": 6, "when": "after"},
        {"match": "sha256sum", "times": 4, "when": "after"},
        {"match": "rsync ", "times": 3, "when": "after"},
        {"match": "systemctl", "times": 1, "when": "after"},
    ]
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps(faults))
    cli.main(argv)
    tools = remote_dirs.tools()
    assert len([t for t in tools if t["tool"] == "gunzip"]) == 1
    mysql = [t["stdin"] for t in tools if t["tool"] == "mysql"]
    assert sum("DROP DATABASE IF EXISTS" in s for s in mysql) == 1
    assert sum("CREATE DEFINER = `confluence`@`10.0.0.3` PROCEDURE" in s for s in mysql) == 1
    assert sum("UPDATE `PLUGIN_SETTING`" in s for s in mysql) == 1
    assert sum(1 for e in fake_ssh.entries() if e.get("fault")) == 32
