"""Diagnostics support for HA Multi MCP Bridge."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import BRIDGE_API_VERSION, VERSION
from .models import HaMultiBridgeConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: HaMultiBridgeConfigEntry,
) -> dict[str, Any]:
    """Return non-sensitive diagnostic status for the config entry."""
    runtime_data = entry.runtime_data
    return {
        "version": VERSION,
        "bridge_api": BRIDGE_API_VERSION,
        "entry_id": entry.entry_id,
        "allow_file_edits": runtime_data.allow_file_edits,
        "supervisor_available": runtime_data.supervisor_available,
        "config_dir_name": runtime_data.config_dir.name,
    }
