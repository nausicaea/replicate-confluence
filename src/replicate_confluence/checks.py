"""Safety checks. They only read, and they run before the first change."""

from __future__ import annotations

import ipaddress
import shlex
import socket
import sys
from collections.abc import Sequence

from .constants import IDENTITY_COMMAND, PROD_SSH_OPTIONS, TARGET_MARKER_FILE
from .remote import MySQL, Remote


def check_host_role(remote: Remote, is_test: bool, dry_run: bool) -> None:
    """Stop if the marker file shows that the host has a different role.

    A test host must have TARGET_MARKER_FILE. A production host must not
    have it. The check only reads.
    """
    quoted = shlex.quote(str(TARGET_MARKER_FILE))
    output = remote.run_bash(f"if [ -e {quoted} ]; then echo present; else echo absent; fi", capture=True)
    if dry_run:
        return
    state = output.strip()
    if is_test and state != "present":
        raise SystemExit(
            f"error: the test host {remote.host} does not have {TARGET_MARKER_FILE}. If {remote.host} is "
            f"really a test host, create the file there (touch {TARGET_MARKER_FILE}). Nothing was changed."
        )
    if not is_test and state != "absent":
        raise SystemExit(
            f"error: the production host {remote.host} has {TARGET_MARKER_FILE} ({state!r}). "
            "Are the arguments in the correct order? Nothing was changed."
        )


def check_target_is_other_host(source: Remote, target_host: str, dry_run: bool) -> None:
    """Stop if, seen from the source host, the target host is the source host.

    The check runs on the source host (production), because rsync and scp
    resolve the target name there. The name can resolve to a different
    address there than on the local computer. The check only reads
    /etc/machine-id and the host name on both hosts. It stops if both are
    the same.
    """
    script = (
        f"{IDENTITY_COMMAND}; echo ---; "
        f"{shlex.join(['ssh', *PROD_SSH_OPTIONS, f'{source.user}@{target_host}', IDENTITY_COMMAND])}"
    )
    output = source.run_bash(script, capture=True)
    if dry_run:
        return
    source_id, _, target_id = output.partition("---")
    if not source_id.split() or not target_id.split():
        raise SystemExit(f"error: cannot identify {source.host} and {target_host}: {output!r}")
    if source_id.split() == target_id.split():
        raise SystemExit(
            f"error: seen from {source.host}, {target_host} is the same host "
            f"(same machine ID and host name). Nothing was changed."
        )


def check_definer_account(mysql: MySQL, user: str, host: str, dry_run: bool) -> None:
    """Stop if the definer account does not exist on the test DB server.

    The Atlassian article says that the definer account must exist and have
    privileges on the Confluence database. MySQL compares user@host exactly:
    'confluence'@'%' is not the same account as 'confluence'@'10.0.0.3'.
    The check only reads. A missing grant on the database gives a warning.
    """
    accounts = mysql.execute(f"SELECT Host FROM mysql.user WHERE User = '{user}';\n", use_database=False, capture=True)
    if dry_run:
        return
    hosts = accounts.split()
    if host not in hosts:
        raise SystemExit(
            f"error: the definer account '{user}'@'{host}' does not exist on {mysql.remote.host}. "
            f"Accounts of '{user}': {', '.join(repr(h) for h in hosts) or 'none'}. "
            "Use --dev-definer-host with the host of the account that Confluence uses. Nothing was changed."
        )
    grants = mysql.execute(f"SHOW GRANTS FOR '{user}'@'{host}';\n", use_database=False, capture=True)
    # "GRANT USAGE ON *.*" means no privileges. Thus, ignore it.
    has_grant = any(
        line.startswith("GRANT ")
        and not line.startswith("GRANT USAGE ON ")
        and (f" ON `{mysql.database}`.* " in line or " ON *.* " in line)
        for line in grants.splitlines()
    )
    if not has_grant:
        print(
            f"WARNING: '{user}'@'{host}' has no grant on `{mysql.database}`.*. "
            "Triggers and procedures can fail when they run.",
            file=sys.stderr,
        )


def resolve(host: str) -> str:
    """Return the IPv4 address of the host. Stop if it cannot be resolved."""
    try:
        return socket.gethostbyname(host)
    except OSError as exc:
        raise SystemExit(f"error: cannot resolve host {host!r}: {exc}") from exc


def check_hosts_differ(prod_hosts: Sequence[str], dev_hosts: Sequence[str]) -> None:
    """Stop if a test host is a production host or a loopback address.

    Compare each test host with each production host, by name and by
    address. (For example, the test DB host must not be the production
    Confluence host.)
    """
    prod_addresses = {host.lower(): resolve(host) for host in prod_hosts}
    for dev in dev_hosts:
        dev_address = resolve(dev)
        for prod, prod_address in prod_addresses.items():
            if dev.lower() == prod or dev_address == prod_address:
                raise SystemExit(f"error: the test host {dev} is the production host {prod} ({dev_address}).")
        if ipaddress.ip_address(dev_address).is_loopback:
            raise SystemExit(f"error: the test host {dev} resolves to a loopback address.")


def check_tools(remote: Remote, tools: Sequence[str], dry_run: bool) -> None:
    """Stop if a tool that the script needs is not installed on the host (read only)."""
    names = " ".join(shlex.quote(tool) for tool in tools)
    output = remote.run_bash(
        f'missing=; for t in {names}; do command -v "$t" >/dev/null || missing="$missing $t"; done; '
        'echo "missing:$missing"',
        capture=True,
    )
    if dry_run:
        return
    missing = output.strip().removeprefix("missing:").split()
    if missing:
        raise SystemExit(
            f"error: {remote.host} does not have these tools: {', '.join(missing)}. Install them. Nothing was changed."
        )
