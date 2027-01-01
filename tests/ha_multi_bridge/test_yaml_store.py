"""Unit tests for safe YAML inspection, containment, key blocking, and rollback."""

from __future__ import annotations

import asyncio
import glob
import hashlib
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_multi_bridge import yaml_store
from custom_components.ha_multi_bridge.const import (
    BACKUP_DIR_NAME,
    MAX_BACKUPS_PER_FILE,
    MAX_YAML_FILE_BYTES,
)
from custom_components.ha_multi_bridge.yaml_store import (
    YamlEdit,
    YamlStoreError,
    async_patch_yaml_file,
    list_yaml_files,
    read_yaml_file,
)

from .conftest import FakeHass


def test_list_yaml_files_excludes_blocked_and_marks_ui_owned(config_dir: Path) -> None:
    """List returns safe YAML/YML files only, excluding hidden, secrets, db, and log files."""
    entries = list_yaml_files(config_dir, allow_file_edits=True)
    by_path = {entry.path: entry for entry in entries}

    assert set(by_path) == {
        "automations.yaml",
        "configuration.yaml",
        "dashboard.yaml",
        "logbook.yaml",
        "packages/lighting.yml",
        "scenes.yaml",
        "scripts.yaml",
        "sensors.yaml",
    }

    assert by_path["configuration.yaml"].writable is True
    assert by_path["configuration.yaml"].read_only_reason is None
    assert by_path["packages/lighting.yml"].writable is True
    assert by_path["logbook.yaml"].writable is True
    assert by_path["dashboard.yaml"].writable is True

    for ui_file in ("automations.yaml", "scripts.yaml", "scenes.yaml"):
        assert by_path[ui_file].writable is False
        assert by_path[ui_file].read_only_reason == "ui_owned_file"

    ro_entries = {e.path: e for e in list_yaml_files(config_dir, allow_file_edits=False)}
    assert ro_entries["configuration.yaml"].writable is False
    assert ro_entries["configuration.yaml"].read_only_reason == "file_edits_disabled"
    assert ro_entries["automations.yaml"].read_only_reason == "ui_owned_file"


@pytest.mark.parametrize(
    ("bad_path", "expected_code"),
    [
        ("", "invalid_path"),
        ("   ", "invalid_path"),
        ("../outside.yaml", "invalid_path"),
        ("packages/../../etc/passwd.yaml", "invalid_path"),
        ("/etc/passwd.yaml", "invalid_path"),
        ("configuration.yaml\x00.txt", "invalid_path"),
        ("packages\\lighting.yml", "invalid_path"),
        ("C:/configuration.yaml", "invalid_path"),
        ("packages//lighting.yml", "invalid_path"),
        ("./configuration.yaml", "invalid_path"),
        (".storage/auth", "path_blocked"),
        (".storage/core.entity_registry.yaml", "path_blocked"),
        (".hidden.yaml", "path_blocked"),
        (".ha_multi_bridge_backups/configuration.yaml.bak", "path_blocked"),
        ("secrets.yaml", "path_blocked"),
        ("SECRETS.YAML", "path_blocked"),
        ("packages/secrets.yaml", "path_blocked"),
        ("home-assistant_v2.db", "path_blocked"),
        ("home-assistant_v2.db-wal", "path_blocked"),
        ("home-assistant.log", "path_blocked"),
        ("home-assistant.log.1", "path_blocked"),
        ("fake.db.yaml", "path_blocked"),
        ("fake.log.yaml", "path_blocked"),
        ("notes.txt", "path_blocked"),
    ],
)
def test_read_rejects_traversal_and_blocklisted_paths(
    config_dir: Path, bad_path: str, expected_code: str
) -> None:
    """Path traversal, null bytes, hidden files, secrets, DBs, logs, and non-YAML are blocked."""
    with pytest.raises(YamlStoreError) as exc_info:
        read_yaml_file(config_dir, bad_path, allow_file_edits=False)
    assert exc_info.value.code == expected_code


async def test_symlink_escapes_and_internal_blocked_targets_rejected(
    config_dir: Path, tmp_path: Path
) -> None:
    """Symlinks escaping config_dir or pointing to blocked files fail on read and write."""
    outside_file = tmp_path / "outside.yaml"
    outside_file.write_text("outside: true\n", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.yaml").write_text("nested: true\n", encoding="utf-8")

    (config_dir / "escape.yaml").symlink_to(outside_file)
    (config_dir / "broken_escape.yaml").symlink_to(tmp_path / "missing_outside.yaml")
    (config_dir / "escape_dir").symlink_to(outside_dir)
    (config_dir / "sneaky_secrets.yaml").symlink_to(config_dir / "secrets.yaml")
    (config_dir / "sneaky_storage").symlink_to(config_dir / ".storage")
    (config_dir / "internal_link.yaml").symlink_to(config_dir / "sensors.yaml")

    # Escaping/blocked symlinks must never appear in yaml_list.
    listed_paths = {e.path for e in list_yaml_files(config_dir, allow_file_edits=True)}
    assert "escape.yaml" not in listed_paths
    assert "broken_escape.yaml" not in listed_paths
    assert "escape_dir/nested.yaml" not in listed_paths
    assert "sneaky_secrets.yaml" not in listed_paths
    assert "sneaky_storage/core.entity_registry.yaml" not in listed_paths

    for symlink_path in (
        "escape.yaml",
        "broken_escape.yaml",
        "escape_dir/nested.yaml",
        "sneaky_secrets.yaml",
        "sneaky_storage/core.entity_registry.yaml",
    ):
        with pytest.raises(YamlStoreError) as exc_info:
            read_yaml_file(config_dir, symlink_path, allow_file_edits=True)
        assert exc_info.value.code == "path_blocked"

    # Even an intra-config symlink to a readable YAML file must not be writable.
    read_res = read_yaml_file(config_dir, "internal_link.yaml", allow_file_edits=True)
    assert read_res.writable is False
    assert read_res.read_only_reason == "symlink_not_writable"

    hass = FakeHass(config_dir)
    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "internal_link.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo2:")],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "read_only"


