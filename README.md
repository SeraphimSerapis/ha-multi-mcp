<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/header-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/header-light.svg">
    <img src="docs/assets/header-dark.svg" alt="HA Multi MCP with Blood" width="100%">
  </picture>
</p>

# HA Multi MCP with Blood

A multi-site Home Assistant Code Mode MCP server written in [Blood](https://blood-lang.org/) (`v0.0.30`), paired with an optional Home Assistant `2026.12+` companion custom component (`ha_multi_bridge`).

## What it does

* **Compact Code Mode catalog.** Exposes 4 tools (`ha_sdk`, `ha_read`, `ha_control`, `ha_edit`) with a ~1.6 KB read-only schema instead of dozens of flat tools.
* **Multi-site live WebSocket mirrors.** Connects to 1 to 16 Home Assistant instances over `http://` or `https://` from a mounted read-only `/config/sites.json`, maintaining per-site in-memory entity, device, area, floor, label, config-entry, and live state mirrors. HTTPS connections use Blood's zero-FFI `tls.Unaudited` TLS 1.3 stack verifying against `/etc/ssl/certs/ca-certificates.crt` (bind-mount a custom CA bundle there for private CAs). Because `tls.Unaudited` is pre-alpha and unaudited, use it on private LAN, VPN, or Tailscale links rather than the public internet.
* **Dual-era MCP HTTP and SEP-3415 Events.** Serves both stateless `2026-07-28` and sessionful `2025-11-25` MCP HTTP clients (Claude Code, Codex, Antigravity, Pi Agent, LiteLLM, Executor) plus `events/list`, `events/poll`, and `events/stream` backed by an O(1) ring buffer with restart-safe `boot_id:seq` cursors.
* **Defense-in-depth safety.** Enforces fail-closed `HA_MULTI_MODE=ro|rw`, split `/mcp/ro` and `/mcp/rw` bearer routes with constant-time SHA-256 auth, per-site policies (`read_only`, `safe_control`, `full_edit`), entity/domain/device/group/scene/helper exclusions, service denylists, `fsync` mutation journaling, lossless JSON Pointer patching with `if_revision`, `expected`, and top-level `id` binding, atomic pre-edit backups, unified secret and exclusion masking, and a zero-FFI `distroless/cc-debian13:nonroot` container image (~32.6 MB).

## Quick start

1. Copy [config/sites.example.json](config/sites.example.json) to `config/sites.json` and set your site URLs, `token_env` names (`HA_*`, never raw tokens), policies, and exclusions.
2. Copy [.env.example](.env.example) to `.env` and populate bearer and Home Assistant tokens.
3. Build, verify, and run in a hardened container:

```sh
docker buildx build -f Dockerfile.build --target tests .
docker buildx build -f Dockerfile.build --target runtime --load -t ha-multi-mcp:v0.1 .
./tests/spike_smoke.sh ha-multi-mcp:v0.1
./tests/harness_matrix.sh ha-multi-mcp:v0.1
./tests/e2e_mock_ha.sh ha-multi-mcp:v0.1

docker run -d --name ha-multi-mcp \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --memory=512m \
  -p 127.0.0.1:8765:8765 \
  -v ./config/sites.json:/config/sites.json:ro \
  -v ./data:/data \
  --env-file .env \
  ha-multi-mcp:v0.1
```

Make sure `./data` is writable by container nonroot uid `65532`. For read-only `HA_MULTI_MODE=ro`, you can substitute `--tmpfs /data:rw,noexec,nosuid,size=16m`.

## Optional companion component (`ha_multi_bridge`)

Install `custom_components/ha_multi_bridge/` into Home Assistant `2026.12+` if you want admin-only WebSocket access to allowlisted `/config/*.yaml` reads, opt-in raw YAML text patching (`allow_file_edits` defaults to `false`, with transactional config check and rollback), and bounded redacted Supervisor journal logs.

Run the companion checks locally with Python 3.14 and `uv`:

```sh
uv venv .venv
uv pip install --python .venv/bin/python \
  "homeassistant==2026.12.4" "aiohasupervisor==0.12.0" \
  "pytest>=8.0" "pytest-asyncio>=1.0" "ruff>=0.9" "mypy>=1.14"
.venv/bin/ruff check .
.venv/bin/mypy --strict custom_components/ha_multi_bridge tests/ha_multi_bridge benchmarks/probe_ha_mcp.py
.venv/bin/pytest -q tests/ha_multi_bridge
```

## Operational notes and v0.1 limitations

* **Admin token requirement.** Home Assistant REST config, reload, log, and `ha_multi_bridge` endpoints require an admin Long-Lived Access Token. Non-admin tokens receive HTTP 401 on admin-only endpoints; a REST 401 rejects that request without latching the site offline.
* **Bounded `events/stream` SSE.** In v0.1, `events/stream` is a bounded snapshot-and-close SSE stream that emits available events since the requested cursor and then closes. Use `events/poll` with `boot_id:seq` cursors for continuous polling.
* **Target selectors.** `ha_control` follows Home Assistant `2026.12` indirect selector rules (skipping disabled, hidden, and `config`/`diagnostic` entities on area, floor, device, and inherited label selectors). `target.exclude` is rejected in v0.1 rather than silently ignored; resolve and pass explicit `entity_id` lists instead.
* **Empty JSON arrays in Lua.** Empty JSON arrays (`[]`) appear as empty tables (`{}`) inside Lua `ha_read`/`ha_edit` scripts. Use `ha.array()` when asserting or writing an empty JSON array in `ha_edit`.
* **Concurrency and external edits.** Concurrent `ha_edit` mutations are serialized per site in-process and guarded with revision checks, top-level ID binding, and atomic backups. Out-of-band Home Assistant UI edits or external filesystem editors still have an inherent TOCTOU window because Home Assistant's upstream REST config endpoints lack atomic compare-and-swap.

## Architecture, invariants, and benchmarks

* [docs/state-machines.md](docs/state-machines.md): audited state machines, source-tagged invariants, and transition tables across the Blood server and `ha_multi_bridge`.
* [benchmarks/suite.md](benchmarks/suite.md): frozen 10-task benchmark protocol and live head-to-head LAN and VPN measurements against `homeassistant-ai/ha-mcp`.
* [AGENTS.md](AGENTS.md): repository verification gates and safety invariants for coding agents.
