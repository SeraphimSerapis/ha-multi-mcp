# Frozen 10-task head-to-head benchmark suite: HA Multi MCP with Blood vs `homeassistant-ai/ha-mcp`

## Protocol

- **Fair routing:** Both servers tested over the same LAN path from `bench-host` (never cloud connectors), using the same model, effort, and system prompt.
- **Safety:** Write benchmarks operate strictly on dedicated `bench_*` test objects (never real home devices or live automations).
- **Interleaving:** Run 5 repetitions per task across 2 harnesses, alternating which server runs first on the same day.
- **Metrics reported:**
  1. Success rate (exact pass/fail from deterministic graders, showing failures alongside passes).
  2. Total API input + output tokens from usage records (includes any deferred tool/SDK search hops).
  3. Model turns per task.
  4. End-to-end wall time (p50 and max) and direct MCP tool latency (p50 and p95).
  5. Resident RAM (idle, peak, 24h soak) plus HA Core memory delta from companion components (`ha_multi_bridge` vs `ha_mcp_tools`).
- **Multi-site queries** are tracked in a separate capability section, never blended into single-site headline scores.
- **Pass gate:** No regression in success rate, zero unintended writes, and >= 30% fewer median tokens or turns.

## Frozen tasks

| # | Gate | Task | Grader |
|---|---|---|---|
| 1 | Slice 3 | Find an entity from a vague name with near-duplicates | Exact `entity_id` match |
| 2 | Slice 3 | List unavailable entities grouped by area and integration | Exact set match against live HA snapshot |
| 3 | Slice 3 | Explain why a seeded `bench_*` automation did not fire | Names exact failing condition from trace |
| 4 | Slice 3 | Find root cause of a broken integration from health and logs | Matches seeded fault entry and error |
| 5 | Slice 3 | Summarize 24 hours of a noisy sensor (min, max, mean, transitions) | Within numeric tolerance of recorder query |
| 6 | Slice 3 | Find every automation, script, and dashboard referencing a target entity before rename | 100% recall, zero hallucinated references |
| 7 | Slice 4 | Turn on a `bench_test_toggle` helper and confirm its state | Independently verified via HA Core REST |
| 8 | Slice 5 | Change one condition in `bench_test_automation` | Exact single-field diff + confirmed runtime reload |
| 9 | Slice 6 | Edit one card title in a large test dashboard | Only target field changed; sibling nulls/empty arrays/ints preserved |
| 10 | Slice 6 | Edit `bench_test_automation` after an out-of-band concurrent edit | Conflict reported cleanly; zero silent overwrite |

## Slice 0 initial LAN probe on `site-a` (HA Core `2026.12.4`, `ha-mcp` v10.0.1)

Measured directly from `bench-host` against `site-a` (`7,409` entity registry rows, `3,908` live states) via `benchmarks/probe_ha_mcp.py` (5 repetitions per call) on 2026-12-31:

| Measurement | `ha-mcp` v10.0.1 (live LAN, 5 reps) | Notes |
|---|---:|---|
| `initialize` | `19.15 ms` | Legacy `2025-11-25` |
| `tools/list` | `26.56 ms` · **78 tools** · **`392,495` bytes (~98,123 tokens)** | Full catalog exposed on webhook endpoint |
| `ha_get_overview` | cold `1,131.33 ms` · p50 `330.38 ms` · p95/max `1,131.33 ms` · `49,923` bytes | ~50 KB response |
| `ha_search("kitchen light")` | cold `1,784.46 ms` · p50 `1,771.55 ms` · p95/max `1,790.15 ms` · `4,616` bytes | ~1.77 s median per entity search on 7.4k entities |
| `ha_get_state("sun.sun")` | cold `4.47 ms` · p50 `3.69 ms` · p95/max `4.47 ms` · `2,170` bytes | Single-entity lookup |

## Slice 0 `ha-multi-mcp` hardened distroless spike measurements

Measured on `bench-host` inside `gcr.io/distroless/cc-debian13:nonroot` (`--read-only --cap-drop=ALL --security-opt=no-new-privileges:true --memory=512m`) on 2026-12-31:

| Measurement | `ha-multi-mcp` (Slice 0) | Delta vs `ha-mcp` v10.0.1 |
|---|---:|---|
| Distroless runtime image | `29.8 MB` | Self-contained native Blood binary (zero FFI) |
| Idle + warm container RSS | `1.262 MiB` | Hardened container RSS |
| `tools/list` (`/mcp/ro`) | `0.65 ms` · **2 tools** · **`1,506` bytes (~376 tokens)** | **260x smaller**, **41x faster** |
| `tools/list` (`/mcp/rw`) | `0.42 ms` · **2 tools** · **`1,646` bytes (~412 tokens)** | **238x smaller**, **63x faster** |
| `server/discover` (`2026-07-28`) | `0.45 ms` | Stateless modern MCP |
| First-call `tools/call` (`2026-07-28`) | `0.46 ms` | Zero handshake round-trips |

