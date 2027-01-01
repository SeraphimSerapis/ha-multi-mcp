# Plan: `ha-multi-mcp` (Multi-site Home Assistant Code Mode MCP in Blood `v0.0.28`)

- [x] **0. Benchmark freeze and Blood `v0.0.28` container spike (kill-or-continue gate):**
      Freeze 10-task `ha-mcp` benchmark suite + LAN baseline; prove Blood `v0.0.28` builds cleanly on Debian 13 -> `distroless/cc-debian13:nonroot`, passes `Poll` + `WorkerPool`, 6 MB / 10k-entity WS frame decode, `ErrorKind.Limit` uncatchable by `pcall`, and trap exit-101 `fsync` journal recovery.
- [x] **1. Dual-era MCP HTTP (`pkg/mcp/http`) and 4-harness matrix:**
      Verify `ha_sdk`, `ha_read`, `ha_control`, `ha_edit` across `2026-07-28` and `2025-11-25` on `/mcp/ro`, `/mcp/rw`, `/mcp` through LiteLLM, Executor, Claude Code, Codex, Antigravity, and Pi Agent.
- [x] **2. Multi-site read-only mirror and Lua query engine (`site-a` + `site-b`):**
      `subscribe_entities` + subscribe-before-fetch registries + incremental `get_entries`, staged `pkg/fuzzy` search, redaction + canary tests, `pkg/verify` policy proof, `site-b` `read_only`.
- [x] **3. Bug diagnosis suite and SEP-3415 MCP Events (Tasks 1 to 6 benchmark gate):**
      Traces, redacted logs, bounded history/statistics, repairs, integration health, `config.check`, `related`, `ha.broken`, plus `pkg/mcp/events` (`events/list`, `events/poll`, `events/stream` SSE with `boot_id:seq` cursors, `ha.events.recent`).
- [x] **4. Scoped device control (`ha_control`, Task 7 gate):**
      Lua-proposes / host-executes, outer `site` + `operation_id`, expanded targets, durable `fsync` journal, pre-registered WS waiter, bounded idempotent batches.
- [x] **5. Automations and scripts editor (`ha_edit`, Task 8 gate):**
      Lossless host handles, 0-based JSON Pointer patches with prior-read `if_revision` + expected old values, `[REDACTED]` guard, pre-edit validator, per-object atomic backups, config + reload verification.
- [x] **6. Editing expansion and allowlisted Core `supervisor/api` (Tasks 9 and 10 gate):**
      Dashboards, storage + allowlisted config-flow helpers, scenes, registries, calendars, to-dos, energy, and allowlisted `supervisor/api` add-on JSON ops.
- [x] **7. Companion HA 2026.12 custom component (`ha_multi_bridge`):**
      `allow_file_edits`-gated `/config/*.yaml` text patching, bounded `aiohasupervisor` journal logs, add-on docs, full HA 2026.12 best practices (`pytest`, `ruff`, `mypy --strict`).
- [ ] **8. CI publishing, host deployment, and `ha-mcp` retirement:**
      GHCR CI, hardened Compose/LiteLLM/Executor deployment, 4-harness E2E, full 10-task benchmark report, and retiring `ha_mcp_tools` on both HA servers after soak.
