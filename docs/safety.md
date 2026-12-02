# Safety

This page gives the rules that protect production, the preparation of the hosts, and the commands that the tool sends to each host.

## Rules

The tests examine each rule (see [Development](development.md#tests-of-the-rules)).

1. **Production data is read-only.** On `PROD` and `PROD_DB`, the tool reads the data only: checks, and rsync with a test host as the destination. No SQL and no standard input go to production. The connections that production starts use `-o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no`. The only change on production is a temporary run directory for the rsync jobs (copy method A): `<remote dir>/<run ID>/` with the job script, log, status, claim, flock lock and tmux socket. The tool deletes it, and the empty `<remote dir>`, after a successful run. There is no lock on production.
2. **All safety checks run before the first change.** The checks are: the marker file, the host comparison, the identity seen from production, the definer account, and the tools on all hosts that run jobs. The first change is the lock on the test hosts. Swapped arguments stop the tool with no change.
3. **post-start changes only an instance that shows the test instance marker** `<!-- replicate_confluence: test instance -->` on `/login.action`.
4. **Confluence is stopped before the replication.** The tool does not start it again.
5. **The tool never keeps a license.** Not on disk, not in a log, not in a notification. The token comes from the environment or from a prompt.
6. **Dry run is the default.** A dry run changes nothing. In `post-start`, a dry run only reads.
7. **A failed notification never stops the tool.**
8. **The settings edit changes only `baseUrl` and `afterBodyStart`.** If the value has a different form, the tool stops with no change. A second run changes nothing.

## Preparation of the hosts

Do these steps one time.

1. On each test host (`DEV` and `DEV_DB`), create the marker file:

   ```bash
   touch /etc/confluence-replication-target
   ```

   Do not create this file on a production host. The tool stops if a test host does not have the file, or if a production host has it.

2. On each test host, install `tmux`, `flock` (util-linux), `sha256sum` and `base64` (coreutils) and `rsync`. The tool examines this before the first change.

3. On each production host, install `rsync`, `tmux`, `flock`, `sha256sum` and `base64`. The tool examines this before the first change (not for an rsync dry run).

4. Make sure that the executing host can connect with SSH to all 4 hosts, without a password prompt (`BatchMode=yes`). The login shell of the SSH user must be a POSIX shell (for example bash).

5. Make sure that `PROD` can connect to `DEV`, and `PROD_DB` to `DEV_DB`, with SSH. Use a key on production, or use `--forward-agent`. The host key of each test host must be in `known_hosts` on production (`StrictHostKeyChecking=yes`).

6. On the test DB server, make sure that the definer account exists and has privileges on the Confluence database. MySQL compares `user@host` exactly. The default account is `'confluence'@'<IP address of DEV>'`. Use `--dev-definer-host` for a different host part.

## Checks before the first change

| Check | Hosts | What it does |
| --- | --- | --- |
| Host names | local | Accepts only host names and IPv4 addresses. |
| Host comparison | local | Stops if a test host is a production host, by name or by address (also cross-wise), or if a test host is a loopback address. |
| Marker file | all used hosts | Stops if a test host does not have `/etc/confluence-replication-target`, or if a production host has it. |
| Definer account | `DEV_DB` | Stops if the definer account does not exist. Shows a warning if it has no grant on the database. |
| Identity | `PROD`, `PROD_DB` | Reads `/etc/machine-id` and the host name on production and, through production, on the test host. Stops if both are the same. |
| Tools | `DEV`, `DEV_DB`, and `PROD`, `PROD_DB` for a real copy | Stops if a tool that the jobs need is missing. |

## Commands on each host (replicate)

`<run>` is the run directory `/var/tmp/replicate_confluence/<run ID>` (see `--remote-dir`). Each remote command ends with `; e=$?; [ $e -ne 255 ] || e=254; exit $e`. This changes a remote exit code 255 to 254, so that the exit code 255 of ssh always means a connection error.

| Host | Command | Kind |
| --- | --- | --- |
| `PROD` | `if [ -e /etc/confluence-replication-target ]; then echo present; else echo absent; fi` | read |
| `PROD` | `cat /etc/machine-id; hostname --fqdn; echo ---; ssh <options> root@DEV 'cat /etc/machine-id; hostname --fqdn'` | read |
| `PROD` | tools check | read |
| `PROD` | run directory: `umask 077; mkdir -p <remote dir>; mkdir -p <run>` | temporary change |
| `PROD` | job `rsync-attachments`, `rsync-keys`: `rsync --archive --delete --partial --stats --human-readable --rsync-path='flock <run>/rsync-<name>.lock rsync' --rsh='ssh <options>' <dir>/ root@DEV:<dir>/` in a tmux session. The job script is in the command line (base64), not in the standard input. | reads the data on `PROD`; writes and deletes only on `DEV` |
| `PROD` | job status polls (status file, tmux session, flock, end of the log) | read |
| `PROD` | an rsync dry run (`--rsync-dry-run` without `-D`) runs rsync directly, with `--dry-run`: no run directory, no job | read |
| `PROD` | clean-up: stop the tmux servers of the run, `rm -rf <run>`, remove the empty `<remote dir>` | removes the temporary change |
| `PROD_DB` | marker file check (as on `PROD`) | read |
| `PROD_DB` | identity check toward `DEV_DB` (as on `PROD`) | read |
| `PROD_DB` | `test -s <dump> && ls -l --time-style=full-iso <dump>` | read |
| `PROD_DB` | tools check, run directory, status polls, clean-up (as on `PROD`) | read / temporary change |
| `PROD_DB` | job `rsync-dump`: `rsync --partial --times --stats --human-readable --rsync-path='flock <run>/rsync-dump.lock rsync' --rsh='ssh <options>' <dump> root@DEV_DB:/var/lib/mysql/backup/confluence.replication.sql.gz` in a tmux session | reads the data on `PROD_DB`; writes only on `DEV_DB` |
| `DEV` | marker file check, tools check | read |
| `DEV` | lock: `ln -sn <run ID> /var/tmp/replicate_confluence/lock`, then `mkdir -p <run>` | change |
| `DEV` | `systemctl stop confluence.service` | change |
| `DEV` | job `java-wait-<id>`: `pgrep --exact --euid confluence java` in a loop | read |
| `DEV` | rsync receiver (started by `PROD`) under `flock` | change |
| `DEV` | clean-up: stop the tmux sessions of the run, `rm -rf <run>`, remove the lock | change |
| `DEV_DB` | marker file check, tools check | read |
| `DEV_DB` | `SELECT Host FROM mysql.user ...`, `SHOW GRANTS FOR ...` | read |
| `DEV_DB` | lock and run directory (as on `DEV`) | change |
| `DEV_DB` | rsync receiver (started by `PROD_DB`) under `flock` | change |
| `DEV_DB` | job `db-import`: `DROP DATABASE`, `CREATE DATABASE`, then `gunzip -c <copy> \| mysql ...` | change |
| `DEV_DB` | `rm --force --verbose -- /var/lib/mysql/backup/confluence.replication.sql.gz` (with `--delete-dump`) | change |
| `DEV_DB` | upload `procedures.sql`, job `procedures` | change |
| `DEV_DB` | `mysqldump --triggers --add-drop-trigger ...` | read |
| `DEV_DB` | upload `triggers.sql`, job `triggers` | change |
| `DEV_DB` | `SELECT ... information_schema.TABLES`, `SELECT HEX(setting_value) ...` | read |
| `DEV_DB` | upload `settings.sql`, job `settings` (`UPDATE` of one `PLUGIN_SETTING` row) | change |
| `DEV_DB` | definer report (`information_schema.TRIGGERS`, `ROUTINES`, `VIEWS`) | read |
| `DEV_DB` | clean-up (as on `DEV`) | change |

A job starts in a detached tmux session. Each job has its own tmux server with the socket `<run>/<step>.tmux`. See [Operations](operations.md#jobs-and-logs).

## Requests to the instance (post-start)

| Request | Kind | When |
| --- | --- | --- |
| `GET /status` | read | always |
| `GET /login.action` | read | always (marker check) |
| `GET /rest/api/color-scheme` | read | `-C` |
| `PUT /rest/api/color-scheme` | change | `-C`, with `--execute` |
| `GET /rest/plugins/1.0/installed-marketplace` | read | `-L` without `--app` |
| `PUT /rest/plugins/1.0/<key>-key/license` | change | `-L`, with `--execute` |
| `GET /rest/rebuildindex/latest/job` | read | `-R` |
| `POST /rest/prototype/latest/index/reindex` | change | `-R`, with `--execute` |

If the login page does not show the test instance marker, the tool stops after `GET /status` and `GET /login.action`.

## Files that the tool makes

| Where | File | When it is deleted |
| --- | --- | --- |
| `DEV`, `DEV_DB` | `/var/tmp/replicate_confluence/lock` (symbolic link to the run ID) | after a successful run |
| `DEV`, `DEV_DB` | `/var/tmp/replicate_confluence/<run ID>/` (job scripts, SQL files, logs, status files, tmux sockets, rsync locks) | after a successful run |
| `PROD`, `PROD_DB` | `/var/tmp/replicate_confluence/<run ID>/` (rsync job scripts, logs, status files, tmux sockets) | after a successful run (also the empty `/var/tmp/replicate_confluence`) |
| `DEV_DB` | `/var/lib/mysql/backup/confluence.replication.sql.gz` | with `--delete-dump`, after the import |
| executing host | `~/.local/state/replicate_confluence/<run ID>.json` (journal, mode 0600, no secrets) | after a successful run |

After a failure, the tool keeps the lock, the run directories (also on production) and the journal. See [Operations](operations.md).
