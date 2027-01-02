#!/bin/sh
# Slice 1 dual-era MCP HTTP wire-level protocol simulation matrix.
# Simulates Claude Code, Codex, Antigravity, Pi Agent, LiteLLM, and Executor HTTP/JSON-RPC
# envelopes (not real client binaries), plus duplicate-header rejection, Host/Origin checks,
# session expiry/DELETE, oversized body (413), unsupported methods (405), and /healthz latency under load.
set -eu
IMAGE=${1:-ha-multi-mcp:v0.2}
NAME="ha-multi-mcp-matrix-$$"
TMPDATA=$(mktemp -d)
chmod 0777 "$TMPDATA"
cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$TMPDATA"
}
trap cleanup EXIT

HOST_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
RO_TOK="ro-matrix-token-0123456789abcdef"
RW_TOK="rw-matrix-token-fedcba9876543210"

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
    -e HA_MULTI_SESSION_TTL_SECS=1 \
    -e HA_MULTI_RO_BEARER_TOKEN="$RO_TOK" \
    -e HA_MULTI_RW_BEARER_TOKEN="$RW_TOK" \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:${HOST_PORT},127.0.0.1:8765,localhost,localhost:${HOST_PORT},ha-multi-mcp,ha-multi-mcp:8765" \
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

python3 - "$RO_TOK" "$RW_TOK" "$HOST_PORT" <<'PY'
import concurrent.futures, json, socket, statistics, sys, time, urllib.error, urllib.request

ro_tok, rw_tok, PORT = sys.argv[1], sys.argv[2], int(sys.argv[3])
HOST = "127.0.0.1"
BASE = f"http://{HOST}:{PORT}"

def http_req(path, method="POST", body=None, headers=None):
    data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
    h = dict(headers or {})
    if data is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, (time.perf_counter() - t0) * 1000, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (time.perf_counter() - t0) * 1000, dict(e.headers), e.read().decode("utf-8", "replace")

def raw_http(raw_bytes):
    with socket.create_connection((HOST, PORT), timeout=5) as s:
        s.sendall(raw_bytes)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            b = s.recv(4096)
            if not b:
                break
            chunks.append(b)
    resp = b"".join(chunks).decode("utf-8", "replace")
    first = resp.split("\r\n", 1)[0]
    code = int(first.split(" ")[1])
    return code, resp

def parse_tool_json(rpc_body):
    obj = json.loads(rpc_body)
    text = obj["result"]["content"][0]["text"]
    return json.loads(text)

meta_modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}

print("=== 1. Claude Code harness (2025-11-25 session lifecycle + DELETE -> 404) ===")
st, _, hdrs, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.1"}}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream"},
)
sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
assert st == 200 and sid, (st, hdrs, body)
st, _, _, _ = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
assert st == 202, st
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
names = [t["name"] for t in json.loads(body)["result"]["tools"]]
catalog_bytes = len(body)
assert st == 200 and names == ["ha_sdk", "ha_read", "ha_control", "ha_control_sensitive", "ha_edit"] and catalog_bytes < 4096, (st, names, catalog_bytes)
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "guide:automation"}}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
env = parse_tool_json(body)
assert st == 200 and env["ok"] and "if_revision" in env["data"]["guide"], env
st, _, _, _ = http_req(
    "/mcp", "DELETE", None,
    {"Authorization": f"Bearer {rw_tok}", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
assert st in (200, 202, 204), st
st, _, _, _ = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-11-25"},
)
assert st == 404, f"expected 404 after DELETE, got {st}"
print(f"PASS Claude Code 2025-11-25 lifecycle + DELETE -> 404 (5-tool catalog {catalog_bytes} bytes)")

print("=== 2. Antigravity harness (2026-07-28 stateless discover + first-call tools/call + header mismatch) ===")
st, dt, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "sites"}, "_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "ha_sdk"},
)
env = parse_tool_json(body)
site_names = [s["name"] for s in env["data"]["sites"]]
assert st == 200 and env["ok"] and site_names == ["home", "cabin"], (st, env)
# Mismatched Mcp-Method -> -32020
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "sites"}, "_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list", "Mcp-Name": "ha_sdk"},
)
assert "-32020" in body or st == 400, (st, body)
# Mismatched MCP-Protocol-Version -> -32022 or 400
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {"_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25", "Mcp-Method": "tools/list"},
)
assert "-32022" in body or st == 400, (st, body)
print(f"PASS Antigravity 2026-07-28 stateless first-call ({dt:.2f} ms) + mismatch guards")

