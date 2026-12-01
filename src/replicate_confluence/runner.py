"""Runners: run a local command (normally "ssh ..."), or only show it."""

from __future__ import annotations

import shlex
import subprocess
import sys
from collections.abc import Sequence
from typing import Protocol


class Runner(Protocol):
    """Run a local command (normally "ssh ...")."""

    def __call__(
        self,
        args: Sequence[str],
        *,
        input: str | None = None,
        capture: bool = False,
        quiet: bool = False,
    ) -> str:
        """Run the command. Return its standard output if capture is set, else "".

        With quiet, do not show the command (for example, for status polls).
        """
        ...


def subprocess_runner(
    args: Sequence[str],
    *,
    input: str | None = None,
    capture: bool = False,
    quiet: bool = False,
) -> str:
    """Run the command and return its output if capture is set.

    Raise subprocess.CalledProcessError if the command fails.
    """
    if not quiet:
        print("+ " + shlex.join(args), file=sys.stderr, flush=True)
    # Without input, give an empty standard input (as "ssh -n"). Else ssh can
    # read the terminal of the operator.
    result = subprocess.run(
        list(args),
        check=True,
        text=True,
        # A log excerpt can end in the middle of a UTF-8 character.
        errors="replace",
        input=input,
        stdin=subprocess.DEVNULL if input is None else None,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout if capture else ""


def dry_runner(
    args: Sequence[str],
    *,
    input: str | None = None,
    capture: bool = False,
    quiet: bool = False,
) -> str:
    """Show the command and its standard input, but do not run the command."""
    line = "+ " + shlex.join(args)
    if input is not None:
        line += " <<'SQL'\n" + input.rstrip("\n") + "\nSQL"
    print(line, flush=True)
    return ""
