"""Run the post-start steps against a mock Confluence REST server."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from replicate_confluence import confluence_api as api_mod
from replicate_confluence.constants import TEST_INSTANCE_MARKER


class MockConfluence:
    """The state of the mock server and the log of its requests."""

    def __init__(self) -> None:
        """Make the start state."""
        self.log: list[tuple[Any, ...]] = []
        self.status = ["STARTING", "RUNNING"]
        self.job: dict[str, Any] = {"id": "old", "stage": "COMPLETE", "progress": 100}
        self.polls = 0
        self.marker = ""
        self.scheme = {
            "colorSchemeModelLight": {"topBarColor": "#0049B0", "linkColor": "#0052CC"},
            "colorSchemeModelDark": {"topBarColor": "#1D2125", "linkColor": "#579DFF"},
        }
        self.url = ""


def make_handler(state: MockConfluence) -> type[BaseHTTPRequestHandler]:
    """Return a request handler class for the state."""

    class Handler(BaseHTTPRequestHandler):
        """Mock Confluence REST API."""

        def log_message(self, *args: Any) -> None:
            """Do not log."""

        def send(self, code: int, obj: Any) -> None:
            """Send a JSON response."""
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self) -> Any:
            """Return the decoded JSON request body."""
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n)) if n else None

        def auth_ok(self) -> bool:
            """Return True if the token is correct."""
            return self.headers.get("Authorization") == "Bearer secret-token"

        def do_GET(self) -> None:
            """Handle GET."""
            state.log.append(("GET", self.path))
            if self.path == "/login.action":
                html = ("<html><body>" + state.marker + "<p>login</p></body></html>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path == "/status":
                value = state.status.pop(0) if len(state.status) > 1 else state.status[0]
                return self.send(200, {"state": value})
            if not self.auth_ok():
                return self.send(401, {"message": "no auth"})
            if self.path == "/rest/api/color-scheme":
                return self.send(200, state.scheme)
            if self.path == "/rest/plugins/1.0/installed-marketplace":
                return self.send(
                    200,
                    {
                        "plugins": [
                            {"key": "com.example.free", "name": "Free App", "usesLicensing": False},
                            {"key": "com.example.paid", "name": "Paid App", "usesLicensing": True},
                            {"key": "com.example.bad", "name": "Bad App", "usesLicensing": True},
                        ]
                    },
                )
            if self.path == "/rest/rebuildindex/latest/job":
                if state.job["id"] == "new":
                    state.polls += 1
                    state.job["progress"] = min(100, state.polls * 40)
                    state.job["stage"] = "COMPLETE" if state.job["progress"] == 100 else "REBUILDING"
                return self.send(200, state.job)
            self.send(404, {"message": "not found"})

        def do_PUT(self) -> None:
            """Handle PUT."""
            b = self.body()
            state.log.append(("PUT", self.path, b, self.headers.get("Content-Type")))
            if not self.auth_ok():
                return self.send(401, None)
            if self.path == "/rest/api/color-scheme":
                state.scheme.update(b)
                return self.send(200, state.scheme)
            if self.path.endswith("-key/license"):
                if "bad" in self.path:
                    return self.send(400, {"subCode": "upm.plugin.license.error.invalid.license"})
                return self.send(200, {"valid": True})
            self.send(404, None)

        def do_POST(self) -> None:
            """Handle POST."""
            b = self.body()
            state.log.append(("POST", self.path, b))
            if self.path == "/rest/prototype/latest/index/reindex":
                state.job = {"id": "new", "stage": "REBUILDING", "progress": 0}
                return self.send(202, None)  # no job ID in the response: the script must wait for a new ID
            self.send(404, None)

    return Handler


@pytest.fixture
def confluence(no_sleep: None) -> Iterator[MockConfluence]:
    """Start a mock Confluence server."""
    state = MockConfluence()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_port}"
    yield state
    srv.shutdown()


def test_dry_run_only_reads(confluence: MockConfluence) -> None:
    """In a dry run, post-start only sends GET requests (rule 6)."""
    dry = api_mod.ConfluenceApi(confluence.url, "secret-token", dry_run=True)
    api_mod.set_top_bar_colour(dry, "#FF3300")
    api_mod.install_app_licenses(dry, [])
    api_mod.reindex(dry, True, 60)
    assert not [e for e in confluence.log if e[0] != "GET"], confluence.log
    assert confluence.scheme["colorSchemeModelLight"]["topBarColor"] == "#0049B0"


def test_marker_check(confluence: MockConfluence) -> None:
    """Without the test instance marker, the check stops (rule 3)."""
    api = api_mod.ConfluenceApi(confluence.url, "secret-token", dry_run=False)
    api_mod.wait_until_running(api, 60)
    with pytest.raises(SystemExit, match="test instance marker"):
        api_mod.check_test_instance(api)
    confluence.marker = TEST_INSTANCE_MARKER + "\r\n<div id=banner>DEV</div>"
    api_mod.check_test_instance(api)


def test_colour(confluence: MockConfluence) -> None:
    """The colour step changes only topBarColor, in both themes."""
    api = api_mod.ConfluenceApi(confluence.url, "secret-token", dry_run=False)
    api_mod.set_top_bar_colour(api, "#FF3300")
    assert confluence.scheme["colorSchemeModelLight"]["topBarColor"] == "#FF3300"
    assert confluence.scheme["colorSchemeModelDark"]["topBarColor"] == "#FF3300"
    assert confluence.scheme["colorSchemeModelLight"]["linkColor"] == "#0052CC"


def test_licenses(confluence: MockConfluence, capsys: pytest.CaptureFixture[str]) -> None:
    """Each licensed app gets a prompt; the license is cleaned and is not shown (rule 5)."""
    api = api_mod.ConfluenceApi(confluence.url, "secret-token", dry_run=False)
    answers = iter(["BAD", "AAAB  lic\nense=="])
    asked: list[str] = []

    def prompt(question: str) -> str:
        """Record the question and give the next answer."""
        asked.append(question)
        return next(answers)

    with pytest.raises(SystemExit, match="Bad App"):
        api_mod.install_app_licenses(api, [], prompt=prompt)
    assert len(asked) == 2 and "Free App" not in "".join(asked), asked
    lic = next(e for e in confluence.log if e[0] == "PUT" and "paid" in e[1])
    assert lic[2] == {"rawLicense": "AAABlicense=="} and lic[3] == "application/vnd.atl.plugins+json", lic
    out = capsys.readouterr()
    assert "AAAB" not in out.out + out.err


def test_reindex_waits_for_new_job(confluence: MockConfluence) -> None:
    """The reindex waits for a new job ID, then for 100 %."""
    api = api_mod.ConfluenceApi(confluence.url, "secret-token", dry_run=False)
    api_mod.reindex(api, wait=True, timeout=60, poll=0)
    assert confluence.job["progress"] == 100


def test_wrong_token(confluence: MockConfluence) -> None:
    """A wrong token gives an ApiError."""
    bad = api_mod.ConfluenceApi(confluence.url, "wrong", dry_run=False)
    with pytest.raises(api_mod.ApiError, match="401"):
        api_mod.set_top_bar_colour(bad, "#FF3300")
