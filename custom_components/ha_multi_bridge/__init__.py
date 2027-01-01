"""The HA Multi MCP Bridge custom component."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS, DOMAIN
from .models import HaMultiBridgeConfigEntry, HaMultiBridgeRuntimeData
from .supervisor_logs import is_supervisor_available
from .websocket_api import async_register_websocket_commands

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

__all__ = [
    "CONFIG_SCHEMA",
    "DOMAIN",
    "HaMultiBridgeConfigEntry",
    "HaMultiBridgeRuntimeData",
    "async_remove_entry",
    "async_setup",
    "async_setup_entry",
    "async_unload_entry",
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register WebSocket commands once at component setup."""
    async_register_websocket_commands(hass)
    return True


async def _async_options_updated(
    hass: HomeAssistant,
    entry: HaMultiBridgeConfigEntry,
) -> None:
    """Apply updated options immediately and reload the config entry cleanly."""
    allow_file_edits = bool(
        entry.options.get(
            CONF_ALLOW_FILE_EDITS,
            entry.data.get(CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS),
        )
    )
    entry.runtime_data.allow_file_edits = allow_file_edits
    await hass.config_entries.async_reload(entry.entry_id)


def _config_dir_lock_key(hass: HomeAssistant) -> str:
    """Return a non-blocking normalized key for hass.config.config_dir."""
    return os.path.normpath(str(hass.config.config_dir))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HaMultiBridgeConfigEntry,
) -> bool:
    """Set up HA Multi MCP Bridge from a config entry."""
    allow_file_edits = bool(
        entry.options.get(
            CONF_ALLOW_FILE_EDITS,
            entry.data.get(CONF_ALLOW_FILE_EDITS, DEFAULT_ALLOW_FILE_EDITS),
        )
    )
    config_dir = Path(hass.config.config_dir)
    lock_key = _config_dir_lock_key(hass)
    locks: dict[str, asyncio.Lock] = hass.data.setdefault(DOMAIN, {})
    yaml_write_lock = locks.setdefault(lock_key, asyncio.Lock())
    entry.runtime_data = HaMultiBridgeRuntimeData(
        config_dir=config_dir,
        allow_file_edits=allow_file_edits,
        supervisor_available=is_supervisor_available(hass),
        yaml_write_lock=yaml_write_lock,
    )
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: HaMultiBridgeConfigEntry,
) -> bool:
    """Unload an HA Multi MCP Bridge config entry while preserving the per-entry write lock."""
    return True


async def async_remove_entry(
    hass: HomeAssistant,
    entry: HaMultiBridgeConfigEntry,
) -> None:
    """Clean up persistent config-dir lock when the entry is removed and no patch is active."""
    locks: dict[str, asyncio.Lock] | None = hass.data.get(DOMAIN)
    if locks is not None:
        lock_key = _config_dir_lock_key(hass)
        existing = locks.get(lock_key)
        if existing is not None and not existing.locked():
            locks.pop(lock_key, None)
        if not locks:
            hass.data.pop(DOMAIN, None)
