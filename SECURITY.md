# Security policy

## Reporting a vulnerability

Report security vulnerabilities privately through GitHub Security Advisories:

* https://github.com/SeraphimSerapis/ha-multi-mcp/security/advisories/new

Do not open a public GitHub issue for security bugs, token-handling flaws, authentication bypasses, or redaction/exclusion leaks. Include reproduction steps, affected version or commit SHA, and any suggested mitigation.

## Supported versions

| Version | Supported |
|---|---|
| `0.1.x` | Yes |
| `< 0.1.0` | No |

## Deployment threat model

HA Multi MCP sits between LLM clients and one or more Home Assistant instances. Review these four trust boundaries before exposing write capabilities.

### 1. MCP client to server (plain HTTP listener)

The server listens on plain HTTP (`HA_MULTI_PORT`, default `8765`). Every `/mcp*` request passes strict HTTP header framing checks, an exact `Host` allowlist (`HA_MULTI_ALLOWED_HOSTS`, ignoring `X-Forwarded-*`), `Origin` rejection, and constant-time SHA-256 bearer token verification.

* Bind the container to loopback (`127.0.0.1:8765:8765`) for local MCP clients.
* For remote clients, place the server behind a TLS-terminating reverse proxy (Caddy, Traefik, nginx) or private WireGuard/Tailscale network, and add your proxy hostname to `HA_MULTI_ALLOWED_HOSTS`.
* Never expose the raw plain HTTP port directly to the public internet.
* Generate distinct `>= 16`-byte random tokens for `HA_MULTI_RO_BEARER_TOKEN` and `HA_MULTI_RW_BEARER_TOKEN` (for example with `openssl rand -hex 32`). Boot fails closed on short, duplicate, or placeholder tokens.

### 2. Server to Home Assistant (`tls.Unaudited` pre-alpha TLS)

The server connects to each configured Home Assistant site over `http://` or `https://`. HTTPS uses Blood's zero-FFI `tls.Unaudited` TLS 1.3 implementation verifying against `/etc/ssl/certs/ca-certificates.crt`.

* For private or internal CAs, bind-mount a PEM CA bundle over `/etc/ssl/certs/ca-certificates.crt:ro`.
* `tls.Unaudited` is pre-alpha and has not undergone a third-party cryptographic audit. Connect to Home Assistant over a private LAN, site-to-site VPN, or Tailscale link rather than the public internet.

### 3. Home Assistant access token privileges

Home Assistant REST configuration, reload, log, and `ha_multi_bridge` endpoints require an admin Long-Lived Access Token (LLAT). An admin LLAT grants full administrative control over the Home Assistant instance if compromised.

* Start in read-only mode (`HA_MULTI_MODE=ro`) and configure every site with `"policy": "read_only"` until you actively need control or edits.
* For purely read-only state and registry queries (where you do not need admin REST config, logs, or `ha_multi_bridge`), use a dedicated non-admin Home Assistant user token. Non-admin tokens receive HTTP `401` on admin REST routes (rejected per-request without latching the site offline) and WebSocket `unauthorized` errors on admin WebSocket commands.
* Keep raw tokens out of `config/sites.json`. Always reference environment variables matching `HA_*` (excluding `HA_MULTI_*`) via `token_env`.

### 4. Prompt injection and blast-radius controls

Entity names, attributes, repair issues, error logs, automation descriptions, and YAML comments are untrusted inputs to an LLM. A malicious string in any of those fields can attempt prompt injection to trigger unintended device actions or config changes.

Use the layered ceilings built into the server to bound blast radius:

* **Process mode ceiling (`HA_MULTI_MODE=ro`):** Default to `ro`. In `ro` mode, `/mcp/rw` is rejected and `/mcp` downgrades even an RW bearer token to read-only tools.
* **Split routes and tokens:** Give read-only agents `/mcp/ro` with `HA_MULTI_RO_BEARER_TOKEN` (`ha_sdk`, `ha_read` only). Reserve `/mcp/rw` or `/mcp` with `HA_MULTI_RW_BEARER_TOKEN` for sessions where mutations are explicitly approved.
* **Per-site policy tiers:** Set each site to the lowest policy it needs (`read_only`, `control`, or `full_edit`). Remember that `control` still permits physical device actions (including non-idempotent domains such as `lock`, `cover`, `alarm_control_panel`, `siren`, and `valve`, capped to 1 target per call) unless excluded, and `full_edit` includes allowlisted Supervisor add-on lifecycle/options calls.
* **Exclusions and redaction:** Exclude sensitive domains (`camera`, `alarm_control_panel`, `lock`) and entities via `exclude_domains` and `exclude_entities`. Configuring any exclusion on a site also disables `ha_multi_bridge` YAML reads and patches on that site so excluded secrets or entities cannot leak through raw files.
* **Companion bridge writes off by default:** In `ha_multi_bridge`, keep `allow_file_edits` set to `false` (the default) unless you specifically need transactional raw YAML text patching.
* **Lua sandbox posture:** `ha_read`, `ha_control`, and `ha_edit` execute user-supplied Lua inside Blood's pre-alpha Lua 5.1 VM (`pkg/lua`) with instruction, memory, stack-depth, table, 25-second wall-clock, and host-call budgets (`Limit` errors escape `pcall`), running inside a read-only `cap_drop: [ALL]` nonroot distroless container. Because Blood and `pkg/lua` are pre-alpha and unaudited, treat the container boundary and least-privilege tokens as essential defense-in-depth rather than relying on the Lua VM alone.
