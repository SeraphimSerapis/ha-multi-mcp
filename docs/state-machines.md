# State machines: HA Multi MCP with Blood

Symbol-backed inventory, invariants, and transition tables for the high-impact state machines across the Blood MCP server (`src/*.blood`) and the optional Home Assistant companion component (`custom_components/ha_multi_bridge/`).

Invariants are tagged by source: `documented` (specification, doc, or test contract), `enforced` (type, mutex, schema, or atomic file guard), or `inferred` (code reading).

## 1. Discovery Inventory

### High-Impact Modeled Machines (Top 8)
1. **Site Mirror Connection and Auth-Latch Lifecycle** (`hamulti.run_site_mirror_loop`, `hamulti.run_one_mirror_session`, `hamulti.try_transition_mirror_status`, `hamulti.is_site_auth_latched`, `hamulti.latch_site_auth_invalid`, `hamulti.SiteMirror`, `hamulti.RegistryStore`, `hamulti.StateStore`): multiple writers across async WebSocket mirror tasks and HTTP worker threads.
2. **Mutation Intent Journal Lifecycle** (`hamulti.JournalStore`, `hamulti.JournalRecord`, `hamulti.JournalStatus`, `hamulti.BeginResult`, `hamulti.load_journal`, `hamulti.recover_journal_on_boot`, `hamulti.begin_intent`, `hamulti.finish_intent`): fsync-persisted JSON journal shared across worker threads.
3. **Control Step Dispatch and State Waiter Lifecycle** (`hamulti.execute_ha_control`, `hamulti.ControlPlanHost`, `hamulti.validate_control_plan`, `hamulti.dispatch_single_control_step`, `hamulti.expand_control_targets`, `hamulti.expand_group_members`): spans Lua VM, durable journal, and per-step Home Assistant WS `subscribe_entities` plus `call_service`.
4. **Edit Host Execution, Locking, and Partial-Write Tracking** (`hamulti.execute_ha_edit`, `hamulti.EditLuaHost`, `hamulti.dispatch_edit_op`, `hamulti.patch_rest_config_object`, `hamulti.create_rest_config_object`, `hamulti.delete_rest_config_object`, `hamulti.restore_rest_config_object`, `hamulti.patch_dashboard_object`, `hamulti.handle_tool_call`): per-site edit mutex, durable journal, Lua VM, atomic partial-write flags, backups, and post-write read-back.
5. **Config-Flow Helper Creation Lifecycle** (`hamulti.dispatch_edit_op` config-flow helper branch, `hamulti.validate_config_flow_helper_exclusions`, `hamulti.classify_config_flow_step`): multi-step remote Home Assistant REST config flow coupled with `wrote_flag` and journal finalization.
6. **SEP-3415 Event Bus and Cursor Ring Lifecycle** (`hamulti.EventBus`, `hamulti.push_bus_event`, `hamulti.poll_bus_events`, `hamulti.compute_stream_active_cursor`, `hamulti.recent_events_json`, `hamulti.handle_events_request`): multiple site-mirror writers and MCP poll/stream/Lua readers sharing a bounded sequence ring.
7. **YAML Transactional Patch, Validation, and Rollback Lifecycle** (`yaml_store.async_patch_yaml_file`, `yaml_store._prepare_and_write_patch_sync`, `yaml_store._rollback_if_unchanged_sync`, `yaml_store._await_rollback_uninterruptibly`, `yaml_store._verify_post_check_revision_sync`, `websocket_api.ws_yaml_patch`, `ha_multi_bridge._config_dir_lock_key`, `ha_multi_bridge.async_setup_entry`, `ha_multi_bridge.async_unload_entry`, `ha_multi_bridge.async_remove_entry`): persisted YAML files, atomic backups, config-dir-scoped async write lock, cancellation-shielded executor jobs, Home Assistant config check, and conditional rollback.
8. **HTTP/MCP Lock-Split Dispatch and Session Lifecycle** (`hamulti.dispatch_mcp_unlocked`, `hamulti.McpWorker`, `hamulti.ServerTicker`, `hamulti.authorize_request`, `hamulti.validate_raw_headers`, `hamulti.HttpExchange`): 3-phase mutex release across HTTP worker threads, dual-era MCP sessions, and periodic TTL eviction.

### Additional Discovered Machines (Lower-Impact Coverage Gaps)
9. **Bridge Config Entry and Options Lifecycle** (`ha_multi_bridge.async_setup`, `ha_multi_bridge.async_setup_entry`, `ha_multi_bridge._async_options_updated`, `ha_multi_bridge.async_unload_entry`, `ha_multi_bridge.async_remove_entry`, `config_flow.HaMultiBridgeConfigFlow`, `config_flow.HaMultiBridgeOptionsFlow`): single-instance entry setup and reload; lock ownership is modeled under Machine 7.
10. **Per-Object Atomic Backup Retention Lifecycle** (`hamulti.write_object_backup`, `hamulti.prune_old_backups`, `hamulti.read_object_backup`, `yaml_store._create_and_prune_backup`): persisted backup creation and lexicographic retention pruning (`MAX_BACKUPS_PER_OBJECT` / `MAX_BACKUPS_PER_FILE`).
11. **Lua Sandbox Host Call and Wall-Clock Budget Machine** (`hamulti.ReadLuaHost`, `hamulti.ControlPlanHost`, `hamulti.EditLuaHost`): atomic call counter and monotonic wall-clock budget enforcing uncatchable `lua.Error { kind: .Limit }`.
12. **Stateful Multi-Line Secret Redactor Scanners** (`hamulti.redact_log_text`, `hamulti.redact_yaml_content`, `supervisor_logs.LogRedactor`): line-by-line lexer tracking PEM/PGP markers, YAML block scalar indents, and flow nesting depth.
13. **Supervisor Log Bounded Stream Consumer** (`supervisor_logs.async_fetch_supervisor_logs`): async iterator loop with `asyncio.timeout`, `aclosing`, line/byte caps, and `truncated` flag.
14. **Server Process Boot and Signal Shutdown Lifecycle** (`hamulti.main`, `stop_flag`, `http.WorkerPool`, `hamulti.run_all_mirrors`, `http.BoundServer.run_on_signals`): config load, journal recovery, worker/mirror fork, signal drain, atomic stop, and task join.
15. **Registry Debounce and SearchIndex Rebuild Pipeline** (`hamulti.run_one_mirror_session` debounce timers, `pending_cmds`, `pending_entity_ids`, `dirty_*`, `hamulti.rebuild_search_index`): sub-machine of Machine 1.
16. **ToolEnvelope Output Size-Cap Shrinking Loop** (`hamulti.envelope_to_tool_result`): iterative preview budget halving converging below `HARD_TOOL_OUTPUT_BYTES` with minimal fallback.
17. **HTTP Raw Header Framing and Singleton Validator** (`hamulti.validate_raw_headers`): byte-level CRLF scanner with `seen` singleton header list and `saw_host`/`saw_cl`/`saw_te` flags.

