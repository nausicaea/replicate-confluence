"""The local journal of a replicate run, for --resume.

The journal is a JSON file on the executing host, one file for each run ID.
It has the settings of the run, the dump file, and the steps that are
complete. With --resume RUN_ID, a new local process continues the run: it
skips the complete steps. The journal has no secrets.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
from dataclasses import dataclass, field
from typing import Any

JOURNAL_VERSION = 1


def default_journal_dir() -> pathlib.Path:
    """Return $XDG_STATE_HOME/replicate_confluence (default: ~/.local/state/replicate_confluence)."""
    state = os.environ.get("XDG_STATE_HOME") or str(pathlib.Path.home() / ".local" / "state")
    return pathlib.Path(state) / "replicate_confluence"


@dataclass
class Journal:
    """The completed steps of one run."""

    path: pathlib.Path
    run_id: str
    settings: dict[str, Any]
    dump_file: str | None = None
    completed: list[str] = field(default_factory=list)
    read_only: bool = False

    @classmethod
    def create(cls, directory: pathlib.Path, run_id: str, settings: dict[str, Any], dump_file: str | None) -> Journal:
        """Make a new journal file for the run."""
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        journal = cls(directory / f"{run_id}.json", run_id, settings, dump_file)
        journal.save()
        return journal

    @classmethod
    def load(
        cls, directory: pathlib.Path, run_id: str, settings: dict[str, Any], *, read_only: bool = False
    ) -> Journal:
        """Read the journal of the run. Stop if it is missing or if the settings are different."""
        path = directory / f"{run_id}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise SystemExit(
                f"error: no journal for the run {run_id} in {directory}. A run that completed has no journal. "
                "Nothing was changed."
            ) from None
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"error: cannot read the journal {path}: {exc}") from exc
        if data.get("version") != JOURNAL_VERSION or data.get("run_id") != run_id:
            raise SystemExit(f"error: the journal {path} has an unknown form. Nothing was changed.")
        old = data.get("settings", {})
        differences = [
            f"{key}: {old.get(key)!r} (run {run_id}) -> {settings.get(key)!r} (now)"
            for key in sorted(set(old) | set(settings))
            if old.get(key) != settings.get(key)
        ]
        if differences:
            raise SystemExit(
                f"error: --resume {run_id} needs the same command line as the first attempt. Differences:\n  "
                + "\n  ".join(differences)
                + "\nNothing was changed."
            )
        return cls(path, run_id, old, data.get("dump_file"), list(data.get("completed", [])), read_only)

    def save(self) -> None:
        """Write the journal (atomic replace)."""
        if self.read_only:
            return
        data = {
            "version": JOURNAL_VERSION,
            "run_id": self.run_id,
            "updated": datetime.datetime.now().isoformat(timespec="seconds"),
            "settings": self.settings,
            "dump_file": self.dump_file,
            "completed": self.completed,
        }
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, self.path)

    def is_done(self, step: str) -> bool:
        """Return True if the step is complete."""
        return step in self.completed

    def mark_done(self, step: str) -> None:
        """Record that the step is complete."""
        if step not in self.completed:
            self.completed.append(step)
            self.save()

    def remove(self) -> None:
        """Delete the journal (after a successful run)."""
        if not self.read_only:
            self.path.unlink(missing_ok=True)
