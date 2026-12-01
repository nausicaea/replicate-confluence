"""The replicate command."""

from __future__ import annotations

import argparse
import datetime
import pathlib
import secrets
import shlex
import sys

from .checks import (
    check_definer_account,
    check_host_role,
    check_hosts_differ,
    check_target_is_other_host,
    check_tools,
    resolve,
)
from .console import confirm, step
from .constants import CONFLUENCE_HOME, DEFAULT_BANNER, PROD_SSH_OPTIONS, TARGET_MARKER_FILE
from .database import (
    copy_db_dump,
    delete_db_dump,
    dump_path_for,
    fix_procedures,
    fix_triggers,
    recreate_and_import_db,
    report_foreign_definers,
)
from .jobs import JobHost, job_script, new_run_id
from .remote import MySQL, Remote
from .retry import RetryPolicy
from .runner import Runner, dry_runner, subprocess_runner
from .settings import update_global_settings

# Tools that the jobs, the lock and the uploads need on the test hosts. flock
# serialises the rsync receivers.
TEST_HOST_TOOLS = ("tmux", "flock", "sha256sum")


def wait_for_no_java(dev_app: Remote, timeout: int, java_user: str | None, jobs: JobHost | None = None) -> None:
    """Stop the script if a java process still runs on the test Confluence host.

    "systemctl stop" can return before the JVM stops (for example, after the
    stop timeout of the unit). Thus, wait until no java process runs. With a
    job runner, the wait is a tmux job. Each process of the script uses a new
    job name, so that --resume examines the host again.
    """
    pgrep = ["pgrep", "--exact"] + (["--euid", java_user] if java_user else []) + ["java"]
    pgrep_cmd = shlex.join(pgrep)
    script = (
        f"for _ in $(seq {int(timeout)}); do {pgrep_cmd} >/dev/null || exit 0; sleep 1; done; "
        'echo "Java is still running. Stop Confluence, then try again:" >&2; '
        f"{shlex.join(pgrep[:1] + ['--list-full'] + pgrep[1:])} >&2; exit 1"
    )
    if jobs is None:
        dev_app.run_bash(script)
    else:
        jobs.run(f"java-wait-{secrets.token_hex(2)}", job_script(script))