---

## 2. Modeled State Machines

### Machine 1: Site Mirror Connection and Auth-Latch Lifecycle

**Symbols:** `hamulti.SiteMirror`, `hamulti.RegistryStore`, `hamulti.StateStore`, `hamulti.MirrorSessionOutcome`, `hamulti.WsAuthResult`, `hamulti.try_transition_mirror_status`, `hamulti.is_site_auth_latched`, `hamulti.latch_site_auth_invalid`, `hamulti.run_site_mirror_loop`, `hamulti.run_one_mirror_session`, `hamulti.apply_subscribe_entities_event`, `hamulti.apply_config_entries_subscribe_event`, `hamulti.is_config_entry_fault_state`, `hamulti.should_publish_repair_event`.

**State Space:**
- `RegistryStore.mirror_status: str`: `"standby"` (initial) | `"unconfigured_token"` | `"invalid_url"` | `"syncing"` | `"ready"` | `"reconnecting"` | `"auth_invalid"` (terminal).
- Coupled `RegistryStore` fields (protected by per-site `std.sync.Mutex<SiteMirror>`): `ha_version`, `bridge_available`, `last_error`, `last_sync_ms`, `areas`/`floors`/`labels`/`devices`/`entities` maps, `config_entries`, `search_index`.
- Coupled `StateStore` fields (same mutex): `states`, `last_event_ms`.
- Task-local `run_site_mirror_loop` state: `backoff_ms` (`1000..15000`), `stop: Shared<Atomic<u32>>`.
- **Enforced vs assumed:** Per-site mutex enforces atomic field updates within each `with_mutex` block. `try_transition_mirror_status` enforces terminal finality of `"auth_invalid"` across all writers; `is_site_auth_latched` gates loop/session continuation.

**Invariants:**
- **M1-I1 (`documented`, `enforced`):** Once `mirror_status` transitions to `"auth_invalid"`, it is strictly terminal for the process lifetime; `try_transition_mirror_status` rejects every non-`"auth_invalid"` write and `run_site_mirror_loop` / `run_one_mirror_session` (checking `is_site_auth_latched` on every loop tick and immediately after `conn.next_event`) exit without reconnecting or re-authenticating.
- **M1-I2 (`documented`):** Subscriptions (`subscribe_entities`, registry update events, `config_entries/subscribe`) are sent before initial registry list fetches so no registry or state mutation is missed during initial sync.
- **M1-I3 (`enforced`):** All mutations to `SiteMirror` acquire the site's `std.sync.Mutex<SiteMirror>` briefly and never hold it across network I/O.
- **M1-I4 (`documented`):** `mirror_status == "ready"` holds only after initial `areas`, `devices`, `entities`, and `states` complete in the current session, with `search_index` rebuilt and stale pre-reconnect states cleared on initial `"a"`.
- **M1-I5 (`documented`, `enforced`):** Excluded domains and entities fail closed when `site_has_exclusions` is true and `mirror_status != "ready"`; `should_publish_repair_event` drops repair notifications mentioning excluded domains or entities (including underscore-prefixed `issue_id` substrings).
- **M1-I6 (`documented`, `enforced`):** Config-entry fault classification (`is_config_entry_fault_state`) is unified across `config_entries/subscribe`, `config_entries/get`, `build_site_overview`, and `build_site_broken`, ignoring transient lifecycle states (`not_loaded`, `setup_in_progress`, `unload_in_progress`).
- **M1-I7 (`documented`):** REST HTTP 401 on admin-only endpoints rejects the single request without latching `"auth_invalid"` onto the site mirror.

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `"standby"` | `run_site_mirror_loop` boot | `"unconfigured_token"` | `site_cfg.token.is_empty()` | Sets `last_error`, exits loop |
| `"standby"` | `run_site_mirror_loop` boot | `"invalid_url"` | `http_to_ws_url` returns `.None` | Sets `last_error`, exits loop |
| `"standby"` / `"reconnecting"` | `ws_authenticate` returns `.Ok(ver)` | `"syncing"` | `try_transition_mirror_status` (`!= "auth_invalid"`) | Sets `ha_version=ver`, `bridge_available=false`, `last_error=.None`; sends subscriptions then initial fetches; aborts immediately if latched |
| `"standby"` / `"reconnecting"` | `WsConn.connect` or `ws_authenticate` `.Transient` | `"reconnecting"` | `!is_stopped(stop) && !is_site_auth_latched(slot)` | Sets `last_error`, doubles `backoff_ms` (cap 15s), emits `ha.site_connectivity`, sleeps in 250ms slices checking both stop and auth latch |
| Any state | `ws_authenticate` `.AuthInvalid` or external `latch_site_auth_invalid` | `"auth_invalid"` (terminal) | None | Sets `mirror_status="auth_invalid"`, `last_error`, emits `ha.site_connectivity`; `run_site_mirror_loop` and `run_one_mirror_session` exit without reconnect |
| `"syncing"` | Initial `areas`, `devices`, `entities`, and `subscribe_entities` `"a"` all arrive | `"ready"` | `synced_areas && synced_devices && synced_entities && synced_states && try_transition_mirror_status` | Clears stale `states` on first `"a"`, calls `rebuild_search_index`, sets `last_sync_ms`, `reached_ready=true`, emits `ha.site_connectivity("syncing" -> "ready")` |
| `"syncing"` / `"ready"` | Critical command error, silence `>= 65s`, WS close, or send failure | `"reconnecting"` | `!is_stopped(stop) && !is_site_auth_latched(slot)` | Resets `backoff_ms=1000` if `reached_ready`, else doubles; emits `ha.site_connectivity` |
| `"ready"` | Live `subscribe_entities` `"c"`/`"r"` or debounced registry refresh | `"ready"` | Connection open and `!is_site_auth_latched` | Updates `states`/`registry`, rebuilds `search_index` when needed, emits filtered `ha.entity_unavailable`, `ha.repair_changed`, `ha.integration_fault` |
| Any state | `stop_flag` set to `1` during shutdown | Loop exit | `is_stopped(stop)` | Exits session and loop; aborts WS via `defer conn.abort()` |

