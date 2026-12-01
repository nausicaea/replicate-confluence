"""Compare the Atlassian KB method (solution 3, MySQL 8.x) with the script, on a local MySQL server."""

from __future__ import annotations

import pathlib
import subprocess

import pytest
from conftest import local_runner

from replicate_confluence.checks import check_definer_account
from replicate_confluence.constants import DENORMALISED_PROCEDURES as PROCS
from replicate_confluence.database import fix_procedures, fix_triggers
from replicate_confluence.remote import MySQL, Remote

OLD, NEW = "`confluence`@`10.0.0.1`", "`confluence`@`10.0.0.3`"


def sh(cmd: str, input: str | None = None) -> str:
    """Run a bash command and return its output."""
    return subprocess.run(["bash", "-c", cmd], input=input, text=True, check=True, capture_output=True).stdout


def mysql(sql: str, db: str = "") -> str:
    """Run the SQL with the local mysql client."""
    return sh(f"mysql -N -B {db}", input=sql)


def setup(db: str) -> None:
    """Make the same start state as after the import of a production dump."""
    procs = "".join(
        f"CREATE DEFINER={OLD} PROCEDURE `{p}`(OUT isServiceDisabled tinyint(1))\n"
        "BEGIN\n    SET isServiceDisabled = FALSE;\nEND;;\n"
        for p in PROCS
    )
    mysql(f"""
DROP DATABASE IF EXISTS {db}; CREATE DATABASE {db} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin; USE {db};
CREATE TABLE CONTENT (ID BIGINT PRIMARY KEY, TITLE VARCHAR(255), N INT);
CREATE TABLE CONTENT_LOG (ID BIGINT, ACTION VARCHAR(10));
DELIMITER ;;
CREATE DEFINER={OLD} TRIGGER content_bi BEFORE INSERT ON CONTENT FOR EACH ROW SET NEW.N = 1;;
CREATE DEFINER={OLD} TRIGGER content_ai AFTER INSERT ON CONTENT FOR EACH ROW
BEGIN
    INSERT INTO CONTENT_LOG VALUES (NEW.ID, 'insert');
    IF NEW.TITLE LIKE '%;%' THEN INSERT INTO CONTENT_LOG VALUES (NEW.ID, 'semi'); END IF;
END;;
CREATE DEFINER={OLD} TRIGGER content_bd BEFORE DELETE ON CONTENT FOR EACH ROW
    INSERT INTO CONTENT_LOG VALUES (OLD.ID, 'delete');;
{procs}
DELIMITER ;
""")


def state(db: str) -> tuple[str, str, str]:
    """Return the routines, parameters and triggers, without the database name and time stamps."""
    routines = mysql(f"""SELECT ROUTINE_NAME, ROUTINE_TYPE, DEFINER, SECURITY_TYPE, SQL_DATA_ACCESS, IS_DETERMINISTIC,
        SQL_MODE, CHARACTER_SET_CLIENT, COLLATION_CONNECTION, DATABASE_COLLATION, ROUTINE_DEFINITION, ROUTINE_COMMENT
        FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA='{db}' ORDER BY ROUTINE_NAME""")
    params = mysql(f"""SELECT SPECIFIC_NAME, ORDINAL_POSITION, PARAMETER_MODE, PARAMETER_NAME, DTD_IDENTIFIER
        FROM information_schema.PARAMETERS WHERE SPECIFIC_SCHEMA='{db}' ORDER BY SPECIFIC_NAME, ORDINAL_POSITION""")
    triggers = mysql(f"""SELECT TRIGGER_NAME, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_ORDER, ACTION_TIMING,
        ACTION_STATEMENT, SQL_MODE, DEFINER, CHARACTER_SET_CLIENT, COLLATION_CONNECTION, DATABASE_COLLATION
        FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='{db}' ORDER BY TRIGGER_NAME""")
    return routines, params, triggers


@pytest.fixture
def accounts(mysql_server: None) -> None:
    """Create the production and the test definer accounts."""
    for user in ("'confluence'@'10.0.0.1'", "'confluence'@'10.0.0.3'"):
        mysql(f"DROP USER IF EXISTS {user}; CREATE USER {user};")
    mysql("GRANT ALL ON *.* TO 'confluence'@'10.0.0.1'; GRANT ALL ON *.* TO 'confluence'@'10.0.0.3';")


