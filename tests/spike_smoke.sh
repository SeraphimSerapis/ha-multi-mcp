#!/bin/sh
# End-to-end hardened container smoke test for Slice 0.
set -eu
IMAGE=${1:-ha-multi-mcp:v0.2}
NAME="ha-multi-mcp-spike-$$"
TMPDATA=$(mktemp -d)
chmod 0777 "$TMPDATA"
cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$TMPDATA"
}
trap cleanup EXIT

echo "=== 1. Fail-closed startup when HA_MULTI_MODE is unset ==="
if docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v "$TMPDATA:/data" "$IMAGE" >/dev/null 2>&1; then
    echo "FAIL: container booted without HA_MULTI_MODE" >&2
    exit 1
fi
echo "PASS: fail-closed when HA_MULTI_MODE unset"

echo "=== 2. Trap exit-101 + journal outcome_unknown crash recovery ==="
set +e
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -e HA_MULTI_ALLOW_SPIKE_SUBCMDS=1 \
    -v "$TMPDATA:/data" "$IMAGE" spike-trap-test /data >/dev/null 2>&1
rc=$?
set -e
if [ "$rc" -ne 101 ]; then
    echo "FAIL: expected trap exit code 101, got $rc" >&2
    exit 1
fi
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -e HA_MULTI_ALLOW_SPIKE_SUBCMDS=1 \
    -v "$TMPDATA:/data" "$IMAGE" spike-check-journal /data
echo "PASS: trap exited 101 and restart recovered pending intent to outcome_unknown"

echo "=== 2b. Operator journal-status and journal-reconcile CLI subcommands ==="
JSTAT_BEFORE=$(docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v "$TMPDATA:/data" "$IMAGE" journal-status)
JRECON=$(docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v "$TMPDATA:/data" "$IMAGE" journal-reconcile home trap-op-1 failed)
JSTAT_AFTER=$(docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges:true \
    -v "$TMPDATA:/data" "$IMAGE" journal-status)
