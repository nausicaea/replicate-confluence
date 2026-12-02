# Operations

This page tells you how the `replicate` command continues through network loss and sleep mode, where the logs are, how to continue a stopped run, and how to remove a stale lock.

## Run ID

Each `replicate` run with `--execute` gets a run ID, for example `20261201-213000-3f2a` (date, time, 4 random hex digits). The tool shows it at the start:

```
Run ID: 20261201-213000-3f2a
```

The run ID is in the names of the run directory, the tmux sessions, the lock and the journal.

## Network loss and sleep mode

The test hosts have stable networks. Only the executing host can lose its connection. The tool does these things:

- **SSH options.** Each ssh call uses `ConnectTimeout=15`, `ServerAliveInterval=15` and `ServerAliveCountMax=4`. A lost connection fails in about one minute.
- **Retries.** The exit code 255 of ssh means a connection error. Then the tool waits and runs the command again. The wait time starts at 2 s and doubles up to 60 s. If the errors continue for longer than `--retry-limit` (default 1800 s), the tool stops. Sleep mode does not count, because the tool uses a clock that stops in sleep mode.
- **No blind retries after an authentication failure.** ssh gives the exit code 255 also when the authentication fails ("Permission denied"). Many failures can make a server block the executing host (for example, fail2ban), and then all connections fail. Thus, the tool does not try again after an authentication failure:
  - At the start, the tool notes if your SSH agent has keys (`ssh-add -l`, on the executing host only). Before each ssh call, it examines the agent again. If the agent had keys and has none now (for example, it is locked), the tool shows a warning and waits. It does not connect to a server until the agent has keys again. Then it continues. The jobs on the hosts continue in the meantime.
  - If the authentication fails while the agent has keys, or without an agent, the tool stops at once. Correct the cause, then continue with `--resume RUN_ID`.
- **Jobs.** The long steps and the steps that change the database run as jobs in detached tmux sessions: rsync on production, the other jobs on the test hosts. A job continues when the connection stops. The tool polls the status of the job and shows the new log lines.
- **Copies.** rsync runs as a tmux job on production (copy method A) and reads the data only. It continues when the connection of the executing host stops, and it starts only once. `--partial` keeps a partly copied file for a new attempt (for example, after a failure and `--resume`). The receiver on the test host runs under `flock`. An rsync dry run runs directly, without a job.
- **Safe repeats.** Each step is safe to run two times. The tool uploads SQL to a file first (a repeated upload replaces it, and a SHA-256 checksum makes sure that the file is complete). The procedures step drops and creates the procedures. The trigger dump has `DROP TRIGGER` statements. The settings edit finds no change in a second run. The deletion of the dump uses `rm --force`.
- **Start only once.** Before the tool starts a job, it looks for the job. If the job runs, the tool waits for it. If the job is complete, the tool uses its result. A claim (a symbolic link to a random token, made with `ln`, which is atomic) makes sure that a job starts only once, also when the tool tries again after a connection error.

If the executing host goes into sleep mode, the jobs on the hosts continue. When the executing host starts again, the next poll continues.

## Jobs and logs

Each job has these files in the run directory `/var/tmp/replicate_confluence/<run ID>/` on its host (see `--remote-dir`):

| File | Content |
| --- | --- |
| `<step>.sh` | The job script. |
| `<step>.sql` | The SQL of the job (for `procedures`, `triggers`, `settings`). |
| `<step>.log` | The output of the job. |
| `<step>.status` | The exit code. The file exists when the job is complete. |
| `<step>.claim` | A symbolic link to the token of the start. |
| `<step>.lock` | The job holds this lock (flock) while it runs. Thus, the tool sees a running job also if its tmux server is not reachable, and `--resume` never starts it a second time. |
| `<step>.tmux` | The socket of the tmux server of the job. |
| `<step>.failed-<time>.*` | The files of a failed attempt (after `--resume`). |

The jobs are:

| Step | Host | What it does |
| --- | --- | --- |
| `rsync-attachments`, `rsync-keys` | `PROD` | Copies the directory to `DEV`. |
| `rsync-dump` | `PROD_DB` | Copies the dump to `DEV_DB`. |
| `java-wait-<id>` | `DEV` | Waits until no `java` process of `--java-user` runs. Each process of the tool uses a new name, so that `--resume` examines the host again. |
| `db-import` | `DEV_DB` | Drops and creates the database, then imports the dump. |
| `procedures` | `DEV_DB` | Creates the 5 procedures again with the test definer. |
| `triggers` | `DEV_DB` | Imports the triggers with the test definer. |
| `settings` | `DEV_DB` | Writes the global settings (base URL, marker, banner). |

To see the files of a run:

```bash
ssh root@test-db.example.com ls -l /var/tmp/replicate_confluence/20261201-213000-3f2a
```

To see a job while it runs:

