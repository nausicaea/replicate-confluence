#!/usr/bin/env python3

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

Protection of production: on the production hosts, the script only reads.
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
import base64
import collections
import datetime
import getpass
import ipaddress
import json
import os
import pathlib
import re
import shlex
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

CONFLUENCE_HOME = pathlib.PurePosixPath("/var/atlassian/application-data/confluence")
BACKUP_DIR = pathlib.PurePosixPath("/var/lib/mysql/backup")
REPLICA_DUMP = BACKUP_DIR / "confluence.replication.sql.gz"

# The backup job names files with English weekday abbreviations. Do not use
# strftime("%a"), because it changes with the locale.
EN_US_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]+$")
# A DEFINER clause in mysqldump output, for example /*!50017 DEFINER=`user`@`host`*/
DEFINER_CLAUSE_RE = re.compile(r"(DEFINER\s*=\s*)(`(?:[^`]|``)*`@`(?:[^`]|``)*`)", re.IGNORECASE)
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")

# SSH options for the connections that production starts to the test hosts
# (rsync and scp). StrictHostKeyChecking=yes and UpdateHostKeys=no prevent
# changes to known_hosts on production.
PROD_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no"]

# Each test host must have this file, and no production host may have it.
# This finds swapped arguments: names and addresses cannot show which host is
# the test host. Create the file once on each test host (touch is enough).
TARGET_MARKER_FILE = pathlib.PurePosixPath("/etc/confluence-replication-target")

# Read-only command that identifies a host.
IDENTITY_COMMAND = "cat /etc/machine-id; hostname --fqdn"

# The replicate command puts this marker at the start of the custom HTML
# "afterBodyStart" of the test instance. post-start changes only an instance
# that shows the marker. Production never has the marker.
TEST_INSTANCE_MARKER = "<!-- replicate_confluence: test instance -->"
HEX_COLOUR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
NTFY_TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
NTFY_DEFAULT_SERVER = "https://ntfy.sh"
NTFY_MAX_MESSAGE_BYTES = 4000  # ntfy sends longer messages as attachments.

DENORMALISED_PROCEDURES = (
    "content_perm_set_procedure_for_denormalised_permissions",
    "content_permission_procedure_for_denormalised_permissions",
    "content_procedure_for_denormalised_permissions",
    "space_permission_procedure_for_denormalised_permissions",
    "space_procedure_for_denormalised_permissions",
)

# Confluence 10 keeps the global settings as JSON in the PLUGIN_SETTING table.
# (The BANDANA table is read-only since Confluence 10.0.)
SETTINGS_NAMESPACE = "_GLOBAL"
SETTINGS_KEY = "atlassian.confluence.settings"
SETTINGS_CLASS = "com.atlassian.confluence.setup.settings.Settings"
CUSTOM_HTML_CLASS = "com.atlassian.confluence.setup.settings.CustomHtmlSettings"

DEFAULT_BANNER = (
    '<div id="banner" style="background-color: #ffffff; border: 2px solid #d20537; '
    'margin: 4px; padding: 2px; font-weight: bold; text-align: center;">\r\n'
    '<h2><font color="#d20537"><b>DEV Instance, NO productive data!</b></font></h2>\r\n'
    "</div>\r\n"
)


class Runner(Protocol):
    """Run a local command (normally "ssh ...")."""

    def __call__(
        self,
        args: Sequence[str],
        *,
        input: str | None = None,
        capture: bool = False,
    ) -> str:
        """Run the command. Return its standard output if capture is set, else ""."""
        ...