print("=== 3. Codex & Pi Agent harnesses (fuzzy ha_sdk + validation errors + direct mode) ===")
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "automation trace"}, "_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "ha_sdk"},
)
env = parse_tool_json(body)
assert st == 200 and env["ok"] and any(m["name"] == "ha.traces" for m in env["data"]["matches"]), env
# Bad ha_control site rejected cleanly inside structured ToolEnvelope
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "ha_control", "arguments": {"site": "mars", "operation_id": "op1", "code": "return 1"}, "_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "ha_control"},
)
env = parse_tool_json(body)
assert not env["ok"] and env["error"]["code"] == "UNKNOWN_SITE", env
# ReadOnly site ("cabin") refuses ha_edit cleanly with POLICY_DENIED
st, _, _, body = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "ha_edit", "arguments": {"site": "cabin", "operation_id": "op2", "code": "return 1"}, "_meta": meta_modern}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "ha_edit"},
)
env = parse_tool_json(body)
assert not env["ok"] and env["error"]["code"] == "POLICY_DENIED", env
print("PASS Codex/Pi fuzzy SDK search + structured error envelope + ReadOnly site policy guard")

print("=== 4. LiteLLM & Executor split routes + Docker Host DNS allowlist ===")
payload = b'{"jsonrpc":"2.0","id":30,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
code, raw = raw_http(
    b"POST /mcp/ro HTTP/1.1\r\n"
    b"Host: ha-multi-mcp:8765\r\n"
    b"X-Forwarded-Host: evil.example\r\n"
    b"Authorization: Bearer " + ro_tok.encode() + b"\r\n"
    b"Accept: application/json, text/event-stream\r\n"
    b"MCP-Protocol-Version: 2026-07-28\r\n"
    b"Mcp-Method: tools/list\r\n"
    b"Content-Type: application/json\r\n"
    + f"Content-Length: {len(payload)}\r\n\r\n".encode()
    + payload
)
assert code == 200 and '"ha_sdk"' in raw and '"ha_read"' in raw and '"name":"ha_edit"' not in raw, (code, raw)
# Disallowed Host rejected with 403 even if X-Forwarded-Host claims localhost
code, _ = raw_http(
    b"POST /mcp/ro HTTP/1.1\r\n"
    b"Host: evil.example\r\n"
    + f"X-Forwarded-Host: localhost:{PORT}\r\n".encode()
    + b"Authorization: Bearer " + ro_tok.encode() + b"\r\n"
    b"Content-Length: 2\r\n\r\n{}"
)
assert code == 403, f"expected 403 for disallowed Host, got {code}"
# Missing bearer token -> 401 with WWW-Authenticate: Bearer
st, _, hdrs, _ = http_req("/mcp/ro", "POST", {"jsonrpc": "2.0", "id": 30, "method": "tools/list", "params": {"_meta": meta_modern}}, {})
assert st == 401 and "bearer" in (hdrs.get("WWW-Authenticate") or hdrs.get("www-authenticate") or "").lower(), (st, hdrs)
# Invalid bearer token -> 401 with WWW-Authenticate: Bearer (on both /mcp/ro and /mcp/rw)
st, _, hdrs, _ = http_req("/mcp/ro", "POST", {"jsonrpc": "2.0", "id": 30, "method": "tools/list", "params": {"_meta": meta_modern}}, {"Authorization": "Bearer wrong-token-0123456789"})
assert st == 401 and "bearer" in (hdrs.get("WWW-Authenticate") or hdrs.get("www-authenticate") or "").lower(), (st, hdrs)
st, _, hdrs, _ = http_req("/mcp/rw", "POST", {"jsonrpc": "2.0", "id": 30, "method": "tools/list", "params": {"_meta": meta_modern}}, {"Authorization": "Bearer wrong-token-0123456789"})
assert st == 401 and "bearer" in (hdrs.get("WWW-Authenticate") or hdrs.get("www-authenticate") or "").lower(), (st, hdrs)
# Executor valid RO token refused on /mcp/rw -> 403 Forbidden
st, _, _, _ = http_req("/mcp/rw", "POST", {"jsonrpc": "2.0", "id": 31, "method": "tools/list", "params": {"_meta": meta_modern}}, {"Authorization": f"Bearer {ro_tok}"})
assert st == 403, st
print("PASS LiteLLM Docker DNS Host + HTTP 401/403 auth & Executor RO/RW isolation")