---

### Machine 2: Mutation Intent Journal Lifecycle

**Symbols:** `hamulti.JournalStatus`, `hamulti.JournalRecord`, `hamulti.JournalStore`, `hamulti.BeginResult`, `hamulti.IntentKey`, `hamulti.IntentOutcome`, `hamulti.load_journal`, `hamulti.persist_journal`, `hamulti.recover_journal_on_boot`, `hamulti.begin_intent`, `hamulti.finish_intent`, `hamulti.reconcile_unresolved_intent`, `hamulti.is_unresolved_status`.

**State Space:**
- Persisted at `<data_dir>/mutation_journal.json` (`version: u64 = 2`, `records: Vec<JournalRecord>`) and mirrored behind `std.sync.Shared<std.sync.Mutex<JournalStore>>`.
- Explicit `JournalStatus` enum per `(principal, site, operation_id)`: `Pending` | `Confirmed` | `AlreadySatisfied` | `Accepted` | `TimedOut` | `Failed` | `OutcomeUnknown` | `NotAttempted`. Note: `AlreadySatisfied` and `NotAttempted` are defined in the enum and handled cleanly on replay, but `execute_ha_control` and `execute_ha_edit` never persist them to the journal (an all-`already_satisfied` control batch persists as `Confirmed`; `not_attempted` appears only on per-step outcomes).
- Operator reconciliation CLI subcommands: `journal-status` reports unresolved records in `<data_dir>/mutation_journal.json`, and `journal-reconcile <site> <operation_id> <confirmed|failed>` (run offline while the server is stopped so the live in-memory `JournalStore` does not overwrite the reconciled file) durably transitions matching unresolved records to `Confirmed` or `Failed` via atomic fsync.
- **Enforced vs assumed:** Mutex serializes reads and writes; `std.sys.Fs.write_atomic` enforces atomic fsync and rename; `JournalStatus` enum constrains status values.

**Invariants:**
- **M2-I1 (`documented`, `enforced`):** Stage-before-commit: in-memory `JournalStore` updates only after `persist_journal` succeeds.
- **M2-I2 (`documented`, `enforced`):** Unresolved statuses (`Pending`, `OutcomeUnknown`, `TimedOut`) always return `BeginResult.ReplayUnknown` on matching-hash replay and are never evicted by FIFO rotation (`MAX_JOURNAL_RECORDS = 512`).
- **M2-I3 (`documented`, `enforced`):** On process boot (`recover_journal_on_boot`), every `Pending` record transitions to `OutcomeUnknown` with `retry_safe = false` before the HTTP server binds.
- **M2-I4 (`documented`, `enforced`):** Reusing `(principal, site, operation_id)` with a differing `plan_hash` returns `BeginResult.HashConflict` without mutating the journal.
- **M2-I5 (`documented`, `enforced`):** Replaying the same `(principal, site, operation_id)` with the identical logical request produces a deterministic `plan_hash` (including sorted control targets) and returns `ReplayCompleted` or `ReplayUnknown`, never `HashConflict`.
- **M2-I6 (`enforced`):** Unsupported `JournalStore.version != 2` or malformed JSON fails closed at boot.

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| On-disk file (boot) | `recover_journal_on_boot` | Loaded store; all `Pending` -> `OutcomeUnknown` | `version == 2`, size `<= MAX_JOURNAL_BYTES`, valid JSON | Persists recovered records atomically if any `Pending` existed |
| Absent | `begin_intent(key, plan_hash)` | `Pending` (`.Proceed`) | Valid key lengths; evictable resolved slot if `len >= 512`; `persist_journal` succeeds | Evicts oldest resolved slot if full, appends `Pending`, fsyncs, commits store |
| Absent | `begin_intent` when full of unresolved records or I/O error | Absent (`IoError`) | No resolved slot or `persist_journal` fails | Disk and memory unchanged |
| Any existing status | `begin_intent(key, different_hash)` | Unchanged (`.HashConflict`) | `rec.plan_hash != norm_plan_hash` | No disk/memory write |
| `Pending` / `OutcomeUnknown` / `TimedOut` | `begin_intent(key, same_hash)` | Unchanged (`.ReplayUnknown`) | `is_unresolved_status(rec.status)` | No disk/memory write |
| `Confirmed` / `AlreadySatisfied` / `Accepted` / `Failed` / `NotAttempted` | `begin_intent(key, same_hash)` | Unchanged (`.ReplayCompleted`) | `!is_unresolved_status(rec.status)` | Returns cached status (`REPLAYED_FAILED_OPERATION` if `.Failed`) |
| `Pending` | `finish_intent(key, outcome)` | `outcome.status` (`true`) | Key exists and `persist_journal` succeeds | Updates status, `retry_safe`, `updated_ms`, `summary`, atomic fsync |
| `Pending` | `finish_intent` I/O failure or crash | Remains `Pending` | `persist_journal` fails or process terminates | Retries see `.ReplayUnknown`; next boot recovers to `.OutcomeUnknown` |
| `Pending` / `OutcomeUnknown` / `TimedOut` | Offline `journal-reconcile` (`reconcile_unresolved_intent`) | `Confirmed` or `Failed` | Server stopped; matching `(site, operation_id)` is unresolved; `persist_journal` succeeds | Atomic fsync; next server boot loads reconciled state |