def subprocess_runner(
    args: Sequence[str],
    *,
    input: str | None = None,
    capture: bool = False,
) -> str:
    """Run the command and return its output if capture is set.

    Raise subprocess.CalledProcessError if the command fails.
    """
    print("+ " + shlex.join(args), file=sys.stderr, flush=True)
    # Without input, give an empty standard input (as "ssh -n"). Else ssh can
    # read the terminal of the operator.
    result = subprocess.run(
        list(args),
        check=True,
        text=True,
        input=input,
        stdin=subprocess.DEVNULL if input is None else None,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout if capture else ""


def dry_runner(
    args: Sequence[str],
    *,
    input: str | None = None,
    capture: bool = False,
) -> str:
    """Show the command and its standard input, but do not run the command."""
    line = "+ " + shlex.join(args)
    if input is not None:
        line += " <<'SQL'\n" + input.rstrip("\n") + "\nSQL"
    print(line, flush=True)
    return ""


@dataclass(frozen=True)
class Remote:
    """A host that the script controls through SSH."""

    host: str
    user: str
    runner: Runner
    forward_agent: bool = False

    @property
    def target(self) -> str:
        """Return the SSH destination, user@host."""
        return f"{self.user}@{self.host}"

    def run(
        self,
        command: Sequence[str],
        *,
        input: str | None = None,
        capture: bool = False,
    ) -> str:
        """Run the command on the host.

        SSH sends the command to the remote shell as one string. Thus, quote
        each argument. Else the remote shell splits SQL text at ";" and spaces.
        """
        ssh = ["ssh", "-o", "BatchMode=yes"]
        if self.forward_agent:
            ssh.append("-A")
        ssh += [self.target, shlex.join(command)]
        return self.runner(ssh, input=input, capture=capture)

    def run_bash(self, script: str, *, capture: bool = False) -> str:
        """Run a bash script on the host, with errexit and pipefail."""
        return self.run(["bash", "-o", "errexit", "-o", "pipefail", "-c", script], capture=capture)


@dataclass(frozen=True)
class MySQL:
    """The MySQL client on a remote host, for one database."""

    remote: Remote
    admin_user: str
    database: str

    def client_args(self, *, use_database: bool = True) -> list[str]:
        """Return the arguments of the mysql client."""
        args = [
            "mysql",
            f"--user={self.admin_user}",
            "--default-character-set=utf8mb4",
            "--show-warnings",
        ]
        if use_database:
            args.append(f"--database={self.database}")
        return args

    def execute(self, sql: str, *, use_database: bool = True, capture: bool = False) -> str:
        """Run the SQL and return the output if capture is set.

        The SQL goes through standard input. This prevents quoting problems.
        With capture, the output has no column names and uses tabs.
        """
        args = self.client_args(use_database=use_database)
        if capture:
            args += ["--batch", "--skip-column-names"]
        return self.remote.run(args, input=sql, capture=capture)


def step(title: str) -> None:
    """Show the title of the next step."""
    print(f"\n### {title}", flush=True)


def wait_for_no_java(dev_app: Remote, timeout: int, java_user: str | None) -> None:
    """Stop the script if a java process still runs on the test Confluence host.

    "systemctl stop" can return before the JVM stops (for example, after the
    stop timeout of the unit). Thus, wait until no java process runs.
    """
    pgrep = ["pgrep", "--exact"] + (["--euid", java_user] if java_user else []) + ["java"]
    pgrep_cmd = shlex.join(pgrep)
    dev_app.run_bash(
        f"for _ in $(seq {int(timeout)}); do {pgrep_cmd} >/dev/null || exit 0; sleep 1; done; "
        "echo \"Java is still running. Stop Confluence, then try again:\" >&2; "
        f"{shlex.join(pgrep[:1] + ['--list-full'] + pgrep[1:])} >&2; exit 1"
    )


def sync_directory(prod: Remote, dev_host: str, path: pathlib.PurePosixPath, *, rsync_dry_run: bool = False) -> None:
    """Copy a directory from production to the same path on the test host.

    rsync runs on production. It only reads there: the source is local, and
    --delete deletes only on the receiver (the test host).

    With rsync_dry_run, rsync compares the directories and shows the
    statistics (for example "Total transferred file size"), but it does not
    copy or delete files.
    """
    options = ["--archive", "--delete", "--stats", "--human-readable"]
    if rsync_dry_run:
        options.append("--dry-run")
    prod.run([
        "rsync", *options,
        "--rsh=" + shlex.join(["ssh", *PROD_SSH_OPTIONS]),
        f"{path}/",
        f"{prod.user}@{dev_host}:{path}/",
    ])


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
        raise SystemExit(f"error: seen from {source.host}, {target_host} is the same host "
                         f"(same machine ID and host name). Nothing was changed.")


def dump_path_for(date: datetime.date) -> pathlib.PurePosixPath:
    """Return the path of the nightly dump for the weekday of the date."""
    weekday = EN_US_WEEKDAYS[date.weekday()]
    return BACKUP_DIR / f"confluence.{weekday}.sql.gz"


def copy_db_dump(prod_db: Remote, dev_db_host: str, src_path: pathlib.PurePosixPath) -> pathlib.PurePosixPath:
    """Copy the dump from the production DB host to the test DB host.

    Stop if the dump is missing or empty. Show the time of the dump, so that
    the operator can see if the backup job ran today.
    """
    quoted = shlex.quote(str(src_path))
    prod_db.run_bash(f"test -s {quoted} && ls -l --time-style=full-iso {quoted}")
    prod_db.run([
        "scp", *PROD_SSH_OPTIONS,
        str(src_path),
        f"{prod_db.user}@{dev_db_host}:{REPLICA_DUMP}",
    ])
    return REPLICA_DUMP


def recreate_db(mysql: MySQL) -> None:
    """Drop the test database and create it again, empty."""
    db = mysql.database
    mysql.execute(
        f"DROP DATABASE IF EXISTS `{db}`;\n"
        f"CREATE DATABASE `{db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;\n",
        use_database=False,
    )


def import_db_dump(mysql: MySQL, dump: pathlib.PurePosixPath) -> None:
    """Import the gzip dump into the test database.

    pipefail makes a gunzip error fail the command. The exit code goes back
    through SSH, so the script stops on an error.
    """
    client = mysql.client_args() + ["--max_allowed_packet=384M"]
    mysql.remote.run_bash(f"time gunzip -c {shlex.quote(str(dump))} | {shlex.join(client)}")


def delete_db_dump(remote: Remote, dump: pathlib.PurePosixPath) -> None:
    """Delete the copied dump on the test DB host.

    Delete only the copy (REPLICA_DUMP), never the nightly dumps of production.
    """
    if dump != REPLICA_DUMP:
        raise ValueError(f"refusing to delete {dump}: it is not the copied dump {REPLICA_DUMP}")
    remote.run(["rm", "--verbose", "--", str(dump)])


def procedures_sql(definer: str) -> str:
    """Return the SQL that creates the procedures again with the definer.

    This is solution 3 (MySQL 8.x) of the Atlassian article "Rebuild Confluence
    procedures and triggers in a MySQL database".
    """
    drops = "".join(f"DROP PROCEDURE IF EXISTS `{name}`;\n" for name in DENORMALISED_PROCEDURES)
    creates = "".join(
        f"CREATE DEFINER = {definer} PROCEDURE `{name}`(OUT isServiceDisabled TINYINT(1))\n"
        "BEGIN\n"
        "    SET isServiceDisabled = TRUE;\n"
        "END//\n\n"
        for name in DENORMALISED_PROCEDURES
    )
    return drops + "\nDELIMITER //\n\n" + creates + "DELIMITER ;\n"


def fix_procedures(mysql: MySQL, definer: str) -> None:
    """Create the "denormalised permissions" procedures again with the test definer."""
    mysql.execute(procedures_sql(definer))


def rewrite_definers(sql: str, new_definer: str) -> tuple[str, collections.Counter[str]]:
    """Replace every other definer in the DEFINER clauses with the new definer.

    This is the same as the trigger step of the Atlassian article: "replace
    every old definer with the new one". Only DEFINER clauses change, not
    other text. Return the new SQL and the count of each replaced definer.
    """
    replaced: collections.Counter[str] = collections.Counter()

    def replace(match: re.Match[str]) -> str:
        """Return the DEFINER clause with the new definer."""
        if match.group(2) == new_definer:
            return match.group(0)
        replaced[match.group(2)] += 1
        return match.group(1) + new_definer

    return DEFINER_CLAUSE_RE.sub(replace, sql), replaced


def fix_triggers(mysql: MySQL, new_definer: str, dry_run: bool) -> None:
    """Export the triggers, change their definers, and import them again.

    This is the trigger step of the Atlassian article "Rebuild Confluence
    procedures and triggers in a MySQL database", with the same mysqldump
    options.
    """
    dump = mysql.remote.run(
        [
            "mysqldump",
            f"--user={mysql.admin_user}",
            "--triggers", "--add-drop-trigger",
            "--no-create-info", "--no-data", "--no-create-db",
            "--skip-opt",
            mysql.database,
        ],
        capture=True,
    )
    if dry_run:
        print(f"# (dry run) In the trigger dump, change every other definer to {new_definer}, then import it.")
        mysql.execute(f"-- trigger dump with DEFINER={new_definer}")
        return

    new_dump, replaced = rewrite_definers(dump, new_definer)
    if not replaced:
        print(f"All triggers already use the definer {new_definer}.")
        return
    for old_definer, count in sorted(replaced.items()):
        print(f"Changing {count} trigger definer(s) from {old_definer} to {new_definer}.")
    mysql.execute(new_dump)


def check_definer_account(mysql: MySQL, user: str, host: str, dry_run: bool) -> None:
    """Stop if the definer account does not exist on the test DB server.

    The Atlassian article says that the definer account must exist and have
    privileges on the Confluence database. MySQL compares user@host exactly:
    'confluence'@'%' is not the same account as 'confluence'@'10.0.0.3'.
    The check only reads. A missing grant on the database gives a warning.
    """
    accounts = mysql.execute(f"SELECT Host FROM mysql.user WHERE User = '{user}';\n",
                             use_database=False, capture=True)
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
        line.startswith("GRANT ") and not line.startswith("GRANT USAGE ON ")
        and (f" ON `{mysql.database}`.* " in line or " ON *.* " in line)
        for line in grants.splitlines()
    )
    if not has_grant:
        print(f"WARNING: '{user}'@'{host}' has no grant on `{mysql.database}`.*. "
              "Triggers and procedures can fail when they run.", file=sys.stderr)