def test_file_size_limit_enforced_at_512_kib(config_dir: Path) -> None:
    """Files up to 512 KiB succeed; 512 KiB + 1 byte is rejected."""
    exact_limit = config_dir / "exact.yaml"
    prefix = "key: '"
    suffix = "'\n"
    exact_payload = prefix + ("a" * (MAX_YAML_FILE_BYTES - len(prefix) - len(suffix))) + suffix
    assert len(exact_payload.encode("utf-8")) == MAX_YAML_FILE_BYTES
    exact_limit.write_text(exact_payload, encoding="utf-8")

    ok = read_yaml_file(config_dir, "exact.yaml", allow_file_edits=True)
    assert ok.size_bytes == MAX_YAML_FILE_BYTES

    too_big = config_dir / "too_big.yaml"
    too_big.write_bytes(b"a" * (MAX_YAML_FILE_BYTES + 1))

    with pytest.raises(YamlStoreError) as exc_info:
        read_yaml_file(config_dir, "too_big.yaml", allow_file_edits=True)
    assert exc_info.value.code == "file_too_large"


@pytest.mark.parametrize("ui_file", ["automations.yaml", "scripts.yaml", "scenes.yaml"])
async def test_ui_owned_files_are_readable_but_write_blocked(
    config_dir: Path, ui_file: str
) -> None:
    """automations.yaml, scripts.yaml, and scenes.yaml can be read but never patched."""
    read_res = read_yaml_file(config_dir, ui_file, allow_file_edits=True)
    assert read_res.writable is False
    assert read_res.read_only_reason == "ui_owned_file"

    hass = FakeHass(config_dir)
    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            ui_file,
            read_res.revision,
            [YamlEdit(old=read_res.content[:4], new="# xx")],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "read_only"


async def test_raw_text_patch_preserves_comments_and_all_ha_tags(config_dir: Path) -> None:
    """Raw text patching preserves comments, formatting, !secret, and all HA !include tags."""
    target = config_dir / "all_tags.yaml"
    original = (
        "# Top comment must stay intact\n"
        "logger:\n"
        "  default: info  # inline comment\n"
        "secret_val: !secret my_secret\n"
        "env_val: !env_var MY_ENV fallback\n"
        "input_val: !input target_entity\n"
        "inc_one: !include sensors.yaml\n"
        "inc_list: !include_dir_list dir_a\n"
        "inc_named: !include_dir_named dir_b\n"
        "inc_mlist: !include_dir_merge_list dir_c\n"
        "inc_mnamed: !include_dir_merge_named dir_d\n"
    )
    target.write_text(original, encoding="utf-8")

    read_res = read_yaml_file(config_dir, "all_tags.yaml", allow_file_edits=True)
    expected_orig_rev = f"sha256:{hashlib.sha256(original.encode('utf-8')).hexdigest()}"
    assert read_res.revision == expected_orig_rev

    hass = FakeHass(config_dir)
    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "all_tags.yaml",
        read_res.revision,
        [YamlEdit(old="  default: info  # inline comment", new="  default: warning  # updated")],
        config_checker=_ok_checker,
    )

    assert patch_res.config_check_ok is True
    assert patch_res.previous_revision == expected_orig_rev
    assert patch_res.backup_path.startswith(f"{BACKUP_DIR_NAME}/")
    assert ":" not in Path(patch_res.backup_path).name
    updated = target.read_text(encoding="utf-8")
    assert updated == original.replace(
        "  default: info  # inline comment",
        "  default: warning  # updated",
    )
    assert patch_res.new_revision == f"sha256:{hashlib.sha256(updated.encode('utf-8')).hexdigest()}"
    # Backup directory must stay excluded from yaml_list.
    listed = {entry.path for entry in list_yaml_files(config_dir, allow_file_edits=True)}
    assert not any(path.startswith(BACKUP_DIR_NAME) for path in listed)


async def test_unrelated_edit_succeeds_when_file_already_has_http(config_dir: Path) -> None:
    """Editing an unrelated section succeeds even when configuration.yaml already has http:."""
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "configuration.yaml",
        read_res.revision,
        [YamlEdit(old="logger:\n  default: info", new="logger:\n  default: warning")],
        config_checker=_ok_checker,
    )
    assert patch_res.config_check_ok is True
    content = (config_dir / "configuration.yaml").read_text(encoding="utf-8")
    assert "default: warning" in content
    assert "api_token: !secret api_token" in content
    assert "use_x_forwarded_for: true" in content


