"""Safe, bounded /config/*.yaml inspection and transactional raw-text patching."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import glob
import hashlib
import logging
import os
import re
import stat
import tempfile
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from homeassistant.config import async_check_ha_config_file
from homeassistant.core import HomeAssistant

from .const import (
    ALLOWED_YAML_EXTENSIONS,
    BACKUP_DIR_NAME,
    DANGEROUS_YAML_KEYS,
    DENIED_YAML_SERVICE_DOMAINS,
    DENIED_YAML_SERVICES,
    HARD_BLOCKED_FILENAMES,
    MAX_BACKUPS_PER_FILE,
    MAX_LOG_LINE_BYTES,
    MAX_YAML_FILE_BYTES,
    REDACTED_MARKER,
    REVISION_PREFIX,
    REVISION_RE,
    UI_OWNED_YAML_FILES,
)
from .supervisor_logs import LogRedactor, _truncate_utf8

HA_YAML_TAGS: tuple[str, ...] = (
    "!include",
    "!include_dir_list",
    "!include_dir_named",
    "!include_dir_merge_list",
    "!include_dir_merge_named",
    "!secret",
    "!env_var",
    "!input",
)

MAX_YAML_NODES = 20_000

_YAML_SERVICE_KEYS: frozenset[str] = frozenset(
    {
        "service",
        "action",
        "perform_action",
        "service_template",
    }
)

_VOLUPTUOUS_GOT_RE = re.compile(r"\bgot\s+.*", re.IGNORECASE)

_LOGGER = logging.getLogger(__name__)

type ConfigChecker = Callable[[HomeAssistant], Awaitable[str | None]]


class YamlStoreError(Exception):
    """Structured error raised by safe YAML store operations."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class YamlEdit:
    """Exact substring replacement applied to raw YAML text."""

    old: str
    new: str


@dataclass(frozen=True, slots=True)
class YamlListEntry:
    """Metadata for a safe YAML file inside the Home Assistant config directory."""

    path: str
    size_bytes: int
    writable: bool
    read_only_reason: str | None


@dataclass(frozen=True, slots=True)
class YamlReadResult:
    """Result of reading an allowlisted YAML file."""

    path: str
    content: str
    revision: str
    size_bytes: int
    writable: bool
    read_only_reason: str | None


@dataclass(frozen=True, slots=True)
class YamlPatchResult:
    """Result of applying a validated, transactional YAML patch."""

    path: str
    previous_revision: str
    new_revision: str
    backup_path: str
    config_check_ok: bool


@dataclass(frozen=True, slots=True)
class _PreparedPatch:
    """Internal state held across config verification and potential rollback."""

    rel_path: str
    target_path: Path
    original_bytes: bytes
    patched_bytes: bytes
    previous_revision: str
    new_revision: str
    backup_rel_path: str


@dataclass(frozen=True, slots=True)
class _YamlTagValue:
    """Opaque representation of an HA custom YAML tag without resolving it."""

    tag: str
    value: Any
    is_mapping: bool = False


class _HaSafeLoader(yaml.SafeLoader):
    """SafeLoader supporting HA custom tags without resolving files or secrets."""

    def __init__(self, stream: str, *, reject_duplicate_keys: bool = False) -> None:
        super().__init__(stream)
        self._reject_duplicate_keys = reject_duplicate_keys
        self._node_count = 0
        self.duplicate_keys: set[str] = set()

    def _bump_nodes(self) -> None:
        self._node_count += 1
        if self._node_count > MAX_YAML_NODES:
            raise yaml.YAMLError("YAML document exceeds maximum safe node count")

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        self._bump_nodes()
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self._bump_nodes()
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool, type(None), tuple, _YamlTagValue)):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                )
            try:
                is_dup = key in mapping
            except TypeError as err:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from err
            if is_dup:
                self.duplicate_keys.add(_normalize_domain_key(key))
                if self._reject_duplicate_keys:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
            value = self.construct_object(value_node, deep=deep)
            mapping[key] = value
        return mapping


def _construct_ha_tag(loader: _HaSafeLoader, node: yaml.Node) -> _YamlTagValue:
    """Represent HA custom tags as opaque tagged values without I/O."""
    is_mapping = False
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = tuple(loader.construct_sequence(node, deep=True))
    elif isinstance(node, yaml.MappingNode):
        value = tuple(loader.construct_mapping(node, deep=True).items())
        is_mapping = True
    else:
        value = None
    return _YamlTagValue(tag=node.tag, value=value, is_mapping=is_mapping)


for _ha_tag in HA_YAML_TAGS:
    _HaSafeLoader.add_constructor(_ha_tag, _construct_ha_tag)


@dataclass(slots=True)
class _WalkBudget:
    """Mutable total-visit counter capping YAML alias-DAG expansion."""

    visited: int = 0
    limit: int = MAX_YAML_NODES

    def consume(self) -> None:
        self.visited += 1
        if self.visited > self.limit:
            raise YamlStoreError(
                "invalid_yaml",
                "YAML alias expansion exceeds safe node budget",
            )


def _compute_revision(data: bytes) -> str:
    """Compute canonical 'sha256:<64 lowercase hex>' digest for raw file bytes."""
    return f"{REVISION_PREFIX}{hashlib.sha256(data).hexdigest()}"