def sql_utf8_literal(text: str) -> str:
    """Return a MySQL expression for the text that needs no escaping."""
    return f"CONVERT(X'{text.encode('utf-8').hex()}' USING utf8mb4)"


def find_plugin_setting_table(mysql: MySQL) -> str:
    """Return the name of the PLUGIN_SETTING table, with its case in this database."""
    output = mysql.execute(
        "SELECT TABLE_NAME FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{mysql.database}' AND LOWER(TABLE_NAME) = 'plugin_setting';\n",
        capture=True,
    )
    names = output.split()
    if len(names) != 1:
        raise SystemExit(f"error: expected one PLUGIN_SETTING table, found {names}. Is this Confluence 10?")
    name = names[0]
    if not IDENTIFIER_RE.match(name):
        raise SystemExit(f"error: unexpected table name {name!r}")
    return name


def split_type_line(raw: str) -> tuple[str, str]:
    """Split the value into the type line and the JSON.

    Confluence 10 writes a type line, for example "#java.lang.String", before
    the JSON. Return the type line (with its line break) and the JSON.
    """
    if raw.startswith("#"):
        head, separator, body = raw.partition("\n")
        return head + separator, body
    return "", raw


def typed_object(node: Any, class_name: str) -> dict[str, Any]:
    """Return the object in a Jackson type wrapper, ["class name", {...}].

    Stop if the node does not have this form. Then the script changes nothing.
    """
    if isinstance(node, list) and len(node) == 2 and node[0] == class_name and isinstance(node[1], dict):
        return node[1]
    raise SystemExit(
        f"error: expected [\"{class_name}\", {{...}}] in the global settings, found {str(node)[:200]}. "
        "Nothing was changed."
    )


