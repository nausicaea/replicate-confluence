"""Remote hosts (SSH) and the MySQL client on a remote host."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from .constants import LOCAL_SSH_OPTIONS, REMOTE_EXIT_GUARD, SSH_CONNECTION_ERROR
from .retry import RetryPolicy
from .runner import Runner


def is_ssh_connection_error(exc: BaseException) -> bool:
    """Return True if ssh failed with exit code 255 (connection error)."""
    return isinstance(exc, subprocess.CalledProcessError) and exc.returncode == SSH_CONNECTION_ERROR


@dataclass(frozen=True)
class Remote:
    """A host that the script controls through SSH."""

    host: str
    user: str
    runner: Runner
    forward_agent: bool = False
    retry_policy: RetryPolicy | None = None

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
        """
        ssh = ["ssh", *LOCAL_SSH_OPTIONS]
        if self.forward_agent:
            ssh.append("-A")
        ssh += [self.target, shlex.join(command) + REMOTE_EXIT_GUARD]

        def once() -> str:
            """Run the ssh command one time."""
            return self.runner(ssh, input=input, capture=capture, quiet=quiet)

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
