"""The global settings in the PLUGIN_SETTING table: base URL and custom HTML."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

from .constants import (
    CUSTOM_HTML_CLASS,
    IDENTIFIER_RE,
    SETTINGS_CLASS,
    SETTINGS_KEY,
    SETTINGS_NAMESPACE,
    TEST_INSTANCE_MARKER,
)
from .remote import MySQL


def sql_utf8_literal(text: str) -> str:
    """Return a MySQL expression for the text that needs no escaping."""
    return f"CONVERT(X'{text.encode('utf-8').hex()}' USING utf8mb4)"


def find_plugin_setting_table(mysql: MySQL) -> str:
    """Return the name of the PLUGIN_SETTING table, with its case in this database."""
    output = mysql.execute(
        "SELECT TABLE_NAME FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{mysql.database}' AND LOWER(TABLE_NAME) = 'plugin_setting';\n",
        capture=True,
    )
    names = output.split()
    if len(names) != 1:
        raise SystemExit(f"error: expected one PLUGIN_SETTING table, found {names}. Is this Confluence 10?")
    name = names[0]
    if not IDENTIFIER_RE.match(name):
        raise SystemExit(f"error: unexpected table name {name!r}")
    return name


def split_type_line(raw: str) -> tuple[str, str]:
    """Split the value into the type line and the JSON.

    Confluence 10 writes a type line, for example "#java.lang.String", before
    the JSON. Return the type line (with its line break) and the JSON.
    """
    if raw.startswith("#"):
        head, separator, body = raw.partition("\n")
        return head + separator, body
    return "", raw


def typed_object(node: Any, class_name: str) -> dict[str, Any]:
    """Return the object in a Jackson type wrapper, ["class name", {...}].

    Stop if the node does not have this form. Then the script changes nothing.
    """
    if isinstance(node, list) and len(node) == 2 and node[0] == class_name and isinstance(node[1], dict):
        return node[1]
    raise SystemExit(
        f'error: expected ["{class_name}", {{...}}] in the global settings, found {str(node)[:200]}. '
        "Nothing was changed."
    )


def derive_base_url(prod_base_url: str, dev_host: str) -> str:
    """Return the production base URL with the host name of the test instance."""
    parts = urllib.parse.urlsplit(prod_base_url)
    netloc = dev_host if parts.port is None else f"{dev_host}:{parts.port}"
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc)).rstrip("/")


def edit_global_settings(raw: str, base_url: str | None, dev_host: str, banner: str | None) -> tuple[str, list[str]]:
    """Change the base URL and the banner in the global settings value.

    The value is a type line and JSON with Jackson type wrappers:
        #java.lang.String
        ["com.atlassian.confluence.setup.settings.Settings",{..., "baseUrl":"...",
         "customHtmlSettings":["com.atlassian.confluence.setup.settings.CustomHtmlSettings",
                               {"beforeHeadEnd":"...","afterBodyStart":"...","beforeBodyEnd":"..."}], ...}]

    If base_url is None, use the production base URL with the test host name.
    Put the test instance marker and the banner at the start of
    "afterBodyStart", if they are not there yet.
    Return the new JSON and a description of the changes.
    """
    type_line, body = split_type_line(raw)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: the global settings are not JSON ({exc}). Nothing was changed.") from exc
    settings = typed_object(data, SETTINGS_CLASS)

    changes: list[str] = []

    old_url = settings.get("baseUrl")
    if not isinstance(old_url, str) or not old_url:
        raise SystemExit("error: the global settings have no baseUrl. Nothing was changed.")
    new_url = base_url or derive_base_url(old_url, dev_host)
    if old_url != new_url:
        settings["baseUrl"] = new_url
        changes.append(f"baseUrl: {old_url} -> {new_url}")

    if settings.get("customHtmlSettings") is None:
        settings["customHtmlSettings"] = [
            CUSTOM_HTML_CLASS,
            {"beforeHeadEnd": "", "afterBodyStart": "", "beforeBodyEnd": ""},
        ]
    custom_html = typed_object(settings["customHtmlSettings"], CUSTOM_HTML_CLASS)
    old_html = custom_html.get("afterBodyStart") or ""
    prefix = TEST_INSTANCE_MARKER + "\r\n" + (banner or "")
    if not old_html.startswith(prefix):
        custom_html["afterBodyStart"] = prefix + old_html
        changes.append("afterBodyStart: added the test instance marker" + (" and the banner" if banner else ""))

    return type_line + json.dumps(data, ensure_ascii=False, separators=(",", ":")), changes


def update_global_settings(
    mysql: MySQL,
    base_url: str | None,
    dev_host: str,
    banner: str | None,
    dry_run: bool,
) -> None:
    """Set the base URL and the custom HTML banner in the test database.

    The edit is safe to run two times: a second edit finds no change.
    """
    if dry_run:
        print(
            f"# (dry run) Read {SETTINGS_NAMESPACE}/{SETTINGS_KEY} from PLUGIN_SETTING, "
            f"set baseUrl to {base_url or 'the production URL with host ' + dev_host}, "
            "add the test instance marker"
            + (" and the banner" if banner else "")
            + " to afterBodyStart, then write it back."
        )
        return
    if mysql.job_was_started("settings"):
        return

    table = find_plugin_setting_table(mysql)
    where = f"WHERE namespace = '{SETTINGS_NAMESPACE}' AND setting_key = '{SETTINGS_KEY}'"
    # HEX() keeps tabs and new lines in the value from breaking the batch output.
    rows = mysql.execute(f"SELECT HEX(setting_value) FROM `{table}` {where};\n", capture=True).split()
    if len(rows) != 1:
        raise SystemExit(f"error: expected one {SETTINGS_KEY} row in {table}, found {len(rows)}.")
    raw = bytes.fromhex(rows[0]).decode("utf-8")

    new_raw, changes = edit_global_settings(raw, base_url, dev_host, banner)
    if not changes:
        print("The global settings are already correct.")
        return
    mysql.apply("settings", f"UPDATE `{table}` SET setting_value = {sql_utf8_literal(new_raw)} {where};\n")
    for change in changes:
        print("Changed " + change)
