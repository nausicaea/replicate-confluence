# Plan: replicate\_confluence — robust remote jobs, Python package, tests and docs

Dec 1, 2026 · @Jade

## How to use this plan

This plan has two goals: (1) make `replicate_confluence.py` continue through network loss and sleep mode of the executing host, and (2) convert it into a Python package with unit tests and documentation. Give this plan to a Claude Code session that has the repository.

1. Put these starting files into the repository (from the archive `replicate_confluence_start.zip`):
   - `replicate_confluence.py`: the current script (1,325 lines, `mypy --strict` clean).
   - `tests/`: the current test scripts and the fake `ssh` command (see "Existing tests").
2. Give Claude Code this prompt: *"Read PLAN.md (this plan). First ask me the open decisions. Then do the steps in order. Do not change the behaviour that the section 'Rules that must not break' describes."*
3. Save this doc as `PLAN.md` in the repository (export it as Markdown).

Writing style: write all documentation, help texts, log messages and replies in ASD-STE100 (Simplified Technical English). This is the preference of the user.

## Current state of the script

The script replicates a Confluence Data Center 10.2 instance (MySQL 8.4) from production to a test instance. The executing host (the laptop of the operator) controls all hosts through SSH. The default is a dry run; `--execute` runs the commands.

**Command `replicate PROD PROD_DB DEV DEV_DB`** (Confluence on the test host must stop; the script does not start it again):

| Step | What the script does | Host |
| --- | --- | --- |
| Pre-checks | Host names valid; no test host is a production host (name, address, cross-wise); marker file `/etc/confluence-replication-target` present on test hosts and absent on production hosts; machine ID and host name differ, seen from production; definer account exists on the test DB server | All (read only) |
| Stop | `systemctl stop confluence.service` (`--service`, `--no-stop-service`), then wait until no `java` process of user `confluence` runs (`--java-user`, `--stop-timeout`) | DEV |
| `-A` / `-K` | `rsync --archive --delete --stats --human-readable` of `attachments/` and `keys/` in `/var/atlassian/application-data/confluence`; starts on PROD, destination DEV; `--rsync-dry-run` shows the size only | PROD → DEV |
| `-D` copy | `test -s` + `ls -l` of `/var/lib/mysql/backup/confluence.<Mon..Sun>.sql.gz` (`--dump-file`), then `scp` to `/var/lib/mysql/backup/confluence.replication.sql.gz` | PROD\_DB → DEV\_DB |
| `-D` database | Drop and create the database (utf8mb4\_bin); import with `gunzip \| mysql`; `--delete-dump` deletes the copy | DEV\_DB |
| `-D` definers | Create the 5 "denormalised permissions" procedures again; export the triggers, replace every other definer, import again; report foreign definers | DEV\_DB |
| `-D` settings | In `PLUGIN_SETTING`, set `baseUrl` (`--base-url`, default: production URL with DEV host name) and put the test instance marker + DEV banner at the start of `afterBodyStart` (`--banner-file`, `--no-banner`) | DEV\_DB |

**Command `post-start URL`** (after the operator starts Confluence; actions `-C`, `-L`, `-R`, all if none is set): wait for `/status` = `RUNNING`; refuse if `/login.action` does not show the test instance marker (`--skip-test-instance-check`); confirm; set `topBarColor` to `#FF3300` (`--top-bar-colour`); ask for each Marketplace app license with `getpass` (`--app KEY`); start a reindex and poll the progress (`--no-wait`, `--reindex-timeout`). The token comes from `CONFLUENCE_TOKEN` or a prompt.

**Both commands:** ntfy notification on completion and on failure, from `NTFY_TOPIC`, `NTFY_SERVER` (default `https://ntfy.sh`) and `NTFY_TOKEN` (`--ntfy-*-env` change the names). Help uses a formatter that inherits from `ArgumentDefaultsHelpFormatter` and `RawDescriptionHelpFormatter`. Every function has a docstring.

## Verified facts (do not research again)

These facts were checked in the earlier session. Keep the code that depends on them.

