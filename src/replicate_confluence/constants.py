"""Constants: paths, markers, names and patterns."""

from __future__ import annotations

import pathlib
import re

CONFLUENCE_HOME = pathlib.PurePosixPath("/var/atlassian/application-data/confluence")

BACKUP_DIR = pathlib.PurePosixPath("/var/lib/mysql/backup")

REPLICA_DUMP = BACKUP_DIR / "confluence.replication.sql.gz"

# The backup job names files with English weekday abbreviations. Do not use
# strftime("%a"), because it changes with the locale.
EN_US_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]+$")

# A DEFINER clause in mysqldump output, for example /*!50017 DEFINER=`user`@`host`*/
DEFINER_CLAUSE_RE = re.compile(r"(DEFINER\s*=\s*)(`(?:[^`]|``)*`@`(?:[^`]|``)*`)", re.IGNORECASE)

HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")

# SSH options for all connections that the script starts. A lost connection
# fails in less than about one minute: ConnectTimeout for a new connection,
# ServerAliveInterval x ServerAliveCountMax for an open connection. Then the
# script waits and tries again.
LOCAL_SSH_OPTIONS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=4",
]  # fmt: skip

# ssh gives the exit code 255 for a connection error, and also when the remote
# command gives 255. The script adds this text to each remote command. It
# changes a remote exit code 255 to 254. Thus, 255 always means a connection
# error, and the script can try again.
REMOTE_EXIT_GUARD = "; e=$?; [ $e -ne 255 ] || e=254; exit $e"
SSH_CONNECTION_ERROR = 255

# SSH options for the connections that production starts to the test hosts
# (rsync and scp). StrictHostKeyChecking=yes and UpdateHostKeys=no prevent
# changes to known_hosts on production.
PROD_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no"]

# Each test host must have this file, and no production host may have it.
# This finds swapped arguments: names and addresses cannot show which host is
# the test host. Create the file once on each test host (touch is enough).
TARGET_MARKER_FILE = pathlib.PurePosixPath("/etc/confluence-replication-target")

# Read-only command that identifies a host.
IDENTITY_COMMAND = "cat /etc/machine-id; hostname --fqdn"

# The replicate command puts this marker at the start of the custom HTML
# "afterBodyStart" of the test instance. post-start changes only an instance
# that shows the marker. Production never has the marker.
TEST_INSTANCE_MARKER = "<!-- replicate_confluence: test instance -->"

HEX_COLOUR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

NTFY_TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")

NTFY_DEFAULT_SERVER = "https://ntfy.sh"

NTFY_MAX_MESSAGE_BYTES = 4000  # ntfy sends longer messages as attachments.

DENORMALISED_PROCEDURES = (
    "content_perm_set_procedure_for_denormalised_permissions",
    "content_permission_procedure_for_denormalised_permissions",
    "content_procedure_for_denormalised_permissions",
    "space_permission_procedure_for_denormalised_permissions",
    "space_procedure_for_denormalised_permissions",
)

# Confluence 10 keeps the global settings as JSON in the PLUGIN_SETTING table.
# (The BANDANA table is read-only since Confluence 10.0.)
SETTINGS_NAMESPACE = "_GLOBAL"

SETTINGS_KEY = "atlassian.confluence.settings"

SETTINGS_CLASS = "com.atlassian.confluence.setup.settings.Settings"

CUSTOM_HTML_CLASS = "com.atlassian.confluence.setup.settings.CustomHtmlSettings"

DEFAULT_BANNER = (
    '<div id="banner" style="background-color: #ffffff; border: 2px solid #d20537; '
    'margin: 4px; padding: 2px; font-weight: bold; text-align: center;">\r\n'
    '<h2><font color="#d20537"><b>DEV Instance, NO productive data!</b></font></h2>\r\n'
    "</div>\r\n"
)
