"""The database steps as tmux jobs against a local MySQL server (real job scripts)."""

from __future__ import annotations

import gzip
import os
import pathlib
import shutil
import subprocess
import tempfile
from collections.abc import Iterator

import pytest
from conftest import local_runner
from test_db import DEV_DEFINER, settings_fixture, sql

from replicate_confluence.constants import DEFAULT_BANNER, TEST_INSTANCE_MARKER
from replicate_confluence.database import fix_procedures, fix_triggers, recreate_and_import_db
from replicate_confluence.jobs import JobHost
from replicate_confluence.remote import MySQL, Remote
from replicate_confluence.settings import sql_utf8_literal, update_global_settings


@pytest.fixture
def tmux_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Use a private tmux server."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    tmux_dir = tempfile.mkdtemp(prefix="rc-tmux-")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_dir)
    monkeypatch.delenv("TMUX", raising=False)
    yield
    subprocess.run(["tmux", "-L", "replicate_confluence", "kill-server"], capture_output=True, env=dict(os.environ))
    shutil.rmtree(tmux_dir, ignore_errors=True)


def test_import_and_fix_as_jobs(mysql_server: None, tmux_env: None, tmp_path: pathlib.Path) -> None:
    """Import a gzip dump two times, then fix procedures, triggers and settings, all as jobs."""
    _, _, raw_value = settings_fixture()
    sql(
        "DROP USER IF EXISTS 'confluence'@'10.0.0.1'; DROP USER IF EXISTS 'confluence'@'10.0.0.3'; "
        "CREATE USER 'confluence'@'10.0.0.1'; CREATE USER 'confluence'@'10.0.0.3'; "
        "GRANT ALL ON *.* TO 'confluence'@'10.0.0.1'; GRANT ALL ON *.* TO 'confluence'@'10.0.0.3';"
    )
    dump = (
        "CREATE TABLE CONTENT (ID BIGINT PRIMARY KEY, N INT);\n"
        "CREATE TABLE PLUGIN_SETTING (ID BIGINT AUTO_INCREMENT PRIMARY KEY, namespace VARCHAR(255), "
        "setting_key VARCHAR(255), setting_value LONGTEXT);\n"
        "INSERT INTO CONTENT VALUES (1, 0);\n"
        "INSERT INTO PLUGIN_SETTING (namespace, setting_key, setting_value) VALUES "
        f"('_GLOBAL', 'atlassian.confluence.settings', {sql_utf8_literal(raw_value)});\n"
        "DELIMITER ;;\n"
        "/*!50003 CREATE*/ /*!50017 DEFINER=`confluence`@`10.0.0.1`*/ /*!50003 TRIGGER content_bi BEFORE INSERT "
        "ON CONTENT FOR EACH ROW SET NEW.N = 1 */;;\n"
        "DELIMITER ;\n"
    )
    dump_path = tmp_path / "dump.sql.gz"
    dump_path.write_bytes(gzip.compress(dump.encode()))

    jobs = JobHost(
        Remote("local", "root", local_runner()),
        pathlib.PurePosixPath(str(tmp_path / "remote")),
        "run-db",
        poll_interval=0.2,
    )
    jobs.acquire_lock()
    m = MySQL(jobs.remote, "root", "conf_jobs", jobs=jobs)
    recreate_and_import_db(m, pathlib.PurePosixPath(str(dump_path)))
    assert sql("SELECT COUNT(*) FROM conf_jobs.CONTENT").strip() == "1"

    # A second run of the same job (same run ID) does not import again.
    sql("INSERT INTO conf_jobs.CONTENT VALUES (2, 0)")
    recreate_and_import_db(m, pathlib.PurePosixPath(str(dump_path)))
    assert sql("SELECT COUNT(*) FROM conf_jobs.CONTENT").strip() == "2"

    fix_procedures(m, DEV_DEFINER)
    fix_triggers(m, DEV_DEFINER, dry_run=False)
    update_global_settings(m, None, "wiki-test.example.com", DEFAULT_BANNER, dry_run=False)
    # Repeated calls find the complete jobs and do not read or change the database again.
    fix_triggers(m, DEV_DEFINER, dry_run=False)
    update_global_settings(m, None, "wiki-test.example.com", DEFAULT_BANNER, dry_run=False)

    definers = sql(
        "SELECT DEFINER FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='conf_jobs' "
        "UNION ALL SELECT DEFINER FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA='conf_jobs'"
    ).split()
    assert set(definers) == {"confluence@10.0.0.3"} and len(definers) == 6
    value = sql("SELECT setting_value FROM conf_jobs.PLUGIN_SETTING")
    assert TEST_INSTANCE_MARKER in value and "wiki-test.example.com" in value
    run_dir = tmp_path / "remote" / "run-db"
    assert sorted(p.name for p in run_dir.glob("*.status")) == [
        "db-import.status",
        "procedures.status",
        "settings.status",
        "triggers.status",
    ]
    jobs.cleanup()
    assert not run_dir.exists()
