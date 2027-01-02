#!/bin/sh
# Verify version parity across package.blood, src/version.blood, docker-compose.yml,
# and (optionally) a vX.Y.Z release tag passed as $1 or $EXPECTED_TAG.
set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
EXPECTED_TAG="${1:-${EXPECTED_TAG:-}}"

pkg_ver=$(sed -n 's/^[[:space:]]*version:[[:space:]]*"\([^"]*\)".*/\1/p' "$ROOT/package.blood" | head -n 1)
src_ver=$(sed -n 's/^pub const SERVER_VERSION:[[:space:]]*str[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$ROOT/src/version.blood" | head -n 1)
compose_ver=$(sed -n 's|^[[:space:]]*image:[[:space:]]*ghcr\.io/seraphimserapis/ha-multi-mcp:v\([^[:space:]]*\).*|\1|p' "$ROOT/docker-compose.yml" | head -n 1)

if [ -z "$pkg_ver" ] || [ -z "$src_ver" ] || [ -z "$compose_ver" ]; then
  echo "FAIL: could not extract version from all files (package.blood='$pkg_ver', src/version.blood='$src_ver', docker-compose.yml='$compose_ver')" >&2
  exit 1
fi

case "$pkg_ver" in
  [0-9]*.[0-9]*.[0-9]*) ;;
  *)
    echo "FAIL: package.blood version '$pkg_ver' is not valid semver X.Y.Z" >&2
    exit 1
    ;;
esac

if [ "$pkg_ver" != "$src_ver" ]; then
  echo "FAIL: version mismatch: package.blood ($pkg_ver) != src/version.blood ($src_ver)" >&2
  exit 1
fi

if [ "$pkg_ver" != "$compose_ver" ]; then
  echo "FAIL: version mismatch: package.blood ($pkg_ver) != docker-compose.yml (v$compose_ver)" >&2
  exit 1
fi

if [ -n "$EXPECTED_TAG" ]; then
  case "$EXPECTED_TAG" in
    v[0-9]*.[0-9]*.[0-9]*)
      tag_ver="${EXPECTED_TAG#v}"
      ;;
    *)
      echo "FAIL: expected tag '$EXPECTED_TAG' must match vX.Y.Z" >&2
      exit 1
      ;;
  esac
  if [ "$pkg_ver" != "$tag_ver" ]; then
    echo "FAIL: version mismatch: release tag $EXPECTED_TAG ($tag_ver) != package.blood ($pkg_ver)" >&2
    exit 1
  fi
fi

echo "PASS: version parity verified ($pkg_ver${EXPECTED_TAG:+ == $EXPECTED_TAG})"
