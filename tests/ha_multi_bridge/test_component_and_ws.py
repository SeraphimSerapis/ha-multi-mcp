"""Unit tests for component lifecycle, config/options flow, diagnostics, and WS commands."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized

from custom_components.ha_multi_bridge import (
    DOMAIN,
    HaMultiBridgeRuntimeData,
    async_remove_entry,
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.ha_multi_bridge.config_flow import (
    HaMultiBridgeConfigFlow,
    HaMultiBridgeOptionsFlow,
)
from custom_components.ha_multi_bridge.const import (
    BRIDGE_API_VERSION,
    CONF_ALLOW_FILE_EDITS,
    VERSION,
)
from custom_components.ha_multi_bridge.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ha_multi_bridge.supervisor_logs import SupervisorLogsResult

from .conftest import (
    FakeConfigEntry,
    FakeConnection,
    FakeHass,
    FakeUser,
    as_config_entry,
    dispatch_ws_command,
)

COMPONENT_DIR = (
    Path(__file__).resolve().parents[2] / "custom_components" / "ha_multi_bridge"
)


def test_manifest_and_translations_match_ha_2026_12_requirements() -> None:
    """Verify manifest.json fields, optional hassio ordering, and translation files."""
    manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["domain"] == "ha_multi_bridge"
    assert manifest["name"] == "HA Multi MCP Bridge"
    assert manifest["version"] == VERSION
    assert manifest["config_flow"] is True
    assert manifest["single_config_entry"] is True
    assert manifest["integration_type"] == "service"
    assert manifest["iot_class"] == "local_push"
    assert manifest["after_dependencies"] == ["hassio"]
    assert "hassio" not in manifest.get("dependencies", [])
    assert manifest["codeowners"] == ["@seraphimserapis"]
    assert manifest["requirements"] == []

    strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == en
    assert CONF_ALLOW_FILE_EDITS in strings["config"]["step"]["user"]["data"]
    assert CONF_ALLOW_FILE_EDITS in strings["options"]["step"]["init"]["data"]
    assert "single_instance_allowed" in strings["config"]["abort"]


async def test_setup_registers_ws_once_and_reload_updates_runtime_data(config_dir: Path) -> None:
    """WS commands register once in async_setup; setup/unload/options listener manage entry."""
    hass = FakeHass(config_dir, hassio_loaded=False)
    assert await async_setup(hass.as_hass(), {}) is True

    registered = set(hass.data[websocket_api.DOMAIN].keys())
    expected_commands = {
        f"{DOMAIN}/info",
        f"{DOMAIN}/yaml_list",
        f"{DOMAIN}/yaml_read",
        f"{DOMAIN}/yaml_patch",
        f"{DOMAIN}/supervisor_logs",
    }
    assert registered == expected_commands

    entry = FakeConfigEntry(options={CONF_ALLOW_FILE_EDITS: False})
    hass.config_entries.add_entry(entry, loaded=True)

    with patch.object(
        websocket_api, "async_register_command", wraps=websocket_api.async_register_command
    ) as reg_spy:
        assert await async_setup_entry(hass.as_hass(), as_config_entry(entry)) is True
        assert reg_spy.call_count == 0

    assert isinstance(entry.runtime_data, HaMultiBridgeRuntimeData)
    assert entry.runtime_data.config_dir == config_dir
    assert entry.runtime_data.allow_file_edits is False
    assert entry.runtime_data.supervisor_available is False
    assert len(entry.update_listeners) == 1

    # Simulate toggling allow_file_edits via options UI.
    entry.options[CONF_ALLOW_FILE_EDITS] = True
    await entry.update_listeners[0](hass.as_hass(), as_config_entry(entry))
    reloaded_runtime: HaMultiBridgeRuntimeData = as_config_entry(entry).runtime_data
    assert reloaded_runtime.allow_file_edits is True
    assert hass.config_entries.reloaded_ids == [entry.entry_id]

    assert await async_unload_entry(hass.as_hass(), as_config_entry(entry)) is True


async def test_config_flow_and_options_flow(config_dir: Path) -> None:
    """Config flow enforces single_instance_allowed and defaults allow_file_edits to False."""
    hass = FakeHass(config_dir)

    flow = HaMultiBridgeConfigFlow()
    flow.hass = hass.as_hass()
    flow.handler = DOMAIN
    flow.context = {"source": "user"}

    form = await flow.async_step_user(None)
    assert form["type"] == "form"
    assert form["step_id"] == "user"

    created = await flow.async_step_user({})
    assert created["type"] == "create_entry"
    assert created["options"] == {CONF_ALLOW_FILE_EDITS: False}

    # Add the created entry and verify a second setup attempt aborts.
    entry = FakeConfigEntry(options={CONF_ALLOW_FILE_EDITS: False})
    hass.config_entries.add_entry(entry, loaded=True)
    second_flow = HaMultiBridgeConfigFlow()
    second_flow.hass = hass.as_hass()
    second_flow.handler = DOMAIN
    second_flow.context = {"source": "user"}
    aborted = await second_flow.async_step_user(None)
    assert aborted["type"] == "abort"
    assert aborted["reason"] == "single_instance_allowed"

    # Options flow exposes current setting and saves toggled value.
    opt_flow = HaMultiBridgeConfigFlow.async_get_options_flow(as_config_entry(entry))
    assert isinstance(opt_flow, HaMultiBridgeOptionsFlow)
    opt_flow.hass = hass.as_hass()
    opt_flow.handler = entry.entry_id

    opt_form = await opt_flow.async_step_init(None)
    assert opt_form["type"] == "form"
    assert opt_form["step_id"] == "init"

    saved = await opt_flow.async_step_init({CONF_ALLOW_FILE_EDITS: True})
    assert saved["type"] == "create_entry"
    assert saved["data"] == {CONF_ALLOW_FILE_EDITS: True}


@pytest.mark.parametrize(
    "msg",
    [
        {"id": 1, "type": f"{DOMAIN}/info"},
        {"id": 2, "type": f"{DOMAIN}/yaml_list"},
        {"id": 3, "type": f"{DOMAIN}/yaml_read", "path": "configuration.yaml"},
        {
            "id": 4,
            "type": f"{DOMAIN}/yaml_patch",
            "path": "configuration.yaml",
            "if_revision": f"sha256:{'0' * 64}",
            "edits": [{"old": "a", "new": "b"}],
        },
        {"id": 5, "type": f"{DOMAIN}/supervisor_logs", "service": "core"},
    ],
)
async def test_all_ws_commands_require_admin_and_fail_when_unloaded(
    config_dir: Path, msg: dict[str, Any]
) -> None:
    """Every WS command rejects non-admins/anonymous users and fails cleanly if entry unloaded."""
    hass = FakeHass(config_dir)
    await async_setup(hass.as_hass(), {})

    # Non-admin user must raise Unauthorized.
    non_admin = FakeConnection(user=FakeUser(is_admin=False))
    with pytest.raises(Unauthorized):
        await dispatch_ws_command(hass, non_admin, msg)

    # Anonymous connection (user=None) must also raise Unauthorized.
    anon = FakeConnection(user=None)
    with pytest.raises(Unauthorized):
        await dispatch_ws_command(hass, anon, msg)

    # Admin user when config entry is not loaded receives `not_loaded`.
    admin = FakeConnection(user=FakeUser(is_admin=True))
    await dispatch_ws_command(hass, admin, msg)
    assert admin.results == []
    assert len(admin.errors) == 1
    assert admin.errors[0][1] == "not_loaded"


async def test_ws_end_to_end_info_yaml_and_supervisor_logs(config_dir: Path) -> None:
    """Exercise all 5 WS commands end to end with real schema validation."""
    hass = FakeHass(config_dir, hassio_loaded=False)
    await async_setup(hass.as_hass(), {})
    entry = FakeConfigEntry(options={CONF_ALLOW_FILE_EDITS: False})
    hass.config_entries.add_entry(entry, loaded=True)
    await async_setup_entry(hass.as_hass(), as_config_entry(entry))

    admin = FakeConnection(user=FakeUser(is_admin=True))

    # 1. info
    await dispatch_ws_command(hass, admin, {"id": 1, "type": f"{DOMAIN}/info"})
    assert admin.results[-1] == (
        1,
        {
            "version": VERSION,
            "bridge_api": BRIDGE_API_VERSION,
            "allow_file_edits": False,
            "supervisor_available": False,
            "config_dir_name": "config",
        },
    )

    # 2. yaml_list
    await dispatch_ws_command(hass, admin, {"id": 2, "type": f"{DOMAIN}/yaml_list"})
    list_result: dict[str, Any] = admin.results[-1][1]
    files: list[dict[str, Any]] = list_result["files"]
    paths = {str(item["path"]) for item in files}
    assert "configuration.yaml" in paths
    assert "secrets.yaml" not in paths

    # 3. yaml_read
    await dispatch_ws_command(
        hass, admin, {"id": 3, "type": f"{DOMAIN}/yaml_read", "path": "configuration.yaml"}
    )
    read_payload: dict[str, Any] = admin.results[-1][1]
    assert read_payload["path"] == "configuration.yaml"
    assert read_payload["writable"] is False
    revision = str(read_payload["revision"])
    assert revision.startswith("sha256:")
    assert len(revision) == 71

    # 3b. yaml_patch schema rejects malformed if_revision tokens.
    for bad_rev in ("abc", "0" * 64, f"sha256:{'A' * 64}"):
        with pytest.raises(probatio.Invalid):
            await dispatch_ws_command(
                hass,
                admin,
                {
                    "id": 39,
                    "type": f"{DOMAIN}/yaml_patch",
                    "path": "configuration.yaml",
                    "if_revision": bad_rev,
                    "edits": [{"old": "default: info", "new": "default: warning"}],
                },
            )

    # 4. yaml_patch rejected when allow_file_edits is False
    await dispatch_ws_command(
        hass,
        admin,
        {
            "id": 4,
            "type": f"{DOMAIN}/yaml_patch",
            "path": "configuration.yaml",
            "if_revision": revision,
            "edits": [{"old": "default: info", "new": "default: warning"}],
        },
    )
    assert admin.errors[-1][0] == 4
    assert admin.errors[-1][1] == "file_edits_disabled"

    # Enable allow_file_edits and patch cleanly.
    entry.runtime_data.allow_file_edits = True
    with patch(
        "custom_components.ha_multi_bridge.yaml_store.async_check_ha_config_file",
        new=AsyncMock(return_value=None),
    ):
        await dispatch_ws_command(
            hass,
            admin,
            {
                "id": 5,
                "type": f"{DOMAIN}/yaml_patch",
                "path": "configuration.yaml",
                "if_revision": revision,
                "edits": [{"old": "default: info", "new": "default: warning"}],
            },
        )
    patch_payload: dict[str, Any] = admin.results[-1][1]
    assert patch_payload["config_check_ok"] is True
    assert patch_payload["previous_revision"] == revision
    assert str(patch_payload["new_revision"]).startswith("sha256:")
    assert patch_payload["new_revision"] != revision
    assert str(patch_payload["backup_path"]).startswith(".ha_multi_bridge_backups/")

    # 4b. yaml_patch rolls back and returns exact HA error when config check fails
    before_fail_bytes = (config_dir / "configuration.yaml").read_bytes()
    with patch(
        "custom_components.ha_multi_bridge.yaml_store.async_check_ha_config_file",
        new=AsyncMock(return_value="Invalid config for [logger]: bad level"),
    ):
        await dispatch_ws_command(
            hass,
            admin,
            {
                "id": 51,
                "type": f"{DOMAIN}/yaml_patch",
                "path": "configuration.yaml",
                "if_revision": patch_payload["new_revision"],
                "edits": [{"old": "default: warning", "new": "default: not_a_level"}],
            },
        )
    assert admin.errors[-1] == (
        51,
        "config_check_failed",
        "Invalid config for [logger]: bad level",
    )
    assert (config_dir / "configuration.yaml").read_bytes() == before_fail_bytes

    # 5. supervisor_logs degrades cleanly when supervisor_available is False
    await dispatch_ws_command(
        hass,
        admin,
        {"id": 6, "type": f"{DOMAIN}/supervisor_logs", "service": "core", "lines": 50},
    )
    assert admin.errors[-1][0] == 6
    assert admin.errors[-1][1] == "supervisor_unavailable"

    # Invalid service fails with invalid_service even when Supervisor is absent.
    await dispatch_ws_command(
        hass,
        admin,
        {"id": 7, "type": f"{DOMAIN}/supervisor_logs", "service": "../etc/passwd"},
    )
    assert admin.errors[-1][0] == 7
    assert admin.errors[-1][1] == "invalid_service"

    # When Supervisor is available, logs return structured bounded payload.
    entry.runtime_data.supervisor_available = True
    with patch(
        "custom_components.ha_multi_bridge.websocket_api.async_fetch_supervisor_logs",
        new=AsyncMock(
            return_value=SupervisorLogsResult(
                service="core",
                lines=["INFO ready"],
                truncated=False,
                redacted_count=1,
            )
        ),
    ):
        await dispatch_ws_command(
            hass,
            admin,
            {"id": 8, "type": f"{DOMAIN}/supervisor_logs", "service": "core"},
        )
    assert admin.results[-1] == (
        8,
        {
            "service": "core",
            "lines": ["INFO ready"],
            "truncated": False,
            "redacted_count": 1,
        },
    )

    # Schema validation rejects invalid line bounds and booleans.
    for bad_lines in (0, 501, True):
        with pytest.raises(probatio.Invalid):
            await dispatch_ws_command(
                hass,
                admin,
                {
                    "id": 9,
                    "type": f"{DOMAIN}/supervisor_logs",
                    "service": "core",
                    "lines": bad_lines,
                },
            )


async def test_diagnostics_exposes_only_non_sensitive_status(config_dir: Path) -> None:
    """Diagnostics exposes safe metadata only, never file contents or secrets."""
    hass = FakeHass(config_dir, hassio_loaded=True)
    entry = FakeConfigEntry(entry_id="diag_entry", options={CONF_ALLOW_FILE_EDITS: False})
    await async_setup_entry(hass.as_hass(), as_config_entry(entry))

    diag = await async_get_config_entry_diagnostics(hass.as_hass(), as_config_entry(entry))
    assert diag == {
        "version": VERSION,
        "bridge_api": BRIDGE_API_VERSION,
        "entry_id": "diag_entry",
        "allow_file_edits": False,
        "supervisor_available": True,
        "config_dir_name": "config",
    }
    serialized = json.dumps(diag)
    assert "super-secret-value" not in serialized
    assert str(config_dir) not in serialized


async def test_yaml_write_lock_persists_across_reload_and_serializes_patches(
    config_dir: Path,
) -> None:
    """Reloading options preserves the per-entry write lock; only async_remove_entry removes it."""
    hass = FakeHass(config_dir, hassio_loaded=False)
    await async_setup(hass.as_hass(), {})
    entry = FakeConfigEntry(entry_id="lock_entry", options={CONF_ALLOW_FILE_EDITS: True})
    hass.config_entries.add_entry(entry, loaded=True)
    await async_setup_entry(hass.as_hass(), as_config_entry(entry))

    lock_key = str(config_dir)
    original_lock = entry.runtime_data.yaml_write_lock
    assert hass.data[DOMAIN][lock_key] is original_lock

    admin = FakeConnection(user=FakeUser(is_admin=True))
    await dispatch_ws_command(
        hass, admin, {"id": 1, "type": f"{DOMAIN}/yaml_read", "path": "dashboard.yaml"}
    )
    rev1 = str(admin.results[-1][1]["revision"])

    first_in_checker = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def _coordinated_checker(_hass_arg: HomeAssistant) -> str | None:
        if not first_in_checker.is_set():
            order.append("first_start")
            first_in_checker.set()
            await release_first.wait()
            order.append("first_end")
        else:
            order.append("second_start")
        return None

    handlers: dict[str, tuple[Any, Any]] = hass.data[websocket_api.DOMAIN]
    patch_handler, patch_schema = handlers[f"{DOMAIN}/yaml_patch"]

    with patch(
        "custom_components.ha_multi_bridge.yaml_store.async_check_ha_config_file",
        new=_coordinated_checker,
    ):
        msg1 = patch_schema(
            {
                "id": 10,
                "type": f"{DOMAIN}/yaml_patch",
                "path": "dashboard.yaml",
                "if_revision": rev1,
                "edits": [{"old": "title: Overview", "new": "title: Step 1"}],
            }
        )
        patch_handler(hass.as_hass(), admin, msg1)
        await first_in_checker.wait()
        assert original_lock.locked() is True

        # Simulate OptionsFlow reload mid-patch: unload + setup must reuse the exact same lock.
        assert await async_unload_entry(hass.as_hass(), as_config_entry(entry)) is True
        assert lock_key in hass.data[DOMAIN]
        assert await async_setup_entry(hass.as_hass(), as_config_entry(entry)) is True
        assert entry.runtime_data.yaml_write_lock is original_lock
        assert entry.runtime_data.yaml_write_lock.locked() is True

        # Launch a second concurrent patch after reload; it must wait for the first to finish.
        msg2 = patch_schema(
            {
                "id": 11,
                "type": f"{DOMAIN}/yaml_patch",
                "path": "dashboard.yaml",
                "if_revision": rev1,
                "edits": [{"old": "title: Overview", "new": "title: Step 2"}],
            }
        )
        patch_handler(hass.as_hass(), admin, msg2)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert order == ["first_start"]

        release_first.set()
        await hass.async_drain_tasks()

    # First patch succeeded; second ran strictly after release and hit revision_mismatch.
    assert order == ["first_start", "first_end"]
    assert any(msg_id == 10 and res["config_check_ok"] is True for msg_id, res in admin.results)
    assert any(msg_id == 11 and code == "revision_mismatch" for msg_id, code, _ in admin.errors)

    # Removing the config entry cleans up the persistent lock from hass.data.
    await async_remove_entry(hass.as_hass(), as_config_entry(entry))
    assert DOMAIN not in hass.data


async def test_remove_and_readd_entry_shares_yaml_lock_while_patch_active(
    config_dir: Path,
) -> None:
    """Removing and re-adding the config entry mid-patch must share the config_dir write lock."""
    hass = FakeHass(config_dir, hassio_loaded=False)
    await async_setup(hass.as_hass(), {})
    entry1 = FakeConfigEntry(
        entry_id="entry-old",
        options={CONF_ALLOW_FILE_EDITS: True},
    )
    hass.config_entries.add_entry(entry1, loaded=True)
    assert await async_setup_entry(hass.as_hass(), as_config_entry(entry1)) is True
    lock1 = entry1.runtime_data.yaml_write_lock

    admin = FakeConnection(user=FakeUser(is_admin=True))
    await dispatch_ws_command(
        hass, admin, {"id": 1, "type": f"{DOMAIN}/yaml_read", "path": "dashboard.yaml"}
    )
    rev1 = str(admin.results[-1][1]["revision"])

    first_in_checker = asyncio.Event()
    release_first = asyncio.Event()

    async def _gated_checker(_h: HomeAssistant) -> str | None:
        first_in_checker.set()
        await release_first.wait()
        return None

    handlers: dict[str, tuple[Any, Any]] = hass.data[websocket_api.DOMAIN]
    patch_handler, patch_schema = handlers[f"{DOMAIN}/yaml_patch"]

    with patch(
        "custom_components.ha_multi_bridge.yaml_store.async_check_ha_config_file",
        new=_gated_checker,
    ):
        patch_handler(
            hass.as_hass(),
            admin,
            patch_schema(
                {
                    "id": 20,
                    "type": f"{DOMAIN}/yaml_patch",
                    "path": "dashboard.yaml",
                    "if_revision": rev1,
                    "edits": [{"old": "title: Overview", "new": "title: Entry1"}],
                }
            ),
        )
        await first_in_checker.wait()
        assert lock1.locked() is True

        # Remove entry1 and re-add entry2 with a brand-new entry_id while patch 20 is active.
        assert await async_unload_entry(hass.as_hass(), as_config_entry(entry1)) is True
        await async_remove_entry(hass.as_hass(), as_config_entry(entry1))
        entry2 = FakeConfigEntry(
            entry_id="entry-new",
            options={CONF_ALLOW_FILE_EDITS: True},
        )
        hass.config_entries.add_entry(entry2, loaded=True)
        assert await async_setup_entry(hass.as_hass(), as_config_entry(entry2)) is True
        assert entry2.runtime_data.yaml_write_lock is lock1
        assert entry2.runtime_data.yaml_write_lock.locked() is True

        release_first.set()
        await hass.async_drain_tasks()

    assert any(msg_id == 20 and res["config_check_ok"] is True for msg_id, res in admin.results)
    await async_remove_entry(hass.as_hass(), as_config_entry(entry2))
    assert DOMAIN not in hass.data