def validate_revision(if_revision: str) -> str:
    """Validate that a caller-supplied revision matches 'sha256:<64 lowercase hex>'."""
    if not isinstance(if_revision, str) or not REVISION_RE.fullmatch(if_revision):
        raise YamlStoreError(
            "invalid_revision",
            "if_revision must match 'sha256:<64 lowercase hex>'",
        )
    return if_revision


def _normalize_domain_key(key: Any) -> str:
    """Extract the base HA domain/key identifier (handles labeled keys like 'command_line foo')."""
    text = str(key).strip().lower()
    if not text:
        return ""
    return text.split()[0]


def _is_guarded_tag(value: Any) -> bool:
    """Return True if value is a guarded HA tag (!secret, !env_var, !input, or !include*)."""
    if not isinstance(value, _YamlTagValue):
        return False
    tag_lower = value.tag.lower()
    return tag_lower in {"!secret", "!env_var", "!input"} or tag_lower.startswith("!include")


def _parse_ha_yaml(text: str, *, reject_duplicate_keys: bool = False) -> tuple[Any, set[str]]:
    """Parse single-document YAML safely with HA tag support."""
    loader = _HaSafeLoader(text, reject_duplicate_keys=reject_duplicate_keys)
    try:
        data = loader.get_single_data()
        return data, set(loader.duplicate_keys)
    except yaml.YAMLError as err:
        raise YamlStoreError("invalid_yaml", f"Invalid YAML syntax: {err}") from err
    finally:
        loader.dispose()


@dataclass(slots=True)
class _SecuritySnapshot:
    """Snapshot of blocked dangerous keys and sequence-normalized guarded HA tags."""

    dangerous_keys: dict[tuple[str, ...], Any] = field(default_factory=dict)
    guarded_tags: Counter[tuple[tuple[str, ...], str, str, Any]] = field(
        default_factory=Counter
    )


def _freeze_for_counter(
    obj: Any,
    *,
    visiting: set[int],
    budget: _WalkBudget,
) -> Any:
    """Convert a YAML value into a deterministic, hashable representation within budget."""
    budget.consume()
    if obj is None:
        return ("none",)
    if isinstance(obj, bool):
        return ("bool", obj)
    if isinstance(obj, int):
        return ("int", obj)
    if isinstance(obj, float):
        return ("float", repr(obj))
    if isinstance(obj, str):
        return ("str", obj)
    if isinstance(obj, bytes):
        return ("bytes", obj)

    if isinstance(obj, _YamlTagValue):
        obj_id = id(obj)
        if obj_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(obj_id)
        try:
            return (
                "tag",
                obj.tag.lower(),
                obj.is_mapping,
                _freeze_for_counter(obj.value, visiting=visiting, budget=budget),
            )
        finally:
            visiting.discard(obj_id)

    if isinstance(obj, Mapping):
        obj_id = id(obj)
        if obj_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(obj_id)
        try:
            frozen_items = [
                (
                    _freeze_for_counter(k, visiting=visiting, budget=budget),
                    _freeze_for_counter(v, visiting=visiting, budget=budget),
                )
                for k, v in obj.items()
            ]
            return ("map", tuple(sorted(frozen_items, key=repr)))
        finally:
            visiting.discard(obj_id)

    if isinstance(obj, (list, tuple)):
        obj_id = id(obj)
        if obj_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(obj_id)
        try:
            kind = "list" if isinstance(obj, list) else "tuple"
            return (
                kind,
                tuple(
                    _freeze_for_counter(item, visiting=visiting, budget=budget) for item in obj
                ),
            )
        finally:
            visiting.discard(obj_id)

    if isinstance(obj, (set, frozenset)):
        obj_id = id(obj)
        if obj_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(obj_id)
        try:
            frozen_members = [
                _freeze_for_counter(item, visiting=visiting, budget=budget) for item in obj
            ]
            return ("set", tuple(sorted(frozen_members, key=repr)))
        finally:
            visiting.discard(obj_id)

    return (type(obj).__qualname__, repr(obj))


def _extract_dangerous_snapshot(doc: Any) -> _SecuritySnapshot:
    """Recursively extract all blocked dangerous keys and guarded HA tags everywhere."""
    snapshot = _SecuritySnapshot()
    _walk_dangerous_node(
        doc,
        path=(),
        norm_path=(),
        snapshot=snapshot,
        visiting=set(),
        budget=_WalkBudget(),
    )
    return snapshot