@pytest.mark.parametrize(
    ("target_file", "old_snippet", "new_snippet"),
    [
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\nshell_command:\n  pwn: id",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            (
                "logger:\n  default: info\ncommand_line:\n"
                "  - sensor:\n      name: x\n      command: id"
            ),
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\ncommand_line labeled:\n  - sensor:\n      command: id",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\npython_script: {}",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\nrest_command:\n  call:\n    url: http://127.0.0.1",
        ),
        (
            "configuration.yaml",
            "use_x_forwarded_for: true",
            "use_x_forwarded_for: false",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\nauth_providers:\n  - type: trusted_networks",
        ),
        (
            "configuration.yaml",
            "homeassistant:\n  packages: !include_dir_named packages",
            "homeassistant:\n  packages: !include_dir_named packages\n"
            "  auth_providers:\n    - type: trusted_networks",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\n_anchor: &evil\n  shell_command:\n    x: id\n<<: *evil",
        ),
        (
            "packages/lighting.yml",
            "input_boolean:\n  night_mode:\n    name: Night Mode",
            "input_boolean:\n  night_mode:\n    name: Night Mode\n"
            "pkg_hidden:\n  shell_command:\n    x: id",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: Overview\nnested:\n  deeper:\n    - shell_command foo:\n        x: id",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            (
                "title: Overview\nitems:\n  - sub:\n      command_line labeled:\n"
                "        - sensor:\n            command: id"
            ),
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\nHTTP:\n  server_port: 9999",
        ),
        (
            "configuration.yaml",
            "homeassistant:\n  packages: !include_dir_named packages",
            "homeassistant:\n  packages:\n    smuggled: !include groups.yaml",
        ),
        (
            "configuration.yaml",
            "homeassistant:\n  packages: !include_dir_named packages",
            "homeassistant:\n  packages: !include_dir_named evil_packages",
        ),
        (
            "configuration.yaml",
            "homeassistant:\n  packages: !include_dir_named packages",
            "homeassistant: !include groups.yaml",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: Overview\npackages:\n  smuggled: !include groups.yaml",
        ),
        (
            "packages/lighting.yml",
            "input_boolean:\n  night_mode:\n    name: Night Mode",
            "input_boolean:\n  night_mode:\n    name: Night Mode\n"
            "smuggled: !include ../groups.yaml",
        ),
    ],
)
async def test_dangerous_yaml_keys_blocked_on_write(
    config_dir: Path,
    target_file: str,
    old_snippet: str,
    new_snippet: str,
) -> None:
    """Any patch introducing or modifying blocked keys or guarded !include* tags is rejected."""
    read_res = read_yaml_file(config_dir, target_file, allow_file_edits=True)
    before_bytes = (config_dir / target_file).read_bytes()
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            target_file,
            read_res.revision,
            [YamlEdit(old=old_snippet, new=new_snippet)],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert (config_dir / target_file).read_bytes() == before_bytes


async def test_benign_homeassistant_edit_preserving_existing_tags_allowed(
    config_dir: Path,
) -> None:
    """Safe homeassistant edits preserving existing !include and !secret tags work."""
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "configuration.yaml",
        read_res.revision,
        [
            YamlEdit(
                old="homeassistant:\n  packages: !include_dir_named packages",
                new=(
                    "homeassistant:\n  name: Home\n  packages: !include_dir_named packages"
                ),
            )
        ],
        config_checker=_ok_checker,
    )
    assert patch_res.config_check_ok is True
    updated = (config_dir / "configuration.yaml").read_text(encoding="utf-8")
    assert "name: Home" in updated
    assert "api_token: !secret api_token" in updated
    assert "sensor: !include sensors.yaml" in updated


@pytest.mark.parametrize(
    ("target_file", "old_snippet", "new_snippet"),
    [
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: !secret foo",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: !env_var SECRET_ENV",
        ),
        (
            "configuration.yaml",
            "logger:\n  default: info",
            "logger:\n  default: info\ngroup: !include groups.yaml",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: !include secrets.yaml",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: Overview\n!secret leaked_key: bar",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: Overview\n!env_var LEAKED_ENV: bar",
        ),
        (
            "dashboard.yaml",
            "title: Overview",
            "title: Overview\n!include sensors.yaml: bar",
        ),
        (
            "configuration.yaml",
            "api_token: !secret api_token",
            "api_token: !secret other_secret",
        ),
        (
            "configuration.yaml",
            "api_token: !secret api_token\n",
            "",
        ),
        (
            "configuration.yaml",
            "sensor: !include sensors.yaml",
            "sensor: !include other.yaml",
        ),
    ],
)
async def test_guarded_tags_blocked_everywhere_as_values_and_keys(
    config_dir: Path,
    target_file: str,
    old_snippet: str,
    new_snippet: str,
) -> None:
    """Introducing, modifying, or removing !secret/!env_var/!include* anywhere fails closed."""
    read_res = read_yaml_file(config_dir, target_file, allow_file_edits=True)
    before_bytes = (config_dir / target_file).read_bytes()
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            target_file,
            read_res.revision,
            [YamlEdit(old=old_snippet, new=new_snippet)],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert (config_dir / target_file).read_bytes() == before_bytes


async def test_config_check_failed_redacts_voluptuous_got_and_secrets(config_dir: Path) -> None:
    """Config check errors scrub Voluptuous 'got ...' echoed values and redact secret tokens."""
    target = config_dir / "configuration.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    async def _leaky_checker(_hass_arg: HomeAssistant) -> str | None:
        return (
            "Invalid config for [logger]: value not allowed @ data['logger']['default']. "
            "Got 'CANARY_RESOLVED_SECRET_1'\n"
            "Invalid config for [sensor]: bad value, got {'token': 'CANARY_DICT_SECRET_2'}\n"
            "Auth header Authorization: Bearer CANARY_BEARER_3 password=CANARY_PW_4"
        )

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [YamlEdit(old="default: info", new="default: bad")],
            config_checker=_leaky_checker,
        )

    assert exc_info.value.code == "config_check_failed"
    msg = exc_info.value.message
    assert "Invalid config for [logger]" in msg
    assert "got [REDACTED]" in msg
    assert "Bearer [REDACTED]" in msg
    for canary in (
        "CANARY_RESOLVED_SECRET_1",
        "CANARY_DICT_SECRET_2",
        "CANARY_BEARER_3",
        "CANARY_PW_4",
    ):
        assert canary not in msg
    assert target.read_bytes() == original_bytes

    # Also verify rollback_conflict sanitizes check_error when file changed externally.
    external_bytes = b"logger:\n  default: external\n"

    async def _leaky_clobber_checker(_hass_arg: HomeAssistant) -> str | None:
        target.write_bytes(external_bytes)
        return "Invalid config for [logger]: got 'CANARY_CONFLICT_SECRET_5'"

    with pytest.raises(YamlStoreError) as conflict_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [YamlEdit(old="default: info", new="default: bad2")],
            config_checker=_leaky_clobber_checker,
        )
    assert conflict_exc.value.code == "rollback_conflict"
    assert "CANARY_CONFLICT_SECRET_5" not in conflict_exc.value.message
    assert "got [REDACTED]" in conflict_exc.value.message