print("=== 5. Duplicate headers, untrusted Origin, oversized 413, 405, unknown/expired session 404 ===")
# Duplicate Authorization -> 400
code, _ = raw_http(
    b"POST /mcp/ro HTTP/1.1\r\n"
    b"Host: ha-multi-mcp:8765\r\n"
    b"Authorization: Bearer " + ro_tok.encode() + b"\r\n"
    b"Authorization: Bearer " + rw_tok.encode() + b"\r\n"
    b"Content-Length: 2\r\n\r\n{}"
)
assert code == 400, f"expected 400 on duplicate Authorization, got {code}"
# Duplicate Host -> 400
code, _ = raw_http(
    b"POST /mcp/ro HTTP/1.1\r\n"
    b"Host: ha-multi-mcp:8765\r\n"
    + f"Host: localhost:{PORT}\r\n".encode()
    + b"Authorization: Bearer " + ro_tok.encode() + b"\r\n"
    b"Content-Length: 2\r\n\r\n{}"
)
assert code == 400, f"expected 400 on duplicate Host, got {code}"
# Duplicate MCP-Protocol-Version -> 400
code, _ = raw_http(
    b"POST /mcp/ro HTTP/1.1\r\n"
    b"Host: ha-multi-mcp:8765\r\n"
    b"Authorization: Bearer " + ro_tok.encode() + b"\r\n"
    b"MCP-Protocol-Version: 2026-07-28\r\n"
    b"MCP-Protocol-Version: 2025-11-25\r\n"
    b"Content-Length: 2\r\n\r\n{}"
)
assert code == 400, f"expected 400 on duplicate MCP-Protocol-Version, got {code}"
# Untrusted Origin -> 403
st, _, _, _ = http_req(
    "/mcp/ro", "POST",
    {"jsonrpc": "2.0", "id": 40, "method": "tools/list", "params": {"_meta": meta_modern}},
    {"Authorization": f"Bearer {ro_tok}", "Origin": "https://attacker.invalid", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"},
)
assert st == 403, st
# Unsupported method PUT -> 405
st, _, _, _ = http_req("/mcp/ro", "PUT", {}, {"Authorization": f"Bearer {ro_tok}"})
assert st == 405, f"expected 405 for PUT, got {st}"
# Oversized body (> 1 MiB) -> 413
big_body = b"{" + b" " * (1_048_576 + 1024) + b"}"
st, _, _, _ = http_req(
    "/mcp/ro", "POST", big_body,
    {"Authorization": f"Bearer {ro_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"},
)
assert st == 413, f"expected 413 for >1 MiB body, got {st}"
# Unknown session -> 404
st, _, _, _ = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 41, "method": "tools/list", "params": {}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": "nonexistent-session-id", "MCP-Protocol-Version": "2025-11-25"},
)
assert st == 404, f"expected 404 for unknown session, got {st}"
# Real idle TTL expiry (HA_MULTI_SESSION_TTL_SECS=1, ticker 1s) -> stay idle 2.5s (polling would refresh idle TTL!) -> 404
st, _, hdrs, _ = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 42, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "ttl-test", "version": "1"}}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream"},
)
ttl_sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
assert st == 200 and ttl_sid
time.sleep(2.5)
st, _, _, _ = http_req(
    "/mcp", "POST",
    {"jsonrpc": "2.0", "id": 43, "method": "tools/list", "params": {}},
    {"Authorization": f"Bearer {rw_tok}", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": ttl_sid, "MCP-Protocol-Version": "2025-11-25"},
)
assert st == 404, f"expected 404 for expired session, got {st}"
print("PASS duplicate headers (400), Origin (403), PUT (405), >1MiB (413), unknown & expired session (404)")

print("=== 6. /healthz p95 latency < 15 ms under concurrent MCP traffic ===")
def mcp_burst(_):
    st, _, _, _ = http_req(
        "/mcp/ro", "POST",
        {"jsonrpc": "2.0", "id": 50, "method": "tools/call", "params": {"name": "ha_sdk", "arguments": {"query": "*"}, "_meta": meta_modern}},
        {"Authorization": f"Bearer {ro_tok}", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "ha_sdk"},
    )
    return st

health_times = []
with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
    futs = [ex.submit(mcp_burst, i) for i in range(40)]
    for _ in range(25):
        st, dt, _, _ = http_req("/healthz", "GET")
        assert st == 200
        health_times.append(dt)
    statuses = [f.result() for f in futs]
ok_count = statuses.count(200)
assert all(s in (200, 503) for s in statuses) and ok_count >= 36, (ok_count, statuses)
health_times.sort()
p50 = statistics.median(health_times)
p95 = health_times[int(len(health_times) * 0.95)]
print(f"PASS /healthz under 40 concurrent MCP calls ({ok_count}/40 HTTP 200): p50={p50:.2f} ms, p95={p95:.2f} ms")
assert p95 < 15.0, f"/healthz p95 too high: {p95:.2f} ms"
print("ALL SLICE 1 HARNESS MATRIX CHECKS PASSED")
PY
