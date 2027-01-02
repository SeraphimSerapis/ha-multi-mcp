# Contributing

Contributions, bug reports, and focused pull requests are welcome.

## Development prerequisites

* **Docker with Buildx** (required to compile and test the Blood `v0.0.30` server reproducibly without installing the pre-alpha Blood toolchain on your host).
* **Python 3.14 and `uv`** (for the optional `ha_multi_bridge` Home Assistant companion component and Python benchmark probes).

Blood is pinned by exact version and SHA-256 checksum in `workspace.blood` and `install-blood.sh`. `Dockerfile.build` pins both its Debian 13 builder and `gcr.io/distroless/cc-debian13:nonroot` runtime base images by `@sha256` digest. The `lockgen` and `lockfile` stages in `Dockerfile.build` exist to regenerate `package.lock` inside the pinned toolchain when updating Blood dependencies (`docker buildx build -f Dockerfile.build --target lockfile --output . .`).

## Building and testing the Blood server

Run the full local gate (version parity, POSIX shell syntax, Blood type-check/lint/unit/formal proofs, runtime build + all 3 container E2E suites, and companion bridge tests when `.venv` is installed):

```sh
./scripts/check_all.sh
```

Or run individual stages:

```sh
docker buildx build -f Dockerfile.build --target tests .
docker buildx build -f Dockerfile.build --target runtime --load -t ha-multi-mcp:v0.2 .
./tests/spike_smoke.sh ha-multi-mcp:v0.2
./tests/harness_matrix.sh ha-multi-mcp:v0.2
./tests/e2e_mock_ha.sh ha-multi-mcp:v0.2
```

## Releasing

1. Bump the version consistently across `package.blood`, `src/version.blood`, and `docker-compose.yml`, then run `./scripts/check_all.sh vX.Y.Z`.
2. Push to `main` and wait for `CI` and `Publish image` (which publishes `sha-<short>` and CalVer tags across `linux/amd64` and `linux/arm64`) to pass.
3. Publish GitHub Release `vX.Y.Z`. `Publish image` verifies version parity and promotes the already-verified `sha-<short>` multi-arch OCI index directly to `:vX.Y.Z`, `:X.Y.Z`, and `:latest` without rebuilding.

## Developing and testing `ha_multi_bridge`

Create a Python 3.14 virtual environment with `uv` and install Home Assistant plus dev dependencies:

```sh
uv venv .venv --python 3.14
uv pip install --python .venv/bin/python \
  "homeassistant==2026.12.4" "aiohasupervisor==0.12.0" \
  "pytest>=8.0" "pytest-asyncio>=1.0" "ruff>=0.9" "mypy>=1.14" "types-PyYAML"
```

Run lint, strict type checking, and the full pytest suite (including automated Blood-to-Python policy parity in `tests/ha_multi_bridge/test_policy_parity.py` and HACS/manifest checks in `tests/ha_multi_bridge/test_hacs_manifest.py`):

```sh
.venv/bin/ruff check .
.venv/bin/mypy --strict custom_components/ha_multi_bridge tests/ha_multi_bridge benchmarks/probe_ha_mcp.py benchmarks/probe_ha_multi.py
.venv/bin/pytest -q tests/ha_multi_bridge
```

## Code and repository conventions

* **Conventional Commits:** Prefix commit messages with `feat:`, `fix:`, `docs:`, `test:`, `chore:`, or `ci:`.
* **Zero lint warnings:** Never suppress or bypass `blood --frozen lint` warnings, `ruff` security rules, or `mypy --strict` checks.
* **Policy parity:** Whenever you modify denied services or dangerous keys in `src/policy.blood` or `custom_components/ha_multi_bridge/const.py`, keep both sides aligned and verify `tests/ha_multi_bridge/test_policy_parity.py` passes.
* **State machines:** Update [docs/state-machines.md](docs/state-machines.md) whenever you change a state space, guard, invariant, or transition in the mirror lifecycle, mutation journal, control/edit dispatch, event bus, HTTP session handling, or bridge YAML store.
* **Public hygiene:** Keep personal hostnames, private LAN IP addresses, local filesystem paths, and real credentials out of all source files, fixtures, tests, and documentation. Use RFC 5737 documentation IPs (`192.0.2.0/24`) in examples.
* **Security bugs:** Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md) rather than opening a public issue or PR.
