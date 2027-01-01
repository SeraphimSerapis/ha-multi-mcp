"""Deterministic offline seeded fuzz tests for YAML store and Supervisor log redaction."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from custom_components.ha_multi_bridge.const import (
    HARD_BLOCKED_FILENAMES,
    MAX_LOG_LINE_BYTES,
    UI_OWNED_YAML_FILES,
)
from custom_components.ha_multi_bridge.supervisor_logs import (
    LogRedactor,
    SupervisorLogsError,
    _truncate_utf8,
    validate_service_name,
)
from custom_components.ha_multi_bridge.yaml_store import (
    YamlEdit,
    YamlStoreError,
    _check_dangerous_key_changes,
    _check_denied_services,
    _parse_ha_yaml,
    _resolve_yaml_path,
    apply_text_edits,
    validate_revision,
)


def _rand_str(rng: random.Random, alphabet: str, max_len: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, max_len)))


def test_fuzz_resolve_yaml_path_containment(tmp_path: Path) -> None:
    """Seeded path fuzzing must never escape config_dir or accept blocked/UI-owned files."""
    rng = random.Random(20261231)  # noqa: S311
    cfg = tmp_path / "config"
    cfg.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("secret: 1\n", encoding="utf-8")
    (cfg / "escape.yaml").symlink_to(outside)
    (cfg / "ok.yaml").write_text("a: 1\n", encoding="utf-8")

    alphabet = "abc./\\~:%\x00_-yamlYML"
    for _ in range(300):
        candidate = _rand_str(rng, alphabet, 36)
        try:
            rel_posix, resolved, is_symlink = _resolve_yaml_path(cfg, candidate, for_write=True)
        except YamlStoreError:
            continue
        assert not is_symlink
        assert resolved.is_relative_to(cfg.resolve())
        assert rel_posix.lower().endswith((".yaml", ".yml"))
        assert rel_posix.lower() not in UI_OWNED_YAML_FILES
        assert Path(rel_posix).name.lower() not in HARD_BLOCKED_FILENAMES

    # Explicit traversal, symlink, UI-owned, and blocked targets must always fail.
    for bad in [
        "../outside.yaml",
        "/etc/passwd",
        "escape.yaml",
        "secrets.yaml",
        "automations.yaml",
        "scripts.yaml",
        "scenes.yaml",
        "configuration.yaml\x00.txt",
        ".storage/auth",
    ]:
        with pytest.raises(YamlStoreError):
            _resolve_yaml_path(cfg, bad, for_write=True)


def test_fuzz_yaml_parser_and_security_validators() -> None:
    """Seeded YAML AST, revision, and edit fuzzing must never raise unhandled exceptions."""
    rng = random.Random(20261232)  # noqa: S311
    yaml_tokens = [
        "a: 1\n",
        "b:\n  - x\n  - y\n",
        "homeassistant:\n  name: Home\n",
        "c: !secret my_key\n",
        "d: !include sub.yaml\n",
        "  bad: [1, 2\n",
        "&a\n*a\n",
        "key: 'val'\n",
        "{x: 1, y: [2, 3]}\n",
    ]
    for _ in range(200):
        doc_text = "".join(rng.choice(yaml_tokens) for _ in range(rng.randint(1, 6)))
        try:
            parsed, dups = _parse_ha_yaml(doc_text, reject_duplicate_keys=True)
            _check_denied_services(parsed)
            _check_dangerous_key_changes(parsed, parsed, new_duplicates=dups)
        except YamlStoreError:
            pass

    # Seeded revision validator fuzzing must reject everything except exact sha256:<64 hex>.
    rev_alpha = "sha256:0123456789abcdefABCDEFg- \n"
    for _ in range(250):
        cand = _rand_str(rng, rev_alpha, 80)
        try:
            out = validate_revision(cand)
            assert out.startswith("sha256:")
            assert len(out) == 71
        except YamlStoreError:
            pass

    # Seeded apply_text_edits fuzzing must stay safe and deterministic.
    base = "homeassistant:\n  name: Home\nlogger:\n  default: info\n"
    for _ in range(100):
        old_s = _rand_str(rng, "homeassistant: logger\n ", 12)
        new_s = _rand_str(rng, "abc123: \n", 12)
        try:
            res = apply_text_edits(base, [YamlEdit(old=old_s, new=new_s)])
            assert isinstance(res, str)
        except YamlStoreError:
            pass


def test_fuzz_log_redactor_and_service_validator() -> None:
    """Seeded Supervisor log redactor fuzzing must stay bounded and never leak canaries."""
    rng = random.Random(20261233)  # noqa: S311
    redactor = LogRedactor()
    canary = "ghp_PyFuzzCanarySecret9876543210abcd"
    jwt_canary = (
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiJmdXp6In0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    alphabet = "abcXYZ0123:= /?@#&\"'()[]{}<>-_\t"

    for i in range(300):
        noise = _rand_str(rng, alphabet, 120)
        if i % 3 == 0:
            line = f"{noise} Authorization: Bearer {canary} token={canary}"
        elif i % 3 == 1:
            line = f"{noise} https://user:{canary}@example.invalid/path {jwt_canary}"
        else:
            line = f"{noise} password='{canary}'"
        red = redactor.redact_line(line)
        assert canary not in red
        assert jwt_canary not in red
        trunc = _truncate_utf8(red, MAX_LOG_LINE_BYTES)
        assert len(trunc.encode("utf-8")) <= MAX_LOG_LINE_BYTES

    svc_alpha = "abc0123_-./../ \n"
    for _ in range(200):
        cand = _rand_str(rng, svc_alpha, 40)
        try:
            valid = validate_service_name(cand)
            assert "/" not in valid
            assert ".." not in valid
        except SupervisorLogsError:
            pass
