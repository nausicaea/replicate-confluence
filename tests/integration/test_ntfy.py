"""Test the ntfy notifications with a mock ntfy server (rule 7)."""

from __future__ import annotations

import base64
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from replicate_confluence import cli
from replicate_confluence.notify import Notifier

HOSTS = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]
Received = list[tuple[str, dict[str, str], str]]


@pytest.fixture
def ntfy(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Received]]:
    """Start a mock ntfy server and set the ntfy environment variables."""
    got: Received = []

    class Handler(BaseHTTPRequestHandler):
        """Mock ntfy server."""

        def log_message(self, *args: Any) -> None:
            """Do not log."""

        def do_POST(self) -> None:
            """Record the notification."""
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            got.append((self.path, dict(self.headers), body))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    server = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("NTFY_TOKEN", "tk_test")
    monkeypatch.setenv("NTFY_TOPIC", "conf-test_1")
    monkeypatch.setenv("NTFY_SERVER", server)
    yield server, got
    srv.shutdown()


def test_success(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """A complete command sends a notification with the default priority."""
    _, got = ntfy
    monkeypatch.setattr(cli, "run_replicate", lambda args: print("(replicate ran)"))
    cli.main(["replicate", "-A", "-K", "--rsync-dry-run", "--execute", *HOSTS])
    path, headers, body = got[-1]
    assert path == "/conf-test_1" and headers["Title"] == "Complete: Confluence replication", headers
    assert headers["Authorization"] == "Bearer tk_test"
    assert headers["Tags"] == "white_check_mark" and headers["Priority"] == "default"
    assert "Actions: attachments, keys, rsync dry run" in body and "Duration: 0:00:0" in body, body


def test_failure(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """CalledProcessError becomes SystemExit, and a high-priority notification."""
    _, got = ntfy

    def fail(args: Any) -> None:
        """Fail like a failed rsync."""
        raise subprocess.CalledProcessError(23, ["ssh", "root@x", "rsync ..."])

    monkeypatch.setattr(cli, "run_replicate", fail)
    with pytest.raises(SystemExit, match="exit code 23"):
        cli.main(["replicate", "-A", "--execute", *HOSTS])
    _, headers, body = got[-1]
    assert headers["Title"].startswith("FAILED:") and headers["Priority"] == "high" and headers["Tags"] == "x"
    assert "exit code 23" in body, body


def test_non_ascii_title_and_long_message(ntfy: tuple[str, Received]) -> None:
    """A non-ASCII title uses RFC 2047; a long message is cut below 4096 bytes."""
    server, got = ntfy
    Notifier(server + "/t", None).send("Wartung verfügbar", "ü" * 5000)
    _, headers, body = got[-1]
    assert base64.b64decode(headers["Title"][10:-2]).decode() == "Wartung verfügbar", headers["Title"]
    assert len(body.encode()) <= 4100 and body.endswith("[...]") and "Authorization" not in headers


def test_dry_run_sends_nothing(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """In a dry run, nothing is sent."""
    _, got = ntfy
    monkeypatch.setattr(cli, "run_replicate", lambda args: None)
    cli.main(["replicate", "-A", *HOSTS])
    assert got == []


def test_unreachable_server_warns_only(capsys: pytest.CaptureFixture[str], no_sleep: None) -> None:
    """A server that is not reachable gives a warning; the script continues."""
    Notifier("http://127.0.0.1:9/t").send("x", "y")
    assert "WARNING: cannot send the ntfy notification" in capsys.readouterr().err


def test_no_topic(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a topic in the environment, nothing is sent."""
    _, got = ntfy
    monkeypatch.setattr(cli, "run_replicate", lambda args: None)
    monkeypatch.delenv("NTFY_TOPIC")
    cli.main(["replicate", "-A", "--execute", *HOSTS])
    assert got == []


def test_other_variable_names(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """The --ntfy-*-env options change the names of the variables."""
    server, got = ntfy
    monkeypatch.setattr(cli, "run_replicate", lambda args: None)
    monkeypatch.setenv("MY_TOPIC", "other_topic")
    monkeypatch.setenv("MY_SERVER", server + "/")
    cli.main(["replicate", "-A", "--execute", "--ntfy-topic-env", "MY_TOPIC", "--ntfy-server-env", "MY_SERVER", *HOSTS])
    assert got[-1][0] == "/other_topic", got[-1][0]


@pytest.mark.parametrize(("var", "value"), [("NTFY_TOPIC", "bad/topic"), ("NTFY_SERVER", "ftp://x")])
def test_invalid_values(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch, var: str, value: str) -> None:
    """Invalid values stop the script, and the message does not show the topic."""
    monkeypatch.setenv(var, value)
    with pytest.raises(SystemExit) as info:
        cli.main(["replicate", "-A", "--execute", *HOSTS])
    assert "bad/topic" not in str(info.value)


@pytest.mark.parametrize(("codes", "posts", "delivered"), [([503, 429, 200], 3, True), ([400], 1, False)])
def test_retries(
    no_sleep: None, capsys: pytest.CaptureFixture[str], codes: list[int], posts: int, delivered: bool
) -> None:
    """Server errors (5xx, 429) try again; a client error (4xx) does not; the script never stops (rule 7)."""
    answers = list(codes)
    count = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        """ntfy server with the given answers."""

        def log_message(self, *args: Any) -> None:
            """Do not log."""

        def do_POST(self) -> None:
            """Answer with the next code."""
            self.rfile.read(int(self.headers["Content-Length"]))
            count["n"] += 1
            self.send_response(answers.pop(0) if len(answers) > 1 else answers[0])
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        Notifier(f"http://127.0.0.1:{srv.server_port}/t").send("x", "y")
    finally:
        srv.shutdown()
    assert count["n"] == posts
    assert ("WARNING" in capsys.readouterr().err) is not delivered


def test_unreachable_server_tries_three_times(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable server: 3 attempts, then a warning."""
    import time

    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    Notifier("http://127.0.0.1:9/t").send("x", "y")
    assert waits == [2.0, 4.0] and "WARNING" in capsys.readouterr().err


def test_no_host_names_in_notifications(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure notification names no host, user@host, other host of the domain, address or URL."""
    _, got = ntfy
    hosts = ["prod.example.com", "prod-db.example.com", "dev.example.com", "dev-db.example.com"]

    def fail(args: Any) -> None:
        """Fail with a message that names hosts, as the real errors do."""
        args.run_id = "20261202-090000-abcd"
        raise SystemExit(
            "error: ssh root@prod.example.com 'rsync ... root@dev.example.com:/var/x/' failed; "
            "seen from prod-db.example.com, dev-db.example.com is the same host (10.1.2.3, fe80::1). "
            "Other host: backup01.example.com. File: /var/lib/mysql/backup/confluence.Tue.sql.gz"
        )

    monkeypatch.setattr(cli, "run_replicate", fail)
    with pytest.raises(SystemExit):
        cli.main(["replicate", "-A", "-D", "--execute", *hosts])
    _, headers, body = got[-1]
    text = headers["Title"] + "\n" + body
    for secret in ("example.com", "prod", "dev", "10.1.2.3", "fe80::1", "backup01", "root@"):
        assert secret not in text, (secret, text)
    assert "PROD" in body and "DEV_DB" in body and "<host>" in body and "<address>" in body
    assert "confluence.Tue.sql.gz" in body and "Run ID: 20261202-090000-abcd" in body


def test_no_url_in_post_start_notifications(ntfy: tuple[str, Received], monkeypatch: pytest.MonkeyPatch) -> None:
    """post-start notifications do not show the URL of the instance."""
    _, got = ntfy

    def fail(args: Any) -> None:
        """Fail with a message that has the URL."""
        raise SystemExit("error: https://wiki-test.example.com/login.action does not show the marker.")

    monkeypatch.setattr(cli, "run_post_start", fail)
    with pytest.raises(SystemExit):
        cli.main(["post-start", "--execute", "https://wiki-test.example.com"])
    _, headers, body = got[-1]
    assert "example.com" not in headers["Title"] + body
    assert headers["Title"] == "FAILED: Confluence post-start" and "TEST_INSTANCE/login.action" in body