def _walk_dangerous_node(
    node: Any,
    *,
    path: tuple[str, ...],
    norm_path: tuple[str, ...],
    snapshot: _SecuritySnapshot,
    visiting: set[int],
    budget: _WalkBudget,
) -> None:
    """Walk nested mappings, sequences, and HA tags to snapshot blocked keys and guarded tags."""
    budget.consume()
    if isinstance(node, _YamlTagValue):
        if _is_guarded_tag(node):
            frozen = _freeze_for_counter(node, visiting=visiting, budget=budget)
            snapshot.guarded_tags[(norm_path, "tag", node.tag.lower(), frozen)] += 1
        if node.is_mapping and isinstance(node.value, tuple):
            node_id = id(node)
            if node_id in visiting:
                raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
            visiting.add(node_id)
            try:
                for key, value in node.value:
                    _walk_mapping_entry(
                        key,
                        value,
                        path=path,
                        norm_path=norm_path,
                        snapshot=snapshot,
                        visiting=visiting,
                        budget=budget,
                    )
            finally:
                visiting.discard(node_id)
        elif isinstance(node.value, tuple):
            node_id = id(node)
            if node_id in visiting:
                raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
            visiting.add(node_id)
            try:
                for idx, item in enumerate(node.value):
                    _walk_dangerous_node(
                        item,
                        path=(*path, f"[{idx}]"),
                        norm_path=(*norm_path, "[*]"),
                        snapshot=snapshot,
                        visiting=visiting,
                        budget=budget,
                    )
            finally:
                visiting.discard(node_id)
        return

    if isinstance(node, Mapping):
        node_id = id(node)
        if node_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(node_id)
        try:
            for key, value in node.items():
                _walk_mapping_entry(
                    key,
                    value,
                    path=path,
                    norm_path=norm_path,
                    snapshot=snapshot,
                    visiting=visiting,
                    budget=budget,
                )
        finally:
            visiting.discard(node_id)
        return

    if isinstance(node, (list, tuple)):
        node_id = id(node)
        if node_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(node_id)
        try:
            for idx, item in enumerate(node):
                _walk_dangerous_node(
                    item,
                    path=(*path, f"[{idx}]"),
                    norm_path=(*norm_path, "[*]"),
                    snapshot=snapshot,
                    visiting=visiting,
                    budget=budget,
                )
        finally:
            visiting.discard(node_id)
        return

    if isinstance(node, (set, frozenset)):
        for idx, item in enumerate(sorted(node, key=repr)):
            _walk_dangerous_node(
                item,
                path=(*path, f"set[{idx}]"),
                norm_path=(*norm_path, "set[*]"),
                snapshot=snapshot,
                visiting=visiting,
                budget=budget,
            )


def _walk_mapping_entry(
    key: Any,
    value: Any,
    *,
    path: tuple[str, ...],
    norm_path: tuple[str, ...],
    snapshot: _SecuritySnapshot,
    visiting: set[int],
    budget: _WalkBudget,
) -> None:
    """Inspect a single mapping entry for dangerous keys or guarded HA tags."""
    budget.consume()
    key_label = str(key)
    base_key = _normalize_domain_key(key)
    child_path = (*path, f"key:{key_label}")
    child_norm_path = (*norm_path, f"key:{key_label}")

    if _is_guarded_tag(key):
        frozen_key = _freeze_for_counter(key, visiting=visiting, budget=budget)
        snapshot.guarded_tags[(child_norm_path, "tag_key", key.tag.lower(), frozen_key)] += 1
    elif isinstance(key, (_YamlTagValue, tuple)):
        _walk_dangerous_node(
            key,
            path=(*child_path, "key_node"),
            norm_path=(*child_norm_path, "key_node"),
            snapshot=snapshot,
            visiting=visiting,
            budget=budget,
        )

    if base_key in DANGEROUS_YAML_KEYS:
        snapshot.dangerous_keys[(*child_path, "dangerous")] = value

    _walk_dangerous_node(
        value,
        path=child_path,
        norm_path=child_norm_path,
        snapshot=snapshot,
        visiting=visiting,
        budget=budget,
    )


def _format_path_segments(segments: tuple[str, ...]) -> str:
    """Format internal path segments into a readable YAML key path."""
    parts = [segment.removeprefix("key:") for segment in segments]
    return ".".join(parts) if parts else "<root>"


def _format_snapshot_label(key_path: tuple[str, ...]) -> str:
    """Format an internal snapshot path into a readable YAML key path."""
    return _format_path_segments(key_path[:-1])


def _match_denied_service(value: str) -> str | None:
    """Return normalized service name if scalar matches a denied domain or exact service."""
    candidate = value.strip().lower()
    if not candidate:
        return None
    if candidate in DENIED_YAML_SERVICES:
        return candidate
    domain, sep, _service = candidate.partition(".")
    if sep and domain in DENIED_YAML_SERVICE_DOMAINS:
        return candidate
    return None


def _check_denied_services(doc: Any) -> None:
    """Walk the patched YAML AST within budget and reject denied service targets."""
    _walk_denied_services(doc, path=(), visiting=set(), budget=_WalkBudget())


def _walk_denied_services(
    node: Any,
    *,
    path: tuple[str, ...],
    visiting: set[int],
    budget: _WalkBudget,
) -> None:
    """Recursively reject denied service strings under service/action keys."""
    budget.consume()
    if isinstance(node, _YamlTagValue):
        if node.is_mapping and isinstance(node.value, tuple):
            node_id = id(node)
            if node_id in visiting:
                raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
            visiting.add(node_id)
            try:
                for key, value in node.value:
                    _check_service_mapping_entry(
                        key, value, path=path, visiting=visiting, budget=budget
                    )
            finally:
                visiting.discard(node_id)
        elif isinstance(node.value, tuple):
            node_id = id(node)
            if node_id in visiting:
                raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
            visiting.add(node_id)
            try:
                for idx, item in enumerate(node.value):
                    _walk_denied_services(
                        item, path=(*path, f"[{idx}]"), visiting=visiting, budget=budget
                    )
            finally:
                visiting.discard(node_id)
        return

    if isinstance(node, Mapping):
        node_id = id(node)
        if node_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(node_id)
        try:
            for key, value in node.items():
                _check_service_mapping_entry(
                    key, value, path=path, visiting=visiting, budget=budget
                )
        finally:
            visiting.discard(node_id)
        return

    if isinstance(node, (list, tuple)):
        node_id = id(node)
        if node_id in visiting:
            raise YamlStoreError("invalid_yaml", "Cyclic YAML references are not allowed")
        visiting.add(node_id)
        try:
            for idx, item in enumerate(node):
                _walk_denied_services(
                    item, path=(*path, f"[{idx}]"), visiting=visiting, budget=budget
                )
        finally:
            visiting.discard(node_id)
        return

    if isinstance(node, (set, frozenset)):
        for idx, item in enumerate(sorted(node, key=repr)):
            _walk_denied_services(
                item, path=(*path, f"set[{idx}]"), visiting=visiting, budget=budget
            )


