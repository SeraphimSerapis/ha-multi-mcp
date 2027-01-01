"""Shared fixtures and lightweight typed Home Assistant test doubles."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ParamSpec, TypeVar, cast

import pytest
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from custom_components.ha_multi_bridge.const import DOMAIN
from custom_components.ha_multi_bridge.models import (
    HaMultiBridgeConfigEntry,
    HaMultiBridgeRuntimeData,
)

P = ParamSpec("P")
R = TypeVar("R")


@dataclass
class FakeUser:
    """Minimal Home Assistant user double for admin checks."""

    is_admin: bool


@dataclass
class FakeConnection:
    """Minimal ActiveConnection double capturing WS responses."""

    user: FakeUser | None
    results: list[tuple[int, Any]] = field(default_factory=list)
    errors: list[tuple[int, str, str]] = field(default_factory=list)
    exceptions: list[tuple[int, Exception]] = field(default_factory=list)

    def send_result(self, msg_id: int, result: Any = None) -> None:
        self.results.append((msg_id, result))

    def send_error(
        self,
        msg_id: int,
        code: str,
        message: str,
        translation_domain: str | None = None,
        translation_key: str | None = None,
        translation_placeholders: dict[str, Any] | None = None,
    ) -> None:
        self.errors.append((msg_id, code, message))

    def async_handle_exception(self, msg: dict[str, Any], err: Exception) -> None:
        self.exceptions.append((int(msg["id"]), err))


@dataclass
class FakeConfigEntry:
    """Minimal typed ConfigEntry double matching HA 2026.12 runtime_data usage."""

    entry_id: str = "entry_1"
    domain: str = DOMAIN
    data: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    runtime_data: HaMultiBridgeRuntimeData = field(
        default_factory=lambda: HaMultiBridgeRuntimeData(
            config_dir=Path("/nonexistent"),
            allow_file_edits=False,
            supervisor_available=False,
        )
    )
    update_listeners: list[Callable[..., Any]] = field(default_factory=list)
    unload_callbacks: list[Callable[[], None]] = field(default_factory=list)

    def add_update_listener(self, listener: Callable[..., Any]) -> Callable[[], None]:
        self.update_listeners.append(listener)

        def _unsub() -> None:
            if listener in self.update_listeners:
                self.update_listeners.remove(listener)

        return _unsub

    def async_on_unload(self, func: Callable[[], None]) -> None:
        self.unload_callbacks.append(func)


@dataclass
class FakeConfig:
    """Minimal hass.config double."""

    config_dir: str
    components: set[str] = field(default_factory=set)


class FakeConfigEntries:
    """Minimal hass.config_entries double."""

    def __init__(self) -> None:
        self._entries: dict[str, FakeConfigEntry] = {}
        self._loaded: set[str] = set()
        self.reloaded_ids: list[str] = []

    def add_entry(self, entry: FakeConfigEntry, *, loaded: bool = True) -> None:
        self._entries[entry.entry_id] = entry
        if loaded:
            self._loaded.add(entry.entry_id)

    def set_loaded(self, entry_id: str, loaded: bool) -> None:
        if loaded:
            self._loaded.add(entry_id)
        else:
            self._loaded.discard(entry_id)

    def async_loaded_entries(self, domain: str) -> list[FakeConfigEntry]:
        return [
            entry
            for eid, entry in self._entries.items()
            if eid in self._loaded and entry.domain == domain
        ]

    def async_entries(
        self,
        domain: str | None = None,
        include_ignore: bool = True,
        include_disabled: bool = True,
    ) -> list[FakeConfigEntry]:
        return [
            entry
            for entry in self._entries.values()
            if domain is None or entry.domain == domain
        ]

    def async_get_known_entry(self, entry_id: str) -> FakeConfigEntry:
        return self._entries[entry_id]

    async def async_reload(self, entry_id: str) -> bool:
        self.reloaded_ids.append(entry_id)
        return True


class FakeHass:
    """Minimal HomeAssistant double supporting executor jobs, background tasks, and WS commands."""

    def __init__(self, config_dir: Path, *, hassio_loaded: bool = False) -> None:
        components: set[str] = {"websocket_api"}
        if hassio_loaded:
            components.add("hassio")
        self.config = FakeConfig(config_dir=str(config_dir), components=components)
        self.config_entries = FakeConfigEntries()
        self.data: dict[Any, Any] = {}
        self._pending_tasks: list[asyncio.Task[Any]] = []

    async def async_add_executor_job(
        self,
        target: Callable[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        return await asyncio.to_thread(target, *args, **kwargs)

    def async_create_background_task(
        self,
        target: Coroutine[Any, Any, R],
        name: str | None = None,
        eager_start: bool = True,
    ) -> asyncio.Task[R]:
        task = asyncio.create_task(target, name=name)
        self._pending_tasks.append(task)
        return task

    async def async_drain_tasks(self) -> None:
        while self._pending_tasks:
            batch = list(self._pending_tasks)
            self._pending_tasks.clear()
            await asyncio.gather(*batch)

    def as_hass(self) -> HomeAssistant:
        return cast(HomeAssistant, self)


async def dispatch_ws_command(
    hass: FakeHass,
    connection: FakeConnection,
    raw_msg: dict[str, Any],
) -> None:
    """Validate message against registered HA WS schema and invoke handler."""
    handlers: dict[str, tuple[Any, Any]] = hass.data[websocket_api.DOMAIN]
    cmd_type = str(raw_msg["type"])
    handler, schema = handlers[cmd_type]
    validated = schema(raw_msg) if schema else raw_msg
    handler(hass.as_hass(), cast(websocket_api.ActiveConnection, connection), validated)
    await hass.async_drain_tasks()


def as_config_entry(entry: FakeConfigEntry) -> HaMultiBridgeConfigEntry:
    """Cast FakeConfigEntry to HaMultiBridgeConfigEntry for typed unit tests."""
    return cast(HaMultiBridgeConfigEntry, entry)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """Create a realistic temporary Home Assistant /config directory."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "configuration.yaml").write_text(
        "# Main Home Assistant configuration\n"
        "default_config:\n"
        "http:\n"
        "  use_x_forwarded_for: true\n"
        "  trusted_proxies:\n"
        "    - 127.0.0.1\n"
        "logger:\n"
        "  default: info\n"
        "sensor: !include sensors.yaml\n"
        "api_token: !secret api_token\n"
        "homeassistant:\n"
        "  packages: !include_dir_named packages\n",
        encoding="utf-8",
    )
    (cfg / "sensors.yaml").write_text(
        "# Sensor definitions\n"
        "- platform: template\n"
        "  sensors:\n"
        "    demo:\n"
        "      value_template: '{{ 1 }}'\n",
        encoding="utf-8",
    )
    (cfg / "automations.yaml").write_text("- id: '1'\n  alias: Demo\n", encoding="utf-8")
    (cfg / "scripts.yaml").write_text("demo_script:\n  sequence: []\n", encoding="utf-8")
    (cfg / "scenes.yaml").write_text("- id: 's1'\n  name: Evening\n", encoding="utf-8")
    (cfg / "secrets.yaml").write_text("api_token: super-secret-value\n", encoding="utf-8")
    (cfg / "logbook.yaml").write_text("exclude:\n  domains:\n    - sun\n", encoding="utf-8")
    (cfg / "dashboard.yaml").write_text("title: Overview\n", encoding="utf-8")
    (cfg / "home-assistant_v2.db").write_bytes(b"sqlite-data")
    (cfg / "home-assistant_v2.db-wal").write_bytes(b"wal-data")
    (cfg / "home-assistant.log").write_text("INFO booted\n", encoding="utf-8")
    (cfg / "home-assistant.log.1").write_text("INFO old\n", encoding="utf-8")
    (cfg / ".hidden.yaml").write_text("hidden: true\n", encoding="utf-8")

    storage = cfg / ".storage"
    storage.mkdir()
    (storage / "auth").write_text('{"users": []}\n', encoding="utf-8")
    (storage / "core.entity_registry.yaml").write_text("secret: true\n", encoding="utf-8")

    packages = cfg / "packages"
    packages.mkdir()
    (packages / "lighting.yml").write_text(
        "# Lighting package\n"
        "input_boolean:\n"
        "  night_mode:\n"
        "    name: Night Mode\n",
        encoding="utf-8",
    )
    (packages / "secrets.yaml").write_text("nested_secret: nope\n", encoding="utf-8")
    return cfg
