"""Admin-only WebSocket API commands for HA Multi MCP Bridge."""

from __future__ import annotations

from functools import partial
from typing import Any

import probatio
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import (
    BRIDGE_API_VERSION,
    DEFAULT_LOG_LINES,
    DOMAIN,
    MAX_LOG_LINES,
    MIN_LOG_LINES,
    REVISION_RE,
    VERSION,
)
from .models import HaMultiBridgeConfigEntry, HaMultiBridgeRuntimeData
from .supervisor_logs import (
    SupervisorLogsError,
    async_fetch_supervisor_logs,
    validate_service_name,
)
from .yaml_store import (
    YamlEdit,
    YamlStoreError,
    async_patch_yaml_file,
    list_yaml_files,
    read_yaml_file,
)


def _strict_int_in_range(value: Any) -> int:
    """Validate an integer in [MIN_LOG_LINES, MAX_LOG_LINES], rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise probatio.Invalid("lines must be an integer")
    if value < MIN_LOG_LINES or value > MAX_LOG_LINES:
        raise probatio.Invalid(
            f"lines must be between {MIN_LOG_LINES} and {MAX_LOG_LINES}"
        )
    return value


def _strict_revision(value: Any) -> str:
    """Validate that if_revision matches 'sha256:<64 lowercase hex>'."""
    if not isinstance(value, str) or not REVISION_RE.fullmatch(value):
        raise probatio.Invalid("if_revision must match 'sha256:<64 lowercase hex>'")
    return value


def _get_loaded_runtime_data(hass: HomeAssistant) -> HaMultiBridgeRuntimeData | None:
    """Return runtime_data for the loaded config entry, or None if disabled/unloaded."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        return None
    entry: HaMultiBridgeConfigEntry = entries[0]
    return entry.runtime_data


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register all ha_multi_bridge WebSocket commands once at component setup."""
    websocket_api.async_register_command(hass, ws_info)
    websocket_api.async_register_command(hass, ws_yaml_list)
    websocket_api.async_register_command(hass, ws_yaml_read)
    websocket_api.async_register_command(hass, ws_yaml_patch)
    websocket_api.async_register_command(hass, ws_supervisor_logs)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/info",
    }
)
@websocket_api.require_admin
@callback
def ws_info(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return non-sensitive bridge metadata and capability flags."""
    runtime_data = _get_loaded_runtime_data(hass)
    if runtime_data is None:
        connection.send_error(
            msg["id"],
            "not_loaded",
            "HA Multi MCP Bridge config entry is not loaded",
        )
        return

    connection.send_result(
        msg["id"],
        {
            "version": VERSION,
            "bridge_api": BRIDGE_API_VERSION,
            "allow_file_edits": runtime_data.allow_file_edits,
            "supervisor_available": runtime_data.supervisor_available,
            "config_dir_name": runtime_data.config_dir.name,
        },
    )


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/yaml_list",
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_yaml_list(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List allowlisted YAML files under the Home Assistant config directory."""
    runtime_data = _get_loaded_runtime_data(hass)
    if runtime_data is None:
        connection.send_error(
            msg["id"],
            "not_loaded",
            "HA Multi MCP Bridge config entry is not loaded",
        )
        return

    try:
        entries = await hass.async_add_executor_job(
            partial(
                list_yaml_files,
                runtime_data.config_dir,
                allow_file_edits=runtime_data.allow_file_edits,
            )
        )
    except YamlStoreError as err:
        connection.send_error(msg["id"], err.code, err.message)
        return

    connection.send_result(
        msg["id"],
        {
            "files": [
                {
                    "path": item.path,
                    "size_bytes": item.size_bytes,
                    "writable": item.writable,
                    "read_only_reason": item.read_only_reason,
                }
                for item in entries
            ]
        },
    )


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/yaml_read",
        probatio.Required("path"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_yaml_read(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Read an allowlisted YAML file with its SHA-256 revision."""
    runtime_data = _get_loaded_runtime_data(hass)
    if runtime_data is None:
        connection.send_error(
            msg["id"],
            "not_loaded",
            "HA Multi MCP Bridge config entry is not loaded",
        )
        return

    path: str = msg["path"]
    try:
        result = await hass.async_add_executor_job(
            partial(
                read_yaml_file,
                runtime_data.config_dir,
                path,
                allow_file_edits=runtime_data.allow_file_edits,
            )
        )
    except YamlStoreError as err:
        connection.send_error(msg["id"], err.code, err.message)
        return

    connection.send_result(
        msg["id"],
        {
            "path": result.path,
            "revision": result.revision,
            "content": result.content,
            "size_bytes": result.size_bytes,
            "writable": result.writable,
            "read_only_reason": result.read_only_reason,
        },
    )


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/yaml_patch",
        probatio.Required("path"): str,
        probatio.Required("if_revision"): _strict_revision,
        probatio.Required("edits"): probatio.All(
            [
                probatio.Schema(
                    {
                        probatio.Required("old"): str,
                        probatio.Required("new"): str,
                    }
                )
            ],
            probatio.Length(min=1, max=100),
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_yaml_patch(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Apply validated raw-text edits to an allowlisted YAML file with transactional rollback."""
    runtime_data = _get_loaded_runtime_data(hass)
    if runtime_data is None:
        connection.send_error(
            msg["id"],
            "not_loaded",
            "HA Multi MCP Bridge config entry is not loaded",
        )
        return

    if not runtime_data.allow_file_edits:
        connection.send_error(
            msg["id"],
            "file_edits_disabled",
            "YAML file edits are disabled in HA Multi MCP Bridge options",
        )
        return

    raw_edits: list[dict[str, str]] = msg["edits"]
    edits = [YamlEdit(old=item["old"], new=item["new"]) for item in raw_edits]

    async with runtime_data.yaml_write_lock:
        current_runtime = _get_loaded_runtime_data(hass)
        if current_runtime is None:
            connection.send_error(
                msg["id"],
                "not_loaded",
                "HA Multi MCP Bridge config entry is not loaded",
            )
            return
        if not current_runtime.allow_file_edits:
            connection.send_error(
                msg["id"],
                "file_edits_disabled",
                "YAML file edits are disabled in HA Multi MCP Bridge options",
            )
            return
        try:
            result = await async_patch_yaml_file(
                hass,
                current_runtime.config_dir,
                msg["path"],
                msg["if_revision"],
                edits,
            )
        except YamlStoreError as err:
            connection.send_error(msg["id"], err.code, err.message)
            return

    connection.send_result(
        msg["id"],
        {
            "path": result.path,
            "previous_revision": result.previous_revision,
            "new_revision": result.new_revision,
            "backup_path": result.backup_path,
            "config_check_ok": result.config_check_ok,
        },
    )


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/supervisor_logs",
        probatio.Required("service"): str,
        probatio.Optional("lines", default=DEFAULT_LOG_LINES): _strict_int_in_range,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_supervisor_logs(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return bounded, redacted plain-text logs from Home Assistant Supervisor."""
    runtime_data = _get_loaded_runtime_data(hass)
    if runtime_data is None:
        connection.send_error(
            msg["id"],
            "not_loaded",
            "HA Multi MCP Bridge config entry is not loaded",
        )
        return

    service: str = msg["service"]
    try:
        validate_service_name(service)
    except SupervisorLogsError as err:
        connection.send_error(msg["id"], err.code, err.message)
        return

    if not runtime_data.supervisor_available:
        connection.send_error(
            msg["id"],
            "supervisor_unavailable",
            "Home Assistant Supervisor is not available on this installation",
        )
        return

    lines: int = msg.get("lines", DEFAULT_LOG_LINES)

    try:
        result = await async_fetch_supervisor_logs(hass, service, lines=lines)
    except SupervisorLogsError as err:
        connection.send_error(msg["id"], err.code, err.message)
        return

    connection.send_result(
        msg["id"],
        {
            "service": result.service,
            "lines": result.lines,
            "truncated": result.truncated,
            "redacted_count": result.redacted_count,
        },
    )