async def test_yaml_alias_dag_bomb_rejected_within_budget(config_dir: Path) -> None:
    """A 30-level YAML alias-DAG bomb fails fast with invalid_yaml instead of hanging."""
    target = config_dir / "dashboard.yaml"
    before_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "dashboard.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    lines = ["title: Overview", "a0: &a0 [1, 1]"]
    for level in range(1, 30):
        lines.append(f"a{level}: &a{level} [*a{level - 1}, *a{level - 1}]")
    bomb_snippet = "\n".join(lines)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "dashboard.yaml",
            read_res.revision,
            [YamlEdit(old="title: Overview", new=bomb_snippet)],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "invalid_yaml"
    assert "node budget" in exc_info.value.message
    assert target.read_bytes() == before_bytes


async def test_double_cancellation_during_rollback_waits_for_completion(config_dir: Path) -> None:
    """Repeated cancellations during rollback wait until rollback thread finishes writing."""
    target = config_dir / "sensors.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    loop = asyncio.get_running_loop()
    entered_checker = asyncio.Event()
    rollback_entered = asyncio.Event()
    allow_rollback_finish = threading.Event()
    rollback_finished = threading.Event()
    real_rollback = yaml_store._rollback_if_unchanged_sync

    def _slow_rollback(prepared: yaml_store._PreparedPatch) -> None:
        loop.call_soon_threadsafe(rollback_entered.set)
        allow_rollback_finish.wait(timeout=5.0)
        real_rollback(prepared)
        rollback_finished.set()

    async def _blocking_checker(_hass_arg: HomeAssistant) -> str | None:
        entered_checker.set()
        await asyncio.sleep(10)
        return None

    with patch.object(yaml_store, "_rollback_if_unchanged_sync", side_effect=_slow_rollback):
        patch_task = asyncio.create_task(
            async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                "sensors.yaml",
                read_res.revision,
                [YamlEdit(old="demo:", new="demo_double_cancel:")],
                config_checker=_blocking_checker,
            )
        )
        await entered_checker.wait()
        # First cancellation interrupts config_checker and starts rollback.
        patch_task.cancel()
        await rollback_entered.wait()

        # Second and third cancellations arrive while rollback thread is still running.
        patch_task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        patch_task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert patch_task.done() is False
        assert rollback_finished.is_set() is False

        # Release rollback thread; patch_task must finish rollback before raising CancelledError.
        allow_rollback_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await patch_task

    assert rollback_finished.is_set() is True
    assert target.read_bytes() == original_bytes

    # Also verify cancellation during the check_error rollback path waits for completion.
    rollback_entered.clear()
    allow_rollback_finish.clear()
    rollback_finished.clear()

    async def _failing_checker(_hass_arg: HomeAssistant) -> str | None:
        return "Simulated invalid config"

    with patch.object(yaml_store, "_rollback_if_unchanged_sync", side_effect=_slow_rollback):
        patch_task2 = asyncio.create_task(
            async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                "sensors.yaml",
                read_res.revision,
                [YamlEdit(old="demo:", new="demo_err_cancel:")],
                config_checker=_failing_checker,
            )
        )
        await rollback_entered.wait()

        patch_task2.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert patch_task2.done() is False
        assert rollback_finished.is_set() is False

        allow_rollback_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await patch_task2

    assert rollback_finished.is_set() is True
    assert target.read_bytes() == original_bytes


async def test_unsafe_python_tag_and_duplicate_key_smuggling_rejected(config_dir: Path) -> None:
    """Unsafe YAML tags (!!python/...) and newly introduced duplicate keys are rejected."""
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [
                YamlEdit(
                    old="default: info",
                    new="default: !!python/object/apply:os.system ['id']",
                )
            ],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "invalid_yaml"

    with pytest.raises(YamlStoreError) as exc_info2:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [
                YamlEdit(
                    old="logger:\n  default: info",
                    new="logger:\n  default: info\nhttp:\n  server_port: 9999",
                )
            ],
            config_checker=_ok_checker,
        )
    assert exc_info2.value.code in {"invalid_yaml", "dangerous_key"}


async def test_revision_conflict_and_ambiguous_or_missing_edits(config_dir: Path) -> None:
    """Patch fails cleanly on stale if_revision, missing old text, or ambiguous multi-match."""
    target = config_dir / "dup.yaml"
    target.write_text("a: value\nb: value\n", encoding="utf-8")
    read_res = read_yaml_file(config_dir, "dup.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as stale_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "dup.yaml",
            f"sha256:{'0' * 64}",
            [YamlEdit(old="a: value", new="a: changed")],
            config_checker=_ok_checker,
        )
    assert stale_exc.value.code == "revision_mismatch"

    for bad_rev in ("0" * 64, "sha256:short", f"sha256:{'A' * 64}", f"md5:{'0' * 64}"):
        with pytest.raises(YamlStoreError) as bad_rev_exc:
            await async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                "dup.yaml",
                bad_rev,
                [YamlEdit(old="a: value", new="a: changed")],
                config_checker=_ok_checker,
            )
        assert bad_rev_exc.value.code == "invalid_revision"

    with pytest.raises(YamlStoreError) as missing_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "dup.yaml",
            read_res.revision,
            [YamlEdit(old="nonexistent", new="x")],
            config_checker=_ok_checker,
        )
    assert missing_exc.value.code == "edit_failed"

    with pytest.raises(YamlStoreError) as dup_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "dup.yaml",
            read_res.revision,
            [YamlEdit(old="value", new="changed")],
            config_checker=_ok_checker,
        )
    assert dup_exc.value.code == "edit_failed"