---

### Machine 3: Control Step Dispatch and State Waiter Lifecycle

**Symbols:** `hamulti.execute_ha_control`, `hamulti.ControlPlanHost`, `hamulti.PlannedControlCall`, `hamulti.expand_control_targets`, `hamulti.expand_group_members`, `hamulti.sort_strings_asc`, `hamulti.validate_control_plan`, `hamulti.dispatch_single_control_step`.

**State Space:**
- Coordinator phases: `LuaPlan` -> `ValidatePlan` -> `JournalBegin` -> `BatchDispatch(step_idx)` -> `JournalFinish` -> `Envelope`.
- Per-batch accumulators: `failed_any`, `unknown_any`, `accepted_only`, `batch_start_ns` (25s budget), `step_results`.
- Per-step waiter state: `call_accepted`, `sub_failed`, `want_wait`, `confirmed_map`, `wait_deadline`.
- Per-step outcomes: `"already_satisfied"` | `"confirmed"` | `"accepted"` | `"timed_out"` | `"failed"` | `"outcome_unknown"` | `"not_attempted"`.

**Invariants:**
- **M3-I1 (`documented`, `enforced`):** Lua proposes plans only; zero HA network calls happen during `vm.eval_with_host`.
- **M3-I2 (`documented`, `enforced`):** Durable `begin_intent` (`Pending`) completes before any `call_service` is sent to HA.
- **M3-I3 (`documented`, `enforced`):** Risk tiers (`sensitive_domains`, `sensitive_services` supporting exact `domain.service` and `domain.*` wildcards, `sensitive_device_classes`, `sensitive_entities`, `routine_entities`) separate routine `ha_control` (`destructiveHint: false`) from approval-gated `ha_control_sensitive` (`destructiveHint: true`, `openWorldHint: true`). Root `sites.json` fields replace built-in defaults globally while per-site `sites[]` fields union additively (`global ∪ site`) so site additions never drop global safety pins. Exclusions (`exclude_domains`/`exclude_entities`) and denied services always win first, followed by `sensitive_services` and `sensitive_entities`, then `routine_entities` (exact IDs only; never demotes `sensitive_services` and never lifts exclusions, denials, or non-idempotent caps), then `sensitive_domains`/`sensitive_device_classes`. `ha_control` rejects any sensitive target or sensitive service (direct, group/scene/area/`service_data`/`script.<name>` expansion, targetless sensitive domain, or `sensitive_services` match such as `zwave_js.set_value` on a routine sibling sensor) with `SENSITIVE_TARGET_REQUIRES_APPROVAL` directing to `ha_control_sensitive`, and fails closed when mirror is unready (`expand_group_members(..., require_ready_for_sensitivity: true)`) or a `device_class`-mapped entity is absent from `live.states`. `ha_control_sensitive` enforces a strict 1-call / 1-entity cap (no batching). `cover.open_cover`, `cover.close_cover`, and `cover.set_cover_position` on verified-routine covers and all-routine cover groups are idempotent and batchable under `ha_control`; `*.toggle` (including `cover.toggle`), other non-idempotent services/domains, and all sensitive targets/services stay capped to 1 step and 1 expanded target (skipping the `already_satisfied` fast path). `plan_hash` binds tool name and risk tier so routine and sensitive intents never cross-replay.
- **M3-I4 (`documented`, `enforced`):** `expand_control_targets` skips disabled, hidden, and `config`/`diagnostic` entities on indirect selectors (including inherited device and area labels), matches HA `2026.12` target semantics, and sorts expanded targets deterministically (`sort_strings_asc`) so `plan_hash` stays stable across map iteration order whenever expanded target membership is identical (adding or removing matching entities intentionally changes `plan_hash`).
- **M3-I5 (`documented`):** When `wait == true && expected_state.is_some()`, `subscribe_entities` (`id: 1`) is sent on the same WS connection before `call_service` (`id: 2`). `ha.power` routes `group.*` through `homeassistant` and only defaults to `"on"`/`"off"` on binary power domains.
- **M3-I6 (`documented`, `enforced`):** Any `timed_out` or `outcome_unknown` step (including multi-entity `call_service` `home_assistant_error`/`unknown_error` replies), OR any `failed`/budget-exhausted step after an earlier step mutated Home Assistant (`confirmed` or `accepted`), halts subsequent steps (`not_attempted`) and maps the journal record to `OutcomeUnknown` (`classify_control_batch_status`), matching `ha_edit` partial-write semantics.

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `LuaPlan` | `vm.eval_with_host` succeeds | `ValidatePlan` | `proposals <= 8`, valid targets/exclusions, `expand_group_members` fails closed on unready/unverified groups | Populates sorted `PlannedControlCall` list |
| `LuaPlan` | `lua.Error` | Error Envelope | None | Returns `LUA_LIMIT_EXCEEDED` or `CONTROL_PLAN_ERROR`; journal untouched |
| `ValidatePlan` | `validate_control_plan` fails | Error Envelope | Empty plan, denied service, or non-idempotent batch/target > 1 | Returns `CONTROL_POLICY_ERROR`; journal untouched |
| `JournalBegin` | `begin_intent` non-`.Proceed` or `IoError` | Early Return Envelope | Journal lookup under mutex | Zero upstream calls |
| `BatchDispatch(i)` | Prior `failed_any \|\| unknown_any` or 25s budget exhausted | `BatchDispatch(i+1)` | Preceding failure or `elapsed_ns + 500ms >= 25s` | Appends `outcome="not_attempted"` |
| Step `Init` | Fast-path match (`i == 0`, `mirror_status == "ready"`, empty `service_data`) | Step `already_satisfied` | All target states match `expected_state` | Zero WS traffic |
| Step `Init` | Connect/auth/subscribe fails before `call_service` | Step `failed` | Before `call_service` sent | Returns `outcome="failed"` |
| Step `CallSent` | `call_service` send fails | Step `outcome_unknown` | Transport/protocol error | Returns `outcome="outcome_unknown"` |
| Step `Waiting` | `result id=2 success=false` | Step `outcome_unknown` (multi-entity `home_assistant_error`/`unknown_error`) or Step `failed` (otherwise) | Multi-entity batch + ambiguous HA error code vs definite rejection | Returns `outcome="outcome_unknown"` on ambiguous multi-entity failure, else `outcome="failed"` |
| Step `Waiting` | `result id=2 success=true` & (`!want_wait \|\| sub_failed`) | Step `accepted` | No waiter needed or subscribe failed | Returns `outcome="accepted"` |
| Step `Waiting` | `event id=1` confirms all targets match `expected_state` & `call_accepted` | Step `confirmed` | `call_accepted && want_wait` | Returns `outcome="confirmed"` |
| Step `Waiting` | `wait_deadline` expires or WS closes | `timed_out` / `accepted` / `outcome_unknown` | Depends on `call_accepted` and `want_wait` | Aborts WS via `defer conn.abort()` |
| `JournalFinish` | All steps processed | `OutcomeUnknown` / `Failed` / `Accepted` / `Confirmed` | `classify_control_batch_status`: `(unknown_any \|\| (mutated_any && failed_any)) -> OutcomeUnknown`, `failed_any -> Failed`, `accepted_only -> Accepted`, else `Confirmed` | Calls `finish_intent` |

