"""Notifications through ntfy."""

from __future__ import annotations

import base64
import http.client
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .constants import NTFY_MAX_MESSAGE_BYTES


def ntfy_header(value: str) -> str:
    """Return the header value, RFC 2047 encoded if it is not ASCII."""
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


@dataclass
class Notifier:
    """Send notifications to an ntfy topic.

    If url is None, the notifier does nothing. In a dry run, it only shows
    the notification. After a network error or a server error (HTTP 5xx or
    429), the notifier tries again (attempts in total, with a wait time that
    doubles). A failed notification shows a warning, but it does not stop the
    script.
    """

    url: str | None
    token: str | None = None
    dry_run: bool = False
    timeout: float = 15.0
    opener: Callable[..., Any] = field(default=urllib.request.urlopen)
    attempts: int = 3
    first_wait: float = 2.0

    def send(self, title: str, message: str, *, priority: str = "default", tags: Sequence[str] = ()) -> None:
        """Publish the message with a title, a priority and tags."""
        if not self.url:
            return
        if self.dry_run:
            print(f"# (dry run) ntfy {self.url}: [{priority}] {title}: {message}")
            return
        data = message.encode("utf-8")
        if len(data) > NTFY_MAX_MESSAGE_BYTES:
            data = data[:NTFY_MAX_MESSAGE_BYTES].decode("utf-8", "ignore").encode("utf-8") + b"\n[...]"
        headers = {"Title": ntfy_header(title), "Priority": priority}
        if tags:
            headers["Tags"] = ",".join(tags)
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        wait = self.first_wait
        for attempt in range(1, self.attempts + 1):
            req = urllib.request.Request(self.url, data=data, method="POST", headers=headers)
            try:
                with self.opener(req, timeout=self.timeout) as response:
                    response.read()
                return
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                permanent = isinstance(exc, urllib.error.HTTPError) and exc.code < 500 and exc.code != 429
                if permanent or attempt == self.attempts:
                    print(f"WARNING: cannot send the ntfy notification: {exc}", file=sys.stderr)
                    return
                time.sleep(wait)
                wait *= 2