def test_kb_method_and_script_are_equal(accounts: None, tmp_path: pathlib.Path) -> None:
    """The script gives the same routines, parameters and triggers as the KB article."""
    # Method A: the KB article, as an administrator does it by hand.
    setup("conf_kb")
    kb_sql = "-- 1. Drop the existing Stored Procedures\n" + "".join(f"DROP PROCEDURE IF EXISTS {p};\n" for p in PROCS)
    kb_sql += (
        "\nDELIMITER //\n\n"
        + "".join(
            f"CREATE DEFINER = confluence@`10.0.0.3` PROCEDURE `{p}`(OUT isServiceDisabled TINYINT(1))\n"
            "BEGIN\n    SET isServiceDisabled = TRUE;\nEND//\n\n"
            for p in PROCS
        )
        + "DELIMITER ;\n"
    )
    sh("mysql -u root conf_kb", input=kb_sql)
    triggers_sql = tmp_path / "triggers.sql"
    sh(
        "mysqldump -u root --triggers --add-drop-trigger --no-create-info --no-data --no-create-db --skip-opt "
        f"conf_kb > {triggers_sql}"
    )
    text = triggers_sql.read_text()
    assert text.count(OLD) == 3, text.count(OLD)
    triggers_sql.write_text(text.replace(OLD, NEW))  # "edit triggers.sql in a text editor"
    sh(f"mysql -u root conf_kb < {triggers_sql}")

    # Method B: the script.
    setup("conf_sc")
    m = MySQL(Remote("local", "root", local_runner(subprocess.DEVNULL)), "root", "conf_sc")
    fix_procedures(m, NEW)
    fix_triggers(m, NEW, dry_run=False)

    for name, a, b in zip(("routines", "parameters", "triggers"), state("conf_kb"), state("conf_sc"), strict=True):
        assert a == b, name
    sc = state("conf_sc")
    definers = {line.split("\t")[2] for line in sc[0].splitlines()} | {
        line.split("\t")[7] for line in sc[2].splitlines()
    }
    assert definers == {"confluence@10.0.0.3"}

    # Behaviour: the triggers and the procedures run with the new definer.
    for db in ("conf_kb", "conf_sc"):
        mysql("INSERT INTO CONTENT VALUES (1, 'a;b', 0); DELETE FROM CONTENT;", db)
        assert mysql("SELECT ACTION FROM CONTENT_LOG ORDER BY ACTION", db).split() == ["delete", "insert", "semi"]
        assert mysql("CALL content_procedure_for_denormalised_permissions(@x); SELECT @x;", db).split() == ["1"]


def test_special_cases(accounts: None, capsys: pytest.CaptureFixture[str]) -> None:
    """Several production definers, definer text in a trigger body, a second run, and the account checks."""
    for user in ("'confluence'@'%'", "'confluence'@'wiki.example.com'"):
        mysql(f"DROP USER IF EXISTS {user}; CREATE USER {user}; GRANT ALL ON *.* TO {user};")
    mysql("""DROP DATABASE IF EXISTS conf_mix; CREATE DATABASE conf_mix CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
USE conf_mix;
CREATE TABLE T (ID INT, S VARCHAR(100));
CREATE DEFINER=`confluence`@`%` TRIGGER t1 BEFORE INSERT ON T FOR EACH ROW SET NEW.S = CONCAT(NEW.S, '|t1');
CREATE DEFINER=`confluence`@`wiki.example.com` TRIGGER t2 BEFORE UPDATE ON T FOR EACH ROW
    SET NEW.S = '`confluence`@`wiki.example.com`';
CREATE DEFINER=`confluence`@`10.0.0.3` TRIGGER t3 BEFORE DELETE ON T FOR EACH ROW SET @d = 1;
""")
    m = MySQL(Remote("local", "root", local_runner(subprocess.DEVNULL)), "root", "conf_mix")
    fix_triggers(m, NEW, dry_run=False)
    rows = mysql(
        "SELECT TRIGGER_NAME, DEFINER, ACTION_STATEMENT FROM information_schema.TRIGGERS "
        "WHERE TRIGGER_SCHEMA='conf_mix' ORDER BY TRIGGER_NAME"
    ).splitlines()
    assert all(row.split("\t")[1] == "confluence@10.0.0.3" for row in rows), rows
    assert "`confluence`@`wiki.example.com`" in rows[1], "text in the trigger body must not change"

    capsys.readouterr()
    fix_triggers(m, NEW, dry_run=False)  # a second run changes nothing
    assert "All triggers already use the definer" in capsys.readouterr().out

    check_definer_account(m, "confluence", "10.0.0.3", dry_run=False)
    with pytest.raises(SystemExit, match="does not exist"):
        check_definer_account(m, "confluence", "10.0.0.99", dry_run=False)
    mysql("DROP USER IF EXISTS 'confluence'@'10.0.0.50'; CREATE USER 'confluence'@'10.0.0.50';")
    check_definer_account(m, "confluence", "10.0.0.50", dry_run=False)  # exists, no grant: warning only
    assert "has no grant" in capsys.readouterr().err