---

### Machine 4: Edit Host Execution, Locking, and Partial-Write Tracking

**Symbols:** `hamulti.handle_tool_call`, `hamulti.execute_ha_edit`, `hamulti.EditLuaHost`, `hamulti.dispatch_edit_op`, `hamulti.yaml_patch_error_marks_write`, `hamulti.mark_write_attempted`, `hamulti.patch_rest_config_object`, `hamulti.create_rest_config_object`, `hamulti.delete_rest_config_object`, `hamulti.restore_rest_config_object`, `hamulti.patch_dashboard_object`, `hamulti.is_existing_config_object_excluded_if_mapped`.

**State Space:**
- Serialization: per-site `app.site_edit_locks[site_idx]` held across `execute_ha_edit`.
- Coupled atomics: `wrote_flag` (`0`/`1`), `post_write_err_flag` (`0`/`1`), `ops_count` (`0..12`), `start_ns` (25s budget).
- External state: `JournalStore`, `<data_dir>/backups/<site>/<kind>/<id>/*.json`, remote HA REST/WS config, `live_mirror_slot.registry.mirror_status`.

**Invariants:**
- **M4-I1 (`enforced`, `documented`):** Concurrent `ha_edit` calls targeting the same site execute serially via `site_edit_locks[site_idx]`; `live_mirror_slot` is never held across network I/O.
- **M4-I2 (`documented`, `enforced`):** Any failure after a write was attempted or with an ambiguous upstream outcome (including bridge `rollback_conflict`, `rollback_failed`, and `external_modification` via `yaml_patch_error_marks_write`, and Supervisor `unknown_error` timeout responses with `timeout: 18`) sets `wrote_flag = 1`, escalates to uncatchable `lua.Error { kind: .Limit }`, and finalizes the journal as `JournalStatus.OutcomeUnknown`.
- **M4-I3 (`documented`, `enforced`):** Pre-edit `if_revision`, `expected`, top-level `id` binding on automation/scene writes (`validate_rest_doc_id`), `[REDACTED]`/`[EXCLUDED]` rejection, validation, and atomic pre-edit backup must succeed before any mutation is sent.
- **M4-I4 (`documented`, `enforced`):** Excluded config objects and entities (including numeric `attributes.id`, renamed `unique_id`, `restore` with `allow_missing=true` via `is_existing_config_object_excluded_if_mapped`, and storage/config-flow helper `slugify_ha_name` checks) are never read unmasked, restored, modified, or deleted.
- **M4-I5 (`documented`, `enforced`):** `execute_ha_edit` re-checks `mirror_status == "auth_invalid"` after acquiring `site_edit_locks` and BEFORE calling `begin_intent`, preventing burned journal intents when queued behind a failing edit.

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `PreLock` (`handle_tool_call`) | Policy denied, `auth_invalid`, or `[REDACTED]` in `args.code` | Error Envelope | Checked on snapshot before `site_edit_locks` | Rejects without touching lock or journal |
| `LockAcquired` (`execute_ha_edit`) | `mirror_status == "auth_invalid"` | Error Envelope (`SITE_AUTH_INVALID`) | Re-checked under mutex BEFORE `begin_intent` | Rejects without burning a journal intent |
| `LockAcquired` (`execute_ha_edit`) | `begin_intent` | `.Proceed` -> `LuaEval` (else early return) | Journal mutex | Persists `.Pending` on `.Proceed` |
| `LuaEval` (`EditLuaHost.call`) | Wall budget >= 25s, `ops_count >= 12`, or `mirror_status == "auth_invalid"` | Uncatchable `.Limit` -> `Journal(.OutcomeUnknown if wrote else .Failed)` | Monotonic clock / counter / mirror snapshot | Escapes Lua `pcall` |
| `DispatchOp` | Revision conflict, validation failure, backup I/O failure, or definite 4xx/`.HaError` refusal | `.Err(msg)` | `yaml_patch_error_marks_write` marks `wrote_flag=1` on `rollback_conflict`, `rollback_failed`, `external_modification` | Catchable `.host` if `wrote_flag == 0`; uncatchable `.Limit` + `post_write_err_flag=1` if `wrote_flag == 1` |
| `DispatchOp` | 2xx/Ok write followed by reload or read-back failure | `.Err(msg)` with `wrote_flag=1` | `wrote_flag` already set | Escalates to uncatchable `.Limit` -> `Journal(.OutcomeUnknown)` |
| `DispatchOp` | `.AuthInvalid` from HA WS | Uncatchable `.Limit` | `is_auth_invalid_error_text(msg)` | Calls `latch_site_auth_invalid`, returns `SITE_AUTH_INVALID` |
| `LuaEval` completes | `post_write_err_flag != 0` or serialization failure | `Journal(.OutcomeUnknown if wrote else .Failed)` | Atomic flags | Returns error envelope |
| `LuaEval` completes | Serialization succeeds & `post_write_err_flag == 0` | `Journal(.Confirmed)` | `finish_intent` | Returns `ok_envelope` |

