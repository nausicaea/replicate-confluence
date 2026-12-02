# Usage

```
replicate-confluence replicate [options] PROD PROD_DB DEV DEV_DB
replicate-confluence post-start [options] URL
```

The default is a dry run: the tool shows the commands, but it does not run them. To run the commands, use `-x` (`--execute`).

## Command `replicate`

The `replicate` command copies the production data to the test instance. It stops Confluence on the test host. It does not start Confluence again.

### Arguments

| Argument | Description |
| --- | --- |
| `PROD` | The production Confluence host (FQDN). |
| `PROD_DB` | The production MySQL host (FQDN). |
| `DEV` | The test Confluence host (FQDN). |
| `DEV_DB` | The test MySQL host (FQDN). |

The tool accepts only host names and IPv4 addresses. The characters `:`, `@` and `/` are not permitted.

### Actions

Select one or more actions.

| Option | Description |
| --- | --- |
| `-A`, `--attachments` | Copy the attachments directory `/var/atlassian/application-data/confluence/attachments` with rsync. |
| `-K`, `--keys` | Copy the encryption keys directory `/var/atlassian/application-data/confluence/keys` with rsync. |
| `-D`, `--database` | Replace the test database with the nightly production dump. |

The `-D` action does these steps:

1. Copy the dump file to the test DB host (`/var/lib/mysql/backup/confluence.replication.sql.gz`).
2. Drop and create the test database (utf8mb4, utf8mb4_bin), then import the dump.
3. With `--delete-dump`, delete the copied dump.
4. Create the 5 "denormalised permissions" procedures again with the test definer.
5. Change the definer of each trigger to the test definer.
6. Set the base URL. Put the test instance marker and the banner at the start of the custom HTML `afterBodyStart`.
7. Show all triggers, routines and views that do not use the test definer.

### Execution options

