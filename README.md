# replicate-confluence

`replicate-confluence` copies a Confluence Data Center 10.2 instance (MySQL 8.4) from production to a test instance. The executing host (for example, the laptop of the operator) controls all hosts through SSH.

The tool has two commands:

- `replicate` copies the attachments, the encryption keys and the database from production to the test hosts. It stops Confluence on the test host. It does not start Confluence again.
- `post-start` configures the test instance after you start Confluence: the top bar colour, the development licenses of the Marketplace apps, and a new content index.

The default is a dry run. A dry run shows the commands, but it does not change a host. To run the commands, use `--execute`.

## Installation

The tool needs Python 3.12 or later. It uses only the Python standard library.

```bash
pip install .
```

This gives the command `replicate-confluence`. The command `python -m replicate_confluence` does the same.

Before the first run, prepare the hosts. See [Preparation of the hosts](docs/safety.md#preparation-of-the-hosts).

## Quick start

1. Do a dry run. Examine the commands that the tool shows:

   ```bash
   replicate-confluence replicate -A -K -D prod.example.com prod-db.example.com test.example.com test-db.example.com
   ```

2. Run the replication:

   ```bash
   replicate-confluence replicate -A -K -D --execute prod.example.com prod-db.example.com test.example.com test-db.example.com
   ```

   The tool shows the run ID at the start, for example `Run ID: 20261201-213000-3f2a`. Keep it.

3. Start Confluence on the test host.

4. Configure the test instance:

   ```bash
   CONFLUENCE_TOKEN=... replicate-confluence post-start --execute https://test.example.com
   ```

If the executing host loses the network or goes into sleep mode, the tool waits and continues. If the executing host restarts, run the same command again and add `--resume RUN_ID`. See [Operations](docs/operations.md).

## Safety summary

- On the production hosts, the tool reads the data only. No SQL and no standard input go to production. The rsync jobs use a temporary run directory on production (job script, log, status, tmux socket). The tool deletes it after a successful run.
- Each test host must have the file `/etc/confluence-replication-target`. No production host may have it. This finds swapped arguments.
- The tool does all safety checks before the first change.
- `post-start` changes only an instance that shows the test instance marker on its login page.
- The tool never keeps a license (not on disk, not in a log, not in a notification).
- A failed notification never stops the tool.

See [Safety](docs/safety.md) for the full list of rules and the commands on each host.

## Documentation

- [Usage](docs/usage.md): the two commands, all options, and examples.
- [Safety](docs/safety.md): the rules, the preparation of the hosts, and the commands on each host.
- [Operations](docs/operations.md): run ID, jobs, logs, `--resume`, the lock, and troubleshooting.
- [Development](docs/development.md): tests, type checks, lint, and release.
- [Changelog](CHANGELOG.md)
