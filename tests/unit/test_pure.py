"""Unit tests for pure functions (no network, no subprocess)."""

from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys

import pytest

from replicate_confluence import cli
from replicate_confluence.constants import DEFAULT_BANNER, TEST_INSTANCE_MARKER
from replicate_confluence.database import dump_path_for, procedures_sql, rewrite_definers
from replicate_confluence.notify import ntfy_header
from replicate_confluence.settings import derive_base_url, edit_global_settings, split_type_line, sql_utf8_literal

VALUE = (
    "#java.lang.String\n"
    '["com.atlassian.confluence.setup.settings.Settings",{"baseUrl":"https://wiki.example.com:8443/c",'
    '"customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",'
    '{"beforeHeadEnd":"x","afterBodyStart":"old","beforeBodyEnd":"y"}],"other":1}]'
)


def test_edit_changes_only_two_fields() -> None:
    """The settings edit changes only baseUrl and afterBodyStart, and a second edit changes nothing (rule 8)."""
    new, changes = edit_global_settings(VALUE, None, "dev.example.com", DEFAULT_BANNER)
    assert len(changes) == 2
    type_line, body = split_type_line(new)
    assert type_line == "#java.lang.String\n"
    data = json.loads(body)[1]
    assert data["baseUrl"] == "https://dev.example.com:8443/c" and data["other"] == 1
    html = data["customHtmlSettings"][1]
    assert html == {
        "beforeHeadEnd": "x",
        "afterBodyStart": TEST_INSTANCE_MARKER + "\r\n" + DEFAULT_BANNER + "old",
        "beforeBodyEnd": "y",
    }
    again, changes2 = edit_global_settings(new, None, "dev.example.com", DEFAULT_BANNER)
    assert changes2 == [] and again == new


def test_edit_with_explicit_url_and_no_banner() -> None:
    """--base-url and --no-banner."""
    new, _ = edit_global_settings(VALUE, "https://t.example.com", "dev", None)
    data = json.loads(split_type_line(new)[1])[1]
    assert data["baseUrl"] == "https://t.example.com"
    assert data["customHtmlSettings"][1]["afterBodyStart"] == TEST_INSTANCE_MARKER + "\r\nold"


@pytest.mark.parametrize(
    "bad",
    [
        '#java.lang.String\n{"baseUrl":"x"}',
        "not json",
        '["com.atlassian.confluence.setup.settings.Settings",{"customHtmlSettings":null}]',
        '["com.atlassian.confluence.setup.settings.Settings",{"baseUrl":"u","customHtmlSettings":["Other",{}]}]',
    ],
)
def test_edit_refuses_unexpected_forms(bad: str) -> None:
    """A value with a different form stops the script with no change (rule 8)."""
    with pytest.raises(SystemExit, match=r"Nothing was changed|not JSON|no baseUrl"):
        edit_global_settings(bad, None, "dev", DEFAULT_BANNER)


def test_rewrite_definers() -> None:
    """Only DEFINER clauses change, and the counter shows each old definer."""
    sql = "/*!50017 DEFINER=`a`@`h1`*/ x /*!50017 DEFINER=`new`@`h`*/ SET s='`a`@`h1`'; DEFINER = `b`@`%`"
    new, counts = rewrite_definers(sql, "`new`@`h`")
    assert new == "/*!50017 DEFINER=`new`@`h`*/ x /*!50017 DEFINER=`new`@`h`*/ SET s='`a`@`h1`'; DEFINER = `new`@`h`"
    assert counts == {"`a`@`h1`": 1, "`b`@`%`": 1}


def test_procedures_sql() -> None:
    """Five drops and five creates with the definer."""
    text = procedures_sql("`u`@`h`")
    assert text.count("DROP PROCEDURE IF EXISTS") == 5 and text.count("CREATE DEFINER = `u`@`h` PROCEDURE") == 5


def test_misc_helpers() -> None:
    """Weekday dump name, base URL, SQL literal, ntfy header."""
    assert str(dump_path_for(datetime.date(2026, 12, 1))) == "/var/lib/mysql/backup/confluence.Tue.sql.gz"
    assert derive_base_url("https://wiki.example.com/c/", "dev.x") == "https://dev.x/c"
    assert sql_utf8_literal("ä") == "CONVERT(X'c3a4' USING utf8mb4)"
    assert ntfy_header("abc") == "abc" and ntfy_header("ä").startswith("=?UTF-8?B?")


@pytest.mark.parametrize(
    ("func", "good", "bad"),
    [
        (cli.hostname, "dev.example.com", "root@dev"),
        (cli.identifier, "confluence_1", "conf;drop"),
        (cli.definer_host, "10.0.0.%", "x'y"),
        (cli.base_url, "https://x/", "ftp://x"),
        (cli.ntfy_topic, "a-b_c", "a/b"),
        (cli.hex_colour, "#ff3300", "red"),
    ],
)
def test_argument_types(func: object, good: str, bad: str) -> None:
    """Each argparse type accepts a good value and refuses a bad value."""
    assert callable(func)
    func(good)
    with pytest.raises(argparse.ArgumentTypeError):
        func(bad)


def test_describe_error_and_duration() -> None:
    """Short error texts and h:mm:ss."""
    assert "exit code 2" in cli.describe_error(subprocess.CalledProcessError(2, ["ssh", "x"]))
    assert cli.describe_error(KeyboardInterrupt()) == "Stopped by the operator."
    assert cli.format_duration(3725) == "1:02:05"


@pytest.mark.parametrize("command", [[], ["replicate"], ["post-start"]])
def test_help(command: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """--help works for each command and shows the default values."""
    with pytest.raises(SystemExit) as info:
        cli.main([*command, "--help"])
    assert info.value.code == 0
    out = capsys.readouterr().out
    assert "usage:" in out and ("default:" in out or not command)


def test_module_entry_point() -> None:
    """python -m replicate_confluence works."""
    res = subprocess.run([sys.executable, "-m", "replicate_confluence", "--help"], capture_output=True, text=True)
    assert res.returncode == 0 and "replicate" in res.stdout