| Option | Default | Description |
| --- | --- | --- |
| `-x`, `--execute` | off | Run the commands. Without this option, the tool only shows them. |
| `-y`, `--yes` | off | Do not ask for confirmation. |
| `--retry-limit SECONDS` | 1800 | After a connection error (ssh exit code 255 without "Permission denied"), the tool waits and tries again. After an authentication failure, it does not try again (see [Operations](operations.md#network-loss-and-sleep-mode)). The wait time starts at 2 s and doubles up to 60 s. The tool stops when the connection errors continue for longer than this time. Sleep mode of the executing host does not count. |
| `--ssh-user SSH_USER` | `root` | The SSH user on all hosts. |
| `--rsync-dry-run` | off | Run rsync with `--dry-run`: show how much data `-A` and `-K` would copy, but copy nothing. Without `-D`, the tool does not stop Confluence and does not make a lock. |
| `--forward-agent` | off | Forward the SSH agent to production, so that production can connect to the test hosts. |
| `--service UNIT` | `confluence.service` | The systemd unit of Confluence on the test host. |
| `--stop-service`, `--no-stop-service` | on | Stop the systemd unit before the replication. The tool does not start it again. |
| `--stop-timeout SECONDS` | 180 | The time to wait until no `java` process runs on the test host. |
| `--java-user USER` | `confluence` | Examine only the `java` processes of this OS user. An empty value examines all `java` processes. |
| `--remote-dir REMOTE_DIR` | `/var/tmp/replicate_confluence` | The directory for the lock (on the test hosts) and the run directories (job scripts, logs, status files, tmux sockets). The rsync jobs use it on production too. |
| `--resume RUN_ID` | none | Continue the run `RUN_ID` after a stop, for example after a restart of the executing host. Use the same command line as the first attempt. See [Operations](operations.md#continue-a-run-with---resume). |
| `--journal-dir DIR` | `$XDG_STATE_HOME/replicate_confluence` (else `~/.local/state/replicate_confluence`) | The directory on the executing host for the journals of the runs (for `--resume`). |

### Database options

| Option | Default | Description |
| --- | --- | --- |
| `-u`, `--user USER` | `confluence` | The database user of Confluence. The tool uses it as the definer. |
| `-d`, `--database-name DATABASE_NAME` | `confluence` | The database name of Confluence. |
| `--db-admin-user DB_ADMIN_USER` | `root` | The MySQL administrator user on the DB hosts. |
| `--dump-file DUMP_FILE` | `/var/lib/mysql/backup/confluence.<weekday>.sql.gz` | The dump file on the production DB host. The default uses the English weekday of today (`Mon` to `Sun`). With `--resume`, the tool uses the dump file of the first attempt. |
| `--delete-dump` | off | Delete the copied dump on the test DB host after a successful import. |
| `--dev-definer-host DEV_DEFINER_HOST` | the IP address of `DEV` | The host part of the test definer (`'user'@'host'`). The account must exist on the test DB server. |
| `--base-url BASE_URL` | the production base URL with the `DEV` host name | The base URL of the test instance. |
| `--banner-file BANNER_FILE` | the built-in DEV banner | A file with the HTML to put at the start of the body. |
| `--no-banner` | off | Do not add a banner. The tool always adds the test instance marker. |

### Notification options

These options are the same for both commands.

| Option | Default | Description |
| --- | --- | --- |
| `--ntfy-topic-env VAR` | `NTFY_TOPIC` | The environment variable with the ntfy topic. If the variable is set, the tool sends a notification when the command is complete or fails. |
| `--ntfy-server-env VAR` | `NTFY_SERVER` | The environment variable with the ntfy server URL. If it is not set, the tool uses `https://ntfy.sh`. |
| `--ntfy-token-env VAR` | `NTFY_TOKEN` | The environment variable with an ntfy access token. The tool uses it only if it is set. |

The topic name is like a password: anybody who knows it can read the notifications. The notifications are not encrypted end to end: the ntfy server can read them too. Thus, a notification does not name the hosts. It shows the command, the actions, the duration, the run ID (after a failure) and the error. In the error, the tool replaces each host of the command line (also `user@host`, and its address) with its role (`PROD`, `PROD_DB`, `DEV`, `DEV_DB`, or `TEST_INSTANCE` for the URL of `post-start`), each other name in the same domains with `<host>`, and each IP address with `<address>`. After a network error or a server error (HTTP 5xx or 429), the tool tries 3 times in total. Then it shows a warning and continues.

### Examples

Show how much data the copy of the attachments and keys would transfer. This changes nothing:

```bash
replicate-confluence replicate -A -K --rsync-dry-run --execute prod.example.com prod-db.example.com test.example.com test-db.example.com
```

Replace only the test database with the dump of Monday, and delete the copy after the import:

```bash
replicate-confluence replicate -D --dump-file /var/lib/mysql/backup/confluence.Mon.sql.gz --delete-dump --execute prod.example.com prod-db.example.com test.example.com test-db.example.com
```

Continue a run after a restart of the executing host:

```bash
replicate-confluence replicate -A -K -D --execute --resume 20261201-213000-3f2a prod.example.com prod-db.example.com test.example.com test-db.example.com
```

## Command `post-start`

The `post-start` command configures the test instance after you start Confluence. First, it waits until `GET /status` shows `RUNNING`. Then it makes sure that the login page shows the test instance marker. Then it asks for confirmation.

### Arguments

| Argument | Description |
| --- | --- |
| `URL` | The base URL of the test Confluence instance (http or https). |

### Actions

If you select no action, the tool does all actions.

| Option | Description |
| --- | --- |
| `-C`, `--colour` | Set the top bar colour in the light and the dark colour scheme. |
| `-L`, `--licenses` | Install the development licenses of the Marketplace apps. The tool asks for each license. It does not keep them. An empty answer skips the app. |
| `-R`, `--reindex` | Rebuild the content index, and wait until it is complete. |

### Execution options

| Option | Default | Description |
| --- | --- | --- |
| `-x`, `--execute` | off | Change the instance. Without this option, the tool only reads. |
| `-y`, `--yes` | off | Do not ask for confirmation. |
| `--retry-limit SECONDS` | 1800 | The time limit for retries after network errors (see `replicate`). |
| `--token-env VAR` | `CONFLUENCE_TOKEN` | The environment variable with the personal access token of an administrator. If it is not set, the tool asks for the token. |
| `--ca-file CA_FILE` | the system CAs | The CA certificates for the TLS connection. |
| `--start-timeout SECONDS` | 900 | The time to wait until Confluence is `RUNNING`. |
| `--top-bar-colour TOP_BAR_COLOUR` | `#FF3300` | The colour of the top bar, in the form `#RRGGBB`. |
| `--app KEY` | all licensed Marketplace apps | Ask only for the license of this app key. You can use this option more than one time. |
| `--skip-test-instance-check` | off | Do not require the test instance marker on the login page. This is dangerous: if the URL is incorrect, the tool can change production. |
| `--no-wait` | off | Do not wait until the reindex is complete. |
| `--reindex-timeout SECONDS` | 21600 | The time to wait until the reindex is complete. |

The notification options are the same as for `replicate`.

### Network errors in post-start

- All `GET` requests try again after a network error, within `--retry-limit`.
- The colour `PUT` sends the same colour scheme each time. Thus, it also tries again.
- The tool never sends a license again automatically. After a network error, the result of the license request is not known. The tool asks you: type `retry` to send the license again, or push Enter to continue.
- After a network error in the reindex `POST`, the tool waits for a new reindex job. With `--no-wait`, the tool stops and tells you to examine the content index.

### Examples

Do a dry run. The tool only reads:

```bash
replicate-confluence post-start https://test.example.com
```

Install only the license of one app:

```bash
replicate-confluence post-start -L --app com.example.app --execute https://test.example.com
```
