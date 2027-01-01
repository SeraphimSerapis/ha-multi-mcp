#!/bin/sh
# Ephemeral strictly read-only multi-site live benchmark runner for ha-multi-mcp.
# Usage:
#   ./benchmarks/run_live_multi_ro.sh <image> <site1> <url1> <var1> <site2> <url2> <var2> <env_file> [reps]
# Never prints token values; runs strictly HA_MULTI_MODE=ro with read_only policies on all sites.
set -eu
IMAGE=${1:?image required}
SITE1=${2:?site1 required}
URL1=${3:?url1 required}
VAR1=${4:?var1 required}
SITE2=${5:?site2 required}
URL2=${6:?url2 required}
VAR2=${7:?var2 required}
SRC_ENV=${8:?env file required}
REPS=${9:-5}

NAME="ha-multi-mcp-multibench-$$"
TMPDIR=$(mktemp -d)
chmod 0700 "$TMPDIR"

cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$TMPDIR"
}
trap cleanup EXIT

# Extract ONLY the requested token variables into a 0600 ephemeral env file (never printed),
# preflight each site once against HA /api/ (blocking proxies and redirects, verifying HA JSON
# body) before starting the container so an invalid token cannot hammer HA into an IP ban, and
# generate sites.json safely via json.dump.
python3 - "$SRC_ENV" "$TMPDIR/tok.env" "$TMPDIR/sites.json" "$SITE1" "$URL1" "$VAR1" "$SITE2" "$URL2" "$VAR2" <<'PY'
import json, os, re, secrets, sys, urllib.error, urllib.parse, urllib.request

src, tok_dst, sites_dst, site1, url1, var1, site2, url2, var2 = sys.argv[1:10]
site_specs = [(site1, url1, var1), (site2, url2, var2)]
wanted = {var1, var2}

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
raw_found = {}
with open(src, "r", encoding="utf-8-sig") as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = line_re.match(s)
        if m and m.group(1) in wanted:
            raw_found[m.group(1)] = m.group(2)

missing = wanted - set(raw_found)
if missing:
    sys.exit(f"Missing variables in {src}: {sorted(missing)}")

values = {}
for k in (var1, var2):
    if k in values:
        continue
    val = parse_env_value(raw_found[k], k)
    if not val:
        sys.exit(f"Variable {k} is empty in {src}")
    if "\n" in val or "\r" in val:
        sys.exit(f"Variable {k} contains invalid newline characters")
    values[k] = val

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
for site_name, ha_url, key in site_specs:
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
        sys.exit(f"Preflight failed ({site_name}): invalid HA URL {ha_url!r}")
    api_url = ha_url.rstrip("/") + "/api/"
    req = urllib.request.Request(api_url, headers={"Authorization": f"Bearer {values[key]}"})
    try:
        with opener.open(req, timeout=5) as resp:
            body = resp.read(4096)
            final_url = resp.geturl()
            status = resp.status
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            sys.exit(
                f"Preflight failed ({site_name}): {key} rejected by {api_url} (HTTP 401); "
                "aborting before container start to avoid HA IP ban"
            )
        if exc.code == 403:
            sys.exit(
                f"Preflight failed ({site_name}): {api_url} returned HTTP 403 "
                "(client IP may already be banned in HA ip_bans.yaml); aborting"
            )
        if 300 <= exc.code < 400:
            sys.exit(
                f"Preflight failed ({site_name}): {api_url} attempted redirect (HTTP {exc.code}); "
                "refusing to forward bearer token"
            )
        sys.exit(f"Preflight failed ({site_name}): {api_url} returned HTTP {exc.code}")
    except Exception as exc:
        sys.exit(
            f"Preflight failed ({site_name}): could not reach {api_url} "
            f"({type(exc).__name__}: {exc})"
        )

    if status != 200 or final_url != api_url:
        sys.exit(f"Preflight failed ({site_name}): unexpected response from {api_url} (HTTP {status})")
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        sys.exit(f"Preflight failed ({site_name}): {api_url} did not return Home Assistant JSON")
    if not isinstance(payload, dict) or payload.get("message") != "API running.":
        sys.exit(
            f"Preflight failed ({site_name}): {api_url} did not return Home Assistant API running status"
        )

