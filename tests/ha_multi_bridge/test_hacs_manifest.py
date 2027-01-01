"""Static checks for HACS 2 repository metadata and the Home Assistant integration manifest."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from custom_components.ha_multi_bridge.const import DOMAIN, VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "ha_multi_bridge"

# Keys HACS 2 accepts in hacs.json (https://hacs.xyz/docs/publish/start/#hacsjson).
HACS_ALLOWED_KEYS = frozenset(
    {
        "name",
        "content_in_root",
        "zip_release",
        "filename",
        "hide_default_branch",
        "country",
        "homeassistant",
        "hacs",
        "persistent_directory",
    }
)
# Keys required for a custom integration to load in HA and pass HACS validation.
MANIFEST_REQUIRED_KEYS = frozenset(
    {"domain", "name", "codeowners", "documentation", "issue_tracker", "version"}
)
SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$")
HA_VERSION_RE = re.compile(r"^20\d{2}\.(?:[1-9]|1[0-2])\.\d+$")
VALID_IOT_CLASSES = frozenset(
    {
        "assumed_state",
        "cloud_polling",
        "cloud_push",
        "local_polling",
        "local_push",
        "calculated",
    }
)
VALID_INTEGRATION_TYPES = frozenset(
    {"device", "entity", "hardware", "helper", "hub", "service", "system", "virtual"}
)


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _assert_https_github_url(url: object) -> None:
    assert isinstance(url, str)
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "github.com"
    assert parts.path.strip("/")


def test_hacs_json_uses_only_supported_keys() -> None:
    """hacs.json has a name, only HACS 2 keys, and no deprecated render_readme."""
    hacs = _load_json(REPO_ROOT / "hacs.json")
    assert isinstance(hacs.get("name"), str)
    assert hacs["name"].strip()
    assert "render_readme" not in hacs
    assert set(hacs) <= HACS_ALLOWED_KEYS
    assert HA_VERSION_RE.fullmatch(hacs["homeassistant"])


def test_manifest_has_required_keys_and_valid_values() -> None:
    """manifest.json carries every key HA and HACS need, with valid values."""
    manifest = _load_json(COMPONENT_DIR / "manifest.json")
    assert set(manifest) >= MANIFEST_REQUIRED_KEYS
    _assert_https_github_url(manifest["documentation"])
    _assert_https_github_url(manifest["issue_tracker"])
    assert manifest["issue_tracker"].rstrip("/").endswith("/issues")
    assert manifest["issue_tracker"].startswith(manifest["documentation"].rstrip("/"))
    assert SEMVER_RE.fullmatch(manifest["version"])
    assert manifest["iot_class"] in VALID_IOT_CLASSES
    assert manifest["integration_type"] in VALID_INTEGRATION_TYPES
    assert manifest["codeowners"]
    assert all(owner.startswith("@") for owner in manifest["codeowners"])


def test_manifest_domain_name_and_version_are_consistent() -> None:
    """Domain matches folder and const; names match hacs.json; versions match const."""
    manifest = _load_json(COMPONENT_DIR / "manifest.json")
    hacs = _load_json(REPO_ROOT / "hacs.json")
    assert manifest["domain"] == COMPONENT_DIR.name == DOMAIN
    assert manifest["name"] == hacs["name"]
    assert manifest["version"] == VERSION


def test_repository_contains_exactly_one_integration() -> None:
    """HACS integration repositories must ship a single custom_components/<domain>."""
    integrations = [
        p
        for p in (REPO_ROOT / "custom_components").iterdir()
        if p.is_dir() and not p.name.startswith((".", "__"))
    ]
    assert integrations == [COMPONENT_DIR]
    assert (COMPONENT_DIR / "__init__.py").is_file()