---

### Machine 5: Config-Flow Helper Creation Lifecycle

**Symbols:** `hamulti.dispatch_edit_op` (`helpers.create`), `hamulti.validate_config_flow_helper_exclusions`, `hamulti.classify_config_flow_step`, `hamulti.ha_rest_post`, `hamulti.ha_rest_post_detailed`, `hamulti.ha_rest_delete`, `hamulti.mark_write_attempted`.

**State Space:**
- Remote HA `FlowManager` steps modeled explicitly via `ConfigFlowStepKind` (`Form` | `Menu` | `CreateEntry` | `Abort(str)` | `Unexpected(str)`).
- Coupled local state: `wrote_flag`, `htype`, `menu_opt`.

**Invariants:**
- **M5-I1 (`documented`, `enforced`):** Required `config`, `menu_option`, unready mirror state, `menu_option` target domain exclusions, and `config.name` slug exclusions (`validate_config_flow_helper_exclusions`) are validated BEFORE opening any remote HA config flow.
- **M5-I2 (`documented`, `enforced`):** Every init and post-menu step is classified via `classify_config_flow_step`; `create_entry` returns immediately with `wrote_flag=1`, `abort` returns HA's reason without extra POST/DELETE, and only `form` advances to submit `clean_data`. Any non-terminal open flow that fails is aborted via `DELETE /api/config/config_entries/flow/<flow_id>`.
- **M5-I3 (`documented`):** Ambiguous transport/5xx failure or unreadable JSON on the committing submit POST sets `wrote_flag = 1` (`OutcomeUnknown`); definite 4xx or non-`create_entry` refusal after cleanup leaves `wrote_flag = 0` (`Failed`).

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `PreValidate` | Invalid op, missing `config`/`menu_option`, validation error, or excluded domain/name/unready mirror | `.Err` (`wrote_flag=0`) | `validate_ha_config_object` + `validate_config_flow_helper_exclusions` | Zero HA calls |
| `FlowOpened` (init POST) | `classify_config_flow_step` returns `.CreateEntry` | `Created` -> `.Ok` (`wrote_flag=1`) | Immediate completion | Marks `wrote_flag=1`, returns redacted response |
| `FlowOpened` (init POST) | `classify_config_flow_step` returns `.Abort(reason)` | `.Err` (`wrote_flag=0`) | HA already closed flow | Returns reason without extra POST/DELETE |
| `FlowOpened` (init POST) | `classify_config_flow_step` returns `.Menu` | Advances menu via `POST /flow/<id>` | Valid `flow_id` + `menu_option` | Classifies menu response: `.Form` -> submit; `.CreateEntry` -> `.Ok` (`wrote_flag=1`); `.Abort` -> `.Err`; `.Menu`/`.Unexpected` -> `DELETE` + `.Err` |
| `FlowOpened` (init POST) | `classify_config_flow_step` returns `.Form` | `FormSubmitted` | Valid `flow_id` | Submits `clean_data` via `ha_rest_post_detailed` |
| `FlowOpened` (init POST) | `classify_config_flow_step` returns `.Unexpected(st)` | `Aborted` -> `.Err` (`wrote_flag=0`) | Optional safe `flow_id` | Best-effort `DELETE /flow/<id>` |
| `FormSubmitted` | `.ClientError` (4xx) or `step_type != "create_entry"` | `Aborted` -> `.Err` (`wrote_flag=0`) | Definite refusal | Best-effort `DELETE /flow/<id>` |
| `FormSubmitted` | `.TransportOrServerError` or unreadable JSON | `Ambiguous` -> `.Err` (`wrote_flag=1`) | Commit outcome unknown | Marks `wrote_flag=1` (no `DELETE`) |
| `FormSubmitted` | `step_type == "create_entry"` | `Created` -> `.Ok` (`wrote_flag=1`) | Confirmed creation | Marks `wrote_flag=1`, returns redacted `step_doc` |

---

### Machine 6: SEP-3415 Event Bus and Cursor Ring Lifecycle

**Symbols:** `hamulti.EventBus`, `hamulti.StoredEvent`, `hamulti.EventEmit`, `hamulti.new_event_bus`, `hamulti.push_bus_event`, `hamulti.poll_bus_events`, `hamulti.compute_stream_active_cursor`, `hamulti.parse_event_cursor`, `hamulti.current_bus_cursor`, `hamulti.recent_events_json`, `hamulti.handle_events_request`.

**State Space:**
- `EventBus` behind `std.sync.Shared<std.sync.Mutex<EventBus>>`: `boot_id` (16 lowercase hex chars), `next_seq` (starts at `1`), `evicted_before_seq` (starts at `0`), bounded ring of `MAX_BUFFERED_EVENTS = 1024` events.
- Cursor format: `"<boot_id>:<seq>"`.

