#!/bin/sh
# Install pinned Blood v0.0.30 release with SHA-256 verification.
set -eu
version=0.0.30
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) host=linux-x86_64; digest=634709a5df3dcea0b6922ad6d48c426cfe92987f1457c4a13e678ab4915cf1ab ;;
  Linux-aarch64) host=linux-arm64; digest=db755c912a1de54152ba1cb7bebcc0cf7266356416df4f29e650df3bae96a387 ;;
  Darwin-arm64) host=macos-arm64; digest=302e8fa1c7cdf15822870f8c4577eb7fd1f4796f06beedba6f545f2ac55007ed ;;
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
