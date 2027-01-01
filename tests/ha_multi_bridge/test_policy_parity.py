"""Parity between the Blood server service denylist and the companion YAML denylist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from custom_components.ha_multi_bridge.const import (
    DANGEROUS_YAML_KEYS,
    DENIED_YAML_SERVICE_DOMAINS,
    DENIED_YAML_SERVICES,
)
from custom_components.ha_multi_bridge.yaml_store import (
    YamlEdit,
    YamlStoreError,
    _match_denied_service,
    async_patch_yaml_file,
    read_yaml_file,
)

from .conftest import FakeHass

POLICY_BLOOD = Path(__file__).resolve().parents[2] / "src" / "policy.blood"

_FN_RE = re.compile(r"pub fn is_control_service_denied\b[^{]*\{(?P<body>.*?)\n\}", re.DOTALL)
_DOMAIN_MATCH_RE = re.compile(r"match d \{(?P<arms>[^}]*?)=>\s*return true", re.DOTALL)
_DOMAIN_BLOCK_RE = re.compile(
    r'if d == "(?P<domain>[a-z0-9_]+)" \{\s*match s \{(?P<arms>[^}]*?)=>\s*return true',
    re.DOTALL,
)
_DOMAIN_COND_RE = re.compile(
    r'if d == "(?P<domain>[a-z0-9_]+)" && (?P<cond>[^{]+)\{\s*return true',
)
_QUOTED_RE = re.compile(r'"([a-z0-9_]+)"')
_SERVICE_EQ_RE = re.compile(r's == "([a-z0-9_]+)"')


def _parse_blood_denylist() -> tuple[frozenset[str], frozenset[str]]:
    """Extract (denied domains, denied exact services) from is_control_service_denied."""
    fn = _FN_RE.search(POLICY_BLOOD.read_text(encoding="utf-8"))
    assert fn is not None, "is_control_service_denied not found in src/policy.blood"
    body = fn.group("body")

    domain_match = _DOMAIN_MATCH_RE.search(body)
    assert domain_match is not None, "domain-wide `match d` arm not found"
    domains = frozenset(_QUOTED_RE.findall(domain_match.group("arms")))

    services: set[str] = set()
    for block in _DOMAIN_BLOCK_RE.finditer(body):
        services.update(f"{block['domain']}.{s}" for s in _QUOTED_RE.findall(block["arms"]))
    for cond in _DOMAIN_COND_RE.finditer(body):
        services.update(f"{cond['domain']}.{s}" for s in _SERVICE_EQ_RE.findall(cond["cond"]))
    return domains, frozenset(services)


BLOOD_DOMAINS, BLOOD_SERVICES = _parse_blood_denylist()


def test_blood_denylist_parser_found_known_entries() -> None:
    """Guard the regex parser itself so a Blood refactor cannot silently empty the sets."""
    assert {"hassio", "shell_command", "mqtt", "logger"} <= BLOOD_DOMAINS
    assert {
        "homeassistant.stop",
        "homeassistant.set_location",
        "recorder.disable",
        "system_log.clear",
        "scene.create",
    } <= BLOOD_SERVICES
    assert len(BLOOD_DOMAINS) >= 15
    assert len(BLOOD_SERVICES) >= 14


def test_every_blood_denied_domain_is_denied_in_bridge() -> None:
    """Each domain denied by the Blood server is denied for patched YAML."""
    assert sorted(BLOOD_DOMAINS - DENIED_YAML_SERVICE_DOMAINS) == []


def test_every_blood_denied_service_is_denied_in_bridge() -> None:
    """Each exact domain.service denied by the Blood server is denied for patched YAML."""
    assert sorted(BLOOD_SERVICES - DENIED_YAML_SERVICES) == []


def test_bridge_denylist_has_no_entries_unknown_to_blood() -> None:
    """The bridge denylist stays 1:1 with Blood (exact entries under denied domains are fine)."""
    assert sorted(DENIED_YAML_SERVICE_DOMAINS - BLOOD_DOMAINS) == []
    extra = {
        svc
        for svc in DENIED_YAML_SERVICES - BLOOD_SERVICES
        if svc.partition(".")[0] not in BLOOD_DOMAINS
    }
    assert sorted(extra) == []


@pytest.mark.parametrize("domain", sorted(BLOOD_DOMAINS))
def test_yaml_store_rejects_blood_denied_domain(domain: str) -> None:
    """Any service in a Blood-denied domain is matched by the YAML walker, case-insensitively."""
    assert _match_denied_service(f"{domain}.any_service") == f"{domain}.any_service"
    assert _match_denied_service(f"  {domain.upper()}.Any_Service ") == f"{domain}.any_service"


@pytest.mark.parametrize("service", sorted(BLOOD_SERVICES))
def test_yaml_store_rejects_blood_denied_service(service: str) -> None:
    """Each Blood-denied exact service is matched by the YAML walker."""
    assert _match_denied_service(service) == service
    assert _match_denied_service(service.upper()) == service


def test_yaml_store_allows_benign_services() -> None:
    """Sibling services of partially denied domains stay allowed."""
    for service in ("light.turn_on", "homeassistant.turn_off", "recorder.enable", "scene.turn_on"):
        assert _match_denied_service(service) is None


def test_legacy_whitelist_aliases_are_dangerous_keys() -> None:
    """HA 2026.12 still honors the legacy whitelist_* aliases of allowlist_*."""
    assert {
        "allowlist_external_dirs",
        "allowlist_external_urls",
        "whitelist_external_dirs",
        "whitelist_external_urls",
    } <= DANGEROUS_YAML_KEYS


async def _ok_checker(_hass: object) -> str | None:
    return None


@pytest.mark.parametrize(
    "new_block",
    [
        "  whitelist_external_dirs:\n    - /etc",
        "  whitelist_external_urls:\n    - https://example.com",
        "  WhiteList_External_Dirs:\n    - /",
    ],
)
async def test_patch_rejects_legacy_whitelist_keys(config_dir: Path, new_block: str) -> None:
    """Introducing whitelist_external_* via raw YAML patching fails and leaves the file intact."""
    target = config_dir / "configuration.yaml"
    before_bytes = target.read_bytes()
    read_res = read_yaml_file(config_dir, "configuration.yaml", allow_file_edits=True)
    old = "homeassistant:\n  packages: !include_dir_named packages"

    with pytest.raises(YamlStoreError) as exc_info:
        await async_patch_yaml_file(
            FakeHass(config_dir).as_hass(),
            config_dir,
            "configuration.yaml",
            read_res.revision,
            [YamlEdit(old=old, new=f"{old}\n{new_block}")],
            config_checker=_ok_checker,
        )
    assert exc_info.value.code == "dangerous_key"
    assert target.read_bytes() == before_bytes
