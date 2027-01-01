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
        "pyscript",
        "downloader",
        "rest_command",
        "http",
        "auth_providers",
        "auth_mfa_modules",
        "allowlist_external_dirs",
        "allowlist_external_urls",
        # Legacy aliases still honored by Home Assistant 2026.12 core config.
        "whitelist_external_dirs",
        "whitelist_external_urls",
        "panel_custom",
        "extra_module_url",
        "extra_html_url",
        "extra_html_url_es5",
        "resources",
        "resource_mode",
    }
)

# Service domains and exact domain.service targets rejected in patched YAML. Must stay 1:1
# with `is_control_service_denied` in src/policy.blood (enforced by test_policy_parity.py).
DENIED_YAML_SERVICE_DOMAINS: frozenset[str] = frozenset(
    {
        "shell_command",
        "command_line",
        "python_script",
        "pyscript",
        "downloader",
        "rest_command",
        "hassio",
        "update",
        "appdaemon",
        "nodered",
        "backup",
        "logger",
        "mqtt",
        "conversation",
        "assist_satellite",
    }
)
DENIED_YAML_SERVICES: frozenset[str] = frozenset(
    {
        "hassio.host_reboot",
        "hassio.host_shutdown",
        "hassio.addon_stdin",
        "hassio.restore_full",
        "hassio.restore_partial",
        "homeassistant.stop",
        "homeassistant.restart",
        "homeassistant.reload_all",
        "homeassistant.reload_core_config",
        "homeassistant.reload_config_entry",
        "homeassistant.reload_custom_templates",
        "homeassistant.set_location",
        "recorder.purge",
        "recorder.purge_entities",
        "recorder.disable",
        "system_log.clear",
        "group.set",
        "group.remove",
        "scene.create",
        "camera.snapshot",
        "camera.record",
        "image.snapshot",
        "blink.save_video",
        "blink.save_recent_clips",
        "minio.get",
        "telegram_bot.download_file",
        "homematicip_cloud.dump_hap_config",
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
