# Benchmarks: HA Multi MCP with Blood vs `homeassistant-ai/ha-mcp`

This document has two distinct parts:

1. **Completed direct-call microbenchmarks** measuring container footprint, MCP schema bytes, in-RAM mirror query latency, live Home Assistant WebSocket/bridge latency, and sustained HTTP concurrency.
2. **Planned 10-task LLM evaluation (pending / not yet run)** defining the frozen end-to-end task accuracy, token usage, and wall-time protocol.

---

## 1. Completed direct-call microbenchmarks

### Environment and methodology (v2 live dataset, 2027-01-01)

* **Host:** Intel Core i9-13900H (10 vCPUs, Linux 7.0, Docker 29.10). Slower boards (Raspberry Pi 4/5, Intel N100) will see proportionally higher mirror-query latencies.
* **Container:** `ha-multi-mcp:v0.1` (`gcr.io/distroless/cc-debian13:nonroot`, `linux/amd64`, `32.6 MB` / `32,636,594 B` image, `4.90 MB` / `4,903,528 B` native zero-FFI binary, `--read-only --cap-drop=ALL --security-opt=no-new-privileges:true`, 256 MiB memory limit, `HA_MULTI_MAX_IN_FLIGHT=16`).
* **Connected Home Assistant instances:** Two live Home Assistant `2026.12.4` instances configured with `full_edit` and empty exclusion lists:
  * **Site A (LAN):** `7,431` entities, `684` devices, `3,908` live states, `ha_multi_bridge` enabled.
  * **Site B (site-to-site VPN):** `337` entities, `40` devices, `219` live states, no companion bridge.
  * **Combined:** `7,768` entities, `724` devices, `4,127` live states held simultaneously in one container.
* **Transport and percentiles:** MCP `2026-07-28` stateless HTTP over same-host Docker bridge HTTP/1.1 keep-alive (5 warmups excluded on mirror-local calls, 2 warmups excluded on live HA calls). Fresh-TCP `N=100` latencies were typically within +0.03 to +0.9 ms at p50 (on `ha.find{domain="light", limit=20}`, shared-host jitter made fresh-TCP `0.92 ms` faster than keep-alive `1.96 ms`). Percentiles use linear interpolation; `p99` is omitted wherever `N < 100`.
* **What direct-call microbenchmarks do and do not measure:** Mirror-local lookups read an in-RAM WebSocket cache (trading ~53.5 MiB of RAM for zero HA network round trips), while live HA diagnostics, bridge calls, and mutations are bounded by Home Assistant processing time and link RTT. Comparing an in-RAM mirror query against a live HA API call measures caching, not end-to-end LLM task performance.

### Container footprint, memory stability, and cold startup

| Metric | Measured value | Notes |
|---|---|---|
| Runtime image (`linux/amd64`) | `32.6 MB` (`32,636,594 B`) | `gcr.io/distroless/cc-debian13:nonroot`, zero FFI |
| Compiled binary (`/ha-multi-mcp`) | `4.90 MB` (`4,903,528 B`) | Linked only to `libc.so.6` and `libm.so.6` |
| Baseline idle RAM (no mirrors) | `1.59 MiB` cgroup / `6.77 MiB` `VmRSS` | Disposable container, 10 threads |
| Live 2-site RAM (before -> after ~4,200 reqs) | `54.89 -> 55.06 MiB` cgroup; `59.76 -> 59.90 MiB` `VmRSS` | `VmHWM` flat at `60.91 MiB`; cgroup `memory.peak` flat at `60.37 MiB` (~53.5 MiB mirror cost for 7,768 entities) |
| Cold boot (`docker start` -> `/healthz` 200) | `247.6 ms` median (`181.0` to `274.2 ms`, `N=5`, 1 ms poll) | `docker create + start` median `317.3 ms`; stub sites only (async HA mirror hydration runs after HTTP readiness) |

### MCP schema and on-demand `ha_sdk` footprint

Normalized `json.dumps(tools)` byte counts (`tools_json_bytes` alongside `compact_wire_bytes` in both `benchmarks/probe_ha_mcp.py` and `benchmarks/probe_ha_multi.py`) provide an apples-to-apples comparison. Token estimates use `chars / 4`; actual BPE token counts on JSON and code schemas are typically 15 to 35% higher, so compare raw bytes directly.

