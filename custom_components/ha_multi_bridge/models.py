"""Runtime data models for HA Multi MCP Bridge."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from homeassistant.config_entries import ConfigEntry


@dataclass
class HaMultiBridgeRuntimeData:
    """Typed runtime state stored on the HA Multi MCP Bridge config entry."""

    config_dir: Path
    allow_file_edits: bool
    supervisor_available: bool
    yaml_write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


type HaMultiBridgeConfigEntry = ConfigEntry[HaMultiBridgeRuntimeData]