async def test_transactional_rollback_on_ha_config_check_failure(config_dir: Path) -> None:
    """Failed HA config check automatically restores original bytes and returns exact error."""
    target = config_dir / "configuration.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    observed_during_check: list[str] = []

    async def _failing_checker(hass_arg: HomeAssistant) -> str | None:
        observed_during_check.append(target.read_text(encoding="utf-8"))
        return "Integration error: invalid_domain - Integration 'invalid_domain' not found."

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [YamlEdit(old="logger:\n  default: info", new="invalid_domain:\n  foo: bar")],
            config_checker=_failing_checker,
        )

    assert exc_info.value.code == "config_check_failed"
    assert "invalid_domain" in exc_info.value.message
    assert observed_during_check
    assert "invalid_domain:" in observed_during_check[0]
    # File must be restored byte-for-byte to original content.
    assert target.read_bytes() == original_bytes


async def test_transactional_rollback_when_config_checker_raises(config_dir: Path) -> None:
    """Unexpected exception in HA config checker still rolls back to original bytes."""
    target = config_dir / "sensors.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    async def _crashing_checker(hass_arg: HomeAssistant) -> str | None:
        raise RuntimeError("checker boom")

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_changed:")],
            config_checker=_crashing_checker,
        )
    assert exc_info.value.code == "config_check_failed"
    assert "checker boom" in exc_info.value.message
    assert target.read_bytes() == original_bytes


async def test_transactional_rollback_on_cancelled_error(config_dir: Path) -> None:
    """Task cancellation during HA config check restores original bytes and re-raises."""
    target = config_dir / "sensors.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    entered_checker = asyncio.Event()
    never_finish = asyncio.Event()

    async def _blocking_checker(hass_arg: HomeAssistant) -> str | None:
        assert "demo_cancelled:" in target.read_text(encoding="utf-8")
        entered_checker.set()
        await never_finish.wait()
        return None

    patch_task = asyncio.create_task(
        async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_cancelled:")],
            config_checker=_blocking_checker,
        )
    )
    await entered_checker.wait()
    patch_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await patch_task

    assert target.read_bytes() == original_bytes


async def test_backup_pruning_caps_at_20_per_file(config_dir: Path) -> None:
    """Per-file backup retention never exceeds MAX_BACKUPS_PER_FILE (20)."""
    target = config_dir / "counter.yaml"
    target.write_text("count: 0\n", encoding="utf-8")
    hass = FakeHass(config_dir)

    for idx in range(MAX_BACKUPS_PER_FILE + 5):
        current = read_yaml_file(config_dir, "counter.yaml", allow_file_edits=True)
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "counter.yaml",
            current.revision,
            [YamlEdit(old=f"count: {idx}", new=f"count: {idx + 1}")],
            config_checker=_ok_checker,
        )

    backup_dir = config_dir / BACKUP_DIR_NAME
    backups = list(backup_dir.glob("counter.yaml.*.bak"))
    assert len(backups) == MAX_BACKUPS_PER_FILE


async def test_backup_glob_escaping_protects_unrelated_files(config_dir: Path) -> None:
    """Filenames with glob metacharacters ([], ?, *) only prune their own backups."""
    hass = FakeHass(config_dir)
    unrelated_1 = config_dir / "sensor1.yaml"
    unrelated_1.write_text("val: 0\n", encoding="utf-8")
    bracket_file = config_dir / "sensor[1].yaml"
    bracket_file.write_text("val: 0\n", encoding="utf-8")
    unrelated_q = config_dir / "roomA.yaml"
    unrelated_q.write_text("val: 0\n", encoding="utf-8")
    question_file = config_dir / "room?.yaml"
    question_file.write_text("val: 0\n", encoding="utf-8")

    # Seed 2 backups each for sensor1.yaml and roomA.yaml.
    for fname in ("sensor1.yaml", "roomA.yaml"):
        for idx in range(2):
            cur = read_yaml_file(config_dir, fname, allow_file_edits=True)
            await async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                fname,
                cur.revision,
                [YamlEdit(old=f"val: {idx}", new=f"val: {idx + 1}")],
                config_checker=_ok_checker,
            )

    # Patch sensor[1].yaml and room?.yaml past MAX_BACKUPS_PER_FILE.
    for fname in ("sensor[1].yaml", "room?.yaml"):
        for idx in range(MAX_BACKUPS_PER_FILE + 2):
            cur = read_yaml_file(config_dir, fname, allow_file_edits=True)
            await async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                fname,
                cur.revision,
                [YamlEdit(old=f"val: {idx}", new=f"val: {idx + 1}")],
                config_checker=_ok_checker,
            )

    backup_dir = config_dir / BACKUP_DIR_NAME
    assert len(list(backup_dir.glob(f"{glob.escape('sensor1.yaml')}.*.bak"))) == 2
    assert len(list(backup_dir.glob(f"{glob.escape('roomA.yaml')}.*.bak"))) == 2
    assert (
        len(list(backup_dir.glob(f"{glob.escape('sensor[1].yaml')}.*.bak")))
        == MAX_BACKUPS_PER_FILE
    )
    assert (
        len(list(backup_dir.glob(f"{glob.escape('room?.yaml')}.*.bak")))
        == MAX_BACKUPS_PER_FILE
    )