ro_tok = secrets.token_hex(16)
fd = os.open(tok_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as out:
    for k, v in values.items():
        out.write(f"{k}={v}\n")
    out.write(f"HA_MULTI_RO_BEARER_TOKEN={ro_tok}\n")

sites_doc = {
    "version": 1,
    "default_site": site1,
    "sites": [
        {
            "name": site_name,
            "url": ha_url,
            "token_env": key,
            "policy": "read_only",
            "exclude_domains": [],
            "exclude_entities": [],
        }
        for site_name, ha_url, key in site_specs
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
    -p 127.0.0.1:18768:8765 \
    --tmpfs /data:rw,noexec,nosuid,size=16m \
    -v "$TMPDIR/sites.json:/config/sites.json:ro" \
    --env-file "$TMPDIR/tok.env" \
    -e HA_MULTI_MODE=ro \
    -e HA_MULTI_PORT=8765 \
    -e HA_MULTI_DATA_DIR=/data \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:18768,127.0.0.1:8765,localhost,localhost:18768" \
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
    exit 1
fi

echo "=== SITE 1 ($SITE1) ==="
python3 "$(dirname "$0")/probe_ha_multi.py" \
    --base-url "http://127.0.0.1:18768" \
    --bearer-file "$TMPDIR/tok.env" \
    --bearer-env HA_MULTI_RO_BEARER_TOKEN \
    --site "$SITE1" \
    --reps "$REPS" \
    --diag

echo "=== SITE 2 ($SITE2) ==="
python3 "$(dirname "$0")/probe_ha_multi.py" \
    --base-url "http://127.0.0.1:18768" \
    --bearer-file "$TMPDIR/tok.env" \
    --bearer-env HA_MULTI_RO_BEARER_TOKEN \
    --site "$SITE2" \
    --reps "$REPS" \
    --diag

echo "=== COMBINED MULTI-SITE QUERIES (site='all') ==="
python3 - "$TMPDIR/tok.env" "$REPS" <<'PY'
import json, statistics, sys, time, urllib.error, urllib.request
tok_file, reps = sys.argv[1], int(sys.argv[2])
tok = None
with open(tok_file, "r", encoding="utf-8") as f:
    for line in f:
        if line.startswith("HA_MULTI_RO_BEARER_TOKEN="):
            tok = line.split("=", 1)[1].strip()
if not tok:
    sys.exit("HA_MULTI_RO_BEARER_TOKEN missing from tok.env")

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
def call(code):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ha_read", "arguments": {"site": "all", "code": code}, "_meta": META}}).encode()
    req = urllib.request.Request("http://127.0.0.1:18768/mcp/ro", data=body, headers={
        "Authorization": f"Bearer {tok}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/call", "Mcp-Name": "ha_read",
    }, method="POST")
    t0 = time.perf_counter()
    with opener.open(req, timeout=15) as r:
        raw = r.read().decode("utf-8", "replace")
        dt = (time.perf_counter() - t0) * 1000.0
    env = json.loads(json.loads(raw)["result"]["content"][0]["text"])
    assert env["ok"], env
    return dt, len(raw.encode("utf-8"))

for label, code in [
    ("all_overview", "return ha.overview{site='all'}"),
    ("all_find_light", "return ha.find{site='all', query='kitchen light', limit=10}"),
    ("all_broken", "return ha.broken{site='all', group_by='integration', limit=50}"),
]:
    ts = []
    sz = 0
    for _ in range(reps):
        dt, sz = call(code)
        ts.append(dt)
    print(json.dumps({label: {"cold_ms": round(ts[0], 2), "p50_ms": round(statistics.median(ts), 2), "max_ms": round(max(ts), 2), "resp_bytes": sz}}))
PY

echo "--- COMBINED MULTI-SITE CONTAINER MEMORY ---"
docker stats --no-stream --format "MEM: {{.MemUsage}} ({{.MemPerc}})" "$NAME"
