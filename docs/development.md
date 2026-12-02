# Development

## Setup

The tool needs Python 3.12 or later. Install the package in editable mode with the development tools:

```bash
python -m venv .venv
```

```bash
. .venv/bin/activate
```

```bash
pip install -e '.[dev]'
```

## Layout

```
src/replicate_confluence/
  __init__.py  __main__.py
  cli.py              command line: argparse, help formatter, main(), notifications
  replicate.py        the replicate command: order of the checks and steps, journal steps
  confluence_api.py   REST client and the post-start steps
  runner.py           runners: subprocess runner and dry runner
  remote.py           Remote (SSH options, exit code guard, retries), MySQL client
  retry.py            retry policy (wait time that doubles, total limit)
  ssh_agent.py        authentication failures and the SSH agent (no blind retries)
  jobs.py             tmux jobs, run directory, lock, uploads with checksum
  journal.py          the local journal for --resume
  checks.py           host, marker file, identity, definer account and tools checks
  database.py         dump copy, drop/create and import, procedures, triggers, definer report
  settings.py         the PLUGIN_SETTING value: type line, Jackson wrappers, edit
  notify.py           ntfy notifier
  console.py          step titles and confirmation
  constants.py        paths, markers, SSH options and patterns
tests/
  unit/               pure functions, no network, no subprocess (except the exit code guard)
  integration/        fake ssh, mock HTTP servers, real local tmux
  mysql/              a local MySQL server is necessary; skipped if not available
  fakebin/ssh         the fake ssh command
  fakebin/tools/      stub tools (mysql, gunzip, pgrep, systemctl, rsync) for the jobs of the fake hosts
```

Each public function has a docstring. The command line does not change, except for new options.

## Checks

Run all checks before a commit:

```bash
ruff check .
```

```bash
ruff format --check .
```

```bash
mypy
```

```bash
pytest
```

`mypy` uses `--strict` for `src` and `tests` (see `pyproject.toml`).

## Tests

```bash
pytest --cov --cov-report=term-missing
```

The markers select a part of the tests:

```bash
pytest -m "not integration and not mysql"
```

```bash
pytest -m integration
```

```bash
pytest -m mysql
```

The `integration` tests need `tmux`. If `tmux` is not installed, the tests that need it are skipped.

### MySQL tests

The `mysql` tests need a local MySQL server (8.0 or later) and the `mysql` and `mysqldump` clients. The tests connect as `root` without options: through the socket, or with a `[client]` section in `~/.my.cnf`. The tests create and drop the databases `confluence`, `conf_kb`, `conf_sc`, `conf_mix` and `conf_jobs`, and the accounts `'confluence'@'10.0.0.1'`, `'confluence'@'10.0.0.3'`, `'confluence'@'%'`, `'confluence'@'wiki.example.com'` and `'confluence'@'10.0.0.50'`. Use a server only for tests.

If no server is available, pytest skips these tests and shows the reason.

### The fake ssh command

`tests/fakebin/ssh` records each call (target, options, command, standard input, exit code) in `FAKE_SSH_LOG`. It gives canned output for the checks and the database queries. The fixture `fake_ssh` in `tests/conftest.py` puts it first on `PATH`.

With the fixture `remote_dirs`, the commands that use the remote directory (lock, run directory, jobs, uploads, clean-up) run locally with bash, in a directory for each fake host. The jobs run in real tmux servers (one socket for each job, in the run directory). The stub tools in `tests/fakebin/tools` record their calls in `FAKE_TOOLS_LOG`.

`FAKE_SSH_FAULTS` simulates connection errors. It is a JSON list of rules:

```json
[{"match": "has-session", "times": 3, "when": "before"},
 {"match": "new-session", "times": 1, "when": "after"}]
```

A rule matches a call if `match` is in the command (and `host` is the target host, if set). The first `times` matching calls give the exit code 255. With `"when": "before"`, the command does not run. With `"when": "after"`, the command runs, but its output is lost. With `"when": "auth"`, the authentication fails ("Permission denied"). `delay` waits before the call.

`FAKE_TOOL_FAIL="gunzip:1"` makes a stub tool fail. `FAKE_TOOL_SLEEP="gunzip:1.5"` makes it slow.

### Tests of the rules

| Rule | Tests |
| --- | --- |
| 1. Production data is read-only | `tests/integration/test_prod_audit.py::test_full_run_production_commands`, `test_rsync_dry_run_makes_no_file_on_production` |
| 2. Checks before the first change | `test_prod_audit.py`: `test_checks_before_first_change`, `test_same_host_stops_before_change`, `test_swapped_arguments`, `test_partly_swapped_arguments`, `test_missing_marker_file`, `test_cross_hosts`, `test_invalid_host_names`, `test_second_run_stops_at_lock` |
| 3. post-start needs the marker | `tests/integration/test_post_start_guard.py`, `test_api.py::test_marker_check` |
| 4. Confluence is stopped, not started | `test_prod_audit.py::test_full_run_jobs_and_cleanup`, `test_resume.py::test_resume_after_failed_import` |
| 5. Licenses are never stored | `test_api.py::test_licenses`, `test_api.py::test_license_not_sent_again_automatically` |
| 6. Dry run is the default | `test_prod_audit.py::test_dry_run_runs_nothing`, `test_api.py::test_dry_run_only_reads`, `test_jobs.py::test_dry_run_starts_nothing` |
| 7. A failed notification never stops the tool | `test_ntfy.py`: `test_unreachable_server_warns_only`, `test_retries`, `test_unreachable_server_tries_three_times` |
| 8. The settings edit | `tests/unit/test_pure.py::test_edit_changes_only_two_fields`, `test_edit_refuses_unexpected_forms`, `tests/mysql/test_db.py` |

The tests of network loss and sleep mode are in `tests/integration/test_jobs.py`, `test_ssh_retry.py` and `test_resume.py`.

## Continuous integration

`.github/workflows/ci.yml` runs on each push and pull request:

- `lint`: `ruff check`, `ruff format --check` and `mypy`.
- `test`: `pytest` with coverage on Python 3.12 and 3.13, with `tmux` and a MySQL 8.4 service container.

## Release

The project uses [Commitizen](https://commitizen-tools.github.io/commitizen/) with Conventional Commits. The pre-commit hook examines each commit message.

1. Make sure that all checks pass.
2. Bump the version and update the changelog:

   ```bash
   cz bump
   ```

3. Push the commit and the tag.