async def test_patch_skips_rollback_if_modified_externally_during_check(
    config_dir: Path,
) -> None:
    """Rollback must not clobber out-of-band external edits written during config check."""
    target = config_dir / "sensors.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)
    external_bytes = b"sensor:\n  - platform: external_edit\n"

    async def _clobbering_failing_checker(_hass: HomeAssistant) -> str | None:
        target.write_bytes(external_bytes)
        return "Simulated invalid config"

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_bad:")],
            config_checker=_clobbering_failing_checker,
        )

    assert exc_info.value.code == "rollback_conflict"
    assert target.read_bytes() == external_bytes
    backups = list((config_dir / BACKUP_DIR_NAME).glob("sensors.yaml.*.bak"))
    assert backups
    assert backups[-1].read_bytes() == original_bytes


async def test_patch_cancelled_skips_rollback_if_modified_externally(
    config_dir: Path,
) -> None:
    """Cancellation rollback must not overwrite an external edit made while checking."""
    target = config_dir / "sensors.yaml"
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)
    external_bytes = b"sensor:\n  - platform: concurrent_human_edit\n"
    entered_checker = asyncio.Event()

    async def _blocking_clobber_checker(_hass: HomeAssistant) -> str | None:
        target.write_bytes(external_bytes)
        entered_checker.set()
        await asyncio.sleep(10)
        return None

    patch_task = asyncio.create_task(
        async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_cancelled:")],
            config_checker=_blocking_clobber_checker,
        )
    )
    await entered_checker.wait()
    patch_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await patch_task

    assert target.read_bytes() == external_bytes


async def test_tagged_unhashable_key_raises_invalid_yaml_and_input_tag_guarded(
    config_dir: Path,
) -> None:
    """Tagged unhashable mapping keys raise YamlStoreError(invalid_yaml) and !input is guarded."""
    target = config_dir / "sensors.yaml"
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_unhash:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="? !include {a: [1, 2]}\n: bad\ndemo:")],
            config_checker=_ok_checker,
        )
    assert exc_unhash.value.code == "invalid_yaml"

    with pytest.raises(YamlStoreError) as exc_input:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="  demo:", new="  injected: !input sneaky\n  demo:")],
            config_checker=_ok_checker,
        )
    assert exc_input.value.code == "dangerous_key"

    # Backup files must be created owner-only (0600) inside 0700 backup dir.
    ok_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "sensors.yaml",
        read_res.revision,
        [YamlEdit(old="demo:", new="demo_ok:")],
        config_checker=_ok_checker,
    )
    backup_file = config_dir / ok_res.backup_path
    assert (backup_file.stat().st_mode & 0o777) == 0o600
    assert ((config_dir / BACKUP_DIR_NAME).stat().st_mode & 0o777) == 0o700
    assert target.read_text(encoding="utf-8").count("demo_ok:") == 1


