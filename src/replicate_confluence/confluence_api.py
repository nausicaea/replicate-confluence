"""The Confluence REST API client and the steps of the post-start command."""

from __future__ import annotations

import argparse
import getpass
import http.client
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .console import confirm, step
from .constants import TEST_INSTANCE_MARKER
from .retry import RetryPolicy

# Network errors: no answer, or an incomplete answer. An HTTP error status
# (urllib.error.HTTPError) becomes an ApiError before this.
NETWORK_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


def is_network_error(exc: BaseException) -> bool:
    """Return True for a network error (not for an HTTP error status)."""
    return isinstance(exc, NETWORK_ERRORS) and not isinstance(exc, urllib.error.HTTPError)


class ApiError(RuntimeError):
    """A Confluence REST API request failed."""


@dataclass
class ConfluenceApi:
    """A small client for the Confluence REST API, with a personal access token.

    In a dry run, GET requests run, but other requests only show what they
    would send. With a retry policy, GET requests (and requests marked as
    idempotent) try again after a network error.
    """

    base_url: str
    token: str
    dry_run: bool
    context: ssl.SSLContext | None = None
    timeout: float = 60.0
    opener: Callable[..., Any] = field(default=urllib.request.urlopen)
    retry_policy: RetryPolicy | None = None

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        content_type: str = "application/json",
        auth: bool = True,
        redact: bool = False,
        accept: str = "application/json",
        retry: bool | None = None,
    ) -> Any:
        """Send the request and return the decoded JSON response (or None).

        retry: try again after a network error. The default is True for GET
        and False for all other methods. Set it to True only for a request
        that is safe to send two times.
        """
        url = self.base_url + path
        if self.dry_run and method != "GET":
            shown = "<hidden>" if redact else json.dumps(body)
            print(f"# (dry run) {method} {url} {shown if body is not None else ''}".rstrip())
            return None
        if retry is None:
            retry = method == "GET"
        if retry and self.retry_policy is not None:
            return self.retry_policy.call(
                lambda: self._send(method, path, body, content_type, auth, accept),
                is_transient=is_network_error,
                what=f"{method} {url}",
            )
        return self._send(method, path, body, content_type, auth, accept)

    def _send(self, method: str, path: str, body: Any, content_type: str, auth: bool, accept: str) -> Any:
        """Send the request one time, and return the decoded response."""
        url = self.base_url + path

        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": accept, "X-Atlassian-Token": "no-check"}
        if data is not None:
            headers["Content-Type"] = content_type
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener(req, timeout=self.timeout, context=self.context) as response:
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise ApiError(f"{method} {path}: HTTP {exc.code}: {detail}") from exc
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text


def wait_until_running(api: ConfluenceApi, timeout: int) -> None:
    """Wait until GET /status shows that Confluence is RUNNING.

    Network errors do not stop the wait: Confluence is often not reachable
    while it starts, and the network of the executing host can be lost.
    """
    deadline = time.monotonic() + timeout
    last_state = None
    while True:
        try:
            state = (api.request("GET", "/status", auth=False, retry=False) or {}).get("state")
        except (ApiError, *NETWORK_ERRORS) as exc:
            state = f"not reachable ({exc})"
        if state == "RUNNING":
            print("Confluence is RUNNING.")
            return
        if state != last_state:
            print(f"Confluence state: {state}")
            last_state = state
        if time.monotonic() >= deadline:
            raise SystemExit(f"error: Confluence is not RUNNING after {timeout} s.")
        time.sleep(5)


def check_test_instance(api: ConfluenceApi) -> None:
    """Stop if the instance does not show the test instance marker.

    The replicate command puts the marker into the custom HTML of the test
    instance. Confluence adds the custom HTML to each page, also to the login
    page. Production does not have the marker. Thus, this check prevents
    changes to production, for example if the URL is incorrect.
    """
    page = api.request("GET", "/login.action", auth=False, accept="text/html")
    if not isinstance(page, str) or TEST_INSTANCE_MARKER not in page:
        raise SystemExit(
            f"error: {api.base_url}/login.action does not show the test instance marker "
            f"{TEST_INSTANCE_MARKER!r}. Is this the test instance? Nothing was changed."
        )
    print("The instance shows the test instance marker.")


