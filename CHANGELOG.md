# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] - 2027-01-01

Initial public release of HA Multi MCP with Blood (`v0.0.30`) and the optional Home Assistant `2026.12+` companion custom component (`ha_multi_bridge`).

### Added

* **Compact Code Mode MCP server:** Four tools (`ha_sdk`, `ha_read`, `ha_control`, `ha_edit`) with dynamic per-site schemas, exposing 2 tools on `/mcp/ro` (`1.5 KB`), 2 tools on `/mcp/rw` (`1.7 KB`), and 4 tools on `/mcp` (`3.2 KB`).
* **Multi-site live WebSocket mirrors:** Connects to 1 to 16 Home Assistant instances via `/config/sites.json`, `HA_MULTI_SITES_CONFIG`, `HA_SITES_JSON`, or single-site `HA_URL`/`HA_TOKEN` environment variables, maintaining in-memory registries and live state mirrors with staged fuzzy search.
* **Dual-era MCP HTTP and SEP-3415 events:** Supports stateless `2026-07-28` and sessionful `2025-11-25` MCP HTTP clients, plus `events/list`, `events/poll`, and bounded snapshot-and-close `events/stream` backed by an O(1) ring buffer with restart-safe `boot_id:seq` cursors.
* **Defense-in-depth safety controls:** Fail-closed `HA_MULTI_MODE=ro|rw`, split `/mcp/ro` and `/mcp/rw` constant-time SHA-256 bearer routes, placeholder bearer token rejection, per-site policies (`read_only`, `control`, `full_edit`), domain/entity exclusions, service denylists (including `camera.snapshot` and `camera.record`), echoed redaction-marker guards on writes, `fsync` mutation journaling, `journal-status` and `journal-reconcile` operator subcommands, lossless JSON Pointer patching with `if_revision` and post-write postcondition verification, and atomic pre-edit backups.
* **Optional `ha_multi_bridge` companion component:** HACS-compatible Home Assistant `2026.12+` custom integration providing admin-only WebSocket commands for allowlisted `/config/*.yaml` reads, opt-in transactional raw YAML patching (`allow_file_edits=false` by default) with config validation and rollback, and bounded redacted Supervisor journal logs.
* **Hardened container packaging:** Zero-FFI `gcr.io/distroless/cc-debian13:nonroot` multi-arch (`linux/amd64`, `linux/arm64`) image (`32.6 MB` on `linux/amd64`), root `docker-compose.yml`, and SBOM/provenance attestations via GitHub Actions.