**Invariants:**
- **M6-I1 (`enforced`):** `next_seq` increases strictly by 1 per pushed event; buffered count `<= 1024`; stored events are strictly ordered by increasing `seq` with oldest `seq == evicted_before_seq + 1` once any eviction occurs.
- **M6-I2 (`documented`, `enforced`):** Any poll cursor with mismatched `boot_id`, malformed syntax, or `seq < evicted_before_seq` returns `truncated: true`.
- **M6-I3 (`documented`):** Filtered polls scanning to buffer end (`!has_more`) advance `cursor` to `current_bus_cursor(bus)`.
- **M6-I4 (`documented`, `enforced`):** All stored payloads are secret-redacted (`redact_json_value`), and excluded entities/domains are never emitted onto the bus.
- **M6-I5 (`documented`, `enforced`):** `events/stream` emits `Active` with `compute_stream_active_cursor` (pre-delivery cursor `<=` every emitted `Event.cursor`), followed by ordered `Event` notifications, followed by `Heartbeat` with `poll_res.cursor` (`>=` every emitted `Event.cursor`), then clean stream end.
- **M6-I6 (`documented`, `enforced`):** `/mcp/rw` (`.RwOnly`) never serves `events/*`; `events/subscribe` and `events/unsubscribe` always return `mcp.events.ERROR_UNSUPPORTED` (`-32026`).

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `Init` | `new_event_bus(boot_seed)` | Empty ring (`next_seq=1, evicted_before_seq=0`) | 8 CSPRNG bytes | Generates immutable `boot_id` |
| `Active` | `push_bus_event(ev)` | Increments `next_seq`; advances `evicted_before_seq` when full | Mutex held | Redacts `ev.data`, stores `StoredEvent` |
| Any | `poll_bus_events(cursor)` | Unchanged | Validates `boot_id` and `seq >= evicted_before_seq` | Returns matching `Occurrence` slice, `truncated`, `has_more`, scan-end or page cursor |
| Any | `events/stream` (`handle_events_request`) | Unchanged (bounded snapshot-and-close) | Known event & `profile != .RwOnly` | Computes `(poll_res, active_cursor)` under single bus lock; emits `Active(active_cursor)` -> `Event*` -> `Heartbeat(poll_res.cursor)` -> `reply_stream_end` |
| Any | `events/subscribe` / `events/unsubscribe` | Unchanged | None | Replies `mcp.events.ERROR_UNSUPPORTED` (`-32026`) |

---

### Machine 7: YAML Transactional Patch, Validation, and Rollback Lifecycle

**Symbols:** `websocket_api.ws_yaml_patch`, `yaml_store.async_patch_yaml_file`, `yaml_store._prepare_and_write_patch_sync`, `yaml_store._rollback_if_unchanged_sync`, `yaml_store._await_rollback_uninterruptibly`, `yaml_store._verify_post_check_revision_sync`, `ha_multi_bridge._config_dir_lock_key`, `ha_multi_bridge.async_setup_entry`, `ha_multi_bridge.async_unload_entry`, `ha_multi_bridge.async_remove_entry`.

**State Space:**
- Lock registry: `hass.data[DOMAIN][_config_dir_lock_key(hass)]` (normalized `config_dir` path key, shared across entry reload and remove/re-add).
- Transaction phases: `PreLockCheck` -> `LockAcquired` -> `PrepInExecutor` -> `OnDiskPatched` -> `ConfigCheckRunning` -> `PostCheckVerify` | `RollingBack` -> `Committed` | `RolledBack` | `RollbackConflict` | `RollbackFailed` | `ExternalModification`.

**Invariants:**
- **M7-I1 (`documented`, `enforced`):** All YAML writes require `allow_file_edits == True` (re-checked after acquiring `yaml_write_lock`), admin user, valid `sha256:` `if_revision`, allowlisted non-UI-owned non-symlink `.yaml`/`.yml` path, valid YAML AST without new duplicate keys, unchanged dangerous keys (`resources`, `resource_mode`, `extra_module_url`, etc.) and guarded HA tags, and no denied services (including `hassio.*` and Jinja `{{`/`{%` templated service calls).
- **M7-I2 (`enforced`):** Atomic backup under `.ha_multi_bridge_backups` (mode `0600`, max 20 per file) is fsynced before `os.replace` mutates the target file.
- **M7-I3 (`documented`, `enforced`):** On config-check failure or asyncio coroutine cancellation during prep/check, rollback runs uninterruptibly to completion before `yaml_write_lock` is released. Crash-recovery bound: a hard process kill (`SIGKILL`) or host power loss after `os.replace` and before rollback leaves the patched file on disk, while the pre-edit fsynced backup remains preserved under `.ha_multi_bridge_backups` for manual restoration.
- **M7-I4 (`documented`, `enforced`):** Rollback never clobbers external modifications made during config check (aborts with `rollback_conflict`, preserving backup).
- **M7-I5 (`enforced`):** At most one `async_patch_yaml_file` transaction mutates `config_dir` at a time, even across `async_unload_entry`, `async_remove_entry`, and immediate entry re-addition (`_config_dir_lock_key` retains locked locks in `hass.data[DOMAIN]`).

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `PreLockCheck` | Entry unloaded or `!allow_file_edits` | Error (`not_loaded` / `file_edits_disabled`) | Checked before and after acquiring `yaml_write_lock` | Sends WS error; no I/O |
| `LockAcquired` | `_prepare_and_write_patch_sync` fails | Error (`YamlStoreError.code`) | Runs in executor inside `prep_future` | Target file untouched |
| `PrepInExecutor` | `CancelledError` while `prep_future` running | Awaits `prep_future` via `asyncio.shield`; rolls back if written; re-raises | Loop until `prep_future.done()` | Never releases `yaml_write_lock` mid-write |
| `OnDiskPatched` | `checker(hass)` returns `None` | `PostCheckVerify` | HA config check passed | Calls `_verify_post_check_revision_sync` |
| `OnDiskPatched` | `checker(hass)` returns error or raises | `RollingBack` (`_await_rollback_uninterruptibly`) | Error sanitized | Raises `config_check_failed`, `rollback_conflict`, or `rollback_failed` |
| `PostCheckVerify` | On-disk revision matches `prepared.new_revision` | `Committed` | `_verify_post_check_revision_sync` | Releases lock, returns `YamlPatchResult` |
| `PostCheckVerify` | On-disk file missing or revision differs | `ExternalModification` | `_verify_post_check_revision_sync` | Preserves external edit and backup, raises `external_modification` |
| Entry remove/re-add | `async_remove_entry` while patch holds lock | Lock retained in `hass.data[DOMAIN][_config_dir_lock_key(hass)]` | `not lock.locked()` required before popping | Re-added entry reuses the active lock |