def derive_base_url(prod_base_url: str, dev_host: str) -> str:
    """Return the production base URL with the host name of the test instance."""
    parts = urllib.parse.urlsplit(prod_base_url)
    netloc = dev_host if parts.port is None else f"{dev_host}:{parts.port}"
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc)).rstrip("/")


def edit_global_settings(raw: str, base_url: str | None, dev_host: str, banner: str | None) -> tuple[str, list[str]]:
    """Change the base URL and the banner in the global settings value.

    The value is a type line and JSON with Jackson type wrappers:
        #java.lang.String
        ["com.atlassian.confluence.setup.settings.Settings",{..., "baseUrl":"...",
         "customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",
                               {"beforeHeadEnd":"...","afterBodyStart":"...","beforeBodyEnd":"..."}], ...}]

    If base_url is None, use the production base URL with the test host name.
    Put the test instance marker and the banner at the start of
    "afterBodyStart", if they are not there yet.
    Return the new JSON and a description of the changes.
    """
    type_line, body = split_type_line(raw)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: the global settings are not JSON ({exc}). Nothing was changed.") from exc
    settings = typed_object(data, SETTINGS_CLASS)

    changes: list[str] = []

    old_url = settings.get("baseUrl")
    if not isinstance(old_url, str) or not old_url:
        raise SystemExit("error: the global settings have no baseUrl. Nothing was changed.")
    new_url = base_url or derive_base_url(old_url, dev_host)
    if old_url != new_url:
        settings["baseUrl"] = new_url
        changes.append(f"baseUrl: {old_url} -> {new_url}")

    if settings.get("customHtmlSettings") is None:
        settings["customHtmlSettings"] = [CUSTOM_HTML_CLASS, {"beforeHeadEnd": "", "afterBodyStart": "", "beforeBodyEnd": ""}]
    custom_html = typed_object(settings["customHtmlSettings"], CUSTOM_HTML_CLASS)
    old_html = custom_html.get("afterBodyStart") or ""
    prefix = TEST_INSTANCE_MARKER + "\r\n" + (banner or "")
    if not old_html.startswith(prefix):
        custom_html["afterBodyStart"] = prefix + old_html
        changes.append("afterBodyStart: added the test instance marker" + (" and the banner" if banner else ""))

    return type_line + json.dumps(data, ensure_ascii=False, separators=(",", ":")), changes


def update_global_settings(
    mysql: MySQL,
    base_url: str | None,
    dev_host: str,
    banner: str | None,
    dry_run: bool,
) -> None:
    """Set the base URL and the custom HTML banner in the test database."""
    if dry_run:
        print(f"# (dry run) Read {SETTINGS_NAMESPACE}/{SETTINGS_KEY} from PLUGIN_SETTING, "
              f"set baseUrl to {base_url or 'the production URL with host ' + dev_host}, "
              "add the test instance marker" + (" and the banner" if banner else "")
              + " to afterBodyStart, then write it back.")
        return

    table = find_plugin_setting_table(mysql)
    where = f"WHERE namespace = '{SETTINGS_NAMESPACE}' AND setting_key = '{SETTINGS_KEY}'"
    # HEX() keeps tabs and new lines in the value from breaking the batch output.
    rows = mysql.execute(f"SELECT HEX(setting_value) FROM `{table}` {where};\n", capture=True).split()
    if len(rows) != 1:
        raise SystemExit(f"error: expected one {SETTINGS_KEY} row in {table}, found {len(rows)}.")
    raw = bytes.fromhex(rows[0]).decode("utf-8")

    new_raw, changes = edit_global_settings(raw, base_url, dev_host, banner)
    if not changes:
        print("The global settings are already correct.")
        return
    mysql.execute(f"UPDATE `{table}` SET setting_value = {sql_utf8_literal(new_raw)} {where};\n")
    for change in changes:
        print("Changed " + change)