```bash
ssh -t root@test-db.example.com 'cd /var/tmp/replicate_confluence/20261201-213000-3f2a && tmux -S db-import.tmux attach'
```

To leave the session without a stop of the job, push `Ctrl+B`, then `D`.

With `--resume`, the tool shows the log of a running job from its start, with the line "Output of the job ... since its start (the job did not start again)". If the console shows "Started the job", the job did not exist before or it failed.

After a successful run, the tool stops the tmux servers of the run, deletes the run directories (also on production), and removes the lock. After a failure, it keeps them and shows where they are.

## Continue a run with `--resume`

If the tool stops (for example, the executing host restarts, or you push `Ctrl+C`), the jobs on the hosts continue. To continue the run, use the same command line and add `--resume RUN_ID`:

```bash
replicate-confluence replicate -A -K -D --execute --resume 20261201-213000-3f2a prod.example.com prod-db.example.com test.example.com test-db.example.com
```

With `--resume`, the tool does these steps:

1. It reads the journal of the run on the executing host. If the command line has a different setting (hosts, actions, database, banner and others), the tool stops and shows the differences.
2. It does all safety checks again.
3. It takes the lock again. The lock already has the run ID, so this is permitted.
4. It stops Confluence again and waits until no `java` process runs. Somebody can start Confluence between two attempts.
5. It skips the steps that the journal shows as complete.
6. For the other steps, it looks for the jobs on the hosts. If a job runs (its tmux session exists, or it holds its lock), the tool waits for it. If a job is complete, the tool uses its result. If a job failed, the tool starts it again. The files of the failed attempt get the name `<step>.failed-<time>.*`.

The tool uses the dump file of the first attempt (the default name changes at midnight).

The journal is the file `~/.local/state/replicate_confluence/<run ID>.json` (or `$XDG_STATE_HOME/replicate_confluence`, see `--journal-dir`). It has no secrets. After a successful run, the tool deletes it.

## The lock

The lock is the symbolic link `/var/tmp/replicate_confluence/lock` on each test host. It points to the run ID. A second run stops when it finds the lock of another run:

```
error: test-db.example.com has the lock of the run 20261201-213000-3f2a (/var/tmp/replicate_confluence/lock). ...
```

After a failure, the lock stays. Then you have two possibilities:

- Continue the run with `--resume RUN_ID`.
- Start a new run. First, make sure that no job of the old run runs:

  ```bash
  ssh root@test-db.example.com 'ls /var/tmp/replicate_confluence/*/*.tmux'
  ```

  Then remove the stale lock on each test host:

  ```bash
  ssh root@test.example.com rm /var/tmp/replicate_confluence/lock
  ```

  ```bash
  ssh root@test-db.example.com rm /var/tmp/replicate_confluence/lock
  ```

  You can also delete the old run directory, if you do not need its logs:

  ```bash
  ssh root@test-db.example.com rm -rf /var/tmp/replicate_confluence/20261201-213000-3f2a
  ```

## Troubleshooting

| Message | Cause | Action |
| --- | --- | --- |
| `connection error for more than 1800 s` | The network was not available for longer than `--retry-limit`. A server can also block the executing host for some time (for example, fail2ban). | Make sure that the network is available. Then continue with `--resume RUN_ID`. |
| `the SSH agent has no keys (is it locked?)` | The SSH agent is locked. The tool waits and does not connect. | Unlock the agent (for example, `ssh-add -X`). The tool continues. |
| `the SSH authentication for ... failed ... does not try again` | The server refused the key. | Make sure that `ssh <user>@<host> true` works. Then continue with `--resume RUN_ID`. |
| `has the lock of the run ...` | Another run is active, or it stopped. | Continue that run with `--resume`, or remove the stale lock (see above). |
| `the job <step> on <host> failed with exit code N. Log: ...` | The job script failed. | Read the log. Correct the cause. Then continue with `--resume RUN_ID`. |
| `the job <step> on <host> stopped without a result` | The test host restarted while the job ran. | Continue with `--resume RUN_ID`. The tool starts the job again. |
| `does not have these tools: ...` | A tool is missing on a test host. | Install the tool. |
| `does not have /etc/confluence-replication-target` | The marker file is missing on a test host, or the arguments are in the wrong order. | Make sure that the arguments are correct. Then create the file on the test host. |
| `--resume ... needs the same command line` | An option is different from the first attempt. | Use the command line of the first attempt. |
| `no journal for the run ...` | The run completed, or the journal is on a different computer. | Start a new run. |
| `Java is still running` (in the log of `java-wait-*`) | Confluence did not stop in `--stop-timeout` seconds. | Stop Confluence. Then continue with `--resume RUN_ID`. |
| `the result is not known` (post-start license) | A network error occurred during the license request. | Look at the app in the Universal Plugin Manager. Type `retry` only if the license is not installed. |