def set_top_bar_colour(api: ConfluenceApi, colour: str) -> None:
    """Set the top bar colour of the global colour scheme (light and dark theme).

    Use GET /rest/api/color-scheme, change topBarColor, and send the scheme
    back with PUT /rest/api/color-scheme. The PUT sends the same scheme each
    time. Thus, it is safe to send two times after a network error.
    """
    scheme = api.request("GET", "/rest/api/color-scheme")
    if not isinstance(scheme, dict):
        raise ApiError(f"unexpected colour scheme response: {scheme!r}")
    models = [name for name in ("colorSchemeModelLight", "colorSchemeModelDark") if isinstance(scheme.get(name), dict)]
    if not models:
        raise ApiError(f"no colour scheme model in the response. Keys: {sorted(scheme)}")
    body = {name: dict(scheme[name], topBarColor=colour) for name in models}
    api.request("PUT", "/rest/api/color-scheme", body, retry=True)
    if not api.dry_run:
        print(f"Set topBarColor to {colour} in {', '.join(models)}.")


def list_licensed_apps(api: ConfluenceApi) -> list[tuple[str, str]]:
    """Return (key, name) of the installed Marketplace apps that use licenses."""
    data = api.request("GET", "/rest/plugins/1.0/installed-marketplace")
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        raise ApiError(f"unexpected response from installed-marketplace: {str(data)[:300]}")
    apps = []
    for plugin in plugins:
        if not isinstance(plugin, dict) or "key" not in plugin:
            continue
        if plugin.get("usesLicensing") is False:
            continue
        apps.append((str(plugin["key"]), str(plugin.get("name", plugin["key"]))))
    return sorted(apps, key=lambda app: app[1].lower())


def install_app_licenses(
    api: ConfluenceApi,
    app_keys: Sequence[str],
    prompt: Callable[[str], str] = getpass.getpass,
    ask: Callable[[str], str] = input,
) -> None:
    """Ask for the development license of each app, and install it.

    The license is not shown and not kept. An empty answer skips the app.
    After a network error, the result of the request is not known. The
    script does not send the license again automatically: it asks the
    operator.
    """
    apps = [(key, key) for key in app_keys] if app_keys else list_licensed_apps(api)
    if not apps:
        print("No licensed Marketplace apps found.")
        return
    if api.dry_run:
        for key, name in apps:
            print(f"# (dry run) Ask for the license of {name} ({key}), then PUT /rest/plugins/1.0/{key}-key/license")
        return

    failed = []
    for key, name in apps:
        raw = prompt(f"Development license for {name} ({key}), empty to skip: ")
        # Pasted licenses can contain line breaks. A license has no white space.
        license_key = "".join(raw.split())
        if not license_key:
            print(f"Skipped {name}.")
            continue
        path = f"/rest/plugins/1.0/{urllib.parse.quote(key, safe='')}-key/license"
        while True:
            try:
                api.request(
                    "PUT",
                    path,
                    {"rawLicense": license_key},
                    content_type="application/vnd.atl.plugins+json",
                    redact=True,
                    retry=False,
                )
            except ApiError as exc:
                print(f"ERROR: {name}: {exc}", file=sys.stderr)
                failed.append(name)
            except NETWORK_ERRORS as exc:
                print(
                    f"WARNING: {name}: network error ({type(exc).__name__}: {exc}). The result is not known: "
                    "Confluence possibly installed the license. Look at the app in the Universal Plugin Manager.",
                    file=sys.stderr,
                )
                if _ask_retry(ask, name):
                    continue
                failed.append(f"{name} (result not known)")
            else:
                print(f"Installed the license of {name}.")
            break
        del license_key, raw
    if failed:
        raise SystemExit(f"error: the license failed for: {', '.join(failed)}")


def _ask_retry(ask: Callable[[str], str], name: str) -> bool:
    """Ask the operator if the script must send the license again. Return True for "retry"."""
    try:
        answer = ask(f"Type 'retry' to send the license of {name} again, or press Enter to continue: ")
    except EOFError:
        return False
    return answer.strip().lower() == "retry"


