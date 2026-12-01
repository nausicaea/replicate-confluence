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


class FlakyOpener:
    """An opener that gives network errors for selected requests.

    rules: (method, path part, count, when). "before": the server does not
    get the request. "after": the server gets the request, but the answer
    is lost.
    """

    def __init__(self, rules: list[tuple[str, str, int, str]]) -> None:
        """Keep the rules."""
        self.rules: list[list[Any]] = [list(rule) for rule in rules]
        self.errors = 0

    def __call__(self, req: Any, **kwargs: Any) -> Any:
        """Open the URL, or fail."""
        import urllib.error
        import urllib.request

        for rule in self.rules:
            method, part, count, when = rule
            if req.get_method() == method and part in req.full_url and count > 0:
                rule[2] = count - 1
                self.errors += 1
                if when == "after":
                    with urllib.request.urlopen(req, **kwargs) as response:
                        response.read()
                raise urllib.error.URLError(ConnectionResetError("fake network error"))
        return urllib.request.urlopen(req, **kwargs)


def flaky_api(url: str, opener: FlakyOpener) -> api_mod.ConfluenceApi:
    """Return an API client with the flaky opener and a fast retry policy."""
    from replicate_confluence.retry import RetryPolicy

    return api_mod.ConfluenceApi(
        url, "secret-token", dry_run=False, opener=opener, retry_policy=RetryPolicy(first_wait=0, max_wait=0)
    )


def test_get_and_colour_retry(confluence: MockConfluence) -> None:
    """GET requests and the colour PUT try again after network errors."""
    opener = FlakyOpener(
        [
            ("GET", "/login.action", 2, "before"),
            ("GET", "color-scheme", 2, "before"),
            ("PUT", "color-scheme", 1, "after"),
        ]
    )
    api = flaky_api(confluence.url, opener)
    confluence.marker = TEST_INSTANCE_MARKER
    api_mod.check_test_instance(api)
    api_mod.set_top_bar_colour(api, "#FF3300")
    assert confluence.scheme["colorSchemeModelLight"]["topBarColor"] == "#FF3300"
    assert opener.errors == 5
    assert len([e for e in confluence.log if e[0] == "PUT"]) == 2  # the colour PUT is safe to send two times


def test_status_wait_continues_after_network_errors(confluence: MockConfluence) -> None:
    """wait_until_running continues through network errors."""
    opener = FlakyOpener([("GET", "/status", 3, "before")])
    api_mod.wait_until_running(flaky_api(confluence.url, opener), 60)
    assert opener.errors == 3


@pytest.mark.parametrize(("answer", "puts"), [("", 1), ("retry", 2)])
def test_license_not_sent_again_automatically(
    confluence: MockConfluence, capsys: pytest.CaptureFixture[str], answer: str, puts: int
) -> None:
    """After a network error, the license is sent again only if the operator types "retry" (rule 5)."""
    opener = FlakyOpener([("PUT", "paid-key/license", 1, "after")])
    api = flaky_api(confluence.url, opener)
    asked: list[str] = []

    def ask(question: str) -> str:
        """Record the question and give the answer."""
        asked.append(question)
        return answer

    if puts == 1:
        with pytest.raises(SystemExit, match=r"com\.example\.paid \(result not known\)"):
            api_mod.install_app_licenses(api, ["com.example.paid"], prompt=lambda q: "AAAB-LICENSE", ask=ask)
    else:
        api_mod.install_app_licenses(api, ["com.example.paid"], prompt=lambda q: "AAAB-LICENSE", ask=ask)
    assert len(asked) == 1
    assert len([e for e in confluence.log if e[0] == "PUT"]) == puts
    out = capsys.readouterr()
    assert "AAAB-LICENSE" not in out.out + out.err


def test_reindex_polls_and_unclear_post(confluence: MockConfluence, capsys: pytest.CaptureFixture[str]) -> None:
    """Network errors in the polls and an unclear POST: the script waits for the new job; one POST only."""
    opener = FlakyOpener([("POST", "/index/reindex", 1, "after"), ("GET", "/rebuildindex/latest/job", 3, "before")])
    api_mod.reindex(flaky_api(confluence.url, opener), wait=True, timeout=60, poll=0)
    assert confluence.job["progress"] == 100
    assert len([e for e in confluence.log if e[0] == "POST"]) == 1
    assert "waits for a new reindex job" in capsys.readouterr().err


def test_unclear_post_without_wait_stops(confluence: MockConfluence) -> None:
    """With --no-wait, an unclear POST stops the script with advice."""
    opener = FlakyOpener([("POST", "/index/reindex", 1, "before")])
    with pytest.raises(SystemExit, match="result is not known"):
        api_mod.reindex(flaky_api(confluence.url, opener), wait=False, timeout=60, poll=0)
