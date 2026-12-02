"""Shared fixtures and markers for the tests."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

TESTS_DIR = pathlib.Path(__file__).parent
FAKEBIN = TESTS_DIR / "fakebin"

PROD, PROD_DB, DEV, DEV_DB = "10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"

SETTINGS_VALUE = (
    "#java.lang.String\n"
    '["com.atlassian.confluence.setup.settings.Settings",{"baseUrl":"https://wiki.example.com",'
    '"customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",'
    '{"beforeHeadEnd":"","afterBodyStart":"","beforeBodyEnd":""}]}]'
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Add the marker of the test directory (integration or mysql) to each test."""
    for item in items:
        parts = pathlib.Path(str(item.fspath)).relative_to(TESTS_DIR).parts
        if parts[0] in ("integration", "mysql"):
            item.add_marker(getattr(pytest.mark, parts[0]))


@pytest.fixture(autouse=True)
def private_state_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Keep the journals of the tests out of the home directory."""
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return state / "replicate_confluence"


@dataclass
class FakeSsh:
    """The fake ssh command on PATH, and its log."""

    log: pathlib.Path
    state: pathlib.Path

    def entries(self) -> list[dict[str, Any]]:
        """Return the recorded calls (target, options, command, stdin, exit code)."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def reset(self) -> None:
        """Delete the log and the fault counters."""
        self.log.unlink(missing_ok=True)
        shutil.rmtree(self.state, ignore_errors=True)
        self.state.mkdir()


@pytest.fixture
def fake_ssh(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> FakeSsh:
    """Put the fake ssh command first on PATH, with the default canned output."""
    log = tmp_path / "ssh.log"
    state = tmp_path / "ssh-state"
    state.mkdir()
    monkeypatch.setenv("PATH", f"{FAKEBIN}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_SSH_STATE", str(state))
    monkeypatch.setenv("FAKE_TEST_HOSTS", f"{DEV},{DEV_DB}")
    monkeypatch.setenv("FAKE_SAME_HOST", "0")
    monkeypatch.setenv("FAKE_SETTINGS_HEX", SETTINGS_VALUE.encode().hex().upper())
    return FakeSsh(log, state)


def _mysql_reason() -> str | None:
    """Return why the MySQL tests cannot run, or None if they can."""
    if not shutil.which("mysql") or not shutil.which("mysqldump"):
        return "the mysql and mysqldump clients are not installed"
    try:
        subprocess.run(["mysql", "-N", "-B", "-e", "SELECT 1"], check=True, capture_output=True, timeout=10)
    except (subprocess.SubprocessError, OSError) as exc:
        return f"the mysql client cannot connect to a local server as root (socket or ~/.my.cnf): {exc}"
    return None


@pytest.fixture(scope="session")
def mysql_server() -> None:
    """Skip the test if no local MySQL server is available."""
    reason = _mysql_reason()
    if reason:
        pytest.skip(f"MySQL tests skipped: {reason}")


def local_runner(stderr: Any = None) -> Callable[..., str]:
    """Return a runner that runs the remote command (the last ssh argument) with the local bash."""

    def run(args: Any, *, input: str | None = None, capture: bool = False, **_: Any) -> str:
        """Run the command locally."""
        res = subprocess.run(
            ["bash", "-c", args[-1]],
            input=input,
            text=True,
            check=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=stderr,
        )
        return res.stdout if capture else ""

    return run


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make time.sleep return at once."""
    import time

    monkeypatch.setattr(time, "sleep", lambda _s: None)
    yield


@dataclass
class RemoteDirs:
    """The local directories that act as the remote directories of the fake hosts."""

    base: pathlib.Path
    tools_log: pathlib.Path

    def host(self, host: str) -> pathlib.Path:
        """Return the directory of the host (FAKE_REMOTE_DIR/<host>)."""
        return self.base / host

    def is_clean(self, host: str) -> bool:
        """Return True if nothing of a run stays on the host (the base directory is empty or deleted)."""
        path = self.host(host)
        return not path.exists() or not any(path.iterdir())

    def tools(self) -> list[dict[str, Any]]:
        """Return the calls of the stub tools (mysql, gunzip, pgrep) in the jobs."""
        if not self.tools_log.exists():
            return []
        return [json.loads(line) for line in self.tools_log.read_text().splitlines()]


@pytest.fixture
def remote_dirs(fake_ssh: FakeSsh, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RemoteDirs]:
    """Run the commands in the remote directory locally, with a private tmux server."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    import tempfile

    base = tmp_path / "remote"
    base.mkdir()
    # A short directory: the path of a tmux socket must be shorter than about 100 characters.
    tmux_dir = tempfile.mkdtemp(prefix="rc-tmux-")
    monkeypatch.setenv("FAKE_REMOTE_DIR", str(base))
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.delenv("TMUX", raising=False)
    tools_log = tmp_path / "tools.log"
    monkeypatch.setenv("FAKE_TOOLS_LOG", str(tools_log))
    yield RemoteDirs(base, tools_log)
    for sock in base.rglob("*.tmux"):
        subprocess.run(["tmux", "-S", str(sock), "kill-server"], capture_output=True)
    shutil.rmtree(tmux_dir, ignore_errors=True)