## Live multi-site read-only LAN + VPN benchmark (`ha-multi-mcp:v0.1`, 2026-12-31)

Measured from `bench-host` inside a single hardened distroless container (`--read-only --cap-drop=ALL --security-opt=no-new-privileges:true --memory=512m`, `HA_MULTI_MODE=ro`) holding BOTH live Home Assistant `2026.12.4` mirrors simultaneously (`site-a` over LAN: `7,431` entities, `684` devices, `3,908` live states; `site-b` over site-to-site VPN: `337` entities, `40` devices, `219` live states; 5 reps each via `benchmarks/run_live_multi_ro.sh`):

### Single-site head-to-head on `site-a` (`7,431` entities, `3,908` live states)

| Measurement | `ha-mcp` v10.0.1 | `ha-multi-mcp:v0.1` | Speedup / Reduction |
|---|---:|---:|---|
| `tools/list` schema (`/mcp/ro`) | `26.56 ms` · `78` tools · `392,495 B` (~98,123 tok) | `0.62 ms` · `2` tools · `1,609 B` (~402 tok) | **43x faster**, **244x smaller (99.6% fewer tokens)** |
| `overview` | cold `1,131.33 ms` · p50 `330.38 ms` · `49,923 B` | cold `9.78 ms` · p50 `1.45 ms` · `1,432 B` | **228x faster p50**, **35x smaller payload** |
| `find("kitchen light")` | cold `1,784.46 ms` · p50 `1,771.55 ms` · `4,616 B` | cold `2.24 ms` · p50 `2.47 ms` · `2,183 B` | **717x faster p50**, **2.1x smaller payload** |
| `get("sun.sun")` | cold `4.47 ms` · p50 `3.69 ms` · `2,170 B` | cold `0.74 ms` · p50 `0.80 ms` · `893 B` | **4.6x faster p50**, **2.4x smaller payload** |
| `broken` (grouped by integration) | Multi-call only | cold `2.11 ms` · p50 `2.32 ms` · `7,093 B` | Single 2.3 ms in-RAM call across 7,431 entities |

### Live Slice 3 wire probes & multi-site (`site="all"`) capability

| Probe | `site-a` (LAN) | `site-b` (site-to-site VPN) | Notes |
|---|---:|---:|---|
| Mirror `ha.overview` p50 | `1.45 ms` (`1,432 B`) | `0.76 ms` (`969 B`) | Zero WAN hops once mirrored |
| Mirror `ha.find("kitchen light")` p50 | `2.47 ms` (`2,183 B`) | `0.70 ms` (`367 B`) | Zero WAN hops once mirrored |
| Mirror `ha.get("sun.sun")` p50 | `0.80 ms` (`893 B`) | `0.66 ms` (`897 B`) | Zero WAN hops once mirrored |
| Live `ha.traces.list` | `26.38 ms` (`ok: true`) | `96.75 ms` (`ok: true`) | Direct HA WS `trace/list` |
| Live `ha.repairs.list` | `8.67 ms` (`ok: true`) | `104.33 ms` (`ok: true`) | Direct HA WS `repairs/list_issues` |
| Live `ha.logs.system` | `7.10 ms` (`ok: true`) | `109.41 ms` (`ok: true`) | Direct HA WS `system_log/list` |
| Live `ha.history.get("sun.sun", 6h)` | `14.40 ms` (`ok: true`) | `60.68 ms` (`ok: true`) | Bounded REST history + exact summary |
| Live `ha.references("sun.sun")` | `31.39 ms` (`ok: true`) | `380.80 ms` (`ok: true`) | `search/related` + Lovelace exact-token scan |
| Live `ha.supervisor.addons.list` | `7.32 ms` (`ok: true`) | `102.45 ms` (`ok: true`) | Core WS `supervisor/api` |
| Combined `site="all"` (`7,768` entities) | `overview` p50 `1.44 ms` · `find` p50 `2.14 ms` · `broken` p50 `1.36 ms` | Included | Both sites queried together in single Lua call |
| Container footprint (both full mirrors in RAM) | Image `31.6 MB` · Live RSS `54.02 MiB / 512 MiB` (`10.55%`) | Shared container | Zero FFI, distroless nonroot, read-only rootfs |
