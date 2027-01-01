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
  docker buildx build -f Dockerfile.build --target runtime --load -t ha-multi-mcp:v0.1 .
  ./tests/spike_smoke.sh ha-multi-mcp:v0.1
  ./tests/harness_matrix.sh ha-multi-mcp:v0.1
  ./tests/e2e_mock_ha.sh ha-multi-mcp:v0.1
  ```
* **Shell syntax check (loop each file individually; POSIX `sh -n` parses only its first operand):**
  ```sh
  for s in install-blood.sh benchmarks/run_live_ro.sh benchmarks/run_live_multi_ro.sh tests/spike_smoke.sh tests/harness_matrix.sh tests/e2e_mock_ha.sh; do sh -n "$s"; done
  ```
* **Companion component (`ha_multi_bridge`):**
  ```sh
  ruff check .
  mypy --strict custom_components/ha_multi_bridge tests/ha_multi_bridge benchmarks/probe_ha_mcp.py
  pytest -q tests/ha_multi_bridge
  ```
  Ensure `pytest-asyncio>=1.0` is installed in the test environment (the suite has 41 `async def` tests using `asyncio_mode = "auto"`).

## State machines and safety invariants

Read [docs/state-machines.md](docs/state-machines.md) before editing site mirror lifecycles, the mutation journal, `ha_control` or `ha_edit` dispatch, SEP-3415 event buffering, MCP HTTP lock-split dispatch, or bridge YAML patching.

* **Auth and policy proofs:** Keep `src/policy.blood` fail-closed (`is_entity_excluded` rejects invalid entity IDs) and preserve the 432/432 exhaustive proofs in `src/policy_verify.blood`.
* **Exclusions and redaction:** Never leak excluded entities, domains, devices, or secrets through reads, repairs, config dumps, or error messages. Keep `mask_excluded_json_in_place` index-preserving on config documents and reject echoed `[REDACTED]`, `[DEPTH_LIMIT]`, and `[EXCLUDED]` markers on writes.
* **Mutation safety:** Preserve `fsync` stage-before-commit journaling, pre-edit atomic backups, top-level `id` binding on automation/scene writes, and `OutcomeUnknown` classification whenever an earlier step or upstream request may have mutated Home Assistant.
* **Home Assistant `2026.12+` companion parity:** Keep `custom_components/ha_multi_bridge/const.py` denied service domains (`hassio`, `rest_command`, `command_line`, etc.) and `DANGEROUS_YAML_KEYS` (`resources`, `resource_mode`, `extra_module_url`, etc.) aligned with the Blood server policy, and keep Jinja templates blocked under YAML service keys.
* **Blood toolchain and container:** Keep `Dockerfile.build` base images pinned by `@sha256` digest, keep Blood zero-FFI targeting `distroless/cc-debian13:nonroot`, and update `.dockerignore` whenever adding non-build root paths. Never bypass `blood --frozen lint` warnings.

## Git and public repository hygiene

* This is a public open-source repository. Keep personal hostnames, private LAN IPs, local home paths, and real tokens out of tracked files, tests, and fixtures.
* Use Conventional Commits and update [docs/state-machines.md](docs/state-machines.md) whenever a state space, guard, or transition changes.
