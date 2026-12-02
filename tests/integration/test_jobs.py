"""The tmux job runner with real local tmux and the fake ssh (network loss and sleep mode)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import time
from typing import Any

import pytest
from conftest import DEV, FakeSsh, RemoteDirs

from replicate_confluence.jobs import JobFailed, JobHost
from replicate_confluence.remote import Remote
from replicate_confluence.retry import RetryPolicy
from replicate_confluence.runner import subprocess_runner


def job_host(dirs: RemoteDirs, run: str = "run-1", host: str = DEV) -> JobHost:
    """Return a JobHost for the fake host, with short waits."""
    remote = Remote(host, "root", subprocess_runner, retry_policy=RetryPolicy(first_wait=0.01, max_wait=0.05))
    return JobHost(remote, pathlib.PurePosixPath(str(dirs.base)), run, poll_interval=0.05)


def counter_script(dirs: RemoteDirs, seconds: float = 0) -> str:
    """Return a job script that counts its starts in a file."""
    count = dirs.base / "starts"
    return f"echo start >> {count}; sleep {seconds}; echo 'job output'\n"


def starts(dirs: RemoteDirs) -> int:
    """Return how many times the counter job started."""
    path = dirs.base / "starts"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_job_runs_and_shows_log(remote_dirs: RemoteDirs, capsys: pytest.CaptureFixture[str]) -> None:
    """A job runs in tmux; the script shows its log and its files stay in the run directory."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    jobs.run("hello", counter_script(remote_dirs))
    assert "job output" in capsys.readouterr().out
    run_dir = remote_dirs.host(DEV) / "run-1"
    assert (run_dir / "hello.status").read_text().strip() == "0"
    assert (run_dir / "hello.log").read_text() == "job output\n"
    assert starts(remote_dirs) == 1


def test_failed_job(remote_dirs: RemoteDirs) -> None:
    """A job with an exit code other than 0 stops the script and shows the log path."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    with pytest.raises(JobFailed, match=r"failed with exit code 7\. Log: 10\.0\.0\.3:.*/run-1/bad\.log"):
        jobs.run("bad", "echo broken >&2; exit 7\n")


@pytest.mark.parametrize("when", ["before", "after"])
def test_start_only_once_after_connection_error(
    remote_dirs: RemoteDirs, fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """A connection error during the start (before or after the remote command) does not start the job twice."""
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps([{"match": "new-session", "times": 2, "when": when}]))
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    jobs.run("once", counter_script(remote_dirs, 0.2))
    assert starts(remote_dirs) == 1
    assert sum(1 for e in fake_ssh.entries() if e.get("fault") == when) == 2


def test_polls_with_connection_errors(
    remote_dirs: RemoteDirs, fake_ssh: FakeSsh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connection errors in several polls: the script waits and continues."""
    faults = [{"match": "has-session", "times": 4}, {"match": "has-session", "times": 2, "when": "after"}]
    monkeypatch.setenv("FAKE_SSH_FAULTS", json.dumps(faults))
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    jobs.run("polls", counter_script(remote_dirs, 0.5))
    assert starts(remote_dirs) == 1
    assert sum(1 for e in fake_ssh.entries() if e.get("fault")) == 6


def test_job_continues_without_polling(remote_dirs: RemoteDirs) -> None:
    """Sleep mode: the job continues while nobody polls, and a new process finds its result."""
    first = job_host(remote_dirs)
    first.acquire_lock()
    assert first.start("long", counter_script(remote_dirs, 0.5)) is True
    time.sleep(1.0)  # the local process "sleeps": no polls
    second = job_host(remote_dirs)  # for example, a new local process with --resume
    assert second.start("long", counter_script(remote_dirs, 0.5)) is False
    second.wait("long")
    assert starts(remote_dirs) == 1


def test_wait_for_a_running_job(remote_dirs: RemoteDirs) -> None:
    """A second start while the job runs: the script waits for the same job."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    jobs.start("run", counter_script(remote_dirs, 0.5))
    assert jobs.status("run").state == "running"
    jobs.run("run", counter_script(remote_dirs, 0.5))
    assert jobs.status("run").state == "done" and starts(remote_dirs) == 1


def test_lost_job(remote_dirs: RemoteDirs) -> None:
    """A job with a claim, but no session and no status (host restart), stops the script."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    (remote_dirs.host(DEV) / "run-1" / "gone.claim").symlink_to("old-token")
    with pytest.raises(JobFailed, match="stopped without a result"):
        jobs.wait("gone")