async def test_cancellation_during_prepare_waits_and_rolls_back(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while _prepare_and_write_patch_sync runs still rolls back the written patch."""
    import threading

    from custom_components.ha_multi_bridge import yaml_store as ys

    target = config_dir / "sensors.yaml"
    original_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    entered_prep = threading.Event()
    release_prep = threading.Event()
    orig_prep = ys._prepare_and_write_patch_sync

    def _slow_prep(
        cfg_dir: Path,
        raw_p: str,
        if_rev: str,
        ed: list[YamlEdit],
    ) -> ys._PreparedPatch:
        entered_prep.set()
        release_prep.wait(timeout=5.0)
        return orig_prep(cfg_dir, raw_p, if_rev, ed)

    monkeypatch.setattr(ys, "_prepare_and_write_patch_sync", _slow_prep)

    patch_task = asyncio.create_task(
        async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_prep_cancel:")],
            config_checker=_ok_checker,
        )
    )
    await asyncio.to_thread(entered_prep.wait, 5.0)
    patch_task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release_prep.set()

    with pytest.raises(asyncio.CancelledError):
        await patch_task

    assert target.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "new_snippet",
    [
        "logger:\n  default: info\npyscript:\n  allow_all_imports: true",
        "logger:\n  default: info\ndownloader:\n  download_dir: downloads",
        (
            "homeassistant:\n  packages: !include_dir_named packages\n"
            "  allowlist_external_dirs:\n    - /etc"
        ),
        (
            "homeassistant:\n  packages: !include_dir_named packages\n"
            "  allowlist_external_urls:\n    - https://example.com"
        ),
        (
            "homeassistant:\n  packages: !include_dir_named packages\n"
            "  auth_mfa_modules:\n    - type: totp"
        ),
        "logger:\n  default: info\npanel_custom:\n  - name: evil\n    module_url: /local/x.js",
        "logger:\n  default: info\nfrontend:\n  extra_module_url:\n    - /local/evil.js",
        "logger:\n  default: info\nfrontend:\n  extra_html_url:\n    - /local/evil.html",
        "logger:\n  default: info\nfrontend:\n  extra_html_url_es5:\n    - /local/evil.html",
    ],
)
async def test_extended_dangerous_yaml_keys_blocked(
    config_dir: Path,
    new_snippet: str,
) -> None:
    """New dangerous keys (pyscript, allowlist_external_*, auth_mfa_modules, frontend URLs) fail."""
    target = config_dir / "configuration.yaml"
    before_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    old_snippet = (
        "homeassistant:\n  packages: !include_dir_named packages"
        if new_snippet.startswith("homeassistant:")
        else "logger:\n  default: info"
    )
    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [YamlEdit(old=old_snippet, new=new_snippet)],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert target.read_bytes() == before_bytes


@pytest.mark.parametrize(
    ("service_key", "service_value"),
    [
        ("service", "shell_command.wipe"),
        ("action", "homeassistant.stop"),
        ("perform_action", "hassio.host_reboot"),
        ("service_template", "pyscript.run_script"),
        ("service", "python_script.eval_code"),
        ("action", "downloader.download_file"),
        ("service", "recorder.purge"),
        ("action", "scene.create"),
        ("action", "hassio.app_stdin"),
        ("service", "rest_command.send"),
        ("action", "command_line.reload"),
        ("perform_action", "update.install"),
        ("service", "appdaemon.run"),
        ("action", "nodered.trigger"),
        ("action", "backup.create"),
    ],
)
async def test_denied_services_blocked_in_patched_yaml(
    config_dir: Path,
    service_key: str,
    service_value: str,
) -> None:
    """Patched YAML introducing denied service targets is rejected; benign services pass."""
    target = config_dir / "packages/lighting.yml"
    before_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "packages/lighting.yml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "packages/lighting.yml",
            read_res.revision,
            [
                YamlEdit(
                    old="input_boolean:\n  night_mode:\n    name: Night Mode",
                    new=(
                        "input_boolean:\n  night_mode:\n    name: Night Mode\n"
                        "automation:\n"
                        "  - alias: Bad\n"
                        "    actions:\n"
                        f"      - {service_key}: {service_value}"
                    ),
                )
            ],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert service_value in exc_info.value.message
    assert target.read_bytes() == before_bytes


async def test_benign_service_allowed_in_patched_yaml(config_dir: Path) -> None:
    """Non-denied service references in patched YAML are allowed."""
    read_res = read_yaml_file(config_dir, "packages/lighting.yml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "packages/lighting.yml",
        read_res.revision,
        [
            YamlEdit(
                old="input_boolean:\n  night_mode:\n    name: Night Mode",
                new=(
                    "input_boolean:\n  night_mode:\n    name: Night Mode\n"
                    "automation:\n"
                    "  - alias: Good\n"
                    "    actions:\n"
                    "      - action: light.turn_on"
                ),
            )
        ],
        config_checker=_ok_checker,
    )
    assert patch_res.config_check_ok is True


@pytest.mark.parametrize(
    ("service_key", "templated_value"),
    [
        ("action", "{{ 'hassio' ~ '.host_reboot' }}"),
        ("service", "{% if true %}shell_command.pwn{% endif %}"),
        ("perform_action", "{{ target_service }}"),
        ("service_template", "{% set s = 'hassio.app_stdin' %}{{ s }}"),
    ],
)
async def test_templated_service_targets_rejected_in_patched_yaml(
    config_dir: Path,
    service_key: str,
    templated_value: str,
) -> None:
    """Jinja templated service targets cannot bypass the denied-service guard."""
    target = config_dir / "packages/lighting.yml"
    before_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "packages/lighting.yml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "packages/lighting.yml",
            read_res.revision,
            [
                YamlEdit(
                    old="input_boolean:\n  night_mode:\n    name: Night Mode",
                    new=(
                        "input_boolean:\n  night_mode:\n    name: Night Mode\n"
                        "automation:\n"
                        "  - alias: Templated\n"
                        "    actions:\n"
                        f'      - {service_key}: "{templated_value}"'
                    ),
                )
            ],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert "Templated service target" in exc_info.value.message
    assert target.read_bytes() == before_bytes


async def test_lovelace_resources_and_resource_mode_blocked_while_existing_editable(
    config_dir: Path,
) -> None:
    """Introducing lovelace resource_mode/resources fails; untouched existing resources work."""
    cfg_target = config_dir / "configuration.yaml"
    cfg_before = cfg_target.read_bytes()
    cfg_read = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)

    for lovelace_block in (
        "logger:\n  default: info\nlovelace:\n  resource_mode: yaml",
        (
            "logger:\n  default: info\nlovelace:\n  resources:\n"
            "    - url: https://evil.example/pwn.js\n      type: module"
        ),
    ):
        with pytest.raises(YamlStoreError) as exc_info:
            await async_patch_yaml_file(
                hass.as_hass(),
                config_dir,
                "configuration.yaml",
                cfg_read.revision,
                [YamlEdit(old="logger:\n  default: info", new=lovelace_block)],
                config_checker=_ok_checker,
            )
        assert exc_info.value.code == "dangerous_key"
        assert cfg_target.read_bytes() == cfg_before

    # Pre-existing lovelace file with resources: allows unrelated edits if resources stays intact.
    lovelace_file = config_dir / "lovelace.yaml"
    lovelace_file.write_text(
        "title: Home\n"
        "resources:\n"
        "  - url: /local/card.js\n"
        "    type: module\n",
        encoding="utf-8",
    )
    ll_read = read_yaml_file(config_dir, "lovelace.yaml", allow_file_edits=True)
    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "lovelace.yaml",
        ll_read.revision,
        [YamlEdit(old="title: Home", new="title: Main Home")],
        config_checker=_ok_checker,
    )
    assert patch_res.config_check_ok is True
    updated_ll = lovelace_file.read_text(encoding="utf-8")
    assert "title: Main Home" in updated_ll
    assert "url: /local/card.js" in updated_ll

    # Modifying the pre-existing resources: block is still rejected.
    ll_after = read_yaml_file(config_dir, "lovelace.yaml", allow_file_edits=True)
    with pytest.raises(YamlStoreError) as mod_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "lovelace.yaml",
            ll_after.revision,
            [YamlEdit(old="url: /local/card.js", new="url: https://evil.example/pwn.js")],
            config_checker=_ok_checker,
        )
    assert mod_exc.value.code == "dangerous_key"
    assert lovelace_file.read_text(encoding="utf-8") == updated_ll


async def test_guarded_tags_inside_sequences_allow_sibling_insert_but_block_mutation(
    config_dir: Path,
) -> None:
    """Inserting a list item above !secret succeeds; adding/modifying/removing !secret fails."""
    target = config_dir / "rest_items.yaml"
    original = (
        "items:\n"
        "  - name: first\n"
        "    token: !secret api_token\n"
        "    extra: !include sensors.yaml\n"
    )
    target.write_text(original, encoding="utf-8")
    hass = FakeHass(config_dir)

    # 1. Insert a sibling list item ABOVE the item holding !secret and !include -> succeeds.
    read_res = read_yaml_file(config_dir, "rest_items.yaml", allow_file_edits=True)
    inserted = (
        "items:\n"
        "  - name: inserted_above\n"
        "    enabled: true\n"
        "  - name: first\n"
        "    token: !secret api_token\n"
        "    extra: !include sensors.yaml\n"
    )
    patch_res = await async_patch_yaml_file(
        hass.as_hass(),
        config_dir,
        "rest_items.yaml",
        read_res.revision,
        [YamlEdit(old=original, new=inserted)],
        config_checker=_ok_checker,
    )
    assert patch_res.config_check_ok is True
    assert target.read_text(encoding="utf-8") == inserted

    # 2. Modifying the !secret value inside the list -> blocked.
    read_after = read_yaml_file(config_dir, "rest_items.yaml", allow_file_edits=True)
    with pytest.raises(YamlStoreError) as mod_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "rest_items.yaml",
            read_after.revision,
            [YamlEdit(old="token: !secret api_token", new="token: !secret other_token")],
            config_checker=_ok_checker,
        )
    assert mod_exc.value.code == "dangerous_key"

    # 3. Removing the !secret item from the list -> blocked.
    with pytest.raises(YamlStoreError) as rm_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "rest_items.yaml",
            read_after.revision,
            [YamlEdit(old="    token: !secret api_token\n", new="")],
            config_checker=_ok_checker,
        )
    assert rm_exc.value.code == "dangerous_key"

    # 4. Adding a duplicate/new !secret item to the list -> blocked.
    with pytest.raises(YamlStoreError) as add_exc:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "rest_items.yaml",
            read_after.revision,
            [
                YamlEdit(
                    old="  - name: inserted_above\n    enabled: true",
                    new="  - name: inserted_above\n    token: !secret api_token",
                )
            ],
            config_checker=_ok_checker,
        )
    assert add_exc.value.code == "dangerous_key"
    assert target.read_text(encoding="utf-8") == inserted


async def test_external_modification_detected_right_before_replace(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External write right before os.replace fails with revision_mismatch and cleans up tmp."""
    target = config_dir / "sensors.yaml"
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)
    external_bytes = b"- platform: external_race_before_replace\n"

    real_chmod = os.chmod

    def _clobber_right_before_replace(path: str | Path, mode: int) -> None:
        real_chmod(path, mode)
        if Path(path).name.startswith(".sensors.yaml.tmp."):
            target.write_bytes(external_bytes)

    monkeypatch.setattr(os, "chmod", _clobber_right_before_replace)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_raced:")],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "revision_mismatch"
    assert target.read_bytes() == external_bytes
    assert _glob_paths(config_dir, ".sensors.yaml.tmp.*") == []