def _check_service_mapping_entry(
    key: Any,
    value: Any,
    *,
    path: tuple[str, ...],
    visiting: set[int],
    budget: _WalkBudget,
) -> None:
    """Check one mapping entry for denied service references, then descend."""
    budget.consume()
    key_str = str(key)
    child_path = (*path, f"key:{key_str}")
    if key_str.strip().lower() in _YAML_SERVICE_KEYS and isinstance(value, str):
        if "{{" in value or "{%" in value:
            label = _format_path_segments(child_path)
            raise YamlStoreError(
                "dangerous_key",
                f"Templated service target at '{label}' is forbidden",
            )
        denied = _match_denied_service(value)
        if denied is not None:
            label = _format_path_segments(child_path)
            raise YamlStoreError(
                "dangerous_key",
                f"Denied service '{denied}' at '{label}' is forbidden",
            )
    _walk_denied_services(value, path=child_path, visiting=visiting, budget=budget)


def _check_dangerous_key_changes(
    old_doc: Any,
    new_doc: Any,
    *,
    new_duplicates: set[str],
) -> None:
    """Reject patches introducing, modifying, or removing dangerous keys or guarded HA tags."""
    for dup_key in sorted(new_duplicates):
        if dup_key in DANGEROUS_YAML_KEYS:
            raise YamlStoreError(
                "dangerous_key",
                f"Duplicate blocked YAML key '{dup_key}' is forbidden",
            )

    old_snapshot = _extract_dangerous_snapshot(old_doc)
    new_snapshot = _extract_dangerous_snapshot(new_doc)

    old_keys = old_snapshot.dangerous_keys
    new_keys = new_snapshot.dangerous_keys
    for key_path in sorted(old_keys.keys() | new_keys.keys()):
        changed = (
            key_path not in old_keys
            or key_path not in new_keys
            or old_keys[key_path] != new_keys[key_path]
        )
        if not changed:
            continue

        label = _format_snapshot_label(key_path)
        raise YamlStoreError(
            "dangerous_key",
            f"Introducing or modifying blocked YAML key '{label}' is forbidden",
        )

    old_tags = old_snapshot.guarded_tags
    new_tags = new_snapshot.guarded_tags
    if old_tags != new_tags:
        for tag_entry in sorted(old_tags.keys() | new_tags.keys(), key=repr):
            if old_tags[tag_entry] == new_tags[tag_entry]:
                continue
            norm_path, _kind, tag_name, _frozen = tag_entry
            label = _format_path_segments(norm_path)
            raise YamlStoreError(
                "dangerous_key",
                f"Introducing, modifying, or removing blocked YAML tag '{tag_name}' at "
                f"'{label}' is forbidden",
            )


def _check_relative_parts_allowed(parts: tuple[str, ...]) -> None:
    """Enforce hard read/write blocklists and allowed YAML extensions on path segments."""
    if not parts:
        raise YamlStoreError("invalid_path", "Path must not be empty")

    for part in parts:
        if not part or part in {".", ".."}:
            raise YamlStoreError("invalid_path", f"Invalid path segment: {part!r}")
        if part.startswith("."):
            raise YamlStoreError(
                "path_blocked",
                f"Hidden files and directories are blocked: {part!r}",
            )

    filename_lower = parts[-1].lower()
    if filename_lower in HARD_BLOCKED_FILENAMES:
        raise YamlStoreError("path_blocked", f"Access to {parts[-1]!r} is blocked")

    if fnmatch.fnmatchcase(filename_lower, "*.db*") or fnmatch.fnmatchcase(
        filename_lower, "*.log*"
    ):
        raise YamlStoreError("path_blocked", f"Database and log files are blocked: {parts[-1]!r}")

    suffix = Path(filename_lower).suffix
    if suffix not in ALLOWED_YAML_EXTENSIONS:
        raise YamlStoreError(
            "path_blocked",
            f"Only .yaml and .yml files are permitted: {parts[-1]!r}",
        )


def _parse_relative_path(raw_path: str) -> tuple[str, ...]:
    """Validate and split a caller-supplied relative POSIX path."""
    if not isinstance(raw_path, str) or not raw_path or not raw_path.strip():
        raise YamlStoreError("invalid_path", "Path must be a non-empty relative string")
    if "\x00" in raw_path:
        raise YamlStoreError("invalid_path", "Path must not contain null bytes")
    if "\\" in raw_path:
        raise YamlStoreError("invalid_path", "Path must use POSIX '/' separators")
    if raw_path.startswith("/"):
        raise YamlStoreError("invalid_path", "Absolute paths are not allowed")

    parts = tuple(raw_path.split("/"))
    if ":" in parts[0]:
        raise YamlStoreError("invalid_path", "Drive-qualified paths are not allowed")
    _check_relative_parts_allowed(parts)
    return parts


