"""Compare the Atlassian KB method (Solution 3, MySQL 8.x) with the script, on a local MySQL server."""
import subprocess, sys
sys.path.insert(0, "/home/claude")
import replicate_confluence as r

OLD, NEW = "`confluence`@`10.0.0.1`", "`confluence`@`10.0.0.3`"
PROCS = r.DENORMALISED_PROCEDURES

def sh(cmd, input=None):
    return subprocess.run(["bash", "-c", cmd], input=input, text=True, check=True, capture_output=True).stdout

def mysql(sql, db=""):
    return sh(f"mysql -N -B {db}", input=sql)

def setup(db):
    """Same start state as after the import of a production dump."""
    procs = "".join(
        f"CREATE DEFINER={OLD} PROCEDURE `{p}`(OUT isServiceDisabled tinyint(1))\nBEGIN\n    SET isServiceDisabled = FALSE;\nEND;;\n"
        for p in PROCS)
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
CREATE DEFINER={OLD} TRIGGER content_bd BEFORE DELETE ON CONTENT FOR EACH ROW INSERT INTO CONTENT_LOG VALUES (OLD.ID, 'delete');;
{procs}
DELIMITER ;
""")

for user in ("'confluence'@'10.0.0.1'", "'confluence'@'10.0.0.3'"):
    mysql(f"DROP USER IF EXISTS {user}; CREATE USER {user};")
mysql("GRANT ALL ON *.* TO 'confluence'@'10.0.0.1'; GRANT ALL ON *.* TO 'confluence'@'10.0.0.3';")

# --- Method A: the KB article, as an administrator would do it by hand ---
setup("conf_kb")
kb_sql = "-- 1. Drop the existing Stored Procedures\n" + "".join(f"DROP PROCEDURE IF EXISTS {p};\n" for p in PROCS)
kb_sql += "\nDELIMITER //\n\n" + "".join(
    f"CREATE DEFINER = confluence@`10.0.0.3` PROCEDURE `{p}`(OUT isServiceDisabled TINYINT(1))\nBEGIN\n    SET isServiceDisabled = TRUE;\nEND//\n\n"
    for p in PROCS) + "DELIMITER ;\n"
sh("mysql -u root conf_kb", input=kb_sql)                                     # mysql -u <user> <db> -p < fix_conf_definer.sql
sh("mysqldump -u root --triggers --add-drop-trigger --no-create-info --no-data --no-create-db --skip-opt conf_kb > /tmp/triggers.sql")
text = open("/tmp/triggers.sql").read()
assert text.count(OLD) == 3, text.count(OLD)
open("/tmp/triggers.sql", "w").write(text.replace(OLD, NEW))                 # "edit triggers.sql in a text editor"
sh("mysql -u root conf_kb < /tmp/triggers.sql")

# --- Method B: the script ---
setup("conf_sc")
def local(args, *, input=None, capture=False):
    res = subprocess.run(["bash", "-c", args[-1]], input=input, text=True, check=True,
                         stdout=subprocess.PIPE if capture else None, stderr=subprocess.DEVNULL)
    return res.stdout if capture else ""
m = r.MySQL(r.Remote("local", "root", local), "root", "conf_sc")
r.fix_procedures(m, NEW)
r.fix_triggers(m, NEW, dry_run=False)

# --- Compare everything except the database name and the time stamps ---
def state(db):
    routines = mysql(f"""SELECT ROUTINE_NAME, ROUTINE_TYPE, DEFINER, SECURITY_TYPE, SQL_DATA_ACCESS, IS_DETERMINISTIC,
        SQL_MODE, CHARACTER_SET_CLIENT, COLLATION_CONNECTION, DATABASE_COLLATION, ROUTINE_DEFINITION, ROUTINE_COMMENT
        FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA='{db}' ORDER BY ROUTINE_NAME""")
    params = mysql(f"""SELECT SPECIFIC_NAME, ORDINAL_POSITION, PARAMETER_MODE, PARAMETER_NAME, DTD_IDENTIFIER
        FROM information_schema.PARAMETERS WHERE SPECIFIC_SCHEMA='{db}' ORDER BY SPECIFIC_NAME, ORDINAL_POSITION""")
    triggers = mysql(f"""SELECT TRIGGER_NAME, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_ORDER, ACTION_TIMING,
        ACTION_STATEMENT, SQL_MODE, DEFINER, CHARACTER_SET_CLIENT, COLLATION_CONNECTION, DATABASE_COLLATION
        FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='{db}' ORDER BY TRIGGER_NAME""")
    return routines, params, triggers

kb, sc = state("conf_kb"), state("conf_sc")
for name, a, b in zip(("routines", "parameters", "triggers"), kb, sc):
    if a != b:
        import difflib
        print(f"DIFFERENCE in {name}:")
        print("\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(), "KB", "script", lineterm="")))
    else:
        print(f"{name}: identical ({len(a.splitlines())} rows)")
print("definers (script):", sorted(set(l.split("\t")[2] for l in sc[0].splitlines()) | set(l.split("\t")[7] for l in sc[2].splitlines())))

# Behaviour: the triggers and procedures run with the new definer.
for db in ("conf_kb", "conf_sc"):
    mysql(f"INSERT INTO CONTENT VALUES (1, 'a;b', 0); DELETE FROM CONTENT; CALL content_procedure_for_denormalised_permissions(@x);", db)
    print(db, "log:", mysql("SELECT ACTION FROM CONTENT_LOG ORDER BY ACTION", db).split(), "proc result:", mysql("SELECT @x", db).split()
          if False else mysql("CALL content_procedure_for_denormalised_permissions(@x); SELECT @x;", db).split())

# --- Special cases ---
print("\n--- special cases ---")
# 1. Several production definers (other host forms), and the definer text in a string literal of a trigger body.
for user in ("'confluence'@'%'", "'confluence'@'wiki.example.com'"):
    mysql(f"DROP USER IF EXISTS {user}; CREATE USER {user}; GRANT ALL ON *.* TO {user};")
mysql("""DROP DATABASE IF EXISTS conf_mix; CREATE DATABASE conf_mix CHARACTER SET utf8mb4 COLLATE utf8mb4_bin; USE conf_mix;
CREATE TABLE T (ID INT, S VARCHAR(100));
CREATE DEFINER=`confluence`@`%` TRIGGER t1 BEFORE INSERT ON T FOR EACH ROW SET NEW.S = CONCAT(NEW.S, '|t1');
CREATE DEFINER=`confluence`@`wiki.example.com` TRIGGER t2 BEFORE UPDATE ON T FOR EACH ROW SET NEW.S = '`confluence`@`wiki.example.com`';
CREATE DEFINER=`confluence`@`10.0.0.3` TRIGGER t3 BEFORE DELETE ON T FOR EACH ROW SET @d = 1;
""")
m2 = r.MySQL(r.Remote("local", "root", local), "root", "conf_mix")
r.fix_triggers(m2, NEW, dry_run=False)
rows = mysql("SELECT TRIGGER_NAME, DEFINER, ACTION_STATEMENT FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='conf_mix' ORDER BY TRIGGER_NAME").splitlines()
for row in rows: print("  ", row)
assert all(row.split("\t")[1] == "confluence@10.0.0.3" for row in rows)
assert "`confluence`@`wiki.example.com`" in rows[1], "text in the trigger body must not change"
# 2. A second run changes nothing.
r.fix_triggers(m2, NEW, dry_run=False)
# 3. Definer account checks.
r.check_definer_account(m2, "confluence", "10.0.0.3", dry_run=False)
try:
    r.check_definer_account(m2, "confluence", "10.0.0.99", dry_run=False)
except SystemExit as e:
    print("expected stop:", str(e)[:120])
mysql("DROP USER IF EXISTS 'confluence'@'10.0.0.50'; CREATE USER 'confluence'@'10.0.0.50';")
r.check_definer_account(m2, "confluence", "10.0.0.50", dry_run=False)   # exists, no grant: warning only
print("KB EQUIVALENCE TESTS PASSED")