def sync_directory(
    prod: Remote,
    dev_host: str,
    path: pathlib.PurePosixPath,
    *,
    rsync_dry_run: bool = False,
    receiver_lock: pathlib.PurePosixPath | None = None,
) -> None:
    """Copy a directory from production to the same path on the test host.

    rsync runs on production. It only reads there: the source is local, and
    --delete deletes only on the receiver (the test host).

    After a connection error, the script runs rsync again. rsync then copies
    only the files that are missing or different, and --partial keeps a
    partly copied file for the next attempt. The old rsync can continue on
    production for some time. Thus, with receiver_lock, the receiver on the
    test host runs under flock: a new receiver waits until the old one stops.

    With rsync_dry_run, rsync compares the directories and shows the
    statistics (for example "Total transferred file size"), but it does not
    copy or delete files.
    """
    options = ["--archive", "--delete", "--partial", "--stats", "--human-readable"]
    if rsync_dry_run:
        options.append("--dry-run")
    if receiver_lock is not None:
        options.append("--rsync-path=" + shlex.join(["flock", str(receiver_lock), "rsync"]))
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
    dev_db = remote(args.dev_db)

    # An rsync dry run without -D changes nothing on the test host. Then it is
    # not necessary to stop Confluence, to ask for confirmation, or to make a
    # lock and a run directory.
    changes_test = args.database or not args.rsync_dry_run
    copy_verb = "Compare (rsync dry run)" if args.rsync_dry_run else "Copy"

    run_id = new_run_id()
    test_jobs: list[JobHost] = []
    dev_jobs = db_jobs = None
    if changes_test:
        dev_jobs = JobHost(dev_app, args.remote_dir, run_id, dry_run=dry_run)
        test_jobs.append(dev_jobs)
        if args.database:
            db_jobs = JobHost(dev_db, args.remote_dir, run_id, dry_run=dry_run)
            test_jobs.append(db_jobs)
    dev_mysql = MySQL(dev_db, args.db_admin_user, args.database_name, jobs=db_jobs)

    if dry_run:
        print("# Dry run: the script shows the commands. Use --execute to run them.")
    elif changes_test and not args.yes:
        targets = [f"Confluence on {args.dev}"]
        if args.database:
            targets.append(f"database '{args.database_name}' on {args.dev_db}")
        confirm("This overwrites " + " and ".join(targets) + ".")
    if test_jobs:
        print(f"Run ID: {run_id}")

    step(f"Make sure that the hosts have the correct role ({TARGET_MARKER_FILE})")
    uses_app = args.attachments or args.keys
    for remote_host, is_test, used in (
        (prod_app, False, uses_app),
        (prod_db, False, args.database),
        (dev_app, True, True),
        (dev_db, True, args.database),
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

    if test_jobs:
        step("Make sure that the test hosts have the necessary tools")
        for jobs in test_jobs:
            check_tools(jobs.remote, TEST_HOST_TOOLS, dry_run)

        # All safety checks are complete. The lock is the first change.
        step(f"Take the lock on the test hosts ({args.remote_dir}/lock)")
        for jobs in test_jobs:
            jobs.acquire_lock()

    try:
        _replicate_steps(args, prod_app, prod_db, dev_app, dev_mysql, dev_jobs, dev_definer_host, banner, copy_verb)
    except BaseException:
        if test_jobs and not dry_run:
            _show_failure_help(test_jobs)
        raise

    if test_jobs:
        step("Clean up the test hosts (tmux sessions, run directory, lock)")
        for jobs in test_jobs:
            jobs.cleanup()

    if dry_run:
        print("\n# Dry run complete.")
    elif changes_test:
        print("\nDone. Confluence is stopped. Start it, then run the post-start command.")
    else:
        print("\nDone. The rsync dry run changed nothing.")


def _replicate_steps(
    args: argparse.Namespace,
    prod_app: Remote,
    prod_db: Remote,
    dev_app: Remote,
    dev_mysql: MySQL,
    dev_jobs: JobHost | None,
    dev_definer_host: str,
    banner: str | None,
    copy_verb: str,
) -> None:
    """Do the steps that change the test hosts (after the checks and the lock)."""
    dry_run = not args.execute
    if dev_jobs is not None:
        if args.stop_service:
            step(f"Stop {args.service} on {args.dev}")
            dev_app.run(["systemctl", "stop", args.service])

        step(f"Make sure that no java process runs on {args.dev}")
        wait_for_no_java(dev_app, args.stop_timeout, args.java_user, dev_jobs)

    for selected, name, what in (
        (args.attachments, "attachments", "attachments"),
        (args.keys, "keys", "encryption keys"),
    ):
        if selected:
            step(f"{copy_verb} the {what}")
            sync_directory(
                prod_app,
                args.dev,
                CONFLUENCE_HOME / name,
                rsync_dry_run=args.rsync_dry_run,
                receiver_lock=dev_jobs.run_dir / f"rsync-{name}.lock" if dev_jobs else None,
            )

    if args.database:
        dev_definer = f"`{args.user}`@`{dev_definer_host}`"
        src_dump = args.dump_file or dump_path_for(datetime.date.today())

        step(f"Copy the dump {src_dump}")
        db_jobs = dev_mysql.jobs
        dest_dump = copy_db_dump(
            prod_db, args.dev_db, src_dump, receiver_lock=db_jobs.run_dir / "rsync-dump.lock" if db_jobs else None
        )

        step("Drop and create the test database, then import the dump")
        recreate_and_import_db(dev_mysql, dest_dump)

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


def _show_failure_help(test_jobs: list[JobHost]) -> None:
    """Show where the logs are, and how to continue or to remove the lock."""
    first = test_jobs[0]
    lines = [
        "",
        f"The run {first.run_id} stopped. Jobs that run on the test hosts continue. The logs stay on the test hosts:",
    ]
    lines += [f"  {jobs.describe_logs()}" for jobs in test_jobs]
    lines += [
        "The lock stays on the test hosts. A new run stops at the lock. To remove it:",
        *(f"  ssh {jobs.remote.target} rm {jobs.lock_path}" for jobs in test_jobs),
    ]
    print("\n".join(lines), file=sys.stderr, flush=True)