def report_foreign_definers(mysql: MySQL, expected_definer: str, dry_run: bool) -> None:
    """Show all triggers, routines and views that do not use the expected definer."""
    db = mysql.database
    output = mysql.execute(
        "SELECT 'TRIGGER', TRIGGER_NAME, DEFINER FROM information_schema.TRIGGERS "
        f"WHERE TRIGGER_SCHEMA = '{db}'\n"
        "UNION ALL SELECT 'ROUTINE', ROUTINE_NAME, DEFINER FROM information_schema.ROUTINES "
        f"WHERE ROUTINE_SCHEMA = '{db}'\n"
        "UNION ALL SELECT 'VIEW', TABLE_NAME, DEFINER FROM information_schema.VIEWS "
        f"WHERE TABLE_SCHEMA = '{db}';\n",
        capture=True,
    )
    if dry_run:
        return
    # information_schema shows the definer without backticks: user@host
    expected = expected_definer.replace("`", "")
    foreign = [line for line in output.splitlines() if line and line.split("\t")[-1] != expected]
    if foreign:
        print(f"WARNING: These objects do not use the definer {expected}:", file=sys.stderr)
        for line in foreign:
            print("  " + line.replace("\t", "  "), file=sys.stderr)
    else:
        print(f"All triggers, routines and views use the definer {expected}.")


class ApiError(RuntimeError):
    """A Confluence REST API request failed."""


@dataclass
class ConfluenceApi:
    """A small client for the Confluence REST API, with a personal access token.

    In a dry run, GET requests run, but other requests only show what they
    would send.
    """

    base_url: str
    token: str
    dry_run: bool
    context: ssl.SSLContext | None = None
    timeout: float = 60.0
    opener: Callable[..., Any] = field(default=urllib.request.urlopen)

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
    ) -> Any:
        """Send the request and return the decoded JSON response (or None)."""
        url = self.base_url + path
        if self.dry_run and method != "GET":
            shown = "<hidden>" if redact else json.dumps(body)
            print(f"# (dry run) {method} {url} {shown if body is not None else ''}".rstrip())
            return None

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
    """Wait until GET /status shows that Confluence is RUNNING."""
    deadline = time.monotonic() + timeout
    last_state = None
    while True:
        try:
            state = (api.request("GET", "/status", auth=False) or {}).get("state")
        except (ApiError, urllib.error.URLError, OSError) as exc:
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
    back with PUT /rest/api/color-scheme.
    """
    scheme = api.request("GET", "/rest/api/color-scheme")
    if not isinstance(scheme, dict):
        raise ApiError(f"unexpected colour scheme response: {scheme!r}")
    models = [name for name in ("colorSchemeModelLight", "colorSchemeModelDark") if isinstance(scheme.get(name), dict)]
    if not models:
        raise ApiError(f"no colour scheme model in the response. Keys: {sorted(scheme)}")
    body = {name: dict(scheme[name], topBarColor=colour) for name in models}
    api.request("PUT", "/rest/api/color-scheme", body)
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
) -> None:
    """Ask for the development license of each app, and install it.

    The license is not shown and not kept. An empty answer skips the app.
    """
    apps = [(key, key) for key in app_keys] if app_keys else list_licensed_apps(api)
    if not apps:
        print("No licensed Marketplace apps found.")
        return
    if api.dry_run:
        for key, name in apps:
            print(f"# (dry run) Ask for the license of {name} ({key}), then "
                  f"PUT /rest/plugins/1.0/{key}-key/license")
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
        try:
            api.request("PUT", path, {"rawLicense": license_key},
                        content_type="application/vnd.atl.plugins+json", redact=True)
        except ApiError as exc:
            print(f"ERROR: {name}: {exc}", file=sys.stderr)
            failed.append(name)
        else:
            print(f"Installed the license of {name}.")
        del license_key, raw
    if failed:
        raise SystemExit(f"error: the license failed for: {', '.join(failed)}")


def reindex(api: ConfluenceApi, wait: bool, timeout: int, poll: float = 15.0) -> None:
    """Start a full rebuild of the content index, and wait until it is complete.

    POST /rest/prototype/latest/index/reindex starts the rebuild.
    GET /rest/rebuildindex/latest/job shows the progress. The copied database
    can contain the last job of production. Thus, wait for a new job ID.
    """
    def current_job() -> dict[str, Any]:
        """Return the status of the newest reindex job (empty if there is none)."""
        job = api.request("GET", "/rest/rebuildindex/latest/job")
        return job if isinstance(job, dict) else {}

    old_id = current_job().get("id")
    started = api.request("POST", "/rest/prototype/latest/index/reindex", {})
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


def ntfy_header(value: str) -> str:
    """Return the header value, RFC 2047 encoded if it is not ASCII."""
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


@dataclass
class Notifier:
    """Send notifications to an ntfy topic.

    If url is None, the notifier does nothing. In a dry run, it only shows
    the notification. A failed notification shows a warning, but it does not
    stop the script.
    """

    url: str | None
    token: str | None = None
    dry_run: bool = False
    timeout: float = 15.0
    opener: Callable[..., Any] = field(default=urllib.request.urlopen)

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
        req = urllib.request.Request(self.url, data=data, method="POST", headers=headers)
        try:
            with self.opener(req, timeout=self.timeout) as response:
                response.read()
        except (urllib.error.URLError, OSError) as exc:
            print(f"WARNING: cannot send the ntfy notification: {exc}", file=sys.stderr)


def describe_error(exc: BaseException) -> str:
    """Return a short text for the error that stopped the script."""
    if isinstance(exc, subprocess.CalledProcessError):
        return f"error: command failed with exit code {exc.returncode}: {shlex.join(map(str, exc.cmd))}"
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


def resolve(host: str) -> str:
    """Return the IPv4 address of the host. Stop if it cannot be resolved."""
    try:
        return socket.gethostbyname(host)
    except OSError as exc:
        raise SystemExit(f"error: cannot resolve host {host!r}: {exc}") from exc


def hostname(value: str) -> str:
    """Accept only a host name or an IPv4 address (argparse type).

    Characters such as ":", "@" and "/" would change the meaning of the rsync
    and scp targets.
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


