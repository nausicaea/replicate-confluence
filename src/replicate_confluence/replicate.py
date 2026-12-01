"""The replicate command."""

from __future__ import annotations

import argparse
import datetime
import pathlib
import shlex

from .checks import check_definer_account, check_host_role, check_hosts_differ, check_target_is_other_host, resolve
from .console import confirm, step
from .constants import CONFLUENCE_HOME, DEFAULT_BANNER, PROD_SSH_OPTIONS, TARGET_MARKER_FILE
from .database import (
    copy_db_dump,
    delete_db_dump,
    dump_path_for,
    fix_procedures,
    fix_triggers,
    import_db_dump,
    recreate_db,
    report_foreign_definers,
)
from .remote import MySQL, Remote
from .retry import RetryPolicy
from .runner import Runner, dry_runner, subprocess_runner
from .settings import update_global_settings


def wait_for_no_java(dev_app: Remote, timeout: int, java_user: str | None) -> None:
    """Stop the script if a java process still runs on the test Confluence host.

    "systemctl stop" can return before the JVM stops (for example, after the
    stop timeout of the unit). Thus, wait until no java process runs.
    """
    pgrep = ["pgrep", "--exact"] + (["--euid", java_user] if java_user else []) + ["java"]
    pgrep_cmd = shlex.join(pgrep)
    dev_app.run_bash(
        f"for _ in $(seq {int(timeout)}); do {pgrep_cmd} >/dev/null || exit 0; sleep 1; done; "
        'echo "Java is still running. Stop Confluence, then try again:" >&2; '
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
    prod.run(
        [
            "rsync",
            *options,
            "--rsh=" + shlex.join(["ssh", *PROD_SSH_OPTIONS]),
            f"{path}/",
            f"{prod.user}@{dev_host}:{path}/",
        ]
    )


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
    retry_policy = RetryPolicy(limit=args.retry_limit)

    def remote(host: str, fwd: bool = False) -> Remote:
        """Return a Remote for the host, with the SSH user and runner of this run."""
        return Remote(host, args.ssh_user, runner, forward_agent=fwd, retry_policy=retry_policy)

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
    for remote_host, is_test, used in (
        (prod_app, False, uses_app),
        (prod_db, False, args.database),
        (dev_app, True, True),
        (dev_mysql.remote, True, args.database),
    ):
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
