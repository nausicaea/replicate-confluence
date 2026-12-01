"""Unit tests for the journal of --resume."""

from __future__ import annotations

import json
import pathlib
import stat

import pytest

from replicate_confluence.journal import Journal, default_journal_dir

SETTINGS = {"hosts": ["a", "b", "c", "d"], "actions": ["database"]}


def test_create_mark_load_remove(tmp_path: pathlib.Path) -> None:
    """A journal keeps the complete steps and the dump file; only the owner can read it."""
    journal = Journal.create(tmp_path / "j", "run-1", SETTINGS, "/var/lib/mysql/backup/confluence.Tue.sql.gz")
    journal.mark_done("dump-copy")
    journal.mark_done("dump-copy")
    loaded = Journal.load(tmp_path / "j", "run-1", SETTINGS)
    assert loaded.completed == ["dump-copy"] and loaded.dump_file.endswith("Tue.sql.gz")  # type: ignore[union-attr]
    assert stat.S_IMODE(journal.path.stat().st_mode) == 0o600
    assert json.loads(journal.path.read_text())["version"] == 1
    loaded.remove()
    assert not journal.path.exists()


def test_different_settings(tmp_path: pathlib.Path) -> None:
    """--resume with a different command line stops and shows the differences."""
    Journal.create(tmp_path, "run-1", SETTINGS, None)
    with pytest.raises(SystemExit, match=r"hosts: \['a', 'b', 'c', 'd'\] \(run run-1\) -> \['a', 'b', 'x', 'd'\]"):
        Journal.load(tmp_path, "run-1", {**SETTINGS, "hosts": ["a", "b", "x", "d"]})


def test_missing_journal(tmp_path: pathlib.Path) -> None:
    """--resume of an unknown (or completed) run stops."""
    with pytest.raises(SystemExit, match="no journal for the run run-9"):
        Journal.load(tmp_path, "run-9", SETTINGS)


def test_read_only(tmp_path: pathlib.Path) -> None:
    """In a dry run, the journal does not change."""
    Journal.create(tmp_path, "run-1", SETTINGS, None)
    journal = Journal.load(tmp_path, "run-1", SETTINGS, read_only=True)
    journal.mark_done("x")
    journal.remove()
    assert Journal.load(tmp_path, "run-1", SETTINGS).completed == []


def test_default_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """The default directory follows XDG_STATE_HOME."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_journal_dir() == tmp_path / "replicate_confluence"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert default_journal_dir() == pathlib.Path.home() / ".local" / "state" / "replicate_confluence"
