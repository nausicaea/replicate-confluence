"""Run the database steps against a local MySQL server (rule 8)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from conftest import local_runner

from replicate_confluence.checks import check_definer_account
from replicate_confluence.constants import DEFAULT_BANNER, TEST_INSTANCE_MARKER
from replicate_confluence.database import fix_procedures, fix_triggers, report_foreign_definers
from replicate_confluence.remote import MySQL, Remote
from replicate_confluence.settings import sql_utf8_literal, update_global_settings

DEV_DEFINER = "`confluence`@`10.0.0.3`"


def sql(query: str) -> str:
    """Run the SQL with the local mysql client and return the output."""
    return subprocess.run(["mysql", "-N", "-B", "-e", query], text=True, check=True, capture_output=True).stdout


def settings_fixture() -> tuple[dict[str, Any], dict[str, Any], str]:
    """Return the custom HTML, the settings object and the stored value (real value form)."""
    custom = {
        "beforeHeadEnd": '<script>\r\njQuery(".external-link").attr("target", "_blank");\r\n</script>',
        "afterBodyStart": '<!-- Message Banner -->\r\n<!--\r\n<div id="banner">Wartungsarbeiten, nicht verfügbar.</div>\r\n-->',
        "beforeBodyEnd": "<!-- Added MP 2018-07-04 -->",
    }
    inner = {
        "doNotSave": False,
        "allowCamelCase": False,
        "referrerSettings": None,
        "captchaSettings": [
            "com.atlassian.confluence.setup.settings.beans.CaptchaSettings",
            {"enableCaptcha": False, "captchaGroups": ["java.util.ArrayList", []], "exclude": "registered"},
        ],
        "customHtmlSettings": ["com.atlassian.confluence.setup.settings.CustomHtmlSettings", custom],
        "baseUrl": "https://wiki.example.com:8443/confluence",
        "attachmentMaxSize": 104857600,
    }
    raw_json = json.dumps(
        ["com.atlassian.confluence.setup.settings.Settings", inner], ensure_ascii=False, separators=(",", ":")
    )
    return custom, inner, "#java.lang.String\n" + raw_json


@pytest.fixture
def database(mysql_server: None) -> str:
    """Create the test database with a production definer, a trigger, a procedure and the settings."""
    _, _, raw_value = settings_fixture()
    sql("""
DROP DATABASE IF EXISTS confluence; CREATE DATABASE confluence CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
DROP USER IF EXISTS 'confluence'@'10.0.0.1'; DROP USER IF EXISTS 'confluence'@'10.0.0.3';
CREATE USER 'confluence'@'10.0.0.1'; CREATE USER 'confluence'@'10.0.0.3';
GRANT ALL ON confluence.* TO 'confluence'@'10.0.0.1'; GRANT ALL ON confluence.* TO 'confluence'@'10.0.0.3';
USE confluence;
CREATE TABLE CONTENT (ID BIGINT PRIMARY KEY, N INT);
CREATE TABLE PLUGIN_SETTING (ID BIGINT AUTO_INCREMENT PRIMARY KEY, namespace VARCHAR(255),
    setting_key VARCHAR(255), setting_value LONGTEXT);
CREATE DEFINER=`confluence`@`10.0.0.1` TRIGGER content_bi BEFORE INSERT ON CONTENT FOR EACH ROW SET NEW.N = 1;
CREATE DEFINER=`confluence`@`10.0.0.1` PROCEDURE content_procedure_for_denormalised_permissions(
    OUT isServiceDisabled TINYINT(1)) SET isServiceDisabled = FALSE;
""")
    sql(
        "INSERT INTO confluence.PLUGIN_SETTING (namespace, setting_key, setting_value) VALUES "
        f"('_GLOBAL','atlassian.confluence.settings', {sql_utf8_literal(raw_value)}), "
        "('_GLOBAL','other','{\"baseUrl\":\"keep\"}')"
    )
    return "confluence"


def test_database_steps(database: str) -> None:
    """Procedures, triggers, settings (two runs) and the definer report on a real database."""
    custom, inner, _ = settings_fixture()
    m = MySQL(Remote("local", "root", local_runner()), "root", database)
    fix_procedures(m, DEV_DEFINER)
    check_definer_account(m, "confluence", "10.0.0.3", dry_run=False)
    fix_triggers(m, DEV_DEFINER, dry_run=False)
    update_global_settings(m, None, "wiki-test.example.com", DEFAULT_BANNER, dry_run=False)
    stored_first = sql(
        "SELECT setting_value FROM confluence.PLUGIN_SETTING WHERE setting_key='atlassian.confluence.settings'"
    )
    update_global_settings(m, None, "wiki-test.example.com", DEFAULT_BANNER, dry_run=False)  # second run: no change
    report_foreign_definers(m, DEV_DEFINER, dry_run=False)

    hex_value = sql(
        "SELECT HEX(setting_value) FROM confluence.PLUGIN_SETTING WHERE setting_key='atlassian.confluence.settings'"
    )
    stored = bytes.fromhex(hex_value.strip()).decode()
    assert stored_first == sql(
        "SELECT setting_value FROM confluence.PLUGIN_SETTING WHERE setting_key='atlassian.confluence.settings'"
    )
    assert stored.startswith("#java.lang.String\n["), stored[:40]
    new = json.loads(stored.split("\n", 1)[1])
    assert new[0] == "com.atlassian.confluence.setup.settings.Settings"
    assert new[1]["baseUrl"] == "https://wiki-test.example.com:8443/confluence", new[1]["baseUrl"]
    new_custom = new[1]["customHtmlSettings"][1]
    assert new_custom["afterBodyStart"] == TEST_INSTANCE_MARKER + "\r\n" + DEFAULT_BANNER + custom["afterBodyStart"]
    assert new_custom["beforeHeadEnd"] == custom["beforeHeadEnd"]
    assert new_custom["beforeBodyEnd"] == custom["beforeBodyEnd"]
    # Everything except the two changed fields is the same as before.
    inner["baseUrl"] = new[1]["baseUrl"]
    custom["afterBodyStart"] = new_custom["afterBodyStart"]
    assert new == ["com.atlassian.confluence.setup.settings.Settings", inner]
    assert "keep" in sql("SELECT setting_value FROM confluence.PLUGIN_SETTING WHERE setting_key='other'")
    sql("INSERT INTO confluence.CONTENT VALUES (1, 0)")  # the trigger must run with the new definer
    assert sql("SELECT N FROM confluence.CONTENT").strip() == "1"
    definers = sql("SELECT DEFINER FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='confluence'").split()
    assert definers == ["confluence@10.0.0.3"]