| Payload | Tools | `json.dumps(tools)` bytes (~tok) | Compact JSON bytes | Full JSON-RPC bytes | Notes |
|---|---:|---:|---:|---:|---|
| `ha-multi-mcp` `/mcp/ro` (`site-a`/`site-b`) | 2 | `1,478 B` (~369) | `1,416 B` | `1,606 B` | `ha_sdk`, `ha_read` (`1,482 B` for 6+8 char site names) |
| `ha-multi-mcp` `/mcp/rw` (`site-a`/`site-b`) | 2 | `1,682 B` (~420) | `1,597 B` | `1,787 B` | `ha_control`, `ha_edit` |
| `ha-multi-mcp` `/mcp` (`site-a`/`site-b`) | 4 | `3,160 B` (~790) | `3,012 B` | `3,202 B` | All 4 tools (`3,168 B` for 6+8 char site names) |
| `ha_sdk("sites")` | on-demand | n/a | `670 B` (~167) | `948 B` | Live site health, counts, policy, bridge status |
| `ha_sdk("guide:*")` | on-demand | n/a | `552` to `1,032 B` (~138 to ~258) | `762` to `1,244 B` | 7 playbooks loaded only when needed |
| `ha_sdk("*")` | on-demand | n/a | `4,248 B` (~1,062) | `4,732 B` | Full Lua SDK index |
| `ha-mcp` v10.0.1 (reference, 2026-12-31) | 78 | `392,495 B` (~98,123) | n/a | n/a | Measured via `probe_ha_mcp.py` on live endpoint; clients with deferred tool search mitigate upfront prompt cost |

### In-RAM mirror and local endpoints (`N=100` warm, zero HA network hops)

| Operation | Scope | p50 | p95 | p99 | Max | Notes |
|---|---|---:|---:|---:|---:|---|
| `GET /healthz` | Local HTTP | `0.06 ms` | `0.11 ms` | `0.17 ms` | `0.19 ms` | Fresh-TCP p50 `0.12 ms` |
| `tools/list` (`/mcp/ro`) | Local HTTP | `0.11 ms` | `0.16 ms` | `0.19 ms` | `0.24 ms` | `1,612 B` JSON-RPC |
| `events/poll` (`ha.site_connectivity`) | Ring buffer | `0.15 ms` | `0.34 ms` | `0.42 ms` | `0.57 ms` | SEP-3415 |
| `ha_sdk("sites")` | Mirror metadata | `0.51 ms` | `2.29 ms` | `3.23 ms` | `3.84 ms` | Live health + entity counts |
| `ha.find{domain="light", limit=20}` | Site A mirror | `1.96 ms` | `5.18 ms` | `6.56 ms` | `7.88 ms` | 7,431 entities (fresh-TCP p50 `0.92 ms`, shared-host jitter) |
| `ha.find{query="kitchen light", limit=10}` | Site A mirror | `1.68 ms` | `2.51 ms` | `2.72 ms` | `2.74 ms` | Fuzzy search over 7,431 entities |
| `ha.overview{}` (interleaved `N=100`) | Site A mirror | `1.30 ms` | `6.89 ms` | `8.60 ms` | `10.23 ms` | Alternating pair with `site="all"`; tail reflects live WS updates |
| `ha.overview{site="all"}` (interleaved `N=100`) | Both mirrors | `1.54 ms` | `7.83 ms` | `9.36 ms` | `10.15 ms` | 7,768 entities combined (+0.24 ms over Site A alone) |
| `ha.broken{site="all"}` | Both mirrors | `1.83 ms` | `6.36 ms` | `8.09 ms` | `10.92 ms` | Grouped health scan across both sites |

### Live Home Assistant-bound calls (`N=20` warm, `p99` omitted for small `N`)

Each live WebSocket call (`ha_ws_call`) opens a dedicated Home Assistant WebSocket connection and auth handshake, so latency scales with Home Assistant response time and link RTT.

| Operation | Transport | p50 | p95 | Max | Notes |
|---|---|---:|---:|---:|---|
| `ha.repairs.list()` (Site A) | Core WS (LAN) | `1.79 ms` | `2.93 ms` | `3.51 ms` | First warmup `7.67 ms` |
| `ha.yaml.read{path="configuration.yaml"}` (Site A) | `ha_multi_bridge` WS (LAN) | `2.26 ms` | `2.68 ms` | `3.16 ms` | Redacted YAML read |
| `ha.logs.supervisor{service="core", lines=20}` (Site A) | `ha_multi_bridge` WS (LAN) | `5.00 ms` | `5.85 ms` | `7.79 ms` | Redacted Supervisor logs |
| `ha.supervisor.addons.list()` (Site A) | Core WS `supervisor/api` (LAN) | `2.58 ms` | `4.36 ms` | `4.91 ms` | No companion bridge required |
| `ha.repairs.list()` (Site B) | Core WS (site-to-site VPN) | `94.31 ms` | `108.58 ms` | `115.49 ms` | Multi-RTT WS handshake over VPN |
| `ha.supervisor.addons.list()` (Site B) | Core WS `supervisor/api` (VPN) | `104.12 ms` | `121.03 ms` | `168.01 ms` | No companion bridge required |

### Sustained concurrency (`16` workers x `2,000` mixed `ha_read` requests)

Measured with a barrier-synchronized `t0` excluding worker setup (`HA_MULTI_MAX_IN_FLIGHT=16`), running concurrent `/healthz` probes every 2 ms:

* **Throughput:** `3,983 req/s` (`2,000 / 2,000` succeeded in `0.502 s`, `0` errors).
* **`ha_read` latency:** p50 `3.67 ms`, p95 `6.38 ms`, p99 `9.57 ms`, max `16.88 ms`.
* **Concurrent `/healthz` (`n=136`, `0` errors):** p50 `0.63 ms`, p95 `2.67 ms`, p99 `5.81 ms`, max `7.99 ms`.
* **Limitation:** Overload `503` backpressure above 16 in-flight requests and slow HA-RTT saturation were not exercised against the live instance.

