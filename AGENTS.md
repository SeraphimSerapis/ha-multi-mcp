# AGENTS.md: HA Multi MCP with Blood

Repository rules and verification gates for `ha-multi-mcp` (Blood `v0.0.30` MCP server + Home Assistant `2026.12+` companion `ha_multi_bridge`).

## Verification gates

Run every applicable gate before committing or opening a PR:

* **Blood server check, lint (`0` warnings required), and unit tests:**
  ```sh
  docker buildx build -f Dockerfile.build --target tests .
  ```
* **Runtime image and all 3 container E2E suites:**
  ```sh
  docker buildx build -f Dockerfile.build --target runtime --load -t ha-multi-mcp:v0.2 .
  ./tests/spike_smoke.sh ha-multi-mcp:v0.2
  ./tests/harness_matrix.sh ha-multi-mcp:v0.2
  ./tests/e2e_mock_ha.sh ha-multi-mcp:v0.2
  ```
* **Shell syntax check (loop each file individually; POSIX `sh -n` parses only its first operand):**
  ```sh
  for s in install-blood.sh benchmarks/run_live_ro.sh benchmarks/run_live_multi_ro.sh tests/spike_smoke.sh tests/harness_matrix.sh tests/e2e_mock_ha.sh; do sh -n "$s"; done
  ```
* **Companion component (`ha_multi_bridge`) and Python probes:**
  ```sh
  ruff check .
  mypy --strict custom_components/ha_multi_bridge tests/ha_multi_bridge benchmarks/probe_ha_mcp.py benchmarks/probe_ha_multi.py
  pytest -q tests/ha_multi_bridge
  ```
  Ensure `pytest-asyncio>=1.0` is installed in the test environment (the suite runs async tests using `asyncio_mode = "auto"`).

## State machines and safety invariants

Read [docs/state-machines.md](docs/state-machines.md) before editing site mirror lifecycles, the mutation journal, `ha_control` or `ha_edit` dispatch, SEP-3415 event buffering, MCP HTTP lock-split dispatch, or bridge YAML patching.

* **Auth and policy checks:** Keep `src/policy.blood` fail-closed (`is_entity_excluded` rejects invalid entity IDs), keep per-site policy names (`read_only`, `control`, `full_edit`) consistent across server code and docs, keep `ha_control` (routine, `destructiveHint: false`) and `ha_control_sensitive` (sensitive, 1-call / 1-entity cap, `destructiveHint: true`, `openWorldHint: true`, never on `/mcp/ro` or `read_only`) strictly separated with configurable risk tiers (`sensitive_domains`, `sensitive_services` with exact `domain.service` and `domain.*` wildcards, `sensitive_device_classes`, `sensitive_entities`, `routine_entities` where `exclude_*` and denied services win first, `sensitive_services` and `sensitive_entities` beat `routine_entities`, root `sites.json` replaces built-in defaults globally, and per-site `sites[]` unions additively with global), keep `cover.open_cover`/`close_cover`/`set_cover_position` batchable only on verified-routine covers and all-routine cover groups (with `*.toggle` and all sensitive targets/services capped at 1 call / 1 entity), and preserve the exhaustively checked 1,728 access-matrix + 17,280 risk/cap + 27 step-risk aggregation combinations in `src/policy_verify.blood`.
* **Exclusions and redaction:** Never leak excluded entities, domains, devices, or secrets through reads, repairs, config dumps, or error messages (never leak `device_class` or sensitive status of excluded entities). Keep `mask_excluded_json_in_place` index-preserving on config documents, keep `ha.yaml.*` disabled on any site with active exclusions, and reject echoed `[REDACTED]`, `[DEPTH_LIMIT]`, and `[EXCLUDED]` markers on `ha_control`, `ha_control_sensitive`, and `ha_edit` writes.
* **Approval posture (`v0.2.0`):** `ha_control` emits `destructiveHint: false` so gateways deriving approval from MCP annotations auto-approve routine `ha_control` calls, while `ha_control_sensitive` (`destructiveHint: true`, `openWorldHint: true`) and `ha_edit` (`destructiveHint: true`) remain approval-gated (because `ha_edit` can author automations/scripts or modify entity `device_class`/IDs).
* **Mutation safety:** Preserve `fsync` stage-before-commit journaling, `journal-status` / `journal-reconcile` operator subcommands, pre-edit atomic backups, top-level `id` binding on automation/scene writes, post-write postcondition verification, and `OutcomeUnknown` classification whenever an earlier step or upstream request may have mutated Home Assistant.
* **Home Assistant `2026.12+` companion parity:** Keep `custom_components/ha_multi_bridge/const.py` denied service domains (`hassio`, `rest_command`, `command_line`, `logger`, `mqtt`, `conversation`, `assist_satellite`, etc.), denied exact services (`camera.snapshot`, `camera.record`, etc.), and `DANGEROUS_YAML_KEYS` (`resources`, `resource_mode`, `extra_module_url`, `whitelist_external_dirs`, etc.) aligned with the Blood server policy (`src/policy.blood`), and keep Jinja templates blocked under YAML service keys. Keep automated parity and manifest tests (`tests/ha_multi_bridge/test_policy_parity.py`, `tests/ha_multi_bridge/test_hacs_manifest.py`) green.
* **Blood toolchain and container:** Keep `Dockerfile.build` base images pinned by `@sha256` digest, keep Blood zero-FFI targeting `distroless/cc-debian13:nonroot`, and update `.dockerignore` whenever adding non-build root paths. Never bypass `blood --frozen lint` warnings.

## Git and public repository hygiene

* This is a public open-source repository. Keep personal hostnames, private LAN IPs, local home paths, and real tokens out of tracked files, tests, and fixtures.
* Use Conventional Commits and update [docs/state-machines.md](docs/state-machines.md) whenever a state space, guard, or transition changes.