python3 - "$JSTAT_BEFORE" "$JRECON" "$JSTAT_AFTER" <<'PY'
import json, sys
b, r, a = json.loads(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
assert b["total_records"] == 2 and b["unresolved_count"] == 1 and b["unresolved"][0]["operation_id"] == "trap-op-1", b
assert r["reconciled"] == 1 and r["status"] == "failed", r
assert a["total_records"] == 2 and a["unresolved_count"] == 0, a
print("PASS: journal-status & journal-reconcile durably cleared unresolved intent")
PY

echo "=== 3. Start hardened container (read-only, cap-drop=ALL, 512M, nonroot) ==="
HOST_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
RO_TOK="ro-spike-token-0123456789abcdef"
RW_TOK="rw-spike-token-fedcba9876543210"
cat > "$TMPDATA/sites.json" <<'JSON'
{
  "version": 1,
  "default_site": "home",
  "sites": [
    {"name": "home", "url": "http://127.0.0.1:19991", "policy": "full_edit"},
    {"name": "cabin", "url": "http://127.0.0.1:19992", "policy": "read_only"}
  ]
}
JSON
docker run -d --name "$NAME" \
    --read-only \
    --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --memory=512m \
    -p "127.0.0.1:${HOST_PORT}:8765" \
    -v "$TMPDATA:/data" \
    -v "$TMPDATA/sites.json:/config/sites.json:ro" \
    -e HA_MULTI_MODE=rw \
    -e HA_MULTI_PORT=8765 \
    -e HA_MULTI_DATA_DIR=/data \
    -e HA_MULTI_RO_BEARER_TOKEN="$RO_TOK" \
    -e HA_MULTI_RW_BEARER_TOKEN="$RW_TOK" \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:${HOST_PORT},127.0.0.1:8765,localhost,localhost:${HOST_PORT},ha-multi-mcp,ha-multi-mcp:8765" \
    "$IMAGE" >/dev/null

# Wait for built-in healthcheck subcommand inside distroless container (no shell/curl).
ready=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if docker exec "$NAME" /ha-multi-mcp healthcheck >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 0.3
done
if [ "$ready" -ne 1 ]; then
    docker logs "$NAME" >&2
    echo "FAIL: built-in healthcheck failed" >&2
    exit 1
fi
echo "PASS: built-in healthcheck succeeded inside distroless/cc-debian13:nonroot"

echo "=== 4. Verify dual-era MCP (2026-07-28 + 2025-11-25), auth isolation, and RSS ==="
python3 - "$RO_TOK" "$RW_TOK" "$HOST_PORT" <<'PY'
import json, sys, time, urllib.request, urllib.error

ro_tok, rw_tok, host_port = sys.argv[1], sys.argv[2], int(sys.argv[3])
base = f"http://127.0.0.1:{host_port}"

def req(path, method="POST", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    if data is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(base + path, data=data, headers=h, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, (time.perf_counter() - t0) * 1000, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, (time.perf_counter() - t0) * 1000, dict(e.headers), e.read().decode()

# Healthz
st, dt, _, body = req("/healthz", "GET")
assert st == 200 and '"status":"ok"' in body and '"version":"0.2.0"' in body, (st, body)
print(f"PASS /healthz: HTTP {st} in {dt:.2f} ms")

# Unauthenticated -> 401 with WWW-Authenticate: Bearer
st, _, hdrs, _ = req("/mcp/ro", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
assert st == 401 and "bearer" in (hdrs.get("WWW-Authenticate") or hdrs.get("www-authenticate") or "").lower(), (st, hdrs)

# Invalid bearer token -> 401 with WWW-Authenticate: Bearer
st, _, hdrs, _ = req("/mcp/ro", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {"Authorization": "Bearer invalid-token-value"})
assert st == 401 and "bearer" in (hdrs.get("WWW-Authenticate") or hdrs.get("www-authenticate") or "").lower(), (st, hdrs)

# Valid RO token on /mcp/rw -> 403
st, _, _, _ = req("/mcp/rw", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {"Authorization": f"Bearer {ro_tok}"})
assert st == 403, f"expected 403, got {st}"

# Modern 2026-07-28 server/discover on /mcp/ro (with required headers)
meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
st, dt, _, body = req(
    "/mcp/ro",
    "POST",
    {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
    {
        "Authorization": f"Bearer {ro_tok}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "server/discover",
    },
)
assert st == 200 and "ha-multi-mcp" in body, (st, body)
print(f"PASS 2026-07-28 server/discover on /mcp/ro: HTTP {st} in {dt:.2f} ms")

# Modern 2026-07-28 tools/list on /mcp/ro -> only ha_sdk + ha_read
st, dt, _, body = req(
    "/mcp/ro",
    "POST",
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": meta}},
    {
        "Authorization": f"Bearer {ro_tok}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/list",
    },
)
names_ro = [t["name"] for t in json.loads(body)["result"]["tools"]]
assert st == 200 and names_ro == ["ha_sdk", "ha_read"], (st, names_ro)
print(f"PASS 2026-07-28 tools/list (/mcp/ro): {len(body)} bytes in {dt:.2f} ms")

# Direct call to hidden ha_edit on /mcp/ro MUST fail
st, _, _, body = req(
    "/mcp/ro",
    "POST",
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ha_edit", "arguments": {"site": "home", "operation_id": "x", "code": "return 1"}, "_meta": meta}},
    {
        "Authorization": f"Bearer {ro_tok}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/call",
        "Mcp-Name": "ha_edit",
    },
)
assert '"error"' in body or '"isError":true' in body, (st, body)
print("PASS /mcp/ro refuses direct call to hidden ha_edit")

# Modern 2026-07-28 mismatched Mcp-Name MUST fail with -32020
st, _, _, body = req(
    "/mcp/ro",
    "POST",
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "sites"}, "_meta": meta}},
    {
        "Authorization": f"Bearer {ro_tok}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/call",
        "Mcp-Name": "ha_read",
    },
)
assert "-32020" in body or st == 400, (st, body)
print("PASS 2026-07-28 mismatched Mcp-Name rejected")

# Modern 2026-07-28 first-call tools/call on /mcp (RW) without prior discover
st, dt, _, body = req(
    "/mcp",
    "POST",
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "sites"}, "_meta": meta}},
    {
        "Authorization": f"Bearer {rw_tok}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/call",
        "Mcp-Name": "ha_sdk",
    },
)
assert st == 200 and "home" in body and "cabin" in body, (st, body)
print(f"PASS 2026-07-28 stateless first-call tools/call on /mcp: HTTP {st} in {dt:.2f} ms")

# Legacy 2025-11-25 initialize -> notifications/initialized (202) -> tools/list on /mcp/rw
st, dt, hdrs, body = req(
    "/mcp/rw",
    "POST",
    {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1.0"}}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream"},
)
sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
assert st == 200 and sid, (st, hdrs, body)
st2, _, _, _ = req(
    "/mcp/rw",
    "POST",
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
assert st2 == 202, st2
st3, dt3, _, body3 = req(
    "/mcp/rw",
    "POST",
    {"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
names_rw = [t["name"] for t in json.loads(body3)["result"]["tools"]]
assert st3 == 200 and names_rw == ["ha_control", "ha_control_sensitive", "ha_edit"], (st3, names_rw)
print(f"PASS 2025-11-25 legacy handshake + /mcp/rw tools/list: {len(body3)} bytes in {dt3:.2f} ms")

# Origin header rejected -> 403
st4, _, _, _ = req(
    "/mcp/ro",
    "POST",
    {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {"_meta": meta}},
    {
        "Authorization": f"Bearer {ro_tok}",
        "Accept": "application/json, text/event-stream",
        "Origin": "https://evil.example",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/list",
    },
)
assert st4 == 403, f"expected 403 on Origin, got {st4}"
print("PASS untrusted Origin rejected with 403")
PY

echo "=== 5. Container memory usage ==="
docker stats --no-stream --format "MEM: {{.MemUsage}} ({{.MemPerc}})" "$NAME"
echo "ALL SLICE 0 SMOKE CHECKS PASSED"
