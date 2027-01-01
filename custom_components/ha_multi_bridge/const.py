"""Constants for the HA Multi MCP Bridge integration."""

from __future__ import annotations

import re

DOMAIN = "ha_multi_bridge"
VERSION = "0.1.0"
BRIDGE_API_VERSION = 1

CONF_ALLOW_FILE_EDITS = "allow_file_edits"
DEFAULT_ALLOW_FILE_EDITS = False

MAX_YAML_FILE_BYTES = 512 * 1024
BACKUP_DIR_NAME = ".ha_multi_bridge_backups"
MAX_BACKUPS_PER_FILE = 20

REVISION_PREFIX = "sha256:"
REVISION_RE = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)

ALLOWED_YAML_EXTENSIONS: frozenset[str] = frozenset({".yaml", ".yml"})

# Always blocked for both reads and writes (in addition to all hidden .* entries).
HARD_BLOCKED_FILENAMES: frozenset[str] = frozenset({"secrets.yaml", "secrets.yml"})

# Readable, never writable via raw YAML patching (must be edited through HA Core APIs).
UI_OWNED_YAML_FILES: frozenset[str] = frozenset(
    {
        "automations.yaml",
        "scripts.yaml",
        "scenes.yaml",
    }
)

# YAML keys (at any nesting depth) that raw YAML patching must never introduce or modify.
DANGEROUS_YAML_KEYS: frozenset[str] = frozenset(
    {
        "shell_command",
        "command_line",
        "python_script",
        "rest_command",
        "http",
        "auth_providers",
    }
)

# Supervisor log defaults and hard upper bounds.
SUPERVISOR_CORE_SERVICES: frozenset[str] = frozenset(
    {
        "core",
        "supervisor",
        "host",
        "dns",
        "audio",
        "multicast",
        "observer",
    }
)
DEFAULT_LOG_LINES = 100
MIN_LOG_LINES = 1
MAX_LOG_LINES = 500
MAX_LOG_LINE_BYTES = 4_096
MAX_LOG_BYTES = 48_000
SUPERVISOR_LOG_TIMEOUT_SECONDS = 10.0

REDACTED_MARKER = "[REDACTED]"
