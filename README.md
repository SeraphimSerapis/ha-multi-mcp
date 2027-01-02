<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/header-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/header-light.svg">
    <img src="docs/assets/header-dark.svg" alt="" width="100%">
  </picture>
</p>

# HA Multi MCP with Blood

Connect an AI coding or automation client to **1 to 16 Home Assistant instances** through a single hardened container and a compact **5-tool Code Mode** interface (`ha_sdk`, `ha_read`, `ha_control`, `ha_control_sensitive`, `ha_edit`).

Instead of loading dozens of per-action tool schemas into every prompt, HA Multi MCP keeps a live in-memory WebSocket mirror of each Home Assistant site and lets the model run short, sandboxed Lua 5.1 queries across one site or all sites at once.

### Example: one `ha_read` call across two Home Assistant sites

Your MCP client calls `ha_read` with a single Lua expression:

```lua
return ha.broken { site = "all", group_by = "integration", limit = 50 }
```

The server scans both in-memory mirrors in roughly 2 ms with zero Home Assistant round trips and returns a redacted, bounded JSON envelope:

```json
{
  "ok": true,
  "site": "all",
  "data": {
    "sites": [
      {
        "site": "home",
        "group_by": "integration",
        "unavailable_total": 3,
        "unknown_total": 0,
        "grouped": {
          "zigbee2mqtt": [
            "sensor.garage_door_battery (unavailable)",
            "light.patio_string (unavailable)"
          ],
          "esphome": [
            "sensor.attic_humidity (unavailable)"
          ]
        },
        "failing_entries": [
          {
            "entry_id": "01J8EXAMPLEENTRY0001",
            "domain": "esphome",
            "title": "Attic Sensor Node",
            "state": "setup_retry",
            "reason": "Connection refused"
          }
        ]
      },
      {
        "site": "cabin",
        "group_by": "integration",
        "unavailable_total": 0,
        "unknown_total": 0,
        "grouped": {},
        "failing_entries": []
      }
    ]
  },
  "warnings": [],
  "truncated": false
}
```

### How it works

```text
MCP Client (2026-07-28 or 2025-11-25 HTTP + Bearer)
  -> /mcp/ro (ha_sdk, ha_read) | /mcp/rw (ha_control, ha_control_sensitive, ha_edit) | /mcp (all 5)
  -> Sandboxed Lua 5.1 VM (step, memory, depth, table, wall-clock, host-call caps)
  -> In-RAM per-site WebSocket mirrors (entities, devices, areas, floors, labels, states)
  -> Live HA WS/REST calls for traces, logs, history, control, and revision-checked edits
  -> Optional ha_multi_bridge custom component (allowlisted YAML + Supervisor logs)
```