### Historical reference probes (2026-12-31)

Earlier single-site LAN probe of `ha-mcp` v10.0.1 against Site A (`7,409` entity registry rows, `3,908` live states, `N=5` via `benchmarks/probe_ha_mcp.py`; `p95 == max` at `N=5`):

| Measurement | `ha-mcp` v10.0.1 (live LAN, `N=5`) | Notes |
|---|---:|---|
| `initialize` | `19.15 ms` | Legacy `2025-11-25` |
| `tools/list` | `26.56 ms`, `78` tools, `392,495 B` (`json.dumps(tools)`) | Full catalog on live endpoint |
| `ha_get_overview` | cold `1,131.33 ms`, p50 `330.38 ms`, max `1,131.33 ms`, `49,923 B` | Live HA aggregation |
| `ha_search("kitchen light")` | cold `1,784.46 ms`, p50 `1,771.55 ms`, max `1,790.15 ms`, `4,616 B` | Live HA query (no explicit `limit` override) |
| `ha_get_state("sun.sun")` | cold `4.47 ms`, p50 `3.69 ms`, max `4.47 ms`, `2,170 B` | Single-entity lookup |

Earlier live `--diag` wire probes from `benchmarks/probe_ha_multi.py` (`live_diag_probes: {n: 1, probes: {...}}`, single-shot smoke timings, not 5-rep distributions; included for functional wire verification only):

| Probe (`N=1` single-shot) | Site A (LAN) | Site B (site-to-site VPN) | Transport |
|---|---:|---:|---|
| `ha.traces.list` | `26.38 ms` | `96.75 ms` | Core WS `trace/list` |
| `ha.repairs.list` | `8.67 ms` | `104.33 ms` | Core WS `repairs/list_issues` |
| `ha.logs.system` | `7.10 ms` | `109.41 ms` | Core WS `system_log/list` |
| `ha.history.get("sun.sun", 6h)` | `14.40 ms` | `60.68 ms` | Bounded REST history + summary |
| `ha.references("sun.sun")` | `31.39 ms` | `380.80 ms` | `search/related` + Lovelace token scan |
| `ha.supervisor.addons.list` | `7.32 ms` | `102.45 ms` | Core WS `supervisor/api` |

---

## 2. Planned 10-task LLM evaluation (pending / not yet run)

**Status: Pending / Not Yet Run.** None of the 10 end-to-end LLM tasks below have been executed yet. Until this suite is run and published with deterministic grader outputs and API usage logs, no end-to-end LLM accuracy or conversation-level token reduction claims are made.

### Frozen protocol

* **Fair routing:** Test both servers over the same LAN path from the same benchmark host (never cloud connectors), using the same model, effort, and system prompt.
* **Safety:** Run write benchmarks strictly against dedicated `bench_*` test objects (never real home devices or live automations).
* **Interleaving:** Run 5 repetitions per task across 2 harnesses, alternating which server runs first on the same day.
* **Metrics to report:**
  1. Success rate (exact pass/fail from deterministic graders, reporting failures alongside passes).
  2. Total API input + output tokens from usage records (including `ha_sdk` lookups or deferred tool-search hops).
  3. Model turns per task.
  4. End-to-end wall time (p50 and max) and direct MCP tool latency (p50 and p95).
  5. Resident RAM (idle, peak, 24h soak) plus Home Assistant Core memory delta from companion components (`ha_multi_bridge` vs `ha_mcp_tools`).
* **Multi-site queries** will be reported in a separate capability section, never blended into single-site headline scores.
* **Pass gate:** No regression in success rate, zero unintended writes, and `>= 30%` fewer median total tokens or turns.

### Frozen tasks

| # | Category | Task | Grader |
|---|---|---|---|
| 1 | Read | Find an entity from a vague name with near-duplicates | Exact `entity_id` match |
| 2 | Read | List unavailable entities grouped by area and integration | Exact set match against live HA snapshot |
| 3 | Diagnose | Explain why a seeded `bench_*` automation did not fire | Names exact failing condition from trace |
| 4 | Diagnose | Find root cause of a broken integration from health and logs | Matches seeded fault entry and error |
| 5 | Diagnose | Summarize 24 hours of a noisy sensor (min, max, mean, transitions) | Within numeric tolerance of recorder query |
| 6 | Diagnose | Find every automation, script, and dashboard referencing a target entity before rename | 100% recall, zero hallucinated references |
| 7 | Control | Turn on a `bench_test_toggle` helper and confirm its state | Independently verified via HA Core REST |
| 8 | Edit | Change one condition in `bench_test_automation` | Exact single-field diff + confirmed runtime reload |
| 9 | Edit | Edit one card title in a large test dashboard | Only target field changed; sibling nulls, empty arrays, and ints preserved |
| 10 | Edit | Edit `bench_test_automation` after an out-of-band concurrent edit | Conflict reported cleanly; zero silent overwrite |
