#!/bin/sh
# Single local pre-push / pre-release gate mirroring GitHub Actions CI.
set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

echo "=== 1/5 Version parity ==="
sh ./scripts/check_version_parity.sh "${1:-}"

echo "=== 2/5 Shell syntax ==="
for script in \
  install-blood.sh \
  scripts/check_version_parity.sh \
  scripts/check_all.sh \
  benchmarks/run_live_ro.sh \
  benchmarks/run_live_multi_ro.sh \
  tests/spike_smoke.sh \
  tests/harness_matrix.sh \
  tests/e2e_mock_ha.sh; do
  sh -n "$script"
done
echo "PASS: shell syntax clean"

echo "=== 3/5 Blood check, lint, unit & formal verification tests ==="
docker buildx build -f Dockerfile.build --target tests .

echo "=== 4/5 Runtime image + container E2E suites ==="
docker buildx build -f Dockerfile.build --target runtime --load -t ha-multi-mcp:local-check .
./tests/spike_smoke.sh ha-multi-mcp:local-check
./tests/harness_matrix.sh ha-multi-mcp:local-check
./tests/e2e_mock_ha.sh ha-multi-mcp:local-check

echo "=== 5/5 Companion bridge (ruff, mypy, pytest) ==="
if [ -x ".venv/bin/pytest" ] && [ -x ".venv/bin/ruff" ] && [ -x ".venv/bin/mypy" ]; then
  .venv/bin/ruff check .
  .venv/bin/mypy --strict \
    custom_components/ha_multi_bridge \
    tests/ha_multi_bridge \
    benchmarks/probe_ha_mcp.py \
    benchmarks/probe_ha_multi.py
  .venv/bin/pytest -q tests/ha_multi_bridge
else
  echo "SKIP: .venv not initialized (run uv venv && uv pip install to run companion bridge tests locally)" >&2
fi

echo "ALL CHECKS PASSED."
