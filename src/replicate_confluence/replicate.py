"""The replicate command."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import pathlib
import secrets
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from .checks import (
    check_definer_account,
    check_host_role,
    check_hosts_differ,
    check_target_is_other_host,
    check_tools,
    resolve,
)
from .console import confirm, step
from .constants import CONFLUENCE_HOME, DEFAULT_BANNER, PROD_SSH_OPTIONS, REPLICA_DUMP, TARGET_MARKER_FILE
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
from .journal import Journal
from .remote import MySQL, Remote
from .retry import RetryPolicy
from .runner import Runner, dry_runner, subprocess_runner
from .settings import update_global_settings
from .ssh_agent import SshAgent

# Tools that the jobs, the lock and the uploads need on the test hosts. flock
# serialises the rsync receivers and shows that a job runs.
TEST_HOST_TOOLS = ("tmux", "flock", "sha256sum", "base64")
# Tools that the rsync jobs need on production.
PROD_HOST_TOOLS = ("rsync", "tmux", "flock", "sha256sum", "base64")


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
    jobs: JobHost | None = None,
) -> None:
    """Copy a directory from production to the same path on the test host.

    rsync runs on production. It reads the source only, and --delete
    deletes only on the receiver (the test host).

    With jobs (the job runner of the production host), rsync runs as the tmux
    job "rsync-<name>" on production. It continues when the connection of
    the executing host stops, and it starts only once. The job files are in
    a temporary run directory on production. Without jobs (for example, an
    rsync dry run), rsync runs through SSH, and the script runs it again
    after a connection error. --partial keeps a partly copied file for a new
    attempt. With receiver_lock, the receiver on the test host runs under
    flock: a new receiver waits until an old one stops.

    With rsync_dry_run, rsync compares the directories and shows the
    statistics (for example "Total transferred file size"), but it does not
    copy or delete files.
    """
    options = ["--archive", "--delete", "--partial", "--stats", "--human-readable"]
    if rsync_dry_run:
        options.append("--dry-run")
    if receiver_lock is not None:
        options.append("--rsync-path=" + shlex.join(["flock", str(receiver_lock), "rsync"]))
    command = [
        "rsync",
        *options,
        "--rsh=" + shlex.join(["ssh", *PROD_SSH_OPTIONS]),
        f"{path}/",
        f"{prod.user}@{dev_host}:{path}/",
    ]
    if jobs is None or rsync_dry_run:
        prod.run(command)
    else:
        jobs.prepare()
        jobs.run(f"rsync-{path.name}", job_script(shlex.join(command)))


def run_settings(args: argparse.Namespace, banner: str | None) -> dict[str, Any]:
    """Return the settings of the run that --resume must find unchanged."""
    return {
        "hosts": [args.prod, args.prod_db, args.dev, args.dev_db],
        "actions": [name for name in ("attachments", "keys", "database") if getattr(args, name)],
        "rsync_dry_run": args.rsync_dry_run,
        "ssh_user": args.ssh_user,
        "remote_dir": str(args.remote_dir),
        "service": args.service if args.stop_service else None,
        "java_user": args.java_user,
        "user": args.user,
        "database_name": args.database_name,
        "db_admin_user": args.db_admin_user,
        "delete_dump": args.delete_dump,
        "dev_definer_host": args.dev_definer_host,
        "base_url": args.base_url,
        "banner_sha256": hashlib.sha256(banner.encode("utf-8")).hexdigest() if banner else None,
    }


@dataclass
class _Run:
    """The hosts, jobs and journal of one replicate run."""

    args: argparse.Namespace
    prod_app: Remote
    prod_db: Remote
    dev_app: Remote
    dev_mysql: MySQL
    dev_jobs: JobHost | None
    journal: Journal | None
    prod_app_jobs: JobHost | None = None
    prod_db_jobs: JobHost | None = None

    @property
    def dry_run(self) -> bool:
        """Return True in a dry run."""
        return not self.args.execute

    def do(self, key: str, title: str, action: Callable[[], object]) -> None:
        """Do a step, or skip it if the journal shows that it is complete."""
        step(title)
        if self.journal is not None and self.journal.is_done(key):
            print(f"Skipped: the step is complete (run {self.journal.run_id}).")
            return
        action()
        if self.journal is not None and not self.dry_run:
            self.journal.mark_done(key)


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

    # Note if the SSH agent has keys now: if it has none later (locked), the
    # script waits without connections (no authentication failures).
    agent = None if dry_run else SshAgent.detect()

    def remote(host: str, fwd: bool = False) -> Remote:
        """Return a Remote for the host, with the SSH user and runner of this run."""
        return Remote(host, args.ssh_user, runner, forward_agent=fwd, retry_policy=retry_policy, agent=agent)

    prod_app = remote(args.prod, args.forward_agent)
    prod_db = remote(args.prod_db, args.forward_agent)
    dev_app = remote(args.dev)
    dev_db = remote(args.dev_db)

    # An rsync dry run without -D changes nothing on the test host. Then it is
    # not necessary to stop Confluence, to ask for confirmation, or to make a
    # lock, a run directory and a journal.
    changes_test = args.database or not args.rsync_dry_run
    if args.resume and not changes_test:
        raise SystemExit("error: an rsync dry run without -D has nothing to resume.")

    settings = run_settings(args, banner)
    journal = None
    if args.resume:
        journal = Journal.load(args.journal_dir, args.resume, settings, read_only=dry_run)
        if args.dump_file is None and journal.dump_file:
            args.dump_file = pathlib.PurePosixPath(journal.dump_file)
        elif args.database and str(args.dump_file) != journal.dump_file:
            raise SystemExit(
                f"error: --resume {args.resume} needs the same dump file as the first attempt ({journal.dump_file}). "
                "Nothing was changed."
            )
    run_id = args.resume or new_run_id()
    args.run_id = run_id  # for the notification after a failure (--resume RUN_ID)
    if args.database and args.dump_file is None:
        # Keep the dump file of the start of the run (the weekday changes at midnight).
        args.dump_file = dump_path_for(datetime.date.today())

    test_jobs: list[JobHost] = []
    dev_jobs = db_jobs = None
    if changes_test:
        resuming = args.resume is not None
        dev_jobs = JobHost(dev_app, args.remote_dir, run_id, dry_run=dry_run, restart_failed=resuming)
        test_jobs.append(dev_jobs)
        if args.database:
            db_jobs = JobHost(dev_db, args.remote_dir, run_id, dry_run=dry_run, restart_failed=resuming)
            test_jobs.append(db_jobs)
    dev_mysql = MySQL(dev_db, args.db_admin_user, args.database_name, jobs=db_jobs)
    # rsync runs as a tmux job on production (copy method A), but only for a
    # real copy: an rsync dry run makes no file on production.
    prod_jobs: list[JobHost] = []
    prod_app_jobs = prod_db_jobs = None
    if changes_test:
        resuming = args.resume is not None
        if (args.attachments or args.keys) and not args.rsync_dry_run:
            prod_app_jobs = JobHost(prod_app, args.remote_dir, run_id, dry_run=dry_run, restart_failed=resuming)
            prod_jobs.append(prod_app_jobs)
        if args.database:
            prod_db_jobs = JobHost(prod_db, args.remote_dir, run_id, dry_run=dry_run, restart_failed=resuming)
            prod_jobs.append(prod_db_jobs)

    if dry_run:
        print("# Dry run: the script shows the commands. Use --execute to run them.")
    elif changes_test and not args.yes:
        targets = [f"Confluence on {args.dev}"]
        if args.database:
            targets.append(f"database '{args.database_name}' on {args.dev_db}")
        what = "This overwrites " + " and ".join(targets) + "."
        confirm(f"{what} (Continue the run {run_id}.)" if journal else what)
    if test_jobs:
        print(f"Run ID: {run_id}")
        if journal is not None:
            print(f"Complete steps of this run: {', '.join(journal.completed) or 'none'}.")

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
        step("Make sure that the hosts have the necessary tools")
        for jobs in test_jobs:
            check_tools(jobs.remote, TEST_HOST_TOOLS, dry_run)
        for jobs in prod_jobs:
            check_tools(jobs.remote, PROD_HOST_TOOLS, dry_run)

        # All safety checks are complete. The lock is the first change.
        step(f"Take the lock on the test hosts ({args.remote_dir}/lock)")
        _take_locks(test_jobs)
        if journal is None and not dry_run:
            journal = Journal.create(args.journal_dir, run_id, settings, str(args.dump_file) if args.database else None)

    run = _Run(args, prod_app, prod_db, dev_app, dev_mysql, dev_jobs, journal, prod_app_jobs, prod_db_jobs)
    try:
        _replicate_steps(run, dev_definer_host, banner)
    except BaseException:
        if test_jobs and not dry_run:
            _show_failure_help(test_jobs, prod_jobs, journal)
        raise

    if test_jobs:
        step("Clean up the hosts (tmux servers, run directories, lock)")
        for jobs in prod_jobs + test_jobs:
            jobs.cleanup()
    if journal is not None:
        journal.remove()

    if dry_run:
        print("\n# Dry run complete.")
    elif changes_test:
        print("\nDone. Confluence is stopped. Start it, then run the post-start command.")
    else:
        print("\nDone. The rsync dry run changed nothing.")


def _replicate_steps(run: _Run, dev_definer_host: str, banner: str | None) -> None:
    """Do the steps that change the test hosts (after the checks and the lock).

    "Stop" and the java wait always run, also with --resume: somebody can
    start Confluence between two attempts. The journal skips the other
    steps when they are complete.
    """
    args, dry_run = run.args, run.dry_run
    copy_verb = "Compare (rsync dry run)" if args.rsync_dry_run else "Copy"
    if run.dev_jobs is not None:
        if args.stop_service:
            step(f"Stop {args.service} on {args.dev}")
            run.dev_app.run(["systemctl", "stop", args.service])

        step(f"Make sure that no java process runs on {args.dev}")
        wait_for_no_java(run.dev_app, args.stop_timeout, args.java_user, run.dev_jobs)

    for selected, name, what in (
        (args.attachments, "attachments", "attachments"),
        (args.keys, "keys", "encryption keys"),
    ):
        if selected:
            lock = run.dev_jobs.run_dir / f"rsync-{name}.lock" if run.dev_jobs else None
            run.do(
                f"rsync-{name}",
                f"{copy_verb} the {what}",
                partial(
                    sync_directory,
                    run.prod_app,
                    args.dev,
                    CONFLUENCE_HOME / name,
                    rsync_dry_run=args.rsync_dry_run,
                    receiver_lock=lock,
                    jobs=run.prod_app_jobs,
                ),
            )

    if args.database:
        mysql = run.dev_mysql
        dev_definer = f"`{args.user}`@`{dev_definer_host}`"
        src_dump = args.dump_file
        dest_dump = REPLICA_DUMP
        dump_lock = mysql.jobs.run_dir / "rsync-dump.lock" if mysql.jobs else None

        run.do(
            "dump-copy",
            f"Copy the dump {src_dump}",
            partial(copy_db_dump, run.prod_db, args.dev_db, src_dump, receiver_lock=dump_lock, jobs=run.prod_db_jobs),
        )
        run.do(
            "db-import",
            "Drop and create the test database, then import the dump",
            partial(recreate_and_import_db, mysql, dest_dump),
        )
        if args.delete_dump:
            run.do(
                "dump-delete", f"Delete the copied dump {dest_dump}", partial(delete_db_dump, mysql.remote, dest_dump)
            )
        run.do(
            "procedures",
            f"Replace the stored procedures (definer {dev_definer})",
            partial(fix_procedures, mysql, dev_definer),
        )
        run.do(
            "triggers",
            f"Change the trigger definers to {dev_definer}",
            partial(fix_triggers, mysql, dev_definer, dry_run),
        )
        run.do(
            "settings",
            "Set the base URL, the test instance marker and the banner",
            partial(update_global_settings, mysql, args.base_url, args.dev, banner, dry_run),
        )
        step("Examine the definers")
        report_foreign_definers(mysql, dev_definer, dry_run)


def _take_locks(test_jobs: list[JobHost]) -> None:
    """Take the lock on each test host.

    If a host has the lock of another run, remove the locks that this call
    made on the other hosts. Then the stopped run leaves no change.
    """
    made: list[JobHost] = []
    try:
        for jobs in test_jobs:
            if jobs.acquire_lock():
                made.append(jobs)
    except BaseException:
        for jobs in made:
            jobs.release_lock()
        raise


def _show_failure_help(test_jobs: list[JobHost], prod_jobs: list[JobHost], journal: Journal | None) -> None:
    """Show how to continue the run, where the logs are, and how to remove the lock."""
    first = test_jobs[0]
    lines = ["", f"The run {first.run_id} stopped. Jobs that run on the hosts continue."]
    if journal is not None:
        lines += [
            f"To continue the run, use the same command line with --resume {first.run_id}.",
            f"Journal: {journal.path}",
        ]
    lines += [
        "The logs stay on the hosts (production only has the run directory of the rsync jobs):",
        *(f"  {jobs.describe_logs()}" for jobs in prod_jobs + test_jobs),
    ]
    lines += [
        "The lock stays on the test hosts. A new run (without --resume) stops at the lock. To remove it:",
        *(f"  ssh {jobs.remote.target} rm {jobs.lock_path}" for jobs in test_jobs),
    ]
    print("\n".join(lines), file=sys.stderr, flush=True)
