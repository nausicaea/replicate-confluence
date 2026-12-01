"""Output and questions for the operator."""

from __future__ import annotations

import sys


def step(title: str) -> None:
    """Show the title of the next step."""
    print(f"\n### {title}", flush=True)


def confirm(message: str) -> None:
    """Ask the operator to type "yes". Stop for all other answers."""
    if not sys.stdin.isatty():
        raise SystemExit("error: no terminal for confirmation. Use --yes.")
    answer = input(f"{message} Type 'yes' to continue: ")
    if answer.strip().lower() != "yes":
        raise SystemExit("Stopped.")
