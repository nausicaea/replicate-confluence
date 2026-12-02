"""
Replicate a Confluence Data Center 10.2 instance from production to a test instance.

The script has two commands:

replicate   Copy the production data to the test instance. Confluence on the
            test host must be stopped. The script stops it, and it does not
            start it again.
              -A  Copy the attachments directory (rsync).
              -K  Copy the encryption keys directory (rsync).
                  With --rsync-dry-run, rsync only shows how much data it
                  would copy.
              -D  Replace the test database with the nightly production dump:
                    1. Copy the dump file to the test DB host.
                    2. Drop and create the test database.
                    3. Import the dump. With --delete-dump, delete the
                       copied dump after the import.
                    4. Replace the "denormalised permissions" procedures.
                    5. Change every trigger definer to the test definer.
                    6. Set the base URL and add the test banner (custom HTML).
                    7. Show all definers that are not the test definer.

post-start  Configure the test instance after you start Confluence again:
              -C  Set the top bar colour.
              -L  Install the development licenses of the Marketplace apps.
                  The script asks for each license. It does not keep them.
              -R  Rebuild the content index.

The default is a dry run. To run the commands, use --execute.

Network loss and sleep mode of this computer: the long steps run as jobs in
tmux sessions on the hosts: rsync on production, the java wait, the import
and the SQL on the test hosts. They continue when the connection stops. After a connection error, the script waits and
tries again (--retry-limit). The script starts each job only once. A lock on
the test hosts stops a second run. If this computer restarts, continue the
run with the same command line and --resume RUN_ID. The script shows the run
ID at the start.

Protection of production: on the production hosts, the script reads the
data only. It makes only a temporary run directory for the rsync jobs there
(job script, log, status, tmux socket), and deletes it after success.
Each test host must have the file /etc/confluence-replication-target, and no
production host may have it (this finds swapped arguments). The script also
stops if a test host is a production host (by name, by address, or, seen
from production, by machine ID and host name). post-start changes only an
instance that shows the test instance marker, which replicate -D adds.

If the environment variable NTFY_TOPIC is set, both commands send a
notification to ntfy when they are complete or when they fail. NTFY_SERVER
sets the server (default: https://ntfy.sh), and NTFY_TOKEN sets an access
token. The topic name is like a password: anybody who knows it can read the
notifications.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shlex
import subprocess
import time
import urllib.parse
from collections.abc import Sequence

from .confluence_api import run_post_start
from .constants import (
    BACKUP_DIR,
    HEX_COLOUR_RE,
    HOSTNAME_RE,
    IDENTIFIER_RE,
    NTFY_DEFAULT_SERVER,
    NTFY_TOPIC_RE,
    REPLICA_DUMP,
)
from .jobs import DEFAULT_REMOTE_DIR, check_remote_dir, check_run_id
from .journal import default_journal_dir
from .notify import Notifier, Redactor
from .replicate import run_replicate
from .retry import DEFAULT_RETRY_LIMIT, RetryLimitReached


def describe_error(exc: BaseException) -> str:
    """Return a short text for the error that stopped the script."""
    if isinstance(exc, subprocess.CalledProcessError):
        return f"error: command failed with exit code {exc.returncode}: {shlex.join(map(str, exc.cmd))}"
    if isinstance(exc, RetryLimitReached):
        return f"error: {exc}"
    if isinstance(exc, KeyboardInterrupt):
        return "Stopped by the operator."
    if isinstance(exc, SystemExit):
        return str(exc.code)
    return f"error: {type(exc).__name__}: {exc}"


def format_duration(seconds: float) -> str:
    """Return the duration as h:mm:ss."""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def hostname(value: str) -> str:
    """Accept only a host name or an IPv4 address (argparse type).

    Characters such as ":", "@" and "/" would change the meaning of the rsync
    targets.
    """
    if not HOSTNAME_RE.match(value):
        raise argparse.ArgumentTypeError(f"not a valid host name: {value!r}")
    return value


def identifier(value: str) -> str:
    """Accept only a safe MySQL identifier (argparse type)."""
    if not IDENTIFIER_RE.match(value):
        raise argparse.ArgumentTypeError(f"not a safe MySQL identifier: {value!r}")
    return value


def definer_host(value: str) -> str:
    """Accept only a safe host part of a MySQL account (argparse type)."""
    if "`" in value or "'" in value or not value:
        raise argparse.ArgumentTypeError(f"not a safe MySQL host: {value!r}")
    return value


def base_url(value: str) -> str:
    """Accept only an http or https URL, without a trailing slash (argparse type)."""
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise argparse.ArgumentTypeError(f"not a valid base URL: {value!r}")
    return value.rstrip("/")


def remote_directory(value: str) -> pathlib.PurePosixPath:
    """Accept only a safe absolute directory with two or more parts (argparse type)."""
    try:
        return check_remote_dir(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def run_id_type(value: str) -> str:
    """Accept only a safe run ID (argparse type)."""
    try:
        return check_run_id(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def ntfy_topic(value: str) -> str:
    """Accept only a valid ntfy topic name (argparse type)."""
    if not NTFY_TOPIC_RE.match(value):
        raise argparse.ArgumentTypeError(f"not a valid ntfy topic (A-Z, a-z, 0-9, _ and -, max. 64): {value!r}")
    return value


def hex_colour(value: str) -> str:
    """Accept only a colour in the form #RRGGBB (argparse type)."""
    if not HEX_COLOUR_RE.match(value):
        raise argparse.ArgumentTypeError(f"not a colour in the form #RRGGBB: {value!r}")
    return value.upper()


class HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    """Show the default values, and keep the line breaks of the description."""


def _add_common_arguments(parser: argparse._ActionsContainer) -> None:
    """Add the options that both commands have."""
    parser.add_argument(
        "-x",
        "--execute",
        action="store_true",
        help="run the commands (without this option, the script only shows them)",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    parser.add_argument(
        "--retry-limit",
        metavar="SECONDS",
        type=float,
        default=DEFAULT_RETRY_LIMIT,
        help="after a connection error, the script waits and tries again (the wait time increases up to 60 s); "
        "it stops when the connection errors continue for longer than this time (sleep mode of the computer "
        "does not count)",
    )


def _add_ntfy_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the options for ntfy notifications."""
    group = parser.add_argument_group("notifications")
    group.add_argument(
        "--ntfy-topic-env",
        metavar="VAR",
        default="NTFY_TOPIC",
        help="environment variable with the ntfy topic; if it is set, the script sends a "
        "notification when the command is complete or fails",
    )
    group.add_argument(
        "--ntfy-server-env",
        metavar="VAR",
        default="NTFY_SERVER",
        help=f"environment variable with the ntfy server URL (if it is not set: {NTFY_DEFAULT_SERVER})",
    )
    group.add_argument(
        "--ntfy-token-env",
        metavar="VAR",
        default="NTFY_TOKEN",
        help="environment variable with an ntfy access token (used only if it is set)",
    )


def _arg_parser() -> argparse.ArgumentParser:
    """Return the parser for the command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=HelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    rep = commands.add_parser(
        "replicate", formatter_class=HelpFormatter, help="copy the production data to the stopped test instance"
    )
    actions = rep.add_argument_group("actions")
    actions.add_argument("-A", "--attachments", action="store_true", help="copy the Confluence attachments")
    actions.add_argument("-K", "--keys", action="store_true", help="copy the Confluence encryption keys")
    actions.add_argument(
        "-D", "--database", action="store_true", help="replace the test database with the production dump"
    )

    run = rep.add_argument_group("execution")
    _add_common_arguments(run)
    run.add_argument("--ssh-user", default="root", help="SSH user on all hosts")
    run.add_argument(
        "--rsync-dry-run",
        action="store_true",
        help="run rsync with --dry-run: show how much data -A and -K would copy, but copy nothing "
        "(without -D, the script does not stop Confluence)",
    )
    run.add_argument(
        "--forward-agent",
        action="store_true",
        help="forward the SSH agent to production, so that production can connect to test",
    )
    run.add_argument(
        "--service", metavar="UNIT", default="confluence.service", help="systemd unit of Confluence on the test host"
    )
    run.add_argument(
        "--stop-service",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="stop the systemd unit before the replication (the script does not start it again)",
    )
    run.add_argument(
        "--stop-timeout",
        metavar="SECONDS",
        type=int,
        default=180,
        help="time to wait until no java process runs on the test host",
    )
    run.add_argument(
        "--java-user",
        metavar="USER",
        default="confluence",
        help="examine only the java processes of this OS user (an empty value examines all java processes)",
    )

    db = rep.add_argument_group("database")
    db.add_argument(
        "-u", "--user", type=identifier, default="confluence", help="the database user of Confluence, used as definer"
    )
    db.add_argument(
        "-d", "--database-name", type=identifier, default="confluence", help="the database name of Confluence"
    )
    db.add_argument(
        "--db-admin-user", type=identifier, default="root", help="the MySQL administrator user on the DB hosts"
    )
    db.add_argument(
        "--dump-file",
        type=pathlib.PurePosixPath,
        default=None,
        help=f"dump file on the production DB host (if not set: {BACKUP_DIR}/confluence.<weekday of today>.sql.gz)",
    )
    db.add_argument(
        "--delete-dump",
        action="store_true",
        help=f"delete the copied dump {REPLICA_DUMP} on the test DB host after a successful import",
    )
    db.add_argument(
        "--dev-definer-host",
        type=definer_host,
        default=None,
        help="host part of the test definer (if not set: IP address of DEV)",
    )
    db.add_argument(
        "--base-url",
        type=base_url,
        default=None,
        help="base URL of the test instance (if not set: the production base URL with the DEV host name)",
    )
    db.add_argument(
        "--banner-file",
        type=pathlib.Path,
        default=None,
        help="file with the HTML to put at the start of the body (if not set: the built-in DEV banner)",
    )
    db.add_argument("--no-banner", action="store_true", help="do not add a banner")

    run.add_argument(
        "--remote-dir",
        type=remote_directory,
        default=DEFAULT_REMOTE_DIR,
        help="directory for the lock (test hosts) and the run directories (job scripts, logs, status files, tmux "
        "sockets; on the test hosts, and on production for the rsync jobs)",
    )

    run.add_argument(
        "--resume",
        metavar="RUN_ID",
        type=run_id_type,
        default=None,
        help="continue the run RUN_ID after a stop (for example, a restart of this computer): use the same command "
        "line as the first attempt; the script does the safety checks again, stops Confluence again, finds the jobs "
        "on the hosts, and skips the complete steps",
    )
    run.add_argument(
        "--journal-dir",
        metavar="DIR",
        type=pathlib.Path,
        default=default_journal_dir(),
        help="directory on this computer for the journals of the runs (for --resume)",
    )

    _add_ntfy_arguments(rep)

    rep.add_argument("prod", type=hostname, help="the production Confluence host FQDN")
    rep.add_argument("prod_db", type=hostname, help="the production MySQL host FQDN")
    rep.add_argument("dev", type=hostname, help="the test Confluence host FQDN")
    rep.add_argument("dev_db", type=hostname, help="the test MySQL host FQDN")

    post = commands.add_parser(
        "post-start", formatter_class=HelpFormatter, help="configure the test instance after Confluence started"
    )
    actions = post.add_argument_group("actions (if none is set: all)")
    actions.add_argument("-C", "--colour", action="store_true", help="set the top bar colour")
    actions.add_argument("-L", "--licenses", action="store_true", help="install the development app licenses")
    actions.add_argument("-R", "--reindex", action="store_true", help="rebuild the content index")

    run = post.add_argument_group("execution")
    _add_common_arguments(run)
    run.add_argument(
        "--token-env",
        metavar="VAR",
        default="CONFLUENCE_TOKEN",
        help="environment variable with the personal access token of an administrator "
        "(if it is not set, the script asks for the token)",
    )
    run.add_argument(
        "--ca-file",
        type=pathlib.Path,
        default=None,
        help="CA certificates for the TLS connection (if not set: the system CAs)",
    )
    run.add_argument(
        "--start-timeout", metavar="SECONDS", type=int, default=900, help="time to wait until Confluence is RUNNING"
    )
    run.add_argument("--top-bar-colour", type=hex_colour, default="#FF3300", help="colour of the top bar")
    run.add_argument(
        "--app",
        metavar="KEY",
        action="append",
        default=[],
        help="ask only for the license of this app key (more than one is possible; "
        "if not set: all licensed Marketplace apps)",
    )
    run.add_argument(
        "--skip-test-instance-check",
        action="store_true",
        help="do not require the test instance marker on the login page (dangerous: "
        "the script can then change production if the URL is incorrect)",
    )
    run.add_argument("--no-wait", action="store_true", help="do not wait until the reindex is complete")
    run.add_argument(
        "--reindex-timeout",
        metavar="SECONDS",
        type=int,
        default=6 * 3600,
        help="time to wait until the reindex is complete",
    )

    _add_ntfy_arguments(post)

    post.add_argument("url", type=base_url, help="the base URL of the test Confluence instance")
    return parser


def make_notifier(args: argparse.Namespace) -> Notifier:
    """Make the notifier from the ntfy environment variables.

    Stop if the topic or the server URL is not valid. Do not show the values,
    because the topic is like a password.
    """
    topic = os.environ.get(args.ntfy_topic_env, "").strip()
    server = os.environ.get(args.ntfy_server_env, "").strip() or NTFY_DEFAULT_SERVER
    token = os.environ.get(args.ntfy_token_env, "").strip() or None
    if not topic:
        return Notifier(None)
    try:
        ntfy_topic(topic)
    except argparse.ArgumentTypeError:
        raise SystemExit(
            f"error: the value of {args.ntfy_topic_env} is not a valid ntfy topic (A-Z, a-z, 0-9, _ and -, max. 64)."
        ) from None
    try:
        server = base_url(server)
    except argparse.ArgumentTypeError:
        raise SystemExit(f"error: the value of {args.ntfy_server_env} is not an http or https URL.") from None
    return Notifier(f"{server}/{topic}", token, dry_run=not args.execute, redact=make_redactor(args))


def make_redactor(args: argparse.Namespace) -> Redactor:
    """Return the redactor that removes the hosts of the command line from the notifications."""
    if args.command == "replicate":
        hosts = {args.prod: "PROD", args.prod_db: "PROD_DB", args.dev: "DEV", args.dev_db: "DEV_DB"}
    else:
        hosts = {urllib.parse.urlsplit(args.url).hostname or "": "TEST_INSTANCE"}
    return Redactor({host: role for host, role in hosts.items() if host})


def describe_command(args: argparse.Namespace) -> tuple[str, str]:
    """Return a short title and a description of the command, for notifications.

    They do not name the hosts or the URL: anybody who knows the ntfy topic
    can read the notifications.
    """
    if args.command == "replicate":
        actions = [
            name
            for name, selected in (("attachments", args.attachments), ("keys", args.keys), ("database", args.database))
            if selected
        ]
        if args.rsync_dry_run:
            actions.append("rsync dry run")
        return "Confluence replication", f"Actions: {', '.join(actions)}"
    actions = [
        name
        for name, selected in (("colour", args.colour), ("licenses", args.licenses), ("reindex", args.reindex))
        if selected
    ] or ["all"]
    return "Confluence post-start", f"Actions: {', '.join(actions)}"


def main(argv: Sequence[str] | None = None) -> None:
    """Parse the command line, do the command, and send the notification."""
    args = _arg_parser().parse_args(argv)
    notifier = make_notifier(args)
    title, description = describe_command(args)
    start = time.monotonic()
    try:
        if args.command == "replicate":
            run_replicate(args)
        else:
            run_post_start(args)
    except BaseException as exc:
        error = describe_error(exc)
        run_id = getattr(args, "run_id", None)
        notifier.send(
            f"FAILED: {title}",
            f"{description}\n{error}\n"
            + (f"Run ID: {run_id}\n" if run_id else "")
            + f"Duration: {format_duration(time.monotonic() - start)}",
            priority="high",
            tags=["x"],
        )
        if isinstance(exc, (subprocess.CalledProcessError, RetryLimitReached, KeyboardInterrupt)):
            raise SystemExit(error) from exc
        raise
    notifier.send(
        f"Complete: {title}",
        f"{description}\nDuration: {format_duration(time.monotonic() - start)}",
        tags=["white_check_mark"],
    )
