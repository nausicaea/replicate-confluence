"""The documentation lists each option of the command line."""

from __future__ import annotations

import argparse
import pathlib

import pytest

from replicate_confluence import cli

DOCS = pathlib.Path(__file__).parents[2] / "docs"


def options(parser: argparse.ArgumentParser) -> set[str]:
    """Return all option strings of the parser and its subparsers (without --help)."""
    found: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                found |= options(sub)
        found |= {s for s in action.option_strings if s not in ("-h", "--help")}
    return found


@pytest.mark.parametrize("option", sorted(options(cli._arg_parser())))
def test_option_in_usage(option: str) -> None:
    """Each option of --help is in docs/usage.md."""
    assert f"`{option}" in (DOCS / "usage.md").read_text() or f"{option}`" in (DOCS / "usage.md").read_text()


def test_readme_links() -> None:
    """The documents that the README names exist."""
    readme = (DOCS.parent / "README.md").read_text()
    for name in ("usage.md", "safety.md", "operations.md", "development.md"):
        assert f"docs/{name}" in readme and (DOCS / name).exists()
