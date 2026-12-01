"""Run replicate --execute with a fake ssh, and audit each command per host."""
import json, os, shlex, sys, tempfile
sys.path.insert(0, "/home/claude")
import replicate_confluence as r

PROD, PROD_DB, DEV, DEV_DB = "10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"
os.environ["FAKE_TEST_HOSTS"] = f"{DEV},{DEV_DB}"
os.environ["PATH"] = "/home/claude/tests/fakebin:" + os.environ["PATH"]
settings = '#java.lang.String\n["com.atlassian.confluence.setup.settings.Settings",{"baseUrl":"https://wiki.example.com","customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",{"beforeHeadEnd":"","afterBodyStart":"","beforeBodyEnd":""}]}]'
os.environ["FAKE_SETTINGS_HEX"] = settings.encode().hex().upper()

def run(argv, same=False):
    log = tempfile.mktemp()
    os.environ["FAKE_SSH_LOG"] = log
    os.environ["FAKE_SAME_HOST"] = "1" if same else "0"
    try:
        r.main(argv)
        error = None
    except SystemExit as exc:
        error = str(exc.code)
    entries = [json.loads(line) for line in open(log)] if os.path.exists(log) else []
    return entries, error

argv = ["replicate", "-A", "-K", "-D", "--delete-dump", "--execute", "--yes", PROD, PROD_DB, DEV, DEV_DB]
entries, error = run(argv)
assert error is None, error

print("=== Commands per host (full replicate run) ===")
for e in entries:
    host = e["target"].split("@")[1]
    role = {PROD: "PROD", PROD_DB: "PROD_DB", DEV: "DEV", DEV_DB: "DEV_DB"}[host]
    first_sql = e["stdin"].strip().splitlines()[0][:70] if e["stdin"].strip() else ""
    print(f"{role:8} {e['command'][:150]}" + (f"\n{'':8}  stdin: {first_sql} ..." if first_sql else ""))

# Audit: every command on a production host must be one of the allowed read-only forms.
prod_opts = shlex.join(["ssh", *r.PROD_SSH_OPTIONS])
for e in entries:
    host = e["target"].split("@")[1]
    if host not in (PROD, PROD_DB):
        continue
    assert e["stdin"] == "", ("no input to production", e)
    words = shlex.split(e["command"])
    if words[0] == "rsync":
        assert host == PROD
        src, dst = words[-2], words[-1]
        assert src in (f"{r.CONFLUENCE_HOME}/attachments/", f"{r.CONFLUENCE_HOME}/keys/"), src
        assert dst == f"root@{DEV}:{src}", dst          # destination is the test host
        assert f"--rsh={prod_opts}" in words, words
        assert not any(w.startswith(("--remove-source", "--delete-before-transfer")) for w in words)
    elif words[0] == "scp":
        assert host == PROD_DB
        assert words[1:-2] == r.PROD_SSH_OPTIONS and words[-1] == f"root@{DEV_DB}:{r.REPLICA_DUMP}", words
        assert words[-2].startswith(str(r.BACKUP_DIR)), words
    elif words[:5] == ["bash", "-o", "errexit", "-o", "pipefail"]:
        script = words[-1]
        ok_identity = script.startswith(r.IDENTITY_COMMAND) and (f"root@{DEV}" in script or f"root@{DEV_DB}" in script)
        ok_test = script.startswith("test -s ") and " && ls -l " in script
        ok_role = script == f"if [ -e {r.TARGET_MARKER_FILE} ]; then echo present; else echo absent; fi"
        assert ok_identity or ok_test or ok_role, script
    else:
        raise AssertionError(f"unexpected command on production: {e}")

prod_cmds = [e for e in entries if e["target"].split("@")[1] in (PROD, PROD_DB)]
print(f"\nAUDIT PASSED: {len(prod_cmds)} commands on production, all read-only "
      f"(identity checks, test/ls, rsync and scp with the test host as destination).")

# Order: the identity checks run before the first change on a test host.
first_change = next(i for i, e in enumerate(entries) if "systemctl stop" in e["command"])
def is_check(e):
    """Return True for a read-only check (marker file, identity, definer account)."""
    return ("machine-id" in e["command"] or "replication-target" in e["command"]
            or e["stdin"].lstrip().startswith(("SELECT Host FROM mysql.user", "SHOW GRANTS")))
checks = [i for i, e in enumerate(entries) if is_check(e)]
assert len(checks) == 8 and max(checks) < first_change, checks

# Swapped or same host: the identity check stops the script before any change.
entries, error = run(argv, same=True)
assert error and "same host" in error, error
assert all(is_check(e) for e in entries), [e["command"] for e in entries]
print("SAME-HOST TEST PASSED:", error)

# Invalid host names are refused before anything runs.
for bad in ("dev:/etc", "root@dev", "dev/x", "-oProxyCommand=x"):
    entries, error = run(["replicate", "-A", "--execute", "--yes", PROD, PROD_DB, bad, DEV_DB])
    assert error and not entries, (bad, error)
print("HOST NAME TEST PASSED")

# Cross check: test DB host = production Confluence host.
entries, error = run(["replicate", "-D", "--execute", "--yes", PROD, PROD_DB, DEV, PROD])
assert error and "is the production host" in error and not entries, error
print("CROSS-HOST TEST PASSED:", error)

# Fully swapped arguments: the "test" hosts are production. Stop before any change.
entries, error = run(["replicate", "-A", "-K", "-D", "--execute", "--yes", DEV, DEV_DB, PROD, PROD_DB])
assert error and "Are the arguments in the correct order" in error, error
assert all(is_check(e) for e in entries), [e["command"] for e in entries]
print("SWAPPED-ARGUMENTS TEST PASSED:", error[:90])

# Only the application hosts swapped: also stopped.
entries, error = run(["replicate", "-A", "--execute", "--yes", DEV, PROD_DB, PROD, DEV_DB])
assert error and "replication-target" not in "".join(e["command"] for e in entries if "systemctl" in e["command"] or "rsync" in e["command"]), error
assert not any("systemctl" in e["command"] or e["command"].startswith("rsync") for e in entries)
print("PARTIAL-SWAP TEST PASSED:", error[:90])

# A test host without the marker file: stop, with a hint.
os.environ["FAKE_TEST_HOSTS"] = DEV_DB
entries, error = run(argv)
assert error and "touch /etc/confluence-replication-target" in error, error
print("MISSING-MARKER TEST PASSED")
