"""Notifications through ntfy."""

from __future__ import annotations

import base64
import contextlib
import http.client
import ipaddress
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .constants import NTFY_MAX_MESSAGE_BYTES

# IPv4 and IPv6 addresses (IPv6: two or more groups with ":").
IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6_RE = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
HOST_CHARS = r"[A-Za-z0-9-]"


@dataclass
class Redactor:
    """Remove host names and addresses from the text of a notification.

    ntfy notifications are not encrypted end to end: the ntfy server and
    anybody who knows the topic can read them. Thus, a notification must not
    show the hosts. The redactor replaces each known host (also user@host)
    with its role, each other name in the domains of the known hosts with
    "<host>", and each IP address with "<address>".
    """

    hosts: dict[str, str] = field(default_factory=dict)  # host name or address -> role
    resolve: bool = True

    def __post_init__(self) -> None:
        """Add the addresses of the known hosts, and make the patterns."""
        names = dict(self.hosts)
        if self.resolve:
            for host, role in self.hosts.items():
                with contextlib.suppress(OSError):
                    names.setdefault(socket.gethostbyname(host), role)
        # The longest names first, so that "dev.example.com" is replaced before "dev".
        self._names = sorted(names.items(), key=lambda item: len(item[0]), reverse=True)
        domains = set()
        for host in self.hosts:
            if not _is_address(host) and host.count(".") >= 2:
                domains.add(host.split(".", 1)[1].lower())
        self._domain_re = (
            re.compile(
                rf"(?<![\w.-])(?:{HOST_CHARS}+\.)+(?:{'|'.join(re.escape(d) for d in sorted(domains))})(?![\w-])",
                re.IGNORECASE,
            )
            if domains
            else None
        )

    def __call__(self, text: str) -> str:
        """Return the text without host names and addresses."""
        for name, role in self._names:
            pattern = rf"(?<![\w.-])(?:[\w.-]+@)?{re.escape(name)}(?![\w-]|\.\w)"
            text = re.sub(pattern, role, text, flags=re.IGNORECASE)
        if self._domain_re is not None:
            text = self._domain_re.sub("<host>", text)
        text = IPV4_RE.sub("<address>", text)
        return IPV6_RE.sub(lambda m: "<address>" if _is_address(m.group(0)) else m.group(0), text)


def _is_address(value: str) -> bool:
    """Return True if the value is an IP address."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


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
    redact: Callable[[str], str] = field(default=lambda text: text)
    attempts: int = 3
    first_wait: float = 2.0

    def send(self, title: str, message: str, *, priority: str = "default", tags: Sequence[str] = ()) -> None:
        """Publish the message with a title, a priority and tags.

        The redactor removes host names and addresses from the title and the
        message first.
        """
        if not self.url:
            return
        title, message = self.redact(title), self.redact(message)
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