HA Multi MCP is written in [Blood](https://blood-lang.org/) (`v0.0.30`) and ships as a `32.6 MB` (`linux/amd64`, multi-arch `linux/amd64` + `linux/arm64`) distroless container with zero FFI dependencies. Blood and its built-in Lua 5.1 and `tls.Unaudited` packages are pre-alpha and unaudited; read [SECURITY.md](SECURITY.md) before exposing write access.

---

## 5-minute quick start

### Option A: Multi-site with Docker Compose (recommended)

1. Copy the example configuration files:

```sh
cp config/sites.example.json config/sites.json
cp .env.example .env
```

2. Generate two distinct 32-byte bearer tokens and paste them into `.env` alongside your Home Assistant Long-Lived Access Tokens (`HA_HOME_TOKEN`, `HA_CABIN_TOKEN`):

```sh
openssl rand -hex 32   # HA_MULTI_RO_BEARER_TOKEN
openssl rand -hex 32   # HA_MULTI_RW_BEARER_TOKEN
```

3. Edit `config/sites.json` with your Home Assistant URLs (`http://<ip>:8123` or `https://<host>:8123`). Both sites default to `"policy": "read_only"`, and [docker-compose.yml](docker-compose.yml) defaults to `HA_MULTI_MODE=ro` with a read-only root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, loopback port binding (`127.0.0.1:8765`), and a named `/data` volume.

4. Start the server:

```sh
docker compose pull
docker compose up -d
```

### Option B: Single-site environment shortcut (no `sites.json`)

If you have one Home Assistant instance and do not mount `/config/sites.json`, pass `HA_URL` and `HA_TOKEN` directly:

```sh
RO_TOKEN=$(openssl rand -hex 32)
docker run -d --name ha-multi-mcp \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges:true \
  --memory=512m \
  --tmpfs /data:rw,noexec,nosuid,size=16m \
  -p 127.0.0.1:8765:8765 \
  -e HA_MULTI_MODE=ro \
  -e HA_MULTI_RO_BEARER_TOKEN="$RO_TOKEN" \
  -e HA_URL="http://192.0.2.10:8123" \
  -e HA_TOKEN="your-home-assistant-long-lived-token" \
  -e HA_SITE_NAME="home" \
  -e HA_POLICY="read_only" \
  ghcr.io/seraphimserapis/ha-multi-mcp:v0.2.0
```

Optional single-site env filters: `HA_EXCLUDE_DOMAINS` (comma-separated, e.g. `camera,alarm_control_panel`) and `HA_EXCLUDE_ENTITIES` (comma-separated exact IDs or trailing `*` prefix globs). For write mode (`HA_MULTI_MODE=rw`), mount a persistent `/data` volume instead of `--tmpfs` so the mutation journal and pre-edit backups survive restarts.

### Verify with your first query

Check container readiness (unauthenticated):

```sh
curl -s http://127.0.0.1:8765/healthz
```

Run a read-only `ha_read` call against `/mcp/ro` (loading `HA_MULTI_RO_BEARER_TOKEN` from `.env` if you used Compose, or substituting `$RO_TOKEN` from Option B):

```sh
set -a && . ./.env && set +a
curl -s http://127.0.0.1:8765/mcp/ro \
  -H "Authorization: Bearer $HA_MULTI_RO_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "MCP-Protocol-Version: 2026-07-28" \
  -H "Mcp-Method: tools/call" \
  -H "Mcp-Name: ha_read" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "ha_read",
      "arguments": {
        "code": "return ha.overview { site = \"all\" }"
      },
      "_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {}
      }
    }
  }'
```

---

## Client setup and compatibility

HA Multi MCP serves both stateless `2026-07-28` and sessionful `2025-11-25` Streamable HTTP MCP clients on `/mcp/ro`, `/mcp/rw`, and `/mcp`. Point read-only agents at `/mcp/ro` with `HA_MULTI_RO_BEARER_TOKEN`; use `/mcp` or `/mcp/rw` with `HA_MULTI_RW_BEARER_TOKEN` only when `HA_MULTI_MODE=rw` and mutations are intended.

### Compatibility matrix

| Client / Gateway | Status | Notes |
|---|---|---|
| Direct Streamable HTTP (`2026-07-28` & `2025-11-25` probes) | **Live-Tested** | Exercised against two live Home Assistant `2026.12.4` sites in `benchmarks/` |
| Claude Code | **Protocol-Simulated** | HTTP/JSON-RPC envelope verified in `tests/harness_matrix.sh` |
| Codex | **Protocol-Simulated** | HTTP/JSON-RPC envelope verified in `tests/harness_matrix.sh` |
| Antigravity | **Protocol-Simulated** | HTTP/JSON-RPC envelope verified in `tests/harness_matrix.sh` |
| Pi | **Protocol-Simulated** | HTTP/JSON-RPC envelope verified in `tests/harness_matrix.sh` |
| LiteLLM | **Protocol-Simulated** | Split `/mcp/ro` and `/mcp/rw` route envelopes verified in `tests/harness_matrix.sh` |
| Cursor | **Untested** | Standard Streamable HTTP config below; community reports welcome |

### Client configuration examples

<details>
<summary><strong>Claude Code</strong> (<code>claude mcp add</code>)</summary>

```sh
claude mcp add --transport http ha-multi-ro http://127.0.0.1:8765/mcp/ro \
  --header "Authorization: Bearer ${HA_MULTI_RO_BEARER_TOKEN}"
```

</details>

<details>
<summary><strong>Codex</strong> (<code>~/.codex/config.toml</code>)</summary>

```toml
[mcp_servers.ha_multi_ro]
url = "http://127.0.0.1:8765/mcp/ro"
bearer_token_env_var = "HA_MULTI_RO_BEARER_TOKEN"
```

</details>

<details>
<summary><strong>Antigravity</strong> (<code>mcp_config.json</code>)</summary>

```json
{
  "mcpServers": {
    "ha-multi-ro": {
      "serverUrl": "http://127.0.0.1:8765/mcp/ro",
      "headers": {
        "Authorization": "Bearer YOUR_RO_BEARER_TOKEN"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Pi</strong> (MCP server configuration)</summary>

```json
{
  "mcpServers": {
    "ha-multi-ro": {
      "url": "http://127.0.0.1:8765/mcp/ro",
      "headers": {
        "Authorization": "Bearer YOUR_RO_BEARER_TOKEN"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Cursor</strong> (<code>.cursor/mcp.json</code>)</summary>

```json
{
  "mcpServers": {
    "ha-multi-ro": {
      "url": "http://127.0.0.1:8765/mcp/ro",
      "headers": {
        "Authorization": "Bearer YOUR_RO_BEARER_TOKEN"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>LiteLLM</strong> (<code>mcp.yaml</code> split RO/RW servers)</summary>

```yaml
mcp_servers:
  ha_multi_ro:
    url: "http://ha-multi-mcp:8765/mcp/ro"
    transport: "http"
    auth_type: "bearer_token"
    auth_value: "os.environ/HA_MULTI_RO_BEARER_TOKEN"
  ha_multi_rw:
    url: "http://ha-multi-mcp:8765/mcp/rw"
    transport: "http"
    auth_type: "bearer_token"
    auth_value: "os.environ/HA_MULTI_RW_BEARER_TOKEN"
```

</details>

---

## Routes, authentication, and site policy matrix

Every authorization layer (process mode, HTTP route, bearer token, per-site policy, entity/domain exclusions, service denylist, and risk tier) can only narrow access, never widen it. All 1,728 access-matrix combinations, 17,280 risk-tier, `sensitive_services`, cover/idempotent-domain batching, and cap combinations, and 27 step-risk aggregation triples are exhaustively checked in `src/policy_verify.blood`.

### HTTP routes

| Route | Auth required | `HA_MULTI_MODE=ro` | `HA_MULTI_MODE=rw` | SEP-3415 events (`events/*`) |
|---|---|---|---|---|
| `GET /healthz` | None | `200 OK` JSON readiness | `200 OK` JSON readiness | No |
| `POST /mcp/ro` | RO or RW bearer | `ha_sdk`, `ha_read` | `ha_sdk`, `ha_read` | Yes (`list`, `poll`, `stream`) |
| `POST /mcp/rw` | RW bearer only | Rejected (`403`) | `ha_control`, `ha_control_sensitive`, `ha_edit` | No |
| `POST /mcp` | RO or RW bearer | `ha_sdk`, `ha_read` (even with RW token) | RO bearer: `ha_sdk`, `ha_read`; RW bearer: all 5 tools | Yes (`list`, `poll`, `stream`) |

Missing or invalid bearer tokens return HTTP `401 Unauthorized` with `WWW-Authenticate: Bearer`. Valid RO tokens hitting `/mcp/rw`, requests containing an `Origin` header, or requests with a `Host` outside `HA_MULTI_ALLOWED_HOSTS` return HTTP `403 Forbidden`.

### Per-site policies (`config/sites.json`)

| Site policy | Allowed tools | Scope and safeguards |
|---|---|---|
| `read_only` | `ha_sdk`, `ha_read` | Mirror queries, traces, logs, history, repairs, references, config reads. Zero mutations. |
| `control` | `ha_sdk`, `ha_read`, `ha_control`, `ha_control_sensitive` | Adds single-site journaled service calls (`ha.power`, `ha.call`) split by risk tier. `ha_control` (`destructiveHint: false`) serves routine targets and batches idempotent services (including `cover.open_cover`, `cover.close_cover`, and `cover.set_cover_position` on verified-routine covers and all-routine cover groups). `ha_control_sensitive` (`destructiveHint: true`, `openWorldHint: true`, strict 1-call / 1-entity cap) serves sensitive targets and services (locks, alarms, valves, sirens, garage/gate covers, default raw-protocol `sensitive_services`, and configured `sensitive_entities`). Blocks denied domains/services (`hassio`, `shell_command`, `python_script`, `rest_command`, `command_line`, `camera.snapshot`, `camera.record`, etc.); `*.toggle` and non-idempotent domains stay capped to 1 step and 1 target entity per call. |
| `full_edit` | All 5 tools | Adds `ha_edit`: configuration authoring, dashboards, helpers, registries, calendars, to-dos, energy preferences, allowlisted Supervisor add-on ops (`start`, `stop`, `restart`, `update`, `options`), and opt-in `ha_multi_bridge` YAML patches. Keep `ha_edit` approval-gated alongside `ha_control_sensitive` (it can author scripts/automations or change entity `device_class`/IDs). |

### Configurable risk tiers (`config/sites.json`)

> **v0.2.0 Upgrade / Security Posture Note:** Starting in `v0.2.0`, `ha_control` emits `destructiveHint: false` while `ha_control_sensitive` (`destructiveHint: true`, `openWorldHint: true`) and `ha_edit` (`destructiveHint: true`) keep `destructiveHint: true`. MCP gateways and clients that derive tool approval defaults from MCP annotations will therefore auto-approve routine `ha_control` calls on upgrade. Review your site risk-tier rules (`sensitive_domains`, `sensitive_services`, `sensitive_device_classes`, `sensitive_entities`) before upgrading if your gateway relies on annotation-driven approval.

All five risk-tier fields are optional at both the root level (global defaults) and per-site level (`sites[]`):

* **Global level (`sites.json` root):** When specified, replaces the built-in default globally (so an operator can replace or clear a category globally with `[]` or `{}`). Omitted root fields inherit built-in defaults (100% backward-compatible for existing `sites.json` files).
* **Per-site level (`sites[]`):** **Unions additively** with the resolved global rules (`global ∪ site`) for `sensitive_domains`, `sensitive_services`, `sensitive_entities`, `sensitive_device_classes` (unioning domain keys and class lists per domain, deduplicated), and `routine_entities`. Adding a site-specific `sensitive_entities` or `sensitive_services` entry never drops global safety pins.

Supported risk-tier fields:

* `sensitive_domains` (default: `["alarm_control_panel", "lock", "valve", "siren"]`)
* `sensitive_services` (default: `["zwave_js.*", "zha.*", "deconz.configure", "esphome.*", "remote.send_command", "knx.send", "modbus.write_register", "modbus.write_coil", "rfxtrx.send"]`): exact `domain.service` entries or `domain.*` wildcards (case-insensitive, trimmed). Any matching service call is forced to `ha_control_sensitive` (1-call / 1-HA-entity cap) even when targeting a routine entity (such as `sensor.front_lock_battery`), a `routine_entities` entry, or zero targets. This built-in list is a best-effort denylist for common raw-protocol integrations, not exhaustive across every custom Home Assistant integration (for example `homematic.*`, `rflink.send_command`, or `lcn.*`); add any site-specific raw-protocol services in `sites.json`.
* `sensitive_device_classes` (default: `{"cover": ["garage", "gate"]}`): map of domain to list of sensitive `device_class` values. Covers present in a ready mirror with non-sensitive or missing `device_class` (`shutter`, `blind`, etc.) classify as routine; covers absent from live states or queried while the mirror is unready fail closed.
* `sensitive_entities` (default: `[]`): exact `domain.object_id` entries or trailing `*` prefix globs (e.g. `"switch.garage_*"`, `"script.unlock_all"`) promoted to sensitive. Use this for relay switches, `switch_as_x` wrappers, or template/MQTT covers without a `device_class`.
* `routine_entities` (default: `[]`): exact `domain.object_id` entries (no wildcards) demoted from domain/device_class sensitivity.

**Precedence:** `exclude_entities` / `exclude_domains` / `denied_services` always win first, then `sensitive_services` / `sensitive_entities`, then `routine_entities` (never demotes `sensitive_services`, never lifts exclusions, service denials, or non-idempotent caps, and setting `routine_entities` on a group never demotes sensitive members), then `sensitive_domains` / `sensitive_device_classes`, then routine. Calling `ha_control` on any sensitive target or sensitive service (direct, group/scene member, area/floor/label/device selector, `service_data`, `script.<name>`, targetless sensitive domain, or `sensitive_services` match) returns `SENSITIVE_TARGET_REQUIRES_APPROVAL` directing the caller to `ha_control_sensitive`.

**Remaining boundaries:** While default `sensitive_services` provides a best-effort denylist for common raw-protocol and custom-firmware services out of the box, it is not exhaustive across all custom Home Assistant integrations, and risk-tier classification cannot infer physical effects behind indirect scripts, automations, buttons, `switch_as_x` relays, or Hue-style scenes without `attributes.entity_id`. In addition, the 1-entity cap on `ha_control_sensitive` counts Home Assistant entities, not raw bus or protocol fan-out inside a single targetless service call (such as `zwave_js.multicast_set_value` with `broadcast: true`, `zha.issue_zigbee_group_command`, `knx.send` address lists, or `modbus.write_register` value lists). Pin sensitive scripts, relays, custom covers, and additional raw-protocol services in `sensitive_entities` / `sensitive_services`, keep `ha_edit` approval-gated alongside `ha_control_sensitive`, or exclude unused sensitive domains. While a site mirror is not yet `"ready"`, `ha_control` fails closed on group, scene, controllable-group, and `device_class`-mapped targets and indirect selectors until initial sync completes.

### `ha_edit` safety guarantees by operation type

| Operation group | `if_revision` / `expected` | Top-level `id` binding | Pre-edit atomic backup | Post-write verification & reload |
|---|---|---|---|---|
| Automations, scenes (`patch`) | `if_revision` + `expected` | Yes | Yes (`/data/backups/`) | Yes (full-document read-back verify + domain reload) |
| Automations, scenes (`create` / `restore`) | `create`: none; `restore`: `if_revision` (optional with `allow_missing=true`) | Yes | `create`: no; `restore`: yes | Yes (full-document read-back verify + domain reload) |
| Automations, scenes, scripts (`delete`) | `if_revision` | No | Yes (`/data/backups/`) | Domain reload (no read-back) |
| Scripts (`patch` / `create` / `restore`) | `patch`: `if_revision` + `expected`; `restore`: `if_revision` | No | `patch`/`restore`: yes; `create`: no | Yes (full-document read-back verify + domain reload) |
| Lovelace dashboards (`patch` / `restore`) | `patch`: `if_revision` + `expected`; `restore`: `if_revision` | No | Yes (`/data/backups/`) | Yes (full-document read-back verify; WS save) |
| YAML files (`ha.yaml.patch` via `ha_multi_bridge`) | Yes (`sha256:` revision) | No | Yes (`.ha_multi_bridge_backups/`) | Yes (HA config check + automatic rollback on error) |
| Helpers, registries, calendars, to-dos, energy, Supervisor add-ons | No | No | No | Mutation journaled (`fsync`); direct HA API verification |

**Important exclusion rule:** Configuring any `exclude_domains` or `exclude_entities` entry on a site disables `ha.yaml.list`, `ha.yaml.read`, and `ha.yaml.patch` on that site so excluded entities or secrets cannot leak through raw YAML files.

### Environment variables reference

| Variable | Default | Purpose |
|---|---|---|
| `HA_MULTI_MODE` | *(required)* | Process ceiling: `ro` or `rw` (fails closed if unset) |
| `HA_MULTI_RO_BEARER_TOKEN` | *(empty)* | Bearer token for `/mcp/ro` (`>= 16` chars, non-placeholder, distinct from RW) |
| `HA_MULTI_RW_BEARER_TOKEN` | *(empty)* | Bearer token for `/mcp/rw` and `/mcp` (`>= 16` chars, non-placeholder) |
| `HA_MULTI_PORT` | `8765` | HTTP listen port |
| `HA_MULTI_DATA_DIR` | `/data` | Directory for `mutation_journal.json` and `backups/` |
| `HA_MULTI_SITES_CONFIG` | `/config/sites.json` | Absolute path to multi-site config file (`HA_SITES_JSON` inline JSON takes precedence) |
| `HA_MULTI_ALLOWED_HOSTS` | `ha-multi-mcp,ha-multi-mcp:8765,localhost,localhost:8765,127.0.0.1,127.0.0.1:8765` | Comma-separated exact `Host` allowlist |
| `HA_MULTI_SESSION_TTL_SECS` | `900` | Session TTL in seconds for `2025-11-25` MCP HTTP sessions (`1` to `86400`) |
| `HA_MULTI_MAX_IN_FLIGHT` | `16` | Maximum queued/active HTTP requests before returning `503` (`1` to `64`) |
| `HA_URL` / `HA_TOKEN` / `HA_SITE_NAME` / `HA_POLICY` / `HA_EXCLUDE_DOMAINS` / `HA_EXCLUDE_ENTITIES` / `HA_SENSITIVE_DOMAINS` / `HA_SENSITIVE_SERVICES` / `HA_SENSITIVE_ENTITIES` / `HA_ROUTINE_ENTITIES` | `http://homeassistant.local:8123` / empty / `home` / `read_only` / built-in defaults | Single-site fallback when no `sites.json` or `HA_SITES_JSON` is provided. Note: empty `HA_SENSITIVE_DOMAINS=""` and `HA_SENSITIVE_SERVICES=""` fall back to built-in defaults (fail safe); use `sites.json` root `[]` to clear globally. |

---

## Performance snapshot and choosing between `ha-multi-mcp` and `ha-mcp`

### Performance snapshot

Measured on an Intel Core i9-13900H (10 vCPUs, Linux 7.0, Docker 29.10) running `ha-multi-mcp:v0.1` (`32.6 MB` distroless `linux/amd64` image, `4.9 MB` native binary, 256 MiB memory limit) over same-host Docker bridge HTTP/1.1 keep-alive (fresh-TCP `N=100` latencies were typically within +0.03 to +0.9 ms at p50; on `ha.find{domain="light", limit=20}`, shared-host jitter made fresh-TCP `0.92 ms` faster than keep-alive `1.96 ms`). Both sites ran Home Assistant `2026.12.4` with policy `full_edit` and empty exclusion lists: **Site A** (7,431 entities, 684 devices, 3,908 live states, LAN, `ha_multi_bridge` enabled) and **Site B** (337 entities, 40 devices, 219 live states, site-to-site VPN, no bridge). Slower boards (Raspberry Pi, Intel N100) will see proportionally higher mirror-query latencies.

**In-RAM mirror and local endpoints (`N=100` warm, zero HA network hops at query time)**

| Operation | Scope | p50 | p95 | p99 | Max | Notes |
|---|---|---:|---:|---:|---:|---|
| `GET /healthz` | Local HTTP | `0.06 ms` | `0.11 ms` | `0.17 ms` | `0.19 ms` | Fresh-TCP p50 `0.12 ms` |
| `tools/list` (`/mcp/ro`) | Local HTTP | `0.11 ms` | `0.16 ms` | `0.19 ms` | `0.24 ms` | `1,612 B` RPC |
| `events/poll` (`ha.site_connectivity`) | Ring buffer | `0.15 ms` | `0.34 ms` | `0.42 ms` | `0.57 ms` | SEP-3415 |
| `ha_sdk("sites")` | Mirror metadata | `0.51 ms` | `2.29 ms` | `3.23 ms` | `3.84 ms` | Live site health + counts |
| `ha.find{domain="light", limit=20}` | Site A mirror | `1.96 ms` | `5.18 ms` | `6.56 ms` | `7.88 ms` | 7,431 entities (fresh-TCP p50 `0.92 ms`) |
| `ha.find{query="kitchen light", limit=10}` | Site A mirror | `1.68 ms` | `2.51 ms` | `2.72 ms` | `2.74 ms` | Fuzzy search over 7,431 entities |
| `ha.overview{}` (interleaved `N=100`) | Site A mirror | `1.30 ms` | `6.89 ms` | `8.60 ms` | `10.23 ms` | Tail reflects live WS mirror updates |
| `ha.overview{site="all"}` (interleaved `N=100`) | Both mirrors | `1.54 ms` | `7.83 ms` | `9.36 ms` | `10.15 ms` | 7,768 entities combined |
| `ha.broken{site="all"}` | Both mirrors | `1.83 ms` | `6.36 ms` | `8.09 ms` | `10.92 ms` | Grouped health scan across both sites |

**Live Home Assistant-bound calls (`N=20` warm, `p99` omitted for small `N`)**

Each live WebSocket call (`ha_ws_call`) opens a dedicated Home Assistant WebSocket connection and auth handshake, so latency is governed by Home Assistant response time and link RTT.

| Operation | Transport | p50 | p95 | Max | Notes |
|---|---|---:|---:|---:|---|
| `ha.repairs.list()` (Site A) | Core WS (LAN) | `1.79 ms` | `2.93 ms` | `3.51 ms` | First warmup `7.67 ms` |
| `ha.yaml.read{path="configuration.yaml"}` (Site A) | `ha_multi_bridge` WS (LAN) | `2.26 ms` | `2.68 ms` | `3.16 ms` | Redacted YAML read |
| `ha.logs.supervisor{service="core", lines=20}` (Site A) | `ha_multi_bridge` WS (LAN) | `5.00 ms` | `5.85 ms` | `7.79 ms` | Redacted Supervisor logs |
| `ha.supervisor.addons.list()` (Site A) | Core WS `supervisor/api` (LAN) | `2.58 ms` | `4.36 ms` | `4.91 ms` | No companion bridge required |
| `ha.repairs.list()` (Site B) | Core WS (site-to-site VPN) | `94.31 ms` | `108.58 ms` | `115.49 ms` | Multi-RTT WS handshake over VPN |
| `ha.supervisor.addons.list()` (Site B) | Core WS `supervisor/api` (VPN) | `104.12 ms` | `121.03 ms` | `168.01 ms` | No companion bridge required |

* **Memory and cold start:** `1.6 MiB` cgroup baseline idle (`6.8 MiB` `VmRSS`), rising to `55.1 MiB` cgroup (`59.9 MiB` `VmRSS`, `60.4 MiB` cgroup peak) with both full mirrors active (about `53.5 MiB` for 7,768 entities and 4,127 live states). Cold container boot (`docker start` to `/healthz` 200 with stub sites, 1 ms poll) is `248 ms` median (`181` to `274 ms`); initial Home Assistant mirror hydration runs asynchronously after boot and scales with entity count and link RTT.
* **Sustained concurrency (`HA_MULTI_MAX_IN_FLIGHT=16`):** 16 workers executing 2,000 mixed `ha.find`/`ha.overview` requests sustained `3,983 req/s` (`0` errors, `ha_read` p50 `3.67 ms`, p99 `9.57 ms`, concurrent `/healthz` `n=136` p50 `0.63 ms`, p99 `5.81 ms`) with zero `VmHWM` growth. Overload `503` backpressure above 16 in-flight requests was not exercised against the live instance.
* **Schema size vs end-to-end tokens:** `tools/list` (compact `tools` JSON) is `1,394 B` (~348 tokens; `1,584 B` RPC) on `/mcp/ro` (2 tools), `2,373 B` (~593 tokens; `2,563 B` RPC) on `/mcp/rw` (3 tools), and `3,766 B` (~941 tokens; `3,956 B` RPC) on `/mcp` (5 tools), plus on-demand `ha_sdk` docs (`552` to `4,733 B`). Token estimates use `chars / 4` (actual BPE counts on JSON and code can be 15 to 35% higher). End-to-end multi-turn LLM task accuracy and full-conversation token benchmarks ([benchmarks/suite.md](benchmarks/suite.md)) have not yet been run.

### Why Blood, and what comes from the architecture

Separating the language choice from the caching and tool design keeps the numbers honest:

* **What Blood provides.** Blood (`v0.0.30`) compiles the dual-era MCP HTTP server, SEP-3415 event bus, WebSocket mirror client, and budgeted Lua VM into one `4.9 MB` native zero-FFI binary linked only to `libc.so.6` and `libm.so.6` inside a `32.6 MB` distroless container. Without a Python or Node runtime or GC pauses, baseline idle memory is `1.6 MiB` cgroup (`6.8 MiB` `VmRSS`), container boot takes `248 ms` median, and 16 concurrent workers sustain `3,983 req/s` with flat `60.9 MiB` `VmHWM`. Nearly all of the `55.1 MiB` live footprint goes to storing your Home Assistant mirrors rather than runtime overhead. The tradeoff is maturity: Blood is pre-alpha (`v0.0.30`) and its TLS 1.3 stack (`tls.Unaudited`) has not been independently audited.
* **What the architecture provides.** Sub-millisecond reads (`0.5` to `1.8 ms`) come from querying an in-RAM WebSocket mirror instead of making live HA round trips, trading about `53.5 MiB` of RAM for zero network hops per read. That tradeoff pays off most over site-to-site VPN links, where a live WebSocket call takes `94` to `104 ms`. The compact upfront schema (`1.4` to `3.8 KB` vs `392 KB`) comes from Code Mode (2 to 5 tools plus on-demand `ha_sdk` docs) rather than the implementation language.

### Choosing between `ha-multi-mcp` and `homeassistant-ai/ha-mcp`

Both `ha-multi-mcp` and [homeassistant-ai/ha-mcp](https://github.com/homeassistant-ai/ha-mcp) solve Home Assistant MCP integration well with different architectural tradeoffs:

| Dimension | `ha-multi-mcp` (Code Mode + Live Mirror) | [`homeassistant-ai/ha-mcp`](https://github.com/homeassistant-ai/ha-mcp) (Per-Action Catalog) |
|---|---|---|
| **Upfront schema vs discovery** | 2 tools (`/mcp/ro`, `1.4 KB`) or 5 tools (`/mcp`, `3.8 KB`); extra `ha_sdk` lookup turn (`0.6` to `4.7 KB`) when exploring unfamiliar APIs | Flat per-action catalog (`78` tools / `392 KB` measured on v10.0.1); clients with deferred tool search reduce upfront prompt cost |
| **Model ergonomics** | Strong coding models that compose short Lua queries and batch multiple reads in one call (small risk of Lua syntax retries on weaker models) | Simpler for smaller or non-coding models and clients expecting typed per-action JSON schemas and granular per-tool approval UIs |
| **Multi-site and scale** | Native multi-site (`1` to `16` instances) with in-RAM mirrors; fast cross-site queries even over high-RTT VPN links (trades ~53 MiB RAM for ~7.8k entities) | Single-instance direct HA queries with no persistent entity mirror RAM overhead |
| **Maturity and ecosystem** | Early v0.2 in pre-alpha Blood (`v0.0.30`), `linux/amd64` + `linux/arm64` containers, self-hosted HTTP behind your own TLS/proxy | Mature, widely adopted Python project with broad Home Assistant community support and add-on/OAuth/cloud-friendly options |
| **When to choose it** | Multiple HA sites, large entity registries (5k+), clients without deferred tool loading, or strict RO/RW split and blast-radius controls | Single HA instance, quick plug-and-play setup, smaller models, per-tool approval prompts, or preferring a battle-tested Python ecosystem |

### Related work: `ha-blood-mcp`

This project was inspired by [msmps/ha-blood-mcp](https://github.com/msmps/ha-blood-mcp) ([ha.userzero.dev](https://ha.userzero.dev/)). The two projects target different setups:

* **`ha-blood-mcp`** installs as a single-home Home Assistant OS Supervisor app with a built-in web approval panel and no custom component. Pick it if you want one-click HAOS installation with interactive human approvals on a single home.
* **`ha-multi-mcp`** runs as a standalone Docker container connecting 1 to 16 Home Assistant instances behind one MCP endpoint, adding cross-site in-RAM mirrors, split `/mcp/ro` and `/mcp/rw` bearer routes, `fsync` mutation journaling, full-document post-write verification, SEP-3415 events, and an optional `ha_multi_bridge` companion for redacted YAML and Supervisor logs.

---

## Optional companion component (`ha_multi_bridge`)

You do **not** need `ha_multi_bridge` for mirrors, search, traces, history, repairs, Core logs, device control, automation/script/dashboard/registry/helper edits, or Supervisor add-on management. Install `ha_multi_bridge` on Home Assistant `2026.12+` only if you want:

* Allowlisted `/config/*.yaml` reads (`ha.yaml.list`, `ha.yaml.read`)
* Opt-in raw YAML text patching (`ha.yaml.patch`) with transactional Home Assistant config validation and automatic rollback
* Bounded, redacted Supervisor journal logs (`ha.logs.supervisor`)

### Installation via HACS

1. In Home Assistant, open **HACS -> Custom repositories**, add `https://github.com/SeraphimSerapis/ha-multi-mcp` with category **Integration**, and download **HA Multi MCP Bridge**.
2. Restart Home Assistant.
3. Open **Settings -> Devices & Services -> Add Integration**, search for **HA Multi MCP Bridge**, and complete the UI setup.
4. Keep **Allow YAML file edits** (`allow_file_edits`) disabled unless you explicitly need `ha.yaml.patch`. You can toggle it later under **Settings -> Devices & Services -> HA Multi MCP Bridge -> Configure**.
5. Confirm the server detected the companion component by calling `ha_sdk` with `{"query": "sites"}` and checking `"bridge_available": true` for that site.

Even with `allow_file_edits` enabled, `ha_multi_bridge` always blocks UI-owned files (`automations.yaml`, `scripts.yaml`, `scenes.yaml`), `secrets.yaml`, `.storage/*`, symlinks, dangerous YAML keys (`shell_command`, `command_line`, `python_script`, `rest_command`, `http`, `auth_providers`, `resources`, `whitelist_external_dirs`, etc.), adding or modifying `!secret`/`!env_var`/`!include*`/`!input` tags, and denied services (validated across the full patched document, so existing files containing denied services such as `mqtt.publish` or `logger.set_level` cannot be patched via `ha.yaml.patch`).

---

## Operational FAQ

* **How do I check mirror health?**
  Hit `GET /healthz` for container readiness, or call `ha_sdk` with `{"query": "sites"}` to see each site's `mirror_status` (`standby`, `syncing`, `ready`, `reconnecting`, `auth_invalid`), `entity_count`, `state_count`, `ha_version`, `bridge_available`, and `last_error`.
* **A site entered `auth_invalid`. How do I recover?**
  A WebSocket authentication failure latches `mirror_status: "auth_invalid"` permanently for the process lifetime so the server never hammers Home Assistant with bad credentials (note: a REST HTTP `401` on an admin-only endpoint with a non-admin token rejects only that request and does not latch `auth_invalid`). Replace the site's `HA_*` token in `.env` and restart the container (`docker compose up -d --force-recreate`).
* **How do I inspect or clear unresolved mutation journal records?**
  Unresolved records (`pending`, `outcome_unknown`, `timed_out`) are never evicted automatically so ambiguous mutations are never silently replayed. You can inspect unresolved entries live with `journal-status`, and reconcile them **offline** (stopping the server first so the in-memory journal cannot overwrite your edit, then restarting to load the reconciled file):
  ```sh
  # Read-only status check (safe while running)
  docker compose exec ha-multi-mcp /ha-multi-mcp journal-status

  # Offline reconciliation (stop server before editing /data/mutation_journal.json)
  docker compose stop ha-multi-mcp
  docker compose run --rm ha-multi-mcp journal-reconcile <site> <operation_id> confirmed
  # or mark as failed after verifying Home Assistant was not changed:
  # docker compose run --rm ha-multi-mcp journal-reconcile <site> <operation_id> failed
  docker compose up -d ha-multi-mcp
  ```
* **How do I rotate MCP bearer tokens?**
  Generate a new token with `openssl rand -hex 32`, update `HA_MULTI_RO_BEARER_TOKEN` or `HA_MULTI_RW_BEARER_TOKEN` in `.env`, recreate the container, and update your MCP clients. Note that mutation journal principals are scoped by a SHA-256 prefix of the bearer credential (`cred:<hex>`), so rotating the RW token starts a fresh idempotency principal.
* **My reverse proxy returns HTTP `403` (`Host header is not in HA_MULTI_ALLOWED_HOSTS`).**
  Add the exact `Host` header your reverse proxy forwards (for example `ha-mcp.example.internal` or `ha-mcp.example.internal:8765`) to `HA_MULTI_ALLOWED_HOSTS` in `.env`. The server ignores `X-Forwarded-Host` and rejects requests that send a browser `Origin` header.
* **How do I connect to Home Assistant with HTTPS and a private CA?**
  Use `https://...` in `config/sites.json` and bind-mount your CA bundle read-only to `/etc/ssl/certs/ca-certificates.crt:ro`. Remember that HTTPS uses Blood's pre-alpha `tls.Unaudited` TLS 1.3 stack; keep HA links on a private LAN, WireGuard, or Tailscale network.
* **What are the known v0.2 limitations?**
  * `events/stream` is a bounded snapshot-and-close SSE stream that emits available events since the requested cursor and closes. Use `events/poll` with `boot_id:seq` cursors for continuous polling.
  * `ha_control` and `ha_control_sensitive` follow Home Assistant `2026.12` indirect selector rules (skipping disabled, hidden, and `config`/`diagnostic` entities) and reject `target.exclude` rather than silently ignoring it; pass explicit `entity_id` lists instead.
  * Empty JSON arrays (`[]`) appear as empty tables (`{}`) inside Lua `ha_read` and `ha_edit` scripts. Use `ha.array()` when asserting or writing an empty JSON array in `ha_edit`.
  * Out-of-band Home Assistant UI edits or external filesystem edits retain an inherent TOCTOU window because upstream Home Assistant REST config endpoints lack atomic compare-and-swap.

---

## Documentation and governance

* [SECURITY.md](SECURITY.md): private vulnerability disclosure and deployment threat model.
* [CONTRIBUTING.md](CONTRIBUTING.md): building from source, Blood and Python test suites, and policy parity checks.
* [CHANGELOG.md](CHANGELOG.md): release history.
* [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md): Blood (`anomalyco/blood` v0.0.30, MIT) license notice and non-affiliation disclaimer.
* [docs/state-machines.md](docs/state-machines.md): audited state machines, invariants, and transition tables.
* [benchmarks/suite.md](benchmarks/suite.md): completed direct-call microbenchmarks and planned 10-task LLM evaluation protocol.
* [AGENTS.md](AGENTS.md): verification gates and safety invariants for coding agents.

*HA Multi MCP is an independent open-source project and is not affiliated with Anomaly (Blood) or Home Assistant / the Open Home Foundation.*