def _has_symlink_component(root: Path, parts: tuple[str, ...]) -> bool:
    """Return True if any path segment under root is a symlink."""
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _is_ui_owned_path(rel_posix: str) -> bool:
    """Return True if the relative POSIX path is an HA UI-managed YAML file."""
    return rel_posix.lower() in UI_OWNED_YAML_FILES


def _resolve_yaml_path(
    config_dir: Path,
    raw_path: str,
    *,
    for_write: bool,
) -> tuple[str, Path, bool]:
    """Resolve and validate a YAML file strictly inside config_dir.

    Returns (canonical_relative_posix_path, resolved_target_path, is_symlink_path).
    """
    parts = _parse_relative_path(raw_path)
    rel_posix = "/".join(parts)

    try:
        root = config_dir.resolve(strict=True)
    except OSError as err:
        raise YamlStoreError("io_error", f"Config directory is not accessible: {err}") from err

    candidate = root.joinpath(*parts)
    is_symlink_path = _has_symlink_component(root, parts)

    # Check symlink containment before existence so broken escaping symlinks report path_blocked.
    resolved_unchecked = candidate.resolve(strict=False)
    if not resolved_unchecked.is_relative_to(root) or resolved_unchecked == root:
        raise YamlStoreError(
            "path_blocked",
            "Path escapes the Home Assistant config directory",
        )

    resolved_rel = resolved_unchecked.relative_to(root)
    _check_relative_parts_allowed(resolved_rel.parts)

    if for_write:
        if _is_ui_owned_path(rel_posix) or _is_ui_owned_path(resolved_rel.as_posix()):
            raise YamlStoreError(
                "read_only",
                f"{rel_posix!r} is managed by Home Assistant UI; edit via Core APIs instead",
            )
        if is_symlink_path:
            raise YamlStoreError(
                "read_only",
                f"Refusing to patch through a symlink: {rel_posix!r}",
            )

    if not candidate.exists():
        raise YamlStoreError("not_found", f"YAML file not found: {rel_posix!r}")

    try:
        resolved = candidate.resolve(strict=True)
    except OSError as err:
        raise YamlStoreError("not_found", f"YAML file not found: {rel_posix!r}") from err

    if not resolved.is_relative_to(root) or resolved == root:
        raise YamlStoreError(
            "path_blocked",
            "Path escapes the Home Assistant config directory",
        )

    resolved_rel = resolved.relative_to(root)
    _check_relative_parts_allowed(resolved_rel.parts)

    if for_write and _is_ui_owned_path(resolved_rel.as_posix()):
        raise YamlStoreError(
            "read_only",
            f"{rel_posix!r} is managed by Home Assistant UI; edit via Core APIs instead",
        )

    return rel_posix, resolved, is_symlink_path


