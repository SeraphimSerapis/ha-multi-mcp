#!/bin/sh
# Install pinned Blood v0.0.28 release with SHA-256 verification.
set -eu
version=0.0.28
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) host=linux-x86_64; digest=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b ;;
  Linux-aarch64) host=linux-arm64; digest=657610f36a2c0b04148a651f2f1308f58ef304e11f2991a4b7e0ad2207db1bce ;;
  Darwin-arm64) host=macos-arm64; digest=67037f4b13d6e8eacfd9f320dac2a02f9f6fe393263bed06d02ba281db2d9ee1 ;;
  *) echo "No pinned Blood archive for $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac
dest=${1:?Pass a new installation directory}
archive=$(mktemp)
trap 'rm -f "$archive"' EXIT
curl -fLsS --retry 3 "https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-$host.tar.gz" -o "$archive"
if command -v sha256sum >/dev/null; then
  echo "$digest  $archive" | sha256sum -c -
else
  echo "$digest  $archive" | shasum -a 256 -c -
fi
mkdir -p "$dest"
tar -xzf "$archive" -C "$dest"
"$dest/blood" --version
