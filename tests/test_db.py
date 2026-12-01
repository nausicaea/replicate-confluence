"""Run the database steps against a local MySQL server."""
import json, subprocess, sys
sys.path.insert(0, "/home/claude")
import replicate_confluence as r

def local(args, *, input=None, capture=False):
    res = subprocess.run(["bash", "-c", args[-1]], input=input, text=True, check=True,
                         stdout=subprocess.PIPE if capture else None)
    return res.stdout if capture else ""

def sql(q):
    return subprocess.run(["mysql", "-N", "-B", "-e", q], text=True, check=True, capture_output=True).stdout

custom = {"beforeHeadEnd": "<script>\r\njQuery(\".external-link\").attr(\"target\", \"_blank\");\r\n</script>",
          "afterBodyStart": "<!-- Message Banner -->\r\n<!--\r\n<div id=\"banner\">Wartungsarbeiten, nicht verf\u00fcgbar.</div>\r\n-->",
          "beforeBodyEnd": "<!-- Added MP 2018-07-04 -->"}
inner = {"doNotSave": False, "allowCamelCase": False, "referrerSettings": None,
         "captchaSettings": ["com.atlassian.confluence.setup.settings.beans.CaptchaSettings",
                             {"enableCaptcha": False, "captchaGroups": ["java.util.ArrayList", []], "exclude": "registered"}],
         "customHtmlSettings": ["com.atlassian.confluence.setup.settings.CustomHtmlSettings", custom],
         "baseUrl": "https://wiki.example.com:8443/confluence", "attachmentMaxSize": 104857600}
raw_json = json.dumps(["com.atlassian.confluence.setup.settings.Settings", inner], ensure_ascii=False, separators=(",", ":"))
raw_value = "#java.lang.String\n" + raw_json

sql("""
DROP DATABASE IF EXISTS confluence; CREATE DATABASE confluence CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
DROP USER IF EXISTS 'confluence'@'10.0.0.1'; DROP USER IF EXISTS 'confluence'@'10.0.0.3';
CREATE USER 'confluence'@'10.0.0.1'; CREATE USER 'confluence'@'10.0.0.3';
GRANT ALL ON confluence.* TO 'confluence'@'10.0.0.1'; GRANT ALL ON confluence.* TO 'confluence'@'10.0.0.3';
USE confluence;
CREATE TABLE CONTENT (ID BIGINT PRIMARY KEY, N INT);
CREATE TABLE PLUGIN_SETTING (ID BIGINT AUTO_INCREMENT PRIMARY KEY, namespace VARCHAR(255), setting_key VARCHAR(255), setting_value LONGTEXT);
CREATE DEFINER=`confluence`@`10.0.0.1` TRIGGER content_bi BEFORE INSERT ON CONTENT FOR EACH ROW SET NEW.N = 1;
CREATE DEFINER=`confluence`@`10.0.0.1` PROCEDURE content_procedure_for_denormalised_permissions(OUT isServiceDisabled TINYINT(1)) SET isServiceDisabled = FALSE;
""")
sql("INSERT INTO confluence.PLUGIN_SETTING (namespace, setting_key, setting_value) VALUES ('_GLOBAL','atlassian.confluence.settings', "
    + r.sql_utf8_literal(raw_value) + "), ('_GLOBAL','other','{\"baseUrl\":\"keep\"}')")

m = r.MySQL(r.Remote("local", "root", local), "root", "confluence")
r.fix_procedures(m, "`confluence`@`10.0.0.3`")
r.check_definer_account(m, "confluence", "10.0.0.3", dry_run=False)
r.fix_triggers(m, "`confluence`@`10.0.0.3`", dry_run=False)
r.update_global_settings(m, None, "wiki-test.example.com", r.DEFAULT_BANNER, dry_run=False)
r.update_global_settings(m, None, "wiki-test.example.com", r.DEFAULT_BANNER, dry_run=False)  # second run: no change
r.report_foreign_definers(m, "`confluence`@`10.0.0.3`", dry_run=False)

stored = bytes.fromhex(sql("SELECT HEX(setting_value) FROM confluence.PLUGIN_SETTING WHERE setting_key='atlassian.confluence.settings'").strip()).decode()
assert stored.startswith("#java.lang.String\n["), stored[:40]
new = json.loads(stored.split("\n", 1)[1])
assert new[0] == "com.atlassian.confluence.setup.settings.Settings"
assert new[1]["baseUrl"] == "https://wiki-test.example.com:8443/confluence", new[1]["baseUrl"]
new_custom = new[1]["customHtmlSettings"][1]
assert new_custom["afterBodyStart"] == r.TEST_INSTANCE_MARKER + "\r\n" + r.DEFAULT_BANNER + custom["afterBodyStart"]
assert new_custom["beforeHeadEnd"] == custom["beforeHeadEnd"] and new_custom["beforeBodyEnd"] == custom["beforeBodyEnd"]
# Everything except the two changed fields is the same as before.
inner["baseUrl"] = new[1]["baseUrl"]; custom["afterBodyStart"] = new_custom["afterBodyStart"]
assert new == ["com.atlassian.confluence.setup.settings.Settings", inner]
assert "keep" in sql("SELECT setting_value FROM confluence.PLUGIN_SETTING WHERE setting_key='other'")
sql("INSERT INTO confluence.CONTENT VALUES (1, 0)")  # trigger must run with the new definer
assert sql("SELECT N FROM confluence.CONTENT").strip() == "1"
print("DB TESTS PASSED")

# A value with an unexpected form must stop the script and change nothing.
for bad in ["#java.lang.String\n{\"baseUrl\":\"x\"}", "not json"]:
    try:
        r.edit_global_settings(bad, None, "dev", r.DEFAULT_BANNER)
    except SystemExit as e:
        print("expected stop:", str(e)[:80])
    else:
        raise AssertionError(bad)
print("FORMAT TESTS PASSED")