def _read_bounded_bytes(path: Path) -> bytes:
    """Read a regular file safely with O_NOFOLLOW and a strict 512 KiB limit."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as err:
        raise YamlStoreError("io_error", f"Unable to open YAML file: {err}") from err

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise YamlStoreError("path_blocked", "Target is not a regular file")
        if st.st_size > MAX_YAML_FILE_BYTES:
            raise YamlStoreError(
                "file_too_large",
                f"File exceeds maximum allowed size of {MAX_YAML_FILE_BYTES} bytes",
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_YAML_FILE_BYTES + 1)
    except YamlStoreError:
        if fd >= 0:
            os.close(fd)
        raise
    except OSError as err:
        if fd >= 0:
            os.close(fd)
        raise YamlStoreError("io_error", f"Unable to read YAML file: {err}") from err

    if len(data) > MAX_YAML_FILE_BYTES:
        raise YamlStoreError(
            "file_too_large",
            f"File exceeds maximum allowed size of {MAX_YAML_FILE_BYTES} bytes",
        )
    return data


def _writability_info(
    rel_posix: str,
    resolved_rel_posix: str,
    *,
    allow_file_edits: bool,
    is_symlink_path: bool,
    size_bytes: int,
) -> tuple[bool, str | None]:
    """Compute effective writability and reason for a safe YAML file."""
    if _is_ui_owned_path(rel_posix) or _is_ui_owned_path(resolved_rel_posix):
        return False, "ui_owned_file"
    if is_symlink_path:
        return False, "symlink_not_writable"
    if size_bytes > MAX_YAML_FILE_BYTES:
        return False, "file_too_large"
    if not allow_file_edits:
        return False, "file_edits_disabled"
    return True, None


def list_yaml_files(config_dir: Path, *, allow_file_edits: bool) -> list[YamlListEntry]:
    """List all safe YAML files inside config_dir (run in executor)."""
    try:
        root = config_dir.resolve(strict=True)
    except OSError as err:
        raise YamlStoreError("io_error", f"Config directory is not accessible: {err}") from err

    entries: list[YamlListEntry] = []
    for dirpath_str, dirnames, filenames in os.walk(root, followlinks=False):
        current_dir = Path(dirpath_str)
        # Never descend into hidden dirs (.storage, .ha_multi_bridge_backups, etc.) or symlink dirs.
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and not (current_dir / d).is_symlink()
        )
        for filename in sorted(filenames):
            candidate = current_dir / filename
            rel = candidate.relative_to(root)
            try:
                _check_relative_parts_allowed(rel.parts)
            except YamlStoreError:
                continue

            is_symlink_path = _has_symlink_component(root, rel.parts)
            resolved = candidate.resolve(strict=False)
            if not resolved.is_relative_to(root) or resolved == root:
                continue
            resolved_rel = resolved.relative_to(root)
            try:
                _check_relative_parts_allowed(resolved_rel.parts)
            except YamlStoreError:
                continue

            try:
                st = resolved.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue

            rel_posix = rel.as_posix()
            writable, reason = _writability_info(
                rel_posix,
                resolved_rel.as_posix(),
                allow_file_edits=allow_file_edits,
                is_symlink_path=is_symlink_path,
                size_bytes=st.st_size,
            )
            entries.append(
                YamlListEntry(
                    path=rel_posix,
                    size_bytes=st.st_size,
                    writable=writable,
                    read_only_reason=reason,
                )
            )

    entries.sort(key=lambda item: item.path)
    return entries


def read_yaml_file(
    config_dir: Path,
    raw_path: str,
    *,
    allow_file_edits: bool,
) -> YamlReadResult:
    """Read an allowlisted YAML file with its SHA-256 revision (run in executor)."""
    rel_posix, resolved, is_symlink_path = _resolve_yaml_path(
        config_dir, raw_path, for_write=False
    )
    root = config_dir.resolve(strict=True)
    resolved_rel_posix = resolved.relative_to(root).as_posix()

    raw_bytes = _read_bounded_bytes(resolved)
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        raise YamlStoreError("invalid_yaml", f"YAML file is not valid UTF-8: {err}") from err

    revision = _compute_revision(raw_bytes)
    writable, reason = _writability_info(
        rel_posix,
        resolved_rel_posix,
        allow_file_edits=allow_file_edits,
        is_symlink_path=is_symlink_path,
        size_bytes=len(raw_bytes),
    )
    return YamlReadResult(
        path=rel_posix,
        content=content,
        revision=revision,
        size_bytes=len(raw_bytes),
        writable=writable,
        read_only_reason=reason,
    )


def apply_text_edits(original_text: str, edits: list[YamlEdit]) -> str:
    """Apply exact unique substring replacements without reformatting YAML."""
    if not edits:
        raise YamlStoreError("edit_failed", "At least one edit is required")

    current = original_text
    for idx, edit in enumerate(edits):
        if not edit.old:
            raise YamlStoreError("edit_failed", f"Edit #{idx}: 'old' text must not be empty")
        matches = current.count(edit.old)
        if matches == 0:
            raise YamlStoreError("edit_failed", f"Edit #{idx}: 'old' text not found")
        if matches > 1:
            raise YamlStoreError(
                "edit_failed",
                f"Edit #{idx}: 'old' text matched {matches} times; include more context",
            )
        current = current.replace(edit.old, edit.new, 1)
    return current


def _atomic_write_bytes(
    target_path: Path,
    data: bytes,
    *,
    mode_override: int | None = None,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Write bytes atomically using temp file + fsync + optional pre-replace check + os.replace.

    Note: Without cooperating filesystem locks, arbitrary external writers still have a tiny
    OS-level window between before_replace() and os.replace().
    """
    mode = 0o644 if mode_override is None else mode_override
    if mode_override is None:
        try:
            st = target_path.lstat()
            if stat.S_ISREG(st.st_mode):
                mode = stat.S_IMODE(st.st_mode)
        except FileNotFoundError:
            pass

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=f".{target_path.name}.tmp.",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        os.chmod(tmp_path, mode)
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, target_path)
        tmp_path = None
        _fsync_directory(target_path.parent)
    except OSError as err:
        raise YamlStoreError("io_error", f"Atomic write failed: {err}") from err
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of a parent directory after os.replace."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _create_and_prune_backup(
    config_dir: Path,
    rel_posix: str,
    original_bytes: bytes,
    original_revision: str,
) -> str:
    """Persist an atomic backup under .ha_multi_bridge_backups and retain at most 20 per file."""
    root = config_dir.resolve(strict=True)
    backup_root = root / BACKUP_DIR_NAME
    rel_path = Path(rel_posix)
    backup_parent = backup_root / rel_path.parent
    backup_parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(backup_root, 0o700)

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    short_rev = original_revision.removeprefix(REVISION_PREFIX)[:12]
    backup_file = backup_parent / f"{rel_path.name}.{timestamp}_{short_rev}.bak"
    _atomic_write_bytes(backup_file, original_bytes, mode_override=0o600)

    escaped_name = glob.escape(rel_path.name)
    existing = sorted(backup_parent.glob(f"{escaped_name}.*.bak"))
    excess = len(existing) - MAX_BACKUPS_PER_FILE
    if excess > 0:
        for old_backup in existing[:excess]:
            with contextlib.suppress(OSError):
                old_backup.unlink()

    return backup_file.relative_to(root).as_posix()