def test_lock(remote_dirs: RemoteDirs) -> None:
    """A second run stops at the lock; the same run continues; after the release, a new run can start."""
    first = job_host(remote_dirs, "run-1")
    first.acquire_lock()
    first.acquire_lock()  # the same run again (resume): no error
    second = job_host(remote_dirs, "run-2")
    with pytest.raises(SystemExit, match=r"has the lock of the run run-1.*rm .*/lock"):
        second.acquire_lock()
    assert not (remote_dirs.host(DEV) / "run-2").exists()
    first.release_lock()
    second.acquire_lock()


def test_cleanup(remote_dirs: RemoteDirs) -> None:
    """After success: no run directory, no tmux session of the run, no lock."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    jobs.start("bg", "sleep 30\n")
    jobs.run("fg", "true\n")
    jobs.cleanup()
    host_dir = remote_dirs.host(DEV)
    assert not (host_dir / "run-1").exists() and not (host_dir / "lock").is_symlink()
    running = subprocess.run(["pgrep", "-f", "bash bg.sh"], capture_output=True, text=True).stdout
    assert running == "", running


def test_upload_checksum(remote_dirs: RemoteDirs) -> None:
    """An upload replaces the file; a cut upload (connection error) leaves no file."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    path = jobs.upload("step.sql", "SELECT 1;\n")
    assert (remote_dirs.host(DEV) / "run-1" / "step.sql").read_text() == "SELECT 1;\n"
    assert str(path).endswith("/run-1/step.sql")
    jobs.upload("step.sql", "SELECT 2;\n")
    assert (remote_dirs.host(DEV) / "run-1" / "step.sql").read_text() == "SELECT 2;\n"

    def cut(args: Any, *, input: str | None = None, **kwargs: Any) -> str:
        """Send only a part of the input."""
        return subprocess_runner(args, input=(input or "")[:3], **kwargs)

    broken = JobHost(Remote(DEV, "root", cut), jobs.base_dir, "run-1")
    with pytest.raises(subprocess.CalledProcessError) as info:
        broken.upload("other.sql", "SELECT 3;\n")
    assert info.value.returncode == 3
    assert not (remote_dirs.host(DEV) / "run-1" / "other.sql").exists()
    assert not list((remote_dirs.host(DEV) / "run-1").glob("*.tmp"))


def test_dry_run_starts_nothing(remote_dirs: RemoteDirs, fake_ssh: FakeSsh) -> None:
    """In a dry run, the job runner only shows the commands."""
    from replicate_confluence.runner import dry_runner

    jobs = JobHost(Remote(DEV, "root", dry_runner), pathlib.PurePosixPath(str(remote_dirs.base)), "run-1", dry_run=True)
    jobs.acquire_lock()
    jobs.run("x", "true\n")
    assert fake_ssh.entries() == [] and not remote_dirs.host(DEV).exists()


def test_running_job_without_tmux_socket_is_not_restarted(remote_dirs: RemoteDirs) -> None:
    """The job holds a flock while it runs: --resume does not start it again, also if tmux is not reachable."""
    first = job_host(remote_dirs)
    first.acquire_lock()
    first.start("held", counter_script(remote_dirs, 1.0))
    (remote_dirs.host(DEV) / "run-1" / "held.tmux").unlink()  # tmux server not reachable
    resumed = job_host(remote_dirs)
    resumed.restart_failed = True
    assert resumed.status("held").state == "running"
    assert resumed.start("held", counter_script(remote_dirs, 1.0)) is False
    resumed.wait("held")
    assert starts(remote_dirs) == 1


def test_restart_failed_job_on_resume(remote_dirs: RemoteDirs) -> None:
    """With restart_failed (--resume), a failed job starts again, and its old files stay as <step>.failed-*."""
    jobs = job_host(remote_dirs)
    jobs.acquire_lock()
    with pytest.raises(JobFailed):
        jobs.run("flaky", "exit 3\n")
    resumed = job_host(remote_dirs)
    resumed.restart_failed = True
    resumed.run("flaky", "echo ok\n")
    run_dir = remote_dirs.host(DEV) / "run-1"
    assert (run_dir / "flaky.status").read_text().strip() == "0"
    assert len(list(run_dir.glob("flaky.failed-*.status"))) == 1


def test_found_job_log_header(remote_dirs: RemoteDirs, capsys: pytest.CaptureFixture[str]) -> None:
    """A second process that finds the job says that the log lines are old, and that the job did not start again."""
    first = job_host(remote_dirs)
    first.acquire_lock()
    first.run("once", counter_script(remote_dirs))
    capsys.readouterr()
    job_host(remote_dirs).run("once", counter_script(remote_dirs))
    out = capsys.readouterr().out
    assert "Found the job once" in out and "the job did not start again" in out
    assert starts(remote_dirs) == 1