def confirm(message: str) -> None:
    """Ask the operator to type "yes". Stop for all other answers."""
    if not sys.stdin.isatty():
        raise SystemExit("error: no terminal for confirmation. Use --yes.")
    answer = input(f"{message} Type 'yes' to continue: ")
    if answer.strip().lower() != "yes":
        raise SystemExit("Stopped.")


class HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    """Show the default values, and keep the line breaks of the description."""


def _add_common_arguments(parser: argparse._ActionsContainer) -> None:
    """Add the options that both commands have."""
    parser.add_argument("-x", "--execute", action="store_true",
                        help="run the commands (without this option, the script only shows them)")
    parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")


def _add_ntfy_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the options for ntfy notifications."""
    group = parser.add_argument_group("notifications")
    group.add_argument("--ntfy-topic-env", metavar="VAR", default="NTFY_TOPIC",
                       help="environment variable with the ntfy topic; if it is set, the script sends a "
                            "notification when the command is complete or fails")
    group.add_argument("--ntfy-server-env", metavar="VAR", default="NTFY_SERVER",
                       help=f"environment variable with the ntfy server URL (if it is not set: {NTFY_DEFAULT_SERVER})")
    group.add_argument("--ntfy-token-env", metavar="VAR", default="NTFY_TOKEN",
                       help="environment variable with an ntfy access token (used only if it is set)")


def _arg_parser() -> argparse.ArgumentParser:
    """Return the parser for the command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=HelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    rep = commands.add_parser("replicate", formatter_class=HelpFormatter,
                              help="copy the production data to the stopped test instance")
    actions = rep.add_argument_group("actions")
    actions.add_argument("-A", "--attachments", action="store_true", help="copy the Confluence attachments")
    actions.add_argument("-K", "--keys", action="store_true", help="copy the Confluence encryption keys")
    actions.add_argument("-D", "--database", action="store_true", help="replace the test database with the production dump")

    run = rep.add_argument_group("execution")
    _add_common_arguments(run)
    run.add_argument("--ssh-user", default="root", help="SSH user on all hosts")
    run.add_argument("--rsync-dry-run", action="store_true",
                     help="run rsync with --dry-run: show how much data -A and -K would copy, but copy nothing "
                          "(without -D, the script does not stop Confluence)")
    run.add_argument("--forward-agent", action="store_true",
                     help="forward the SSH agent to production, so that production can connect to test")
    run.add_argument("--service", metavar="UNIT", default="confluence.service",
                     help="systemd unit of Confluence on the test host")
    run.add_argument("--stop-service", action=argparse.BooleanOptionalAction, default=True,
                     help="stop the systemd unit before the replication (the script does not start it again)")
    run.add_argument("--stop-timeout", metavar="SECONDS", type=int, default=180,
                     help="time to wait until no java process runs on the test host")
    run.add_argument("--java-user", metavar="USER", default="confluence",
                     help="examine only the java processes of this OS user (an empty value examines all java processes)")

    db = rep.add_argument_group("database")
    db.add_argument("-u", "--user", type=identifier, default="confluence",
                    help="the database user of Confluence, used as definer")
    db.add_argument("-d", "--database-name", type=identifier, default="confluence",
                    help="the database name of Confluence")
    db.add_argument("--db-admin-user", type=identifier, default="root",
                    help="the MySQL administrator user on the DB hosts")
    db.add_argument("--dump-file", type=pathlib.PurePosixPath, default=None,
                    help="dump file on the production DB host "
                         f"(if not set: {BACKUP_DIR}/confluence.<weekday of today>.sql.gz)")
    db.add_argument("--delete-dump", action="store_true",
                    help=f"delete the copied dump {REPLICA_DUMP} on the test DB host after a successful import")
    db.add_argument("--dev-definer-host", type=definer_host, default=None,
                    help="host part of the test definer (if not set: IP address of DEV)")
    db.add_argument("--base-url", type=base_url, default=None,
                    help="base URL of the test instance (if not set: the production base URL with the DEV host name)")
    db.add_argument("--banner-file", type=pathlib.Path, default=None,
                    help="file with the HTML to put at the start of the body (if not set: the built-in DEV banner)")
    db.add_argument("--no-banner", action="store_true", help="do not add a banner")

    _add_ntfy_arguments(rep)

    rep.add_argument("prod", type=hostname, help="the production Confluence host FQDN")
    rep.add_argument("prod_db", type=hostname, help="the production MySQL host FQDN")
    rep.add_argument("dev", type=hostname, help="the test Confluence host FQDN")
    rep.add_argument("dev_db", type=hostname, help="the test MySQL host FQDN")

    post = commands.add_parser("post-start", formatter_class=HelpFormatter,
                               help="configure the test instance after Confluence started")
    actions = post.add_argument_group("actions (if none is set: all)")
    actions.add_argument("-C", "--colour", action="store_true", help="set the top bar colour")
    actions.add_argument("-L", "--licenses", action="store_true", help="install the development app licenses")
    actions.add_argument("-R", "--reindex", action="store_true", help="rebuild the content index")

    run = post.add_argument_group("execution")
    _add_common_arguments(run)
    run.add_argument("--token-env", metavar="VAR", default="CONFLUENCE_TOKEN",
                     help="environment variable with the personal access token of an administrator "
                          "(if it is not set, the script asks for the token)")
    run.add_argument("--ca-file", type=pathlib.Path, default=None,
                     help="CA certificates for the TLS connection (if not set: the system CAs)")
    run.add_argument("--start-timeout", metavar="SECONDS", type=int, default=900,
                     help="time to wait until Confluence is RUNNING")
    run.add_argument("--top-bar-colour", type=hex_colour, default="#FF3300", help="colour of the top bar")
    run.add_argument("--app", metavar="KEY", action="append", default=[],
                     help="ask only for the license of this app key (more than one is possible; "
                          "if not set: all licensed Marketplace apps)")
    run.add_argument("--skip-test-instance-check", action="store_true",
                     help="do not require the test instance marker on the login page (dangerous: "
                          "the script can then change production if the URL is incorrect)")
    run.add_argument("--no-wait", action="store_true", help="do not wait until the reindex is complete")
    run.add_argument("--reindex-timeout", metavar="SECONDS", type=int, default=6 * 3600,
                     help="time to wait until the reindex is complete")

    _add_ntfy_arguments(post)

    post.add_argument("url", type=base_url, help="the base URL of the test Confluence instance")
    return parser


