## Unreleased

### Feat

- Copy method A: rsync runs as a tmux job on production (`rsync-attachments`, `rsync-keys`, `rsync-dump`). It continues when the connection of the executing host stops, and it starts only once. Production gets a temporary run directory (job script, log, status, tmux socket); the tool deletes it after success. An rsync dry run still runs directly and makes no file on production.
- Each job has its own tmux server, with the socket `<step>.tmux` in the run directory. The job holds `<step>.lock` (flock) while it runs, so that `--resume` never starts a running job again.
- The job script goes in the command line (base64), not in the standard input.
- With `--resume`, the log of a job that was found has a header: the job did not start again.
- No blind retries after an SSH authentication failure ("Permission denied", exit code 255), so that a server does not block the executing host (for example, fail2ban). If the SSH agent had keys at the start and has none now (locked), the script waits without connections until the agent has keys again. Else it stops at once with the `--resume` hint. The runner keeps the standard error of ssh for this.

- The script is now the Python package `replicate_confluence`, with the command `replicate-confluence` and `python -m replicate_confluence`. The command line is the same as before, except for the new options below.
- Network loss and sleep mode of the executing host: the long steps and the steps that change the database run as tmux jobs on the test hosts. Each job starts only once. After a connection error (ssh exit code 255), the script waits and tries again.
- All ssh calls use `ConnectTimeout`, `ServerAliveInterval` and `ServerAliveCountMax`. A remote exit code 255 becomes 254.
- A lock on the test hosts (`<remote dir>/lock`) stops a second run. The lock is the first change, after all safety checks.
- The copies use rsync with `--partial`, also for the dump (before: scp). The receiver runs under `flock`.
- post-start: GET requests and the colour PUT try again after network errors. A license is never sent again automatically: the script asks. After an unclear reindex POST, the script waits for a new job.
- ntfy: 3 attempts after a network error or HTTP 5xx/429.
- New options of `replicate`: `--retry-limit`, `--remote-dir`, `--resume`, `--journal-dir`.
- New option of `post-start`: `--retry-limit`.
- Documentation: `README.md` and `docs/` (usage, safety, operations, development).
- Tests with pytest (unit, integration, mysql), `mypy --strict`, ruff, and a GitHub Actions workflow.

### Changes of behaviour

- The test hosts need `tmux`, `flock`, `sha256sum` and `base64`. For a real copy, the production hosts need `rsync`, `tmux`, `flock`, `sha256sum` and `base64`. The script examines this before the first change.
- Rule 1 changes: production gets a temporary run directory for the rsync jobs.
- "Drop and create the database" and "import the dump" are one job.
- The dry run shows the standard input of a command between `<<'EOF'` and `EOF` (before: `SQL`).
- `--delete-dump` uses `rm --force`.

## v0.2.0 (2026-12-01)

### Feat

- **pyproject**: add a version parameter
- initial commit