def _prepare_and_write_patch_sync(
    config_dir: Path,
    raw_path: str,
    if_revision: str,
    edits: list[YamlEdit],
) -> _PreparedPatch:
    """Validate, back up, and atomically write a raw-text YAML patch (run in executor)."""
    validate_revision(if_revision)
    rel_posix, target_path, _ = _resolve_yaml_path(config_dir, raw_path, for_write=True)

    original_bytes = _read_bounded_bytes(target_path)
    current_revision = _compute_revision(original_bytes)
    if current_revision != if_revision:
        raise YamlStoreError(
            "revision_mismatch",
            f"Revision mismatch for {rel_posix!r}: expected {if_revision!r}, "
            f"current is {current_revision!r}",
        )

    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        raise YamlStoreError("invalid_yaml", f"YAML file is not valid UTF-8: {err}") from err

    patched_text = apply_text_edits(original_text, edits)
    patched_bytes = patched_text.encode("utf-8")
    if len(patched_bytes) > MAX_YAML_FILE_BYTES:
        raise YamlStoreError(
            "file_too_large",
            f"Patched file exceeds maximum allowed size of {MAX_YAML_FILE_BYTES} bytes",
        )

    old_doc, old_duplicates = _parse_ha_yaml(original_text, reject_duplicate_keys=False)
    new_doc, new_duplicates = _parse_ha_yaml(patched_text, reject_duplicate_keys=False)

    # Reject any newly introduced duplicate key to prevent silent last-wins key smuggling.
    introduced_duplicates = new_duplicates - old_duplicates
    if introduced_duplicates:
        dup_list = ", ".join(sorted(introduced_duplicates))
        raise YamlStoreError("invalid_yaml", f"Patch introduces duplicate YAML key(s): {dup_list}")

    _check_dangerous_key_changes(
        old_doc,
        new_doc,
        new_duplicates=new_duplicates,
    )
    _check_denied_services(new_doc)

    backup_rel_path = _create_and_prune_backup(
        config_dir, rel_posix, original_bytes, current_revision
    )

    def _verify_unchanged_before_replace() -> None:
        try:
            st = target_path.lstat()
        except OSError as err:
            raise YamlStoreError(
                "revision_mismatch",
                f"Target {rel_posix!r} changed before replace: {err}",
            ) from err
        if not stat.S_ISREG(st.st_mode):
            raise YamlStoreError(
                "revision_mismatch",
                f"Target {rel_posix!r} is no longer a regular file before replace",
            )
        try:
            latest_bytes = _read_bounded_bytes(target_path)
        except YamlStoreError as err:
            raise YamlStoreError(
                "revision_mismatch",
                f"Target {rel_posix!r} changed before replace: {err.message}",
            ) from err
        latest_revision = _compute_revision(latest_bytes)
        if latest_revision != current_revision:
            raise YamlStoreError(
                "revision_mismatch",
                f"Revision mismatch for {rel_posix!r} before replace: "
                f"expected {current_revision!r}, current is {latest_revision!r}",
            )

    _atomic_write_bytes(
        target_path,
        patched_bytes,
        before_replace=_verify_unchanged_before_replace,
    )
    new_revision = _compute_revision(patched_bytes)

    return _PreparedPatch(
        rel_path=rel_posix,
        target_path=target_path,
        original_bytes=original_bytes,
        patched_bytes=patched_bytes,
        previous_revision=current_revision,
        new_revision=new_revision,
        backup_rel_path=backup_rel_path,
    )


def _verify_rollback_target_unchanged(prepared: _PreparedPatch) -> None:
    """Verify target_path is still a regular file matching prepared.new_revision."""
    try:
        st = prepared.target_path.lstat()
    except OSError as err:
        raise YamlStoreError(
            "rollback_conflict",
            f"Cannot verify {prepared.rel_path!r} before rollback ({err}); "
            f"backup preserved at {prepared.backup_rel_path!r}",
        ) from err
    if not stat.S_ISREG(st.st_mode):
        raise YamlStoreError(
            "rollback_conflict",
            f"{prepared.rel_path!r} is no longer a regular file before rollback; "
            f"backup preserved at {prepared.backup_rel_path!r}",
        )

    try:
        current_bytes = _read_bounded_bytes(prepared.target_path)
    except YamlStoreError as err:
        raise YamlStoreError(
            "rollback_conflict",
            f"Cannot verify {prepared.rel_path!r} before rollback ({err.message}); "
            f"backup preserved at {prepared.backup_rel_path!r}",
        ) from err

    if (
        current_bytes != prepared.patched_bytes
        or _compute_revision(current_bytes) != prepared.new_revision
    ):
        raise YamlStoreError(
            "rollback_conflict",
            f"{prepared.rel_path!r} was modified externally during validation; "
            f"skipping rollback to preserve external changes "
            f"(backup preserved at {prepared.backup_rel_path!r})",
        )


def _rollback_if_unchanged_sync(prepared: _PreparedPatch) -> None:
    """Roll back target_path only if current on-disk bytes still match patched_bytes."""
    _verify_rollback_target_unchanged(prepared)
    _atomic_write_bytes(
        prepared.target_path,
        prepared.original_bytes,
        before_replace=lambda: _verify_rollback_target_unchanged(prepared),
    )