def run_replicate(args: argparse.Namespace) -> None:
    """Do the "replicate" command."""
    if not (args.attachments or args.keys or args.database):
        raise SystemExit("error: select one or more actions: -A, -K, -D")

    check_hosts_differ([args.prod, args.prod_db], [args.dev, args.dev_db])

    banner = None
    if args.database and not args.no_banner:
        banner = args.banner_file.read_text(encoding="utf-8") if args.banner_file else DEFAULT_BANNER

    dry_run = not args.execute
    runner: Runner = dry_runner if dry_run else subprocess_runner

    def remote(host: str, fwd: bool = False) -> Remote:
        """Return a Remote for the host, with the SSH user and runner of this run."""
        return Remote(host, args.ssh_user, runner, forward_agent=fwd)

    prod_app = remote(args.prod, args.forward_agent)
    prod_db = remote(args.prod_db, args.forward_agent)
    dev_app = remote(args.dev)
    dev_mysql = MySQL(remote(args.dev_db), args.db_admin_user, args.database_name)

    # An rsync dry run without -D changes nothing on the test host. Then it is
    # not necessary to stop Confluence or to ask for confirmation.
    changes_test = args.database or not args.rsync_dry_run
    copy_verb = "Compare (rsync dry run)" if args.rsync_dry_run else "Copy"

    if dry_run:
        print("# Dry run: the script shows the commands. Use --execute to run them.")
    elif changes_test and not args.yes:
        targets = [f"Confluence on {args.dev}"]
        if args.database:
            targets.append(f"database '{args.database_name}' on {args.dev_db}")
        confirm("This overwrites " + " and ".join(targets) + ".")

    step(f"Make sure that the hosts have the correct role ({TARGET_MARKER_FILE})")
    uses_app = args.attachments or args.keys
    for remote_host, is_test, used in ((prod_app, False, uses_app), (prod_db, False, args.database),
                                       (dev_app, True, True), (dev_mysql.remote, True, args.database)):
        if used:
            check_host_role(remote_host, is_test, dry_run)

    dev_definer_host = args.dev_definer_host or resolve(args.dev)
    if args.database:
        step(f"Make sure that the definer account '{args.user}'@'{dev_definer_host}' exists on {args.dev_db}")
        check_definer_account(dev_mysql, args.user, dev_definer_host, dry_run)

    if args.attachments or args.keys:
        step(f"Make sure that {args.dev} is not {args.prod} (seen from {args.prod})")
        check_target_is_other_host(prod_app, args.dev, dry_run)
    if args.database:
        step(f"Make sure that {args.dev_db} is not {args.prod_db} (seen from {args.prod_db})")
        check_target_is_other_host(prod_db, args.dev_db, dry_run)

    if changes_test:
        if args.stop_service:
            step(f"Stop {args.service} on {args.dev}")
            dev_app.run(["systemctl", "stop", args.service])

        step(f"Make sure that no java process runs on {args.dev}")
        wait_for_no_java(dev_app, args.stop_timeout, args.java_user)

    if args.attachments:
        step(f"{copy_verb} the attachments")
        sync_directory(prod_app, args.dev, CONFLUENCE_HOME / "attachments", rsync_dry_run=args.rsync_dry_run)

    if args.keys:
        step(f"{copy_verb} the encryption keys")
        sync_directory(prod_app, args.dev, CONFLUENCE_HOME / "keys", rsync_dry_run=args.rsync_dry_run)

    if args.database:
        dev_definer = f"`{args.user}`@`{dev_definer_host}`"
        src_dump = args.dump_file or dump_path_for(datetime.date.today())

        step(f"Copy the dump {src_dump}")
        dest_dump = copy_db_dump(prod_db, args.dev_db, src_dump)

        step("Drop and create the test database")
        recreate_db(dev_mysql)

        step("Import the dump")
        import_db_dump(dev_mysql, dest_dump)

        if args.delete_dump:
            step(f"Delete the copied dump {dest_dump}")
            delete_db_dump(dev_mysql.remote, dest_dump)

        step(f"Replace the stored procedures (definer {dev_definer})")
        fix_procedures(dev_mysql, dev_definer)

        step(f"Change the trigger definers to {dev_definer}")
        fix_triggers(dev_mysql, dev_definer, dry_run)

        step("Set the base URL, the test instance marker and the banner")
        update_global_settings(dev_mysql, args.base_url, args.dev, banner, dry_run)

        step("Examine the definers")
        report_foreign_definers(dev_mysql, dev_definer, dry_run)

    if dry_run:
        print("\n# Dry run complete.")
    elif changes_test:
        print("\nDone. Confluence is stopped. Start it, then run the post-start command.")
    else:
        print("\nDone. The rsync dry run changed nothing.")


