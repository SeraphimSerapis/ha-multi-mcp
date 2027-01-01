#!/bin/sh
# Ephemeral strictly read-only live benchmark runner for ha-multi-mcp against any HA instance.
# Usage:
#   ./benchmarks/run_live_ro.sh <image> <site_name> <ha_url> <token_env_var> <env_file_with_token> [reps]
# Never prints token values; mounts an ephemeral 0600 single-variable env file and cleans up on exit.
set -eu
IMAGE=${1:?image required}
SITE=${2:?site name required}
HA_URL=${3:?ha url required}
TOK_VAR=${4:?token env var name required}
SRC_ENV=${5:?source env file required}
REPS=${6:-5}

NAME="ha-multi-mcp-livebench-$$"
TMPDIR=$(mktemp -d)
chmod 0700 "$TMPDIR"

cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$TMPDIR"
}
trap cleanup EXIT

# Extract ONLY the requested token variable into a 0600 ephemeral env file (never printed),
# preflight it once against HA /api/ (blocking proxies and redirects, verifying HA JSON body)
# before starting the container so an invalid token cannot hammer HA into an IP ban, and
# generate sites.json safely via json.dump.
python3 - "$SRC_ENV" "$TOK_VAR" "$TMPDIR/tok.env" "$TMPDIR/sites.json" "$SITE" "$HA_URL" <<'PY'
import json, os, re, secrets, sys, urllib.error, urllib.parse, urllib.request

src, key, tok_dst, sites_dst, site, ha_url = sys.argv[1:7]

def parse_env_value(raw: str, var_name: str) -> str:
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return ""
    if raw[0] in ("'", '"'):
        quote = raw[0]
        chars = []
        i = 1
        closed = False
        while i < len(raw):
            ch = raw[i]
            if quote == '"' and ch == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                chars.append(nxt if nxt in ('"', "\\") else "\\" + nxt)
                i += 2
                continue
            if ch == quote:
                closed = True
                i += 1
                break
            chars.append(ch)
            i += 1
        if not closed:
            sys.exit(f"Variable {var_name} has an unclosed quote in {src}")
        rest = raw[i:].strip()
        if rest and not rest.startswith("#"):
            sys.exit(f"Variable {var_name} has trailing characters after closing quote in {src}")
        return "".join(chars).strip()
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()

line_re = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
raw_val = None
with open(src, "r", encoding="utf-8-sig") as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = line_re.match(s)
        if m and m.group(1) == key:
            raw_val = m.group(2)

if raw_val is None:
    sys.exit(f"Variable {key} not found in {src}")
val = parse_env_value(raw_val, key)
if not val:
    sys.exit(f"Variable {key} is empty in {src}")
if "\n" in val or "\r" in val:
    sys.exit(f"Variable {key} contains invalid newline characters")

parsed = urllib.parse.urlsplit(ha_url)
if (
    parsed.scheme not in ("http", "https")
    or not parsed.netloc
    or parsed.username is not None
    or parsed.password is not None
    or parsed.path not in ("", "/")
    or parsed.query
    or parsed.fragment
):
    sys.exit(f"Preflight failed: invalid HA URL {ha_url!r}")

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

api_url = ha_url.rstrip("/") + "/api/"
req = urllib.request.Request(api_url, headers={"Authorization": f"Bearer {val}"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
try:
    with opener.open(req, timeout=5) as resp:
        body = resp.read(4096)
        final_url = resp.geturl()
        status = resp.status
except urllib.error.HTTPError as exc:
    if exc.code == 401:
        sys.exit(
            f"Preflight failed: {key} rejected by {api_url} (HTTP 401); "
            "aborting before container start to avoid HA IP ban"
        )
    if exc.code == 403:
        sys.exit(
            f"Preflight failed: {api_url} returned HTTP 403 "
            "(client IP may already be banned in HA ip_bans.yaml); aborting"
        )
    if 300 <= exc.code < 400:
        sys.exit(
            f"Preflight failed: {api_url} attempted redirect (HTTP {exc.code}); "
            "refusing to forward bearer token"
        )
    sys.exit(f"Preflight failed: {api_url} returned HTTP {exc.code}")
except Exception as exc:
    sys.exit(f"Preflight failed: could not reach {api_url} ({type(exc).__name__}: {exc})")

if status != 200 or final_url != api_url:
    sys.exit(f"Preflight failed: unexpected response from {api_url} (HTTP {status})")
try:
    payload = json.loads(body.decode("utf-8"))
except Exception:
    sys.exit(f"Preflight failed: {api_url} did not return Home Assistant JSON")
if not isinstance(payload, dict) or payload.get("message") != "API running.":
    sys.exit(f"Preflight failed: {api_url} did not return Home Assistant API running status")

ro_tok = secrets.token_hex(16)
fd = os.open(tok_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as out:
    out.write(f"{key}={val}\n")
    out.write(f"HA_MULTI_RO_BEARER_TOKEN={ro_tok}\n")

sites_doc = {
    "version": 1,
    "default_site": site,
    "sites": [
        {
            "name": site,
            "url": ha_url,
            "token_env": key,
            "policy": "read_only",
            "exclude_domains": [],
            "exclude_entities": [],
        }
    ],
}
with open(sites_dst, "w", encoding="utf-8") as out:
    json.dump(sites_doc, out, indent=2)
    out.write("\n")
os.chmod(sites_dst, 0o644)
PY

docker run -d --name "$NAME" \
    --read-only \
    --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --memory=512m \
    -p 127.0.0.1:18767:8765 \
    --tmpfs /data:rw,noexec,nosuid,size=16m \
    -v "$TMPDIR/sites.json:/config/sites.json:ro" \
    --env-file "$TMPDIR/tok.env" \
    -e HA_MULTI_MODE=ro \
    -e HA_MULTI_PORT=8765 \
    -e HA_MULTI_DATA_DIR=/data \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:18767,127.0.0.1:8765,localhost,localhost:18767" \
    "$IMAGE" >/dev/null

ready=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if docker exec "$NAME" /ha-multi-mcp healthcheck >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 0.25
done
if [ "$ready" -ne 1 ]; then
    docker logs "$NAME" >&2
    echo "FAIL: container did not become healthy" >&2
    exit 1
fi

python3 "$(dirname "$0")/probe_ha_multi.py" \
    --base-url "http://127.0.0.1:18767" \
    --bearer-file "$TMPDIR/tok.env" \
    --bearer-env HA_MULTI_RO_BEARER_TOKEN \
    --site "$SITE" \
    --reps "$REPS" \
    --diag

echo "--- CONTAINER MEMORY (WITH FULL LIVE MIRROR) ---"
docker stats --no-stream --format "MEM: {{.MemUsage}} ({{.MemPerc}})" "$NAME"
