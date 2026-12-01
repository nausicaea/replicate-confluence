## Unreleased

### Feat

- The script is now the Python package `replicate_confluence`, with the command `replicate-confluence` and `python -m replicate_confluence`. The command line is the same as before, except for the new options below.
- Network loss and sleep mode of the executing host: the long steps and the steps that change the database run as tmux jobs on the test hosts. Each job starts only once. After a connection error (ssh exit code 255), the script waits and tries again.
- All ssh calls use `ConnectTimeout`, `ServerAliveInterval` and `ServerAliveCountMax`. A remote exit code 255 becomes 254.
- A lock on the test hosts (`<remote dir>/lock`) stops a second run. The lock is the first change, after all safety checks.
- The copies use rsync with `--partial`, also for the dump (before: scp). The receiver runs under `flock`. rsync still starts on production and only reads there.
- post-start: GET requests and the colour PUT try again after network errors. A license is never sent again automatically: the script asks. After an unclear reindex POST, the script waits for a new job.
- ntfy: 3 attempts after a network error or HTTP 5xx/429.
- New options of `replicate`: `--retry-limit`, `--remote-dir`, `--resume`, `--journal-dir`.
- New option of `post-start`: `--retry-limit`.
- Documentation: `README.md` and `docs/` (usage, safety, operations, development).
- Tests with pytest (unit, integration, mysql), `mypy --strict`, ruff, and a GitHub Actions workflow.

### Changes of behaviour

- The test hosts need `tmux`, `flock` and `sha256sum`. The script examines this before the first change.
- "Drop and create the database" and "import the dump" are one job.
- The dry run shows the standard input of a command between `<<'EOF'` and `EOF` (before: `SQL`).
- `--delete-dump` uses `rm --force`.

## v0.2.0 (2026-12-01)

### Feat

- **pyproject**: add a version parameter
- initial commit