def run_post_start(args: argparse.Namespace) -> None:
    """Do the "post-start" command."""
    do_all = not (args.colour or args.licenses or args.reindex)
    token = os.environ.get(args.token_env) or getpass.getpass("Personal access token of a Confluence administrator: ")
    if not token.strip():
        raise SystemExit("error: no token.")
    context = ssl.create_default_context(cafile=str(args.ca_file) if args.ca_file else None)
    api = ConfluenceApi(args.url, token.strip(), dry_run=not args.execute, context=context)

    if api.dry_run:
        print("# Dry run: the script reads from Confluence, but does not change it. Use --execute to change it.")

    try:
        step(f"Wait until {args.url} is running")
        wait_until_running(api, args.start_timeout)

        step("Make sure that this is the test instance")
        if args.skip_test_instance_check:
            print("WARNING: --skip-test-instance-check is set. The script does not examine the instance.",
                  file=sys.stderr)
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
        raise SystemExit(f"error: the value of {args.ntfy_topic_env} is not a valid ntfy topic "
                         "(A-Z, a-z, 0-9, _ and -, max. 64).") from None
    try:
        server = base_url(server)
    except argparse.ArgumentTypeError:
        raise SystemExit(f"error: the value of {args.ntfy_server_env} is not an http or https URL.") from None
    return Notifier(f"{server}/{topic}", token, dry_run=not args.execute)


def describe_command(args: argparse.Namespace) -> tuple[str, str]:
    """Return a short title and a description of the command, for notifications."""
    if args.command == "replicate":
        actions = [name for name, selected in (("attachments", args.attachments), ("keys", args.keys),
                                               ("database", args.database)) if selected]
        if args.rsync_dry_run:
            actions.append("rsync dry run")
        return (f"Confluence replication to {args.dev}",
                f"{args.prod} -> {args.dev} ({args.prod_db} -> {args.dev_db}); actions: {', '.join(actions)}")
    actions = [name for name, selected in (("colour", args.colour), ("licenses", args.licenses),
                                           ("reindex", args.reindex)) if selected] or ["all"]
    return f"Confluence post-start {args.url}", f"{args.url}; actions: {', '.join(actions)}"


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
        notifier.send(f"FAILED: {title}",
                      f"{description}\n{error}\nDuration: {format_duration(time.monotonic() - start)}",
                      priority="high", tags=["x"])
        if isinstance(exc, (subprocess.CalledProcessError, KeyboardInterrupt)):
            raise SystemExit(error) from exc
        raise
    notifier.send(f"Complete: {title}",
                  f"{description}\nDuration: {format_duration(time.monotonic() - start)}",
                  tags=["white_check_mark"])


if __name__ == "__main__":
    main()