---

### Machine 8: HTTP/MCP Lock-Split Dispatch and Session Lifecycle

**Symbols:** `hamulti.HttpExchange`, `hamulti.McpWorker`, `hamulti.validate_http_request_headers`, `hamulti.validate_raw_headers`, `hamulti.host_matches_allowlist`, `hamulti.authorize_request`, `hamulti.check_request_auth`, `hamulti.dispatch_mcp_unlocked`, `hamulti.ServerTicker`, `hamulti.SharedApp`.

**State Space:**
- Three isolated `mcp.http.Server` instances (`ro_server`, `rw_server`, `full_server`), each behind its own `Shared<Mutex<mcp.http.Server>>`, `era: .Dual`, `max_sessions: 64`, `session_ttl_ns = session_ttl_secs * 1e9`, `max_streams: 64`.
- Per-request phases in `dispatch_mcp_unlocked`: `HttpGuard` -> `Auth` -> `Phase1Locked` -> `Phase2Unlocked` -> `Phase3Locked`.

**Invariants:**
- **M8-I1 (`documented`, `enforced`):** Every `/mcp*` request passes `validate_http_request_headers`, exact `Host` allowlist (ignoring `X-Forwarded-*`), `Origin` rejection, and constant-time SHA-256 bearer auth before touching any `mcp.http.Server`.
- **M8-I2 (`enforced`, exhaustively checked (1,728 access-matrix + 17,280 risk/cap + 27 step-risk aggregation combinations) in `policy_verify.blood`):** All 1,728 combinations of `ServerMode`, `AuthProfile`, `SitePolicy` (`read_only`, `control`, `full_edit`), `ActionKind` (`Read`, `Control`, `ControlSensitive`, `Edit`), entity exclusion, service denylist, and `RiskTier` (`Routine`, `Sensitive`, `Unverified`), all 17,280 combinations of `sensitive_services`, risk-tier override precedence, cover/idempotent-domain batching, and sensitive 1-call/1-entity caps, plus all 27 step-risk aggregation triples verify `ReadOnly`, RO bearer, `/mcp/ro`, `/mcp/rw`, and routine-vs-sensitive isolation ceilings.
- **M8-I3 (`enforced`):** Sessions created under one `AuthProfile` cannot be used under another `AuthProfile`.
- **M8-I4 (`documented`, `enforced`):** `srv_slot` mutex is never held across Lua execution or HA network I/O (`Phase2Unlocked`). In `Phase3Locked`, `dispatch_mcp_unlocked` inspects `srv.reply_tool(sid, tool_res)`: `.Unknown` (session evicted by `evict_expired` or closed by `DELETE` mid-call) returns HTTP `404` JSON and `.Cancelled` calls `finish_stream(sid)` and returns HTTP `409` JSON instead of letting `finish_http_response` emit an empty `200 text/event-stream` body.

**Transition Table:**

| From State | Trigger | To State | Guard | Side Effects |
|---|---|---|---|---|
| `Incoming` | `/healthz` on reactor | `200 OK` JSON | `route_id == 1` | No worker offload, no auth, `Cache-Control: no-store` |
| `Incoming` | Worker queue full | `503 Service Unavailable` | `max_in_flight` reached | `Retry-After: 2` |
| `HttpGuard` | Framing error, duplicate singleton, CL+TE, missing Host | `400 Bad Request` | `validate_http_request_headers` | Rejects before auth |
| `HttpGuard` | Any `Origin` header or non-allowlisted `Host` | `403 Forbidden` | `ForbiddenOrigin` / `host_matches_allowlist` | Rejects before auth |
| `Auth` | Missing/invalid bearer (`401`) or valid RO bearer on `/mcp/rw` (`403`) | `401` / `403` | Constant-time SHA-256 `check_request_auth` | `WWW-Authenticate: Bearer` on `401`; `403` on route ceiling refusal |
| `Phase1Locked` | Fast MCP method or `events/*` | Finished `http.Response` | Non-tool event | Finishes response and releases `srv_slot` |
| `Phase1Locked` | `.CallTool { call }` | `Phase2Unlocked` | Moves `(response, call, stream_id)` out | Releases `srv_slot` |
| `Phase3Locked` | Re-acquire `srv_slot` | Finished `http.Response` | Inspects `srv.reply_tool`: `.Queued` -> `finish_http_response`; `.Unknown` -> HTTP `404` JSON; `.Cancelled` -> `finish_stream` + HTTP `409` JSON | Prevents empty `200 text/event-stream` on mid-flight eviction/DELETE/cancel |
| `ReactorTick` | `now_ns >= last_evict_ns + 1s` | Evicts expired sessions | `ServerTicker.on_tick` | Calls `evict_expired(now_ns)` on all 3 servers |

---

## 3. Remaining Coverage Gaps

- **Uninspected Lower-Impact Machines:** Machines 9 through 17 in Section 1 were inventoried and verified where they interact with Machines 1 through 8, but were not exhaustively modeled independently. All high-impact findings from Machines 1 through 8 (including partial batch failure classification and Machine 8 mid-flight session eviction/deletion) are fixed and covered by unit and container integration tests.