def reindex(api: ConfluenceApi, wait: bool, timeout: int, poll: float = 15.0) -> None:
    """Start a full rebuild of the content index, and wait until it is complete.

    POST /rest/prototype/latest/index/reindex starts the rebuild.
    GET /rest/rebuildindex/latest/job shows the progress. The copied database
    can contain the last job of production. Thus, wait for a new job ID.

    The polls try again after network errors. The POST is not sent again
    automatically: after a network error, its result is not known. Then the
    script waits for a new job, if wait is set.
    """

    def current_job() -> dict[str, Any]:
        """Return the status of the newest reindex job (empty if there is none)."""
        job = api.request("GET", "/rest/rebuildindex/latest/job")
        return job if isinstance(job, dict) else {}

    old_id = current_job().get("id")
    try:
        started = api.request("POST", "/rest/prototype/latest/index/reindex", {})
    except NETWORK_ERRORS as exc:
        message = (
            f"network error when the script started the reindex ({type(exc).__name__}: {exc}). The result is not known."
        )
        if not wait:
            raise SystemExit(
                f"error: {message} Look at the content index in the administration, then run post-start -R again "
                "if necessary."
            ) from exc
        print(f"WARNING: {message} The script waits for a new reindex job.", file=sys.stderr)
        started = None
    if api.dry_run or not wait:
        return
    new_id = started.get("id") if isinstance(started, dict) else None

    deadline = time.monotonic() + timeout
    last = None
    while True:
        job = current_job()
        job_id = job.get("id")
        is_new = job_id == new_id if new_id is not None else job_id not in (None, old_id)
        if is_new:
            stage, progress = str(job.get("stage", "")), job.get("progress")
            if (stage, progress) != last:
                print(f"Reindex: stage {stage}, progress {progress} %")
                last = (stage, progress)
            if any(word in stage.upper() for word in ("FAIL", "CANCEL")):
                raise SystemExit(f"error: the reindex stopped: {job}")
            if isinstance(progress, (int, float)) and progress >= 100:
                print("The reindex is complete.")
                return
        if time.monotonic() >= deadline:
            raise SystemExit(f"error: the reindex is not complete after {timeout} s. Last status: {job}")
        time.sleep(poll)


def run_post_start(args: argparse.Namespace) -> None:
    """Do the "post-start" command."""
    do_all = not (args.colour or args.licenses or args.reindex)
    token = os.environ.get(args.token_env) or getpass.getpass("Personal access token of a Confluence administrator: ")
    if not token.strip():
        raise SystemExit("error: no token.")
    context = ssl.create_default_context(cafile=str(args.ca_file) if args.ca_file else None)
    api = ConfluenceApi(
        args.url,
        token.strip(),
        dry_run=not args.execute,
        context=context,
        retry_policy=RetryPolicy(limit=args.retry_limit),
    )

    if api.dry_run:
        print("# Dry run: the script reads from Confluence, but does not change it. Use --execute to change it.")

    try:
        step(f"Wait until {args.url} is running")
        wait_until_running(api, args.start_timeout)

        step("Make sure that this is the test instance")
        if args.skip_test_instance_check:
            print(
                "WARNING: --skip-test-instance-check is set. The script does not examine the instance.", file=sys.stderr
            )
        else:
            check_test_instance(api)

        if not api.dry_run and not args.yes:
            confirm(f"This changes the Confluence instance at {args.url}.")

        if do_all or args.colour:
            step(f"Set the top bar colour to {args.top_bar_colour}")
            set_top_bar_colour(api, args.top_bar_colour)

        if do_all or args.licenses:
            step("Install the development app licenses")
            install_app_licenses(api, args.app)

        if do_all or args.reindex:
            step("Rebuild the content index")
            reindex(api, wait=not args.no_wait, timeout=args.reindex_timeout)
    except ApiError as exc:
        raise SystemExit(f"error: {exc}") from exc

    print("\n# Dry run complete." if api.dry_run else "\nDone.")