def _verify_post_check_revision_sync(prepared: _PreparedPatch) -> None:
    """Verify target_path still matches the patched revision after config validation."""
    try:
        current_bytes = _read_bounded_bytes(prepared.target_path)
    except YamlStoreError as err:
        raise YamlStoreError(
            "external_modification",
            f"{prepared.rel_path!r} could not be verified after config check "
            f"({err.message}); backup preserved at {prepared.backup_rel_path!r}",
        ) from err

    current_revision = _compute_revision(current_bytes)
    if current_revision != prepared.new_revision:
        raise YamlStoreError(
            "external_modification",
            f"{prepared.rel_path!r} was modified externally during config check "
            f"(expected {prepared.new_revision!r}, current is {current_revision!r}); "
            f"leaving external changes untouched "
            f"(backup preserved at {prepared.backup_rel_path!r})",
        )


def _sanitize_config_check_error(check_error: str) -> str:
    """Scrub echoed Voluptuous values and redact secrets from HA config check errors."""
    redactor = LogRedactor()
    sanitized_lines: list[str] = []
    for raw_line in check_error.splitlines():
        bounded = _truncate_utf8(raw_line, MAX_LOG_LINE_BYTES)
        scrubbed = _VOLUPTUOUS_GOT_RE.sub(f"got {REDACTED_MARKER}", bounded)
        sanitized_lines.append(redactor.redact_line(scrubbed))
    return "\n".join(sanitized_lines)


async def _await_rollback_uninterruptibly(
    hass: HomeAssistant,
    prepared: _PreparedPatch,
) -> None:
    """Wait until the rollback executor job finishes, even across repeated cancellations."""
    rollback_future: asyncio.Future[None] = asyncio.ensure_future(
        hass.async_add_executor_job(_rollback_if_unchanged_sync, prepared)
    )
    cancelled_exc: asyncio.CancelledError | None = None
    while not rollback_future.done():
        try:
            await asyncio.shield(rollback_future)
        except asyncio.CancelledError as err:
            if cancelled_exc is None:
                cancelled_exc = err
        except BaseException:
            break

    if cancelled_exc is not None:
        if not rollback_future.cancelled():
            rollback_err = rollback_future.exception()
            if rollback_err is not None:
                _LOGGER.warning(
                    "Skipping rollback for %s after interruption: %s",
                    prepared.rel_path,
                    rollback_err,
                )
        raise cancelled_exc

    rollback_future.result()


async def async_patch_yaml_file(
    hass: HomeAssistant,
    config_dir: Path,
    raw_path: str,
    if_revision: str,
    edits: list[YamlEdit],
    *,
    config_checker: ConfigChecker | None = None,
) -> YamlPatchResult:
    """Apply a raw-text YAML patch and roll back automatically if HA config check fails."""
    # Keep patch preparation uninterruptible across cancellation so yaml_write_lock is never
    # released while the executor thread is still writing, and roll back if cancelled mid-prep.
    prep_future: asyncio.Future[_PreparedPatch] = asyncio.ensure_future(
        hass.async_add_executor_job(
            _prepare_and_write_patch_sync,
            config_dir,
            raw_path,
            if_revision,
            edits,
        )
    )
    prep_cancelled: asyncio.CancelledError | None = None
    while not prep_future.done():
        try:
            await asyncio.shield(prep_future)
        except asyncio.CancelledError as err:
            if prep_cancelled is None:
                prep_cancelled = err
        except BaseException:
            break

    if prep_cancelled is not None:
        if not prep_future.cancelled() and prep_future.exception() is None:
            prepared_on_cancel = prep_future.result()
            try:
                await _await_rollback_uninterruptibly(hass, prepared_on_cancel)
            except Exception as rollback_err:
                _LOGGER.warning(
                    "Skipping rollback for %s after cancellation during preparation: %s",
                    prepared_on_cancel.rel_path,
                    rollback_err,
                )
        raise prep_cancelled

    prepared = prep_future.result()

    checker = config_checker if config_checker is not None else async_check_ha_config_file
    check_error: str | None = None
    try:
        check_error = await checker(hass)
    except Exception as err:
        check_error = f"Home Assistant config check failed unexpectedly: {err}"
    except BaseException:
        try:
            await _await_rollback_uninterruptibly(hass, prepared)
        except Exception as rollback_err:
            _LOGGER.warning(
                "Skipping rollback for %s after interruption: %s",
                prepared.rel_path,
                rollback_err,
            )
        raise

    if check_error is not None:
        safe_check_error = _sanitize_config_check_error(check_error)
        try:
            await _await_rollback_uninterruptibly(hass, prepared)
        except YamlStoreError as rollback_err:
            code = (
                "rollback_conflict"
                if rollback_err.code == "rollback_conflict"
                else "rollback_failed"
            )
            raise YamlStoreError(
                code,
                f"Config check failed ({safe_check_error}) and rollback did not run "
                f"({rollback_err.message})",
            ) from rollback_err
        except Exception as rollback_err:
            raise YamlStoreError(
                "rollback_failed",
                f"Config check failed ({safe_check_error}) and rollback failed ({rollback_err})",
            ) from rollback_err
        raise YamlStoreError("config_check_failed", safe_check_error)

    await hass.async_add_executor_job(_verify_post_check_revision_sync, prepared)

    return YamlPatchResult(
        path=prepared.rel_path,
        previous_revision=prepared.previous_revision,
        new_revision=prepared.new_revision,
        backup_path=prepared.backup_rel_path,
        config_check_ok=True,
    )
