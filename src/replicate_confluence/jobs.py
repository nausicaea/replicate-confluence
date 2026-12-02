"""Jobs in detached tmux sessions on a test host, the run directory and the lock.

A job continues on the test host when the SSH connection of the executing
host stops (network loss, sleep mode). The script starts each job only once,
and then polls its status. Each job writes to files in the run directory:

    <remote dir>/<run ID>/<step>.sh       the job script
    <remote dir>/<run ID>/<step>.log      the output of the job
    <remote dir>/<run ID>/<step>.status   the exit code (when the job is complete)
    <remote dir>/<run ID>/<step>.claim    made when the job starts (only once)
    <remote dir>/<run ID>/<step>.lock     held (flock) while the job runs
    <remote dir>/<run ID>/<step>.tmux     the socket of the tmux server of the job

The lock is the symbolic link <remote dir>/lock. It points to the run ID.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import pathlib
import re
import secrets
import shlex
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .remote import Remote

DEFAULT_REMOTE_DIR = pathlib.PurePosixPath("/var/tmp/replicate_confluence")
SESSION_PREFIX = "replicate_confluence"
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
STEP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
FILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,60}$")
LOG_CHUNK_BYTES = 65536
# A job is "lost" if it has a claim, but no tmux session and no status (for
# example, after a restart of the test host). The script stops only if it
# sees this state in this number of polls one after the other.
LOST_POLLS = 2


def new_run_id(now: datetime.datetime | None = None) -> str:
    """Return a new run ID: date, time and 4 random hex digits."""
    now = now or datetime.datetime.now()
    return f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def job_script(body: str) -> str:
    """Return a job script: bash with errexit and pipefail, then the body."""
    return "set -o errexit -o pipefail\n" + body.rstrip("\n") + "\n"


def check_run_id(value: str) -> str:
    """Accept only a safe run ID (letters, digits, "_" and "-")."""
    if not RUN_ID_RE.match(value):
        raise ValueError(f"not a valid run ID: {value!r}")
    return value


def check_remote_dir(value: str) -> pathlib.PurePosixPath:
    """Accept only an absolute directory with two or more parts and safe characters."""
    path = pathlib.PurePosixPath(value)
    if (
        not path.is_absolute()
        or len(path.parts) < 3
        or not re.match(r"^[A-Za-z0-9_./-]+$", value)
        or ".." in path.parts
    ):
        raise ValueError(f"not a safe absolute directory: {value!r}")
    return path


class JobFailed(SystemExit):
    """A job on a test host failed, or it stopped without a result."""


@dataclass
class JobStatus:
    """The status of a job, and a part of its log."""

    state: str  # "absent", "running", "done" or "lost"
    exit_code: int | None
    log_size: int
    log: str
    next_offset: int


@dataclass
class JobHost:
    """The jobs of one run on one test host."""

    remote: Remote
    base_dir: pathlib.PurePosixPath
    run_id: str
    dry_run: bool = False
    poll_interval: float = 10.0
    restart_failed: bool = False
    sleep: Callable[[float], None] = field(default=lambda seconds: time.sleep(seconds))

    def __post_init__(self) -> None:
        """Validate the run ID and the directory."""
        check_run_id(self.run_id)
        check_remote_dir(str(self.base_dir))

    @property
    def run_dir(self) -> pathlib.PurePosixPath:
        """Return the run directory on the host."""
        return self.base_dir / self.run_id

    @property
    def lock_path(self) -> pathlib.PurePosixPath:
        """Return the path of the lock (a symbolic link to the run ID)."""
        return self.base_dir / "lock"

    def session(self, step: str) -> str:
        """Return the tmux session name of the step."""
        return f"{SESSION_PREFIX}-{self.run_id}-{step}"

    @staticmethod
    def _tmux(step: str) -> str:
        """Return the tmux command with the socket of the job, <step>.tmux in the run directory.

        Each job has its own tmux server. The socket path is relative: the
        commands run in the run directory. Thus, the clean-up deletes the
        socket with the run directory, and the length limit of a socket path
        does not apply to the run directory.
        """
        return f"tmux -S {shlex.quote(step + '.tmux')}"

    @staticmethod
    def _held(step: str) -> str:
        """Return a shell test that is true while the job runs (the job holds <step>.lock)."""
        return f"! flock -n {shlex.quote(step + '.lock')} true"

    # Lock and run directory ------------------------------------------------

    def acquire_lock(self) -> bool:
        """Take the lock and make the run directory.

        If the lock already has this run ID (for example, after a connection
        error or with --resume), continue. If it has another run ID, stop.
        Return True if this call made the lock.
        """
        base, run, lock = (shlex.quote(str(p)) for p in (self.base_dir, self.run_id, self.lock_path))
        run_dir = shlex.quote(str(self.run_dir))
        output = self.remote.run_bash(
            f"umask 077; mkdir -p {base}; "
            f"if ln -sn {run} {lock} 2>/dev/null; then mkdir -p {run_dir}; echo acquired; "
            f"else owner=$(readlink {lock} || true); "
            f'if [ "$owner" = {run} ]; then mkdir -p {run_dir}; echo held; else echo "locked $owner"; fi; fi',
            capture=True,
        )
        if self.dry_run:
            return False
        words = output.split()
        if not words or words[0] not in ("acquired", "held"):
            owner = " ".join(words[1:]) or "?"
            raise SystemExit(
                f"error: {self.remote.host} has the lock of the run {owner} ({self.lock_path}). Another run is "
                f"active, or it stopped. To continue that run, use --resume {owner}. If no run is active, remove "
                f"the stale lock: ssh {self.remote.target} rm {self.lock_path}. Nothing was changed."
            )
        how = "new lock" if words[0] == "acquired" else "this run already has the lock"
        print(f"Lock on {self.remote.host}: {self.lock_path} -> {self.run_id} ({how}).")
        return words[0] == "acquired"

    def release_lock(self) -> None:
        """Remove the lock, if it has this run ID, and the run directory, if it is empty."""
        run, lock = shlex.quote(self.run_id), shlex.quote(str(self.lock_path))
        self.remote.run_bash(
            f"rmdir {shlex.quote(str(self.run_dir))} 2>/dev/null || true; "
            f'if [ "$(readlink {lock} 2>/dev/null)" = {run} ]; then rm -f {lock}; fi'
        )

    def cleanup(self) -> None:
        """Stop the tmux servers of this run, delete the run directory, and remove the lock.

        Also remove the base directory if it is empty (for example, on production).
        """
        run, lock = shlex.quote(self.run_id), shlex.quote(str(self.lock_path))
        run_dir = shlex.quote(str(self.run_dir))
        self.remote.run_bash(
            f"if cd {run_dir} 2>/dev/null; then "
            'for f in ./*.tmux; do if [ -S "$f" ]; then tmux -S "$f" kill-server 2>/dev/null || true; fi; done; '
            "cd /; fi; "
            f"rm -rf -- {run_dir}; "
            f'if [ "$(readlink {lock} 2>/dev/null)" = {run} ]; then rm -f {lock}; fi; '
            f"rmdir {shlex.quote(str(self.base_dir))} 2>/dev/null || true"
        )

    def prepare(self) -> None:
        """Make the run directory, without a lock (for the jobs on production)."""
        self.remote.run_bash(
            f"umask 077; mkdir -p {shlex.quote(str(self.base_dir))}; mkdir -p {shlex.quote(str(self.run_dir))}"
        )

    # Files -----------------------------------------------------------------

    def upload(self, name: str, content: str) -> pathlib.PurePosixPath:
        """Write the content to a file in the run directory, and return its path.

        The host compares the SHA-256 checksum before it replaces the file.
        Thus, a connection error cannot leave a part of the file. A repeated
        upload replaces the file.
        """
        if not FILE_NAME_RE.match(name):
            raise ValueError(f"not a safe file name: {name!r}")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        path = self.run_dir / name
        quoted = shlex.quote(name)
        self.remote.run(
            [
                "bash",
                "-o",
                "errexit",
                "-o",
                "pipefail",
                "-c",
                f'umask 077; cd {shlex.quote(str(self.run_dir))}; tmp={quoted}.$$.tmp; cat > "$tmp"; '
                f'if echo "{digest}  $tmp" | sha256sum --check --status; then mv -f "$tmp" {quoted}; '
                f'else rm -f "$tmp"; echo "error: incomplete upload of {name}" >&2; exit 3; fi',
            ],
            input=content,
        )
        return path

    # Jobs --------------------------------------------------------------------

    def start(self, step: str, script: str) -> bool:
        """Start the job in a detached tmux session, if it does not exist yet.

        Return True if this call started the job. Return False if the job was
        already started (it runs or it is complete).

        The claim is a symbolic link to a token of this call (ln is atomic).
        Thus, only one attempt starts the job, also when the script tries
        again after a connection error. With restart_failed (--resume), a job
        that failed or stopped without a result starts again; its old files
        get the name <step>.failed-<time>.*.
        """
        if not STEP_RE.match(step):
            raise ValueError(f"not a safe step name: {step!r}")
        digest = hashlib.sha256(script.encode("utf-8")).hexdigest()
        encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
        token = secrets.token_hex(8)
        s = shlex.quote(step)
        session = shlex.quote(self.session(step))
        tmux = self._tmux(step)
        # The job holds <step>.lock while it runs. Thus, the script sees a running
        # job also if its tmux server is not reachable.
        job = (
            f"flock -n {step}.lock bash {step}.sh > {step}.log 2>&1; "
            f"echo $? > {step}.status.tmp; mv -f {step}.status.tmp {step}.status"
        )
        archive = (
            "n=$(date +%Y%m%d-%H%M%S); "
            f"for x in sh log status; do if [ -e {s}.$x ]; then mv -f {s}.$x {s}.failed-$n.$x; fi; done; "
            f"rm -f {s}.claim {s}.tmux; "
        )
        exists = "echo exists; exit 0"
        output = self.remote.run(
            [
                "bash",
                "-o",
                "errexit",
                "-o",
                "pipefail",
                "-c",
                # Ignore SIGHUP and SIGPIPE: after a connection error, the
                # start script continues to its end. The job script is in the
                # command (base64), not in the standard input.
                f"trap '' HUP PIPE; umask 077; cd {shlex.quote(str(self.run_dir))}; "
                f'if [ "$(readlink {s}.claim 2>/dev/null)" = {token} ]; then {exists}; fi; '
                f'if [ -e {s}.status ] && [ "$(cat {s}.status)" = 0 ]; then {exists}; fi; '
                f"if {tmux} has-session -t ={session} 2>/dev/null || {self._held(step)}; then {exists}; fi; "
                f"if [ -e {s}.status ] || [ -L {s}.claim ]; then "
                + (archive if self.restart_failed else f"{exists}; ")
                + "fi; "
                f'tmp={s}.sh.$$.tmp; echo {encoded} | base64 -d > "$tmp"; '
                f'if ! echo "{digest}  $tmp" | sha256sum --check --status; then '
                f'rm -f "$tmp"; echo "error: incomplete job script for {step}" >&2; exit 3; fi; '
                f"if ln -sn {token} {s}.claim 2>/dev/null; then "
                f'mv -f "$tmp" {s}.sh; '
                f"{tmux} new-session -d -s {session} -c {shlex.quote(str(self.run_dir))} "
                f"{shlex.quote(job)} || {{ rm -f {s}.claim; exit 4; }}; echo started; "
                f'else rm -f "$tmp"; echo exists; fi',
            ],
            capture=True,
        )
        started = output.strip() == "started"
        if not self.dry_run:
            how = "Started" if started else "Found"
            print(f"{how} the job {step} on {self.remote.host} (tmux session {self.session(step)}).", flush=True)
        return started

    def status(self, step: str, offset: int = 0) -> JobStatus:
        """Return the status of the job, and the log from the byte offset (read only).

        In a dry run, return "absent" and run nothing.
        """
        if self.dry_run:
            return JobStatus("absent", None, 0, "", offset)
        s = shlex.quote(step)
        session = shlex.quote(self.session(step))
        output = self.remote.run_bash(
            f"cd {shlex.quote(str(self.run_dir))} 2>/dev/null || {{ echo 'state=absent rc= size=0'; exit 0; }}; "
            "rc=; "
            f"if [ -e {s}.status ]; then state=done; rc=$(cat {s}.status); "
            f"elif {self._tmux(step)} has-session -t ={session} 2>/dev/null || {self._held(step)}; "
            "then state=running; "
            f"elif [ -e {s}.status ]; then state=done; rc=$(cat {s}.status); "
            f"elif [ -L {s}.claim ]; then state=lost; "
            "else state=absent; fi; "
            f"size=$(stat -c %s {s}.log 2>/dev/null || echo 0); "
            'echo "state=$state rc=$rc size=$size"; '
            f'if [ "$size" -gt {int(offset)} ]; then '
            f"n=$((size - {int(offset)})); [ $n -le {LOG_CHUNK_BYTES} ] || n={LOG_CHUNK_BYTES}; "
            f'tail -c +{int(offset) + 1} {s}.log | head -c "$n" || true; fi',
            capture=True,
            quiet=True,
        )
        header, _, log = output.partition("\n")
        fields = dict(item.split("=", 1) for item in header.split() if "=" in item)
        size = int(fields.get("size") or 0)
        rc = fields.get("rc") or ""
        next_offset = min(size, offset + LOG_CHUNK_BYTES) if size > offset else offset
        return JobStatus(fields.get("state", "absent"), int(rc) if rc.strip() else None, size, log, next_offset)

    def state(self, step: str) -> JobStatus:
        """Return the status of the job, without the log."""
        return self.status(step, offset=1 << 62)

    def wait(self, step: str, *, found: bool = False) -> None:
        """Poll the job until it is complete. Show its new log lines.

        With found (the job was started before, for example by a first
        attempt), say that the first log lines are old. Stop if the job
        failed or if it stopped without a result.
        """
        if self.dry_run:
            return
        if found:
            print(f"Output of the job {step} since its start (the job did not start again):", flush=True)
        offset = 0
        lost = 0
        # Poll short jobs quickly: the wait starts at 0.25 s and doubles up to poll_interval.
        wait = min(0.25, self.poll_interval)
        while True:
            st = self.status(step, offset)
            if st.log:
                sys.stdout.write(st.log)
                sys.stdout.flush()
            offset = st.next_offset
            if st.state == "done":
                if st.exit_code != 0:
                    raise JobFailed(
                        f"error: the job {step} on {self.remote.host} failed with exit code {st.exit_code}. "
                        f"Log: {self.remote.host}:{self.run_dir}/{step}.log"
                    )
                return
            if st.state == "absent":
                raise JobFailed(f"error: the job {step} on {self.remote.host} does not exist in {self.run_dir}.")
            lost = lost + 1 if st.state == "lost" else 0
            if lost >= LOST_POLLS:
                raise JobFailed(
                    f"error: the job {step} on {self.remote.host} stopped without a result (for example, the host "
                    f"restarted). Log: {self.remote.host}:{self.run_dir}/{step}.log"
                )
            if offset < st.log_size:
                continue  # more log to show
            self.sleep(wait)
            wait = min(wait * 2, self.poll_interval)

    def run(self, step: str, script: str) -> None:
        """Start the job only once, and wait until it is complete."""
        started = self.start(step, script)
        self.wait(step, found=not started)

    def attach_command(self, step: str) -> str:
        """Return the command that shows the tmux session of a running job."""
        inner = f"cd {shlex.quote(str(self.run_dir))} && {self._tmux(step)} attach -t ={self.session(step)}"
        return f"ssh -t {self.remote.target} {shlex.quote(inner)}"

    def describe_logs(self) -> str:
        """Return where the logs of this run are, for the operator."""
        return f"ssh {self.remote.target} ls -l {self.run_dir}"
