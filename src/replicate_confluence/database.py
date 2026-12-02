"""Database steps: dump copy, import, procedures, triggers and definers."""

from __future__ import annotations

import collections
import datetime
import pathlib
import re
import shlex
import sys

from .constants import (
    BACKUP_DIR,
    DEFINER_CLAUSE_RE,
    DENORMALISED_PROCEDURES,
    EN_US_WEEKDAYS,
    PROD_SSH_OPTIONS,
    REPLICA_DUMP,
)
from .jobs import JobHost, job_script
from .remote import MySQL, Remote


def dump_path_for(date: datetime.date) -> pathlib.PurePosixPath:
    """Return the path of the nightly dump for the weekday of the date."""
    weekday = EN_US_WEEKDAYS[date.weekday()]
    return BACKUP_DIR / f"confluence.{weekday}.sql.gz"


def copy_db_dump(
    prod_db: Remote,
    dev_db_host: str,
    src_path: pathlib.PurePosixPath,
    *,
    receiver_lock: pathlib.PurePosixPath | None = None,
    jobs: JobHost | None = None,
) -> pathlib.PurePosixPath:
    """Copy the dump from the production DB host to the test DB host.

    Stop if the dump is missing or empty. Show the time of the dump, so that
    the operator can see if the backup job ran today.

    rsync runs on production and reads the dump only. With jobs (the job
    runner of the production DB host), rsync runs as the tmux job
    "rsync-dump" there (see sync_directory). Without jobs, rsync runs
    through SSH and the script runs it again after a connection error.
    --partial keeps a partly copied file, and --times keeps the time of the
    dump, so that a new attempt finds a complete copy quickly. With
    receiver_lock, the receiver on the test host runs under flock.
    """
    quoted = shlex.quote(str(src_path))
    prod_db.run_bash(f"test -s {quoted} && ls -l --time-style=full-iso {quoted}")
    options = ["--partial", "--times", "--stats", "--human-readable"]
    if receiver_lock is not None:
        options.append("--rsync-path=" + shlex.join(["flock", str(receiver_lock), "rsync"]))
    command = [
        "rsync",
        *options,
        "--rsh=" + shlex.join(["ssh", *PROD_SSH_OPTIONS]),
        str(src_path),
        f"{prod_db.user}@{dev_db_host}:{REPLICA_DUMP}",
    ]
    if jobs is None:
        prod_db.run(command)
    else:
        jobs.prepare()
        jobs.run("rsync-dump", job_script(shlex.join(command)))
    return REPLICA_DUMP


def recreate_db_sql(database: str) -> str:
    """Return the SQL that drops the test database and creates it again, empty."""
    return (
        f"DROP DATABASE IF EXISTS `{database}`;\n"
        f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;\n"
    )


def recreate_and_import_db(mysql: MySQL, dump: pathlib.PurePosixPath) -> None:
    """Drop and create the test database, then import the gzip dump.

    pipefail makes a gunzip error fail the command. With a job runner, both
    parts are one tmux job ("db-import"). Thus, if the job must run again
    (--resume after a failure), it starts again with an empty database.
    Without a job runner, the import runs through SSH and is not tried again
    after a connection error (it is not safe to run two times).
    """
    client = [*mysql.client_args(), "--max_allowed_packet=384M"]
    import_command = f"time gunzip -c {shlex.quote(str(dump))} | {shlex.join(client)}"
    if mysql.jobs is None:
        mysql.execute(recreate_db_sql(mysql.database), use_database=False)
        mysql.remote.run_bash(import_command, retry=False)
        return
    admin = shlex.join(mysql.client_args(use_database=False))
    script = job_script(
        f'echo "Drop and create the database {mysql.database}."\n'
        f"{admin} <<'SQL'\n{recreate_db_sql(mysql.database)}SQL\n"
        f'echo "Import {dump}."\n'
        f"{import_command}\n"
    )
    mysql.jobs.run("db-import", script)


def delete_db_dump(remote: Remote, dump: pathlib.PurePosixPath) -> None:
    """Delete the copied dump on the test DB host.

    Delete only the copy (REPLICA_DUMP), never the nightly dumps of production.
    "rm --force" makes the step safe to run two times.
    """
    if dump != REPLICA_DUMP:
        raise ValueError(f"refusing to delete {dump}: it is not the copied dump {REPLICA_DUMP}")
    remote.run(["rm", "--force", "--verbose", "--", str(dump)])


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
    mysql.apply("procedures", procedures_sql(definer))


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
    options. The new trigger dump has DROP TRIGGER statements: it is safe to
    import two times.
    """
    if not dry_run and mysql.job_was_started("triggers"):
        return
    dump = mysql.remote.run(
        [
            "mysqldump",
            f"--user={mysql.admin_user}",
            "--triggers",
            "--add-drop-trigger",
            "--no-create-info",
            "--no-data",
            "--no-create-db",
            "--skip-opt",
            mysql.database,
        ],
        capture=True,
    )
    if dry_run:
        print(f"# (dry run) In the trigger dump, change every other definer to {new_definer}, then import it.")
        mysql.apply("triggers", f"-- trigger dump with DEFINER={new_definer}")
        return

    new_dump, replaced = rewrite_definers(dump, new_definer)
    if not replaced:
        print(f"All triggers already use the definer {new_definer}.")
        return
    for old_definer, count in sorted(replaced.items()):
        print(f"Changing {count} trigger definer(s) from {old_definer} to {new_definer}.")
    mysql.apply("triggers", new_dump)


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