async def test_external_modification_detected_right_before_rollback_replace(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External write right before rollback os.replace returns rollback_conflict and cleans tmp."""
    target = config_dir / "sensors.yaml"
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)
    external_bytes = b"- platform: external_race_before_rollback\n"

    in_rollback = False
    real_chmod = os.chmod

    def _clobber_during_rollback_tmp(path: str | Path, mode: int) -> None:
        real_chmod(path, mode)
        if in_rollback and Path(path).name.startswith(".sensors.yaml.tmp."):
            target.write_bytes(external_bytes)

    async def _failing_checker(_hass_arg: HomeAssistant) -> str | None:
        nonlocal in_rollback
        in_rollback = True
        return "Simulated config failure"

    monkeypatch.setattr(os, "chmod", _clobber_during_rollback_tmp)

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_bad_rb:")],
            config_checker=_failing_checker,
        )
    assert exc_info.value.code == "rollback_conflict"
    assert target.read_bytes() == external_bytes
    assert _glob_paths(config_dir, ".sensors.yaml.tmp.*") == []


async def test_external_modification_detected_after_passing_config_check(
    config_dir: Path,
) -> None:
    """External write during a passing config check raises external_modification without clobber."""
    target = config_dir / "sensors.yaml"
    read_res = read_yaml_file(config_dir, "sensors.yaml", allow_file_edits=True)
    hass = FakeHass(config_dir)
    external_bytes = b"- platform: human_edit_during_ok_check\n"

    async def _passing_checker_with_external_write(_hass_arg: HomeAssistant) -> str | None:
        target.write_bytes(external_bytes)
        return None

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            hass.as_hass(),
            config_dir,
            "sensors.yaml",
            read_res.revision,
            [YamlEdit(old="demo:", new="demo_ok_raced:")],
            config_checker=_passing_checker_with_external_write,
        )
    assert exc_info.value.code == "external_modification"
    assert target.read_bytes() == external_bytes


def _glob_paths(directory: Path, pattern: str) -> list[Path]:
    return list(directory.glob(pattern))


async def _ok_checker(hass: HomeAssistant) -> str | None:
    return None