- **Global settings (Confluence 10.2):** table `plugin_setting` (find the real case through `information_schema`), row `namespace = '_GLOBAL'`, `setting_key = 'atlassian.confluence.settings'`, column `setting_value`. The BANDANA table is read-only since 10.0 ([Preparing for Confluence 10.0](https://confluence.atlassian.com/doc/preparing-for-confluence-10-0-1509720080.html), [base URL KB](https://support.atlassian.com/confluence/kb/how-to-manually-change-the-Confluence-DC-base-url/)).
- **Value format (seen on the real test database):** a type line `#java.lang.String`, a line break, then JSON with Jackson type wrappers: `["com.atlassian.confluence.setup.settings.Settings",{…,"baseUrl":"…","customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",{"beforeHeadEnd":"…","afterBodyStart":"…","beforeBodyEnd":"…"}],…}]`. Strings use `\r\n`. Read with `HEX()`, write with `CONVERT(X'…' USING utf8mb4)`.
- **Definers and triggers:** the script is equivalent to solution 3 (MySQL 8.x) of the [Atlassian KB article](https://support.atlassian.com/confluence/kb/Rebuild-Confluence-procedures-and-triggers-in-a-MySQL-database/). A side-by-side test on MySQL 8.0 gave identical routines, parameters and triggers. The definer account must exist (MySQL compares user@host exactly) and have privileges; `GRANT USAGE` means no privileges.
- **Colour scheme:** `GET`/`PUT /rest/api/color-scheme`, field `topBarColor` in `colorSchemeModelLight` and `colorSchemeModelDark` ([REST reference](https://developer.atlassian.com/server/confluence/rest/v951/api-group-globalcolorscheme/)).
- **App licenses (UPM, not officially documented):** `GET /rest/plugins/1.0/installed-marketplace`; `PUT /rest/plugins/1.0/<key>-key/license`, content type `application/vnd.atl.plugins+json`, body `{"rawLicense": "…"}`.
- **Reindex:** `POST /rest/prototype/latest/index/reindex`; progress from `GET /rest/rebuildindex/latest/job` (`id`, `stage`, `progress`). The copied database can contain the last job of production, so wait for a new job ID.
- **ntfy:** `POST <server>/<topic>`, headers `Title`, `Priority`, `Tags`, `Authorization: Bearer <token>`; non-ASCII headers in RFC 2047; messages above 4,096 bytes become attachments ([ntfy publish docs](https://docs.ntfy.sh/publish/)).

## Rules that must not break

Each rule has a test now. The new code must keep all of them, and the tests must stay green.

1. **Production is read-only.** On PROD and PROD\_DB, the script only reads: checks, `rsync`/`scp` with the test host as destination. No SQL and no standard input go to production. Connections that production starts use `-o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no`. Any new temporary file, tmux session or lock on production is a change to this rule and needs a decision of the user (see "Open decisions").
2. **All safety checks run before the first change** (marker file, host comparison, identity seen from production, definer account). Swapped arguments must stop the script with no change.
3. **post-start changes only an instance that shows the test instance marker** `<!-- replicate_confluence: test instance -->` on `/login.action`.
4. **Confluence is stopped before the replication and is not started again** by the script.
5. **Licenses are never stored** (not on disk, not in logs, not in notifications). The token comes from the environment or a prompt.
6. **Dry run is the default.** A dry run changes nothing; in post-start it only reads.
7. **A failed notification never stops the script.**
8. **The settings edit changes only `baseUrl` and `afterBodyStart`** and stops with no change if the value has a different form. A second run changes nothing.

## Goal 1: continue through network loss and sleep mode

The target hosts have stable networks and tmux. Only the executing host is unstable. Today, a lost SSH connection stops the remote command: the worst case is a partly imported test database. The script then stops, and the operator must start again.

**Design:**

1. **Long steps run in a detached tmux session on the target host.** These are rsync, the dump copy, the import and the `java` wait. Each job writes its output to a log file and its exit code to a status file in a run directory, for example `/var/tmp/replicate_confluence/<run-id>/<step>.{log,status}`. The session name contains the run ID and the step.
2. **Polling with retries.** The script reads the status and the end of the log. SSH exit code 255 (connection error) means wait and try again, with an increasing wait time. A remote exit code is a real result. All local `ssh` calls get `ConnectTimeout` and `ServerAliveInterval`/`ServerAliveCountMax`, so that a lost connection fails quickly. After sleep mode, the next poll continues.
3. **Short steps are safe to repeat.** SQL goes to a file on the test host first (a repeated upload overwrites it), then a job runs the file. Make each step safe to run two times: `rm -f` for the dump; procedures (drop + create), triggers (`--add-drop-trigger`) and settings (marker check) are already safe.
4. **Start a job only once.** Before a start, look for the session and the status file of that step. If the job runs, wait for it. If it is complete, use its result.
5. **Lock on the test hosts** (for example `mkdir` of a lock directory with the run ID). A second run stops while the first run has a lock. Remove the lock at the end; give a documented command to remove a stale lock.
6. **Optional `--resume RUN_ID`** (see "Open decisions"): a local journal of completed steps, so that a new local process continues from the last completed step.
7. **post-start:** the reindex already runs on the server. Add retries for network errors (`URLError`, `OSError`, timeouts) in all polling (`/status`, reindex job). Never repeat a license `PUT` automatically after an unclear result; ask the operator.
8. **ntfy:** retry a failed notification a few times, then show the warning (rule 7).
9. **Clean-up:** after a successful run, delete the run directory and the tmux sessions on the test hosts. After a failure, keep them and show where the logs are.

**Estimated size:** 400–500 new or changed lines in the code (tmux runner and retries 150–200, step changes 100–150, lock and resume 100–150, post-start and ntfy 30–50), plus tests.

## Open decisions (ask the user before step 3)

**Decision 1: how the copy steps run.** Today, rsync and scp start on production. A tmux job on production would write a session socket and log files there, which breaks rule 1.

| Method | How it works | Change on production | Survives a disconnect during the copy | Setup |
| --- | --- | --- | --- | --- |
| A. tmux on production | rsync/scp run in tmux on PROD/PROD\_DB | Temporary tmux session and log files (deleted after the run) | Yes | None |
| B. Test hosts pull (recommended) | rsync runs in tmux on DEV/DEV\_DB and reads from production through a key that production allows only `rrsync -ro` (read-only rsync) | None (read-only access) | Yes | Once: add the restricted key to `authorized_keys` on PROD and PROD\_DB |
| C. No tmux for the copy | rsync starts on production as today; after a disconnect, the script waits for the network and runs rsync again (rsync continues; the dump copy uses rsync `--partial` instead of scp) | None | No, the copy starts again after the network returns | None |

With B, the direction of trust changes: today production can connect to the test hosts; with B, the test hosts can read from production (only through `rrsync -ro`, only the 3 paths). The identity check (machine ID and host name) must then run from the test host.

**Decision 2: `--resume`.** Without it, the script continues through network loss and sleep mode while the local process runs. With it, a new local process can also continue after a restart of the laptop. Cost: about 100–150 lines.

## Goal 2: Python package, unit tests and documentation

Convert the single file into an installable package with no runtime dependencies (standard library only, as today).

**Proposed layout:**

```
pyproject.toml            # setuptools or hatchling; console script "replicate-confluence"
README.md                 # purpose, installation, quick start, safety summary
CHANGELOG.md
docs/
  usage.md                # both commands, all options, examples
  safety.md               # rules, marker file setup, what touches which host
  operations.md           # logs, resume, stale lock, troubleshooting
  development.md          # test setup, MySQL tests, release
src/replicate_confluence/
  __init__.py  __main__.py
  cli.py                  # argparse, HelpFormatter, main()
  runner.py               # Runner protocol, subprocess and dry runners
  remote.py               # Remote, MySQL, SSH options, retries
  jobs.py                 # tmux job runner, lock, run directory (new)
  checks.py               # host, marker file, identity, definer account checks
  database.py             # dump copy, recreate, import, procedures, triggers
  settings.py             # PLUGIN_SETTING value: type line, Jackson wrappers, edit
  confluence_api.py       # REST client and post-start steps
  notify.py               # ntfy Notifier
  journal.py              # --resume (only if decision 2 is yes)
tests/
  unit/                   # pure functions, no network
  integration/            # fake ssh, mock HTTP servers, real local tmux
  mysql/                  # needs a local MySQL server; skipped if not available
```

**Tooling:** Python 3.12 or later. `pytest` (with markers `integration` and `mysql`), `pytest-cov`, `mypy --strict`, `ruff` (lint and format). Optional CI (for example GitHub Actions with a MySQL 8.4 service container) if the repository uses CI.

**Rules for the conversion:** first move the code without a change of behaviour, and keep all current tests green. Each public function keeps its docstring. The command line stays the same, except for new options. `python -m replicate_confluence` and `replicate-confluence` both work.

**Documentation:** Markdown in ASD-STE100. Each option of `--help` is also in `docs/usage.md`. `docs/safety.md` lists each command per host role (the audit table of the earlier session is a good start).

## Proposed steps

Do the package conversion first, so that the new code goes directly into modules with tests. Commit after each step.

1. **Baseline.** Add the starting files. Run the current tests and `mypy --strict`, and record the result.
2. **Package conversion (no change of behaviour).** Create the layout of Goal 2, move the code into modules, add `pyproject.toml` and the entry point. Convert the test scripts to pytest (unit, integration, mysql). All tests green, `mypy --strict` and `ruff` clean.
3. **Ask the open decisions** (copy method, `--resume`).
4. **SSH resilience.** Add `ConnectTimeout`, `ServerAliveInterval` and `ServerAliveCountMax`. Retry on exit code 255 with an increasing wait time and a total limit (option). Read-only commands retry directly.
5. **tmux job runner** (`jobs.py`): start a job only once, status and log files, poll, show the end of the log, clean up. Test it with real tmux on the local host and with simulated disconnects.
6. **Move the steps to jobs.** Import, `java` wait, SQL files, `rm -f` of the dump. Make each step safe to repeat. Add the lock on the test hosts.
7. **Copy steps** with the chosen method (A, B or C). Update the identity check and the production audit test for the method.
8. **post-start and ntfy retries.**
9. **`--resume`** (only if the user wants it).
10. **Documentation:** README, `docs/*.md`, CHANGELOG, and help texts in ASD-STE100.
11. **Verification:** full test suite, coverage report, dry runs of both commands, the production audit, and a review of the diff against the rules. Give the user a short report: what changed, what to set up (marker file, keys for method B), and how to test on the real hosts.

## Existing tests

The archive has 6 test scripts and a fake `ssh`. They are plain Python scripts with `assert`, not pytest yet. Each one adds `/home/claude` to `sys.path`: change this in step 2.

| File | What it tests | Needs |
| --- | --- | --- |
| `tests/test_prod_audit.py` | Full `replicate --execute` through the fake `ssh`; each command per host; production gets only read-only commands; same host, swapped and partly swapped arguments, missing marker file, bad host names, cross-wise hosts | `tests/fakebin/ssh` on `PATH` |
| `tests/fakebin/ssh` | Records target, options, command and standard input as JSON lines; gives canned output (marker file, identity, `mysql.user`, grants, settings HEX, trigger dump) | Environment variables `FAKE_SSH_LOG`, `FAKE_TEST_HOSTS`, `FAKE_SAME_HOST`, `FAKE_SETTINGS_HEX` |
| `tests/test_db.py` | Procedures, triggers, settings edit (real value format), second run, definer report, unexpected value forms | Local MySQL, root through the socket |
| `tests/test_kb_equivalence.py` | The KB method and the script side by side: identical routines, parameters, triggers; several production definers; definer text in a trigger body; account and grant checks | Local MySQL |
| `tests/test_api.py` | post-start against a mock REST server: dry run, marker check, colour, licenses (one rejected), reindex with a new job ID, wrong token | None |
| `tests/test_post_start_guard.py` | post-start against an instance without the marker: only `GET /status` and `GET /login.action` | None |
| `tests/test_ntfy.py` | Notifications from the environment variables: success, failure, RFC 2047 title, long message, dry run, no topic, unreachable server, invalid values | None |

**New tests for Goal 1:** extend the fake `ssh` so that it can fail with exit code 255 for selected calls (for example the first N polls of each step) and can delay. Test with real local tmux: a job continues when the polling stops, a job is not started twice, the lock refuses a second run, clean-up after success, logs kept after failure.

## Acceptance criteria

- [ ] `pip install .` gives the command `replicate-confluence`; `python -m replicate_confluence` also works.
- [ ] `pytest` is green; `mysql` tests are skipped with a clear reason if no MySQL server is available.
- [ ] `mypy --strict` and `ruff check` find no problems.
- [ ] All rules in "Rules that must not break" have a test, and the tests pass.
- [ ] The production audit test shows only the commands that the chosen copy method allows on production.
- [ ] Disconnect test: with exit code 255 for several polls of each step, a full run completes, and each changing step starts exactly once.
- [ ] Sleep test: a long pause in the polling (simulated) does not stop a running job, and the script continues after the pause.
- [ ] The import never starts two times for the same run; a second concurrent run stops at the lock.
- [ ] If `--resume` is in scope: a new local process continues from the last completed step and does not repeat completed steps.
- [ ] The command line is the same as before, except for new options, which `docs/usage.md` and CHANGELOG list.
- [ ] README and `docs/` exist and use ASD-STE100.
