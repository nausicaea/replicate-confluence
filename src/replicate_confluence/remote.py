"""Remote hosts (SSH) and the MySQL client on a remote host."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .constants import LOCAL_SSH_OPTIONS, REMOTE_EXIT_GUARD, SSH_CONNECTION_ERROR
from .retry import RetryPolicy
from .runner import Runner
from .ssh_agent import SshAgent, auth_failed_error, is_auth_failure

if TYPE_CHECKING:
    from .jobs import JobHost


def is_ssh_connection_error(exc: BaseException) -> bool:
    """Return True if ssh failed with exit code 255 for a connection error (not an authentication failure)."""
    return (
        isinstance(exc, subprocess.CalledProcessError)
        and exc.returncode == SSH_CONNECTION_ERROR
        and not is_auth_failure(exc)
    )


@dataclass(frozen=True)
class Remote:
    """A host that the script controls through SSH."""

    host: str
    user: str
    runner: Runner
    forward_agent: bool = False
    retry_policy: RetryPolicy | None = None
    agent: SshAgent | None = None

    @property
    def target(self) -> str:
        """Return the SSH destination, user@host."""
        return f"{self.user}@{self.host}"

    def run(
        self,
        command: Sequence[str],
        *,
        input: str | None = None,
        capture: bool = False,
        retry: bool = True,
        quiet: bool = False,
    ) -> str:
        """Run the command on the host.

        SSH sends the command to the remote shell as one string. Thus, quote
        each argument. Else the remote shell splits SQL text at ";" and spaces.

        If retry is set and the host has a retry policy, a connection error
        (ssh exit code 255) makes the script wait and run the command again.
        Use retry only for commands that are safe to run two times.

        An authentication failure is not a connection error: the script does
        not try again blindly (a server can block this computer for too many
        failures). With an agent, the script waits without a connection while
        the agent is locked. Else it stops (SshAuthFailed).
        """
        ssh = ["ssh", *LOCAL_SSH_OPTIONS]
        if self.forward_agent:
            ssh.append("-A")
        ssh += [self.target, shlex.join(command) + REMOTE_EXIT_GUARD]

        def once() -> str:
            """Run the ssh command one time (again after the agent is unlocked)."""
            while True:
                if self.agent is not None:
                    self.agent.wait_until_unlocked(self.target)
                try:
                    return self.runner(ssh, input=input, capture=capture, quiet=quiet)
                except subprocess.CalledProcessError as exc:
                    if not is_auth_failure(exc):
                        raise
                    if self.agent is not None and self.agent.wait_until_unlocked(self.target):
                        continue  # the agent was locked: one more attempt
                    raise auth_failed_error(self.target, exc) from exc

        if not retry or self.retry_policy is None:
            return once()
        return self.retry_policy.call(once, is_transient=is_ssh_connection_error, what=f"ssh {self.target}")

    def run_bash(self, script: str, *, capture: bool = False, retry: bool = True, quiet: bool = False) -> str:
        """Run a bash script on the host, with errexit and pipefail."""
        return self.run(
            ["bash", "-o", "errexit", "-o", "pipefail", "-c", script], capture=capture, retry=retry, quiet=quiet
        )


@dataclass(frozen=True)
class MySQL:
    """The MySQL client on a remote host, for one database."""

    remote: Remote
    admin_user: str
    database: str
    jobs: JobHost | None = None

    def client_args(self, *, use_database: bool = True) -> list[str]:
        """Return the arguments of the mysql client."""
        args = [
            "mysql",
            f"--user={self.admin_user}",
            "--default-character-set=utf8mb4",
            "--show-warnings",
        ]
        if use_database:
            args.append(f"--database={self.database}")
        return args

    def execute(self, sql: str, *, use_database: bool = True, capture: bool = False, retry: bool = True) -> str:
        """Run the SQL and return the output if capture is set.

        The SQL goes through standard input. This prevents quoting problems.
        With capture, the output has no column names and uses tabs.
        """
        args = self.client_args(use_database=use_database)
        if capture:
            args += ["--batch", "--skip-column-names"]
        return self.remote.run(args, input=sql, capture=capture, retry=retry)

    def apply(self, step: str, sql: str, *, use_database: bool = True) -> None:
        """Run SQL that changes the database, as the job "step".

        With a job runner, the SQL goes to the file <step>.sql in the run
        directory first (a repeated upload replaces it). Then a tmux job runs
        the file. The job starts only once, and a connection error does not
        stop it. Without a job runner, run the SQL directly. The SQL must be
        safe to run two times.
        """
        if self.jobs is None:
            self.execute(sql, use_database=use_database)
            return
        from .jobs import job_script

        if self.job_was_started(step):
            return
        self.jobs.upload(f"{step}.sql", sql)
        client = shlex.join(self.client_args(use_database=use_database))
        self.jobs.run(step, job_script(f"{client} < {shlex.quote(step + '.sql')}"))

    def job_was_started(self, step: str) -> bool:
        """Return True if the job "step" runs or is complete. Then wait until it is complete.

        Use this before a step reads the database to make its SQL: if the job
        runs or is complete, the script must not read the database again.
        Return False if there is no job, or if the job failed and --resume
        starts it again.
        """
        if self.jobs is None:
            return False
        st = self.jobs.state(step)
        if st.state == "absent":
            return False
        failed = st.state == "lost" or (st.state == "done" and st.exit_code != 0)
        if failed and self.jobs.restart_failed:
            return False
        self.jobs.wait(step, found=True)
        return True
