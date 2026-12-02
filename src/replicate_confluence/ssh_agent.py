"""SSH authentication failures and the SSH agent of the executing host.

ssh gives the exit code 255 for a connection error and for an
authentication failure. The script tries again after a connection error.
It must not try again after an authentication failure: many failures can
make the server block the executing host (for example, fail2ban), and then
all connections fail.

A locked SSH agent is the usual cause of a temporary authentication
failure: it has no keys while it is locked. At the start, the script notes
if the agent has keys. Before each ssh call, and after an authentication
failure, it examines the agent locally (ssh-add -l). If the agent had keys
and has none now, the script waits and does not connect to a server until
the agent has keys again.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .constants import SSH_CONNECTION_ERROR

# OpenSSH messages for an authentication failure (not a connection error).
AUTH_FAILURE_RE = re.compile(
    r"Permission denied \(|Too many authentication failures|agent refused operation|signing failed",
    re.IGNORECASE,
)


class SshAuthFailed(SystemExit):
    """The SSH authentication failed. The script does not try again."""


def is_auth_failure(exc: BaseException) -> bool:
    """Return True if ssh failed with exit code 255 because the authentication failed."""
    if not isinstance(exc, subprocess.CalledProcessError) or exc.returncode != SSH_CONNECTION_ERROR:
        return False
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    return bool(AUTH_FAILURE_RE.search(stderr))


def agent_has_keys() -> bool:
    """Return True if the SSH agent is available and has keys (ssh-add -l, local only)."""
    if not os.environ.get("SSH_AUTH_SOCK") or not shutil.which("ssh-add"):
        return False
    result = subprocess.run(["ssh-add", "-l"], capture_output=True, stdin=subprocess.DEVNULL, check=False)
    return result.returncode == 0


@dataclass
class SshAgent:
    """The SSH agent of the executing host, as seen at the start of the run."""

    had_keys: bool
    check: Callable[[], bool] = field(default=agent_has_keys)
    poll_interval: float = 5.0
    sleep: Callable[[float], None] = field(default=lambda seconds: time.sleep(seconds))

    @classmethod
    def detect(cls) -> SshAgent:
        """Note if the agent has keys now."""
        return cls(had_keys=agent_has_keys())

    def wait_until_unlocked(self, target: str) -> bool:
        """Wait while the agent has no keys, if it had keys at the start.

        Do not connect to a server while it waits. Return True if it waited
        (the agent was locked), False if the agent has keys or never had keys.
        """
        if not self.had_keys or self.check():
            return False
        print(
            f"WARNING: the SSH agent has no keys (is it locked?). The script does not connect to {target} until "
            "the agent has keys again, so that the server does not block this computer for authentication "
            "failures (for example, fail2ban). Unlock the agent (for example: ssh-add -X). The jobs on the "
            "hosts continue.",
            file=sys.stderr,
            flush=True,
        )
        while not self.check():
            self.sleep(self.poll_interval)
        print("The SSH agent has keys again. The script continues.", file=sys.stderr, flush=True)
        return True


def auth_failed_error(target: str, exc: subprocess.CalledProcessError) -> SshAuthFailed:
    """Return the error that stops the script after an authentication failure."""
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    detail = next((line.strip() for line in stderr.splitlines() if AUTH_FAILURE_RE.search(line)), "")
    return SshAuthFailed(
        f"error: the SSH authentication for {target} failed ({detail or 'ssh exit code 255'}). The script does "
        "not try again, so that the server does not block this computer (for example, fail2ban). Make sure that "
        f"your SSH key or agent works (ssh {target} true). Then continue the run with --resume RUN_ID."
    )
