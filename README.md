# ha-multi-mcp

A multi-site Home Assistant Code Mode MCP server written in [Blood](https://blood-lang.org/) (`v0.0.30`), paired with an optional Home Assistant `2026.12+` companion custom component (`ha_multi_bridge`).

## Highlights

* **Compact Code Mode catalog:** Exposes 4 tools (`ha_sdk`, `ha_read`, `ha_control`, `ha_edit`) with a ~1.6 KB read-only schema instead of dozens of flat tools.
* **Multi-site live WebSocket mirrors:** Connects to 1 to 16 Home Assistant instances over `http://` or `https://` from a mounted read-only `/config/sites.json`, maintaining per-site in-memory entity, device, area, floor, label, config-entry, and live state mirrors. HTTPS connections use Blood's pure-Blood zero-FFI `tls.Unaudited` TLS 1.3 stack verifying against `/etc/ssl/certs/ca-certificates.crt` (bind-mount a custom CA bundle there for private homelab CAs). `tls.Unaudited` is pre-alpha and unaudited: treat it as zero-FFI defense-in-depth for private LAN, VPN, or Tailscale links, not for hostile public internet exposure.
* **Dual-era MCP HTTP + SEP-3415 Events:** Supports both modern stateless `2026-07-28` and legacy sessionful `2025-11-25` MCP HTTP clients (Claude Code, Codex, Antigravity, Pi Agent, LiteLLM, Executor) plus `events/list`, `events/poll`, and `events/stream` with restart-safe `boot_id:seq` cursors.
* **Defense-in-depth safety:** Fail-closed `HA_MULTI_MODE=ro|rw`, split `/mcp/ro` and `/mcp/rw` bearer routes with constant-time SHA-256 auth, per-site policies (`read_only`, `safe_control`, `full_edit`), entity/domain exclusions, service denylists, `fsync` mutation journaling, lossless JSON Pointer patching with `if_revision` + `expected` checks and atomic backups, unified secret redaction, and a zero-FFI `distroless/cc-debian13:nonroot` container image (~32.6 MB). See [docs/state-machines.md](docs/state-machines.md) for the audited state-machine invariants and transition tables.

## Quick start

1. Copy [config/sites.example.json](config/sites.example.json) to `config/sites.json` and edit your site URLs, `token_env` names (`HA_*`, never raw tokens), policies, and exclusions.
2. Copy [.env.example](.env.example) to `.env` and populate bearer and HA tokens.
3. Build, test, and run in a hardened container:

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

Make sure `./data` is writable by container nonroot uid `65532` (for read-only `HA_MULTI_MODE=ro`, you can substitute `--tmpfs /data:rw,noexec,nosuid,size=16m`).

## Optional companion component (`ha_multi_bridge`)

Install `custom_components/ha_multi_bridge/` into Home Assistant if you want admin-only WebSocket access to allowlisted `/config/*.yaml` reads, opt-in raw YAML text patching (`allow_file_edits` defaults to `false`, with transactional config check and rollback), and bounded Supervisor journal logs.

## Operational notes and v0.1 limitations

* **Admin token requirement:** Home Assistant REST config, reload, log, and `ha_multi_bridge` companion endpoints require an admin Long-Lived Access Token. Non-admin tokens receive HTTP 401 on admin-only endpoints; a REST 401 rejects that request without latching the site offline.
* **Bounded `events/stream` SSE:** In v0.1, `events/stream` is a bounded snapshot-and-close SSE stream that emits available events since the requested cursor and then closes. Use `events/poll` with `boot_id:seq` cursors for continuous polling.
* **Concurrency and external edits:** Concurrent `ha_edit` mutations are serialized per site in-process and guarded with revision checks and atomic backups. Out-of-band Home Assistant UI edits or non-cooperating external filesystem editors still have an inherent TOCTOU window because Home Assistant's upstream config endpoints lack atomic compare-and-swap.

## Benchmarks

See [benchmarks/suite.md](benchmarks/suite.md) for the frozen 10-task benchmark protocol and live head-to-head LAN and VPN measurements against `homeassistant-ai/ha-mcp`.
