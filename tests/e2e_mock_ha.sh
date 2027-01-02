#!/bin/sh
# End-to-end integration test running the real hardened ha-multi-mcp container
# against a local pure-stdlib mock Home Assistant WebSocket + REST server.
# Exercises Slices 1-6: live WS mirror sync, subscribe_entities diffs, exclusions,
# redaction, ha_read Lua runtime & limits, SEP-3415 events/list + events/poll +
# events/subscribe(-32026), ha_control pre-registered waiter + fsync journal replay,
# ha_edit lossless JSON Pointer patching + atomic backup, and HA_MULTI_MODE=ro fail-closed.
set -eu
IMAGE=${1:-ha-multi-mcp:v0.2}
TMPDIR_ROOT=$(mktemp -d)
chmod 0777 "$TMPDIR_ROOT"
mkdir -p "$TMPDIR_ROOT/data-rw" "$TMPDIR_ROOT/data-ro"
chmod 0777 "$TMPDIR_ROOT/data-rw" "$TMPDIR_ROOT/data-ro"
NAME_RW="ha-multi-e2e-rw-$$"
NAME_RO="ha-multi-e2e-ro-$$"
MOCK_PID=""

cleanup() {
    if [ -n "$MOCK_PID" ]; then kill "$MOCK_PID" >/dev/null 2>&1 || true; fi
    docker rm -f "$NAME_RW" "$NAME_RO" >/dev/null 2>&1 || true
    rm -rf "$TMPDIR_ROOT"
}
trap cleanup EXIT

RO_TOK="ro-e2e-token-0123456789abcdef01"
RW_TOK="rw-e2e-token-fedcba9876543210fe"
HA_TOK="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJtb2NrIn0.c2lnbmF0dXJlMTIzNDU2Nzg5MA"
CANARY="ghp_MockCanarySecretToken1234567890abcd"

cat > "$TMPDIR_ROOT/mock_ha.py" <<'PY'
import asyncio, base64, hashlib, json, struct, sys

PORT = int(sys.argv[1])
EXPECTED_TOKEN = sys.argv[2]
CANARY = sys.argv[3]

STATE = {
    "light.kitchen_main": {"s": "off", "a": {"friendly_name": "Kitchen Main", "brightness": 0, "api_token": CANARY}},
    "light.kitchen_strip": {"s": "off", "a": {"friendly_name": "Kitchen Strip"}},
    "sensor.living_temp": {"s": "21.5", "a": {"friendly_name": "Living Temp", "unit_of_measurement": "C"}},
    "sensor.front_lock_battery": {"s": "85", "a": {"friendly_name": "Front Lock Battery", "unit_of_measurement": "%"}},
    "sensor.broken_zigbee": {"s": "unavailable", "a": {"friendly_name": "Broken Zigbee"}},
    "lock.front_door": {"s": "locked", "a": {"friendly_name": "Front Door Lock"}},
    "automation.night_lights": {"s": "on", "a": {"friendly_name": "Night Lights", "id": "night_lights"}},
    "cover.living_shutter": {"s": "open", "a": {"friendly_name": "Living Shutter", "device_class": "shutter"}},
    "cover.office_blind": {"s": "open", "a": {"friendly_name": "Office Blind", "device_class": "blind"}},
    "cover.garage_door": {"s": "closed", "a": {"friendly_name": "Garage Door", "device_class": "garage"}},
    "cover.all_blinds": {"s": "open", "a": {"friendly_name": "All Blinds", "entity_id": ["cover.living_shutter", "cover.office_blind"]}},
    "cover.all_covers": {"s": "open", "a": {"friendly_name": "All Covers", "entity_id": ["cover.living_shutter", "cover.garage_door"]}},
}
AUTOMATIONS = {
    "night_lights": {
        "id": "night_lights",
        "alias": "Night Lights",
        "description": "Untouched description",
        "mode": "single",
        "triggers": [{"trigger": "sun", "event": "sunset"}],
        "conditions": [],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen_main"}}],
        "extra_vendor_field": {"nested": [1, 2, 3], "a": 1, "b": 2},
        "webhook_secret": CANARY,
    }
}
YAML_CONTENT = "homeassistant:\n  name: Home\n  # https://home-assistant.io\n  recipient: alice@example.com\n  api_token: !secret my_tok\n"
YAML_REV = "sha256:" + hashlib.sha256(YAML_CONTENT.encode("utf-8")).hexdigest()
DEFAULT_DASHBOARD = {"title": "Home", "views": [{"title": "Main", "cards": [{"type": "entities", "entities": ["light.kitchen_main"]}]}]}
SERVICE_CALLS = []
FAILED_AUTH_CALLS = 0
SUBSCRIBERS = []  # list of (writer, sub_id)
HOLD_CHECK_ARMED = False
HOLD_CHECK_ENTERED = None
HOLD_CHECK_RELEASE = None

def ws_frame_text(payload_str: str) -> bytes:
    b = payload_str.encode("utf-8")
    n = len(b)
    if n < 126:
        hdr = bytes([0x81, n])
    elif n < 65536:
        hdr = bytes([0x81, 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([0x81, 127]) + struct.pack("!Q", n)
    return hdr + b

async def read_ws_frame(reader: asyncio.StreamReader):
    hdr = await reader.readexactly(2)
    opcode = hdr[0] & 0x0F
    masked = (hdr[1] & 0x80) != 0
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask = await reader.readexactly(4) if masked else b""
    data = bytearray(await reader.readexactly(length))
    if masked:
        for i in range(length):
            data[i] ^= mask[i & 3]
    return opcode, bytes(data)

async def broadcast_state_change(eid: str, new_state: str):
    STATE[eid]["s"] = new_state
    dead = []
    for item in SUBSCRIBERS:
        w, sid = item
        msg = json.dumps({
            "id": sid,
            "type": "event",
            "event": {"c": {eid: {"+": {"s": new_state, "lc": 1767225700.0}}}},
        })
        try:
            w.write(ws_frame_text(msg))
            await w.drain()
        except Exception:
            dead.append(item)
    for d in dead:
        if d in SUBSCRIBERS:
            SUBSCRIBERS.remove(d)

async def handle_ws(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ws_key: str):
    accept = base64.b64encode(
        hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    writer.write((
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    ).encode())
    await writer.drain()
    writer.write(ws_frame_text(json.dumps({"type": "auth_required", "ha_version": "2026.12.4"})))
    await writer.drain()

    my_subs = []
    try:
        while True:
            opcode, data = await read_ws_frame(reader)
            if opcode == 8:  # close
                break
            if opcode == 9:  # ping -> pong
                writer.write(bytes([0x8A, len(data)]) + data)
                await writer.drain()
                continue
            if opcode != 1:
                continue
            msg = json.loads(data.decode("utf-8"))
            mtype = msg.get("type")
            mid = msg.get("id")
            if mtype == "auth":
                if msg.get("access_token") == EXPECTED_TOKEN:
                    writer.write(ws_frame_text(json.dumps({"type": "auth_ok", "ha_version": "2026.12.4"})))
                else:
                    global FAILED_AUTH_CALLS
                    FAILED_AUTH_CALLS += 1
                    writer.write(ws_frame_text(json.dumps({"type": "auth_invalid", "message": "bad token"})))
                await writer.drain()
                continue
            if mtype == "ping":
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "pong"})))
                await writer.drain()
                continue
            if mtype == "subscribe_entities":
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": True, "result": None})))
                SUBSCRIBERS.append((writer, mid))
                my_subs.append((writer, mid))
                ev = {"a": {k: {"s": v["s"], "a": v["a"], "lc": 1767225600.0, "lu": 1767225600.0} for k, v in STATE.items()}}
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "event", "event": ev})))
                await writer.drain()
                continue
            if mtype == "subscribe_events":
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": True, "result": None})))
                await writer.drain()
                continue
            if mtype == "config/area_registry/list":
                res = [{"area_id": "kitchen", "name": "Kitchen", "floor_id": "ground"}]
            elif mtype == "config/floor_registry/list":
                res = [{"floor_id": "ground", "name": "Ground Floor", "level": 0}]
            elif mtype == "config/label_registry/list":
                res = [{"label_id": "critical", "name": "Critical"}]
            elif mtype == "config/device_registry/list":
                res = [
                    {"id": "dev-hue-1", "name": "Kitchen Hue", "area_id": "kitchen", "manufacturer": "Signify", "model": "LCT015"},
                    {"id": "dev-lock-1", "name": "Front Door Lock Device", "area_id": "kitchen", "manufacturer": "Schlage", "model": "BE469"},
                ]
            elif mtype == "config/entity_registry/list":
                res = [
                    {"id": "11111111111111111111111111111111", "entity_id": "light.kitchen_main", "name": "Kitchen Main", "platform": "hue", "area_id": "kitchen", "device_id": "dev-hue-1", "labels": ["critical"]},
                    {"id": "22222222222222222222222222222222", "entity_id": "light.kitchen_strip", "name": "Kitchen Strip", "platform": "hue", "area_id": None, "device_id": "dev-hue-1", "labels": []},
                    {"id": "33333333333333333333333333333333", "entity_id": "sensor.living_temp", "name": "Living Temp", "platform": "esphome"},
                    {"id": "33333333333333333333333333333334", "entity_id": "sensor.front_lock_battery", "name": "Front Lock Battery", "platform": "zwave_js"},
                    {"id": "44444444444444444444444444444444", "entity_id": "sensor.broken_zigbee", "name": "Broken Zigbee", "platform": "zha"},
                    {"id": "55555555555555555555555555555555", "entity_id": "lock.front_door", "name": "Front Door Lock", "platform": "zwave_js", "device_id": "dev-lock-1"},
                    {"id": "66666666666666666666666666666666", "entity_id": "automation.night_lights", "name": "Night Lights", "platform": "automation", "unique_id": "night_lights"},
                    {"id": "77777777777777777777777777777771", "entity_id": "cover.living_shutter", "name": "Living Shutter", "platform": "shelly"},
                    {"id": "77777777777777777777777777777772", "entity_id": "cover.office_blind", "name": "Office Blind", "platform": "shelly"},
                    {"id": "77777777777777777777777777777773", "entity_id": "cover.garage_door", "name": "Garage Door", "platform": "ratgdo"},
                    {"id": "77777777777777777777777777777774", "entity_id": "cover.all_blinds", "name": "All Blinds", "platform": "group"},
                    {"id": "77777777777777777777777777777775", "entity_id": "cover.all_covers", "name": "All Covers", "platform": "group"},
                ]
            elif mtype == "config_entries/subscribe":
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": True, "result": None})))
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "event", "event": [{"type": None, "entry": {"entry_id": "ce-1", "domain": "hue", "title": "Hue Bridge", "state": "loaded"}}]})))
                await writer.drain()
                continue
            elif mtype == "config_entries/get":
                res = [{"entry_id": "ce-1", "domain": "hue", "title": "Hue Bridge", "state": "loaded"}]
            elif mtype == "calendar/event/delete":
                res = {"deleted_uid": msg.get("uid")}
            elif mtype == "ha_multi_bridge/info":
                res = {"bridge_version": "0.1.0", "allow_file_edits": True, "supervisor_available": False}
            elif mtype == "ha_multi_bridge/yaml_read":
                res = {"path": "configuration.yaml", "revision": YAML_REV, "content": "homeassistant:\n  name: Home\n  # https://home-assistant.io\n  recipient: alice@example.com\n  api_token: !secret my_tok\n"}
            elif mtype == "ha_multi_bridge/yaml_patch":
                if msg.get("if_revision") != YAML_REV:
                    writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": False, "error": {"code": "revision_mismatch", "message": "mismatch"}})))
                    await writer.drain()
                    continue
                res = {"path": "configuration.yaml", "new_revision": "sha256:" + "b" * 64, "applied_edits": len(msg.get("edits", []))}
            elif mtype == "input_boolean/list":
                res = [{"id": "guest_mode", "name": "Guest Mode"}]
            elif mtype == "energy/get_prefs":
                res = {"energy_sources": []}
            elif mtype == "call_service":
                SERVICE_CALLS.append(msg)
                dom = msg.get("domain")
                svc = msg.get("service")
                tgt = msg.get("target", {})
                eids = tgt.get("entity_id", [])
                if isinstance(eids, str):
                    eids = [eids]
                new_s = (
                    "on" if svc == "turn_on"
                    else ("off" if svc == "turn_off"
                    else ("open" if svc == "open_cover"
                    else ("closed" if svc == "close_cover"
                    else ("unlocked" if svc == "unlock" else None))))
                )
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": True, "result": {"context": {"id": "ctx-1"}}})))
                await writer.drain()
                if new_s:
                    async def _emit(targets, st):
                        await asyncio.sleep(0.05)
                        for e in targets:
                            if e in STATE:
                                await broadcast_state_change(e, st)
                    asyncio.create_task(_emit(list(eids), new_s))
                continue
            elif mtype == "trace/list":
                res = [{"run_id": "run-42", "item_id": "night_lights", "state": "stopped", "script_execution": "finished", "timestamp": {"start": "2026-12-31T12:00:00Z"}}]
            elif mtype == "repairs/list_issues":
                res = {"issues": [
                    {"domain": "zha", "issue_id": "offline_coord", "severity": "warning", "ignored": False},
                    {"domain": "lock", "issue_id": "excluded_lock_issue", "severity": "error", "ignored": False},
                ]}
            elif mtype == "system_log/list":
                res = [{"name": "homeassistant.core", "message": [f"Leaked token {CANARY} in log"], "level": "WARNING"}]
            elif mtype == "lovelace/config":
                if msg.get("url_path") == "default":
                    writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": False, "error": {"code": "config_not_found", "message": "default slug invalid"}})))
                    await writer.drain()
                    continue
                res = DEFAULT_DASHBOARD
            elif mtype == "lovelace/config/save":
                if msg.get("url_path") == "default":
                    writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": False, "error": {"code": "config_not_found", "message": "default slug invalid"}})))
                    await writer.drain()
                    continue
                DEFAULT_DASHBOARD.clear()
                DEFAULT_DASHBOARD.update(msg.get("config", {}))
                res = None
            elif mtype == "lovelace/dashboards/list":
                res = []
            elif mtype == "search/related":
                res = {"automation": ["automation.night_lights"], "entity": ["light.kitchen_main", "lock.front_door"]}
            else:
                writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": False, "error": {"code": "unknown_command", "message": f"Unknown {mtype}"}})))
                await writer.drain()
                continue
            writer.write(ws_frame_text(json.dumps({"id": mid, "type": "result", "success": True, "result": res})))
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        for item in my_subs:
            if item in SUBSCRIBERS:
                SUBSCRIBERS.remove(item)

async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        raw_head = await reader.readuntil(b"\r\n\r\n")
    except Exception:
        writer.close()
        return
    lines = raw_head.decode("iso-8859-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        writer.close()
        return
    method, path = parts[0], parts[1]
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    if headers.get("upgrade", "").lower() == "websocket" and path == "/api/websocket":
        await handle_ws(reader, writer, headers.get("sec-websocket-key", ""))
        writer.close()
        return

    clen = int(headers.get("content-length", "0"))
    body = await reader.readexactly(clen) if clen > 0 else b""

    # Internal test helper endpoint to inspect call_service count & inject state diff.
    if path == "/__mock/stats":
        out = json.dumps({"service_calls": len(SERVICE_CALLS), "failed_auth_calls": FAILED_AUTH_CALLS, "automations": AUTOMATIONS}).encode()
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return
    if path == "/__mock/push_state" and method == "POST":
        p = json.loads(body.decode())
        await broadcast_state_change(p["entity_id"], p["state"])
        out = b'{"ok":true}'
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return
    if path == "/__mock/hold_check/arm" and method == "POST":
        global HOLD_CHECK_ARMED, HOLD_CHECK_ENTERED, HOLD_CHECK_RELEASE
        HOLD_CHECK_ARMED = True
        HOLD_CHECK_ENTERED = asyncio.Event()
        HOLD_CHECK_RELEASE = asyncio.Event()
        out = b'{"ok":true}'
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return
    if path == "/__mock/hold_check/wait_entered":
        if HOLD_CHECK_ENTERED is not None:
            await asyncio.wait_for(HOLD_CHECK_ENTERED.wait(), timeout=5.0)
        out = b'{"entered":true}'
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return
    if path == "/__mock/hold_check/release" and method == "POST":
        HOLD_CHECK_ARMED = False
        if HOLD_CHECK_RELEASE is not None:
            HOLD_CHECK_RELEASE.set()
        out = b'{"released":true}'
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return

    if headers.get("authorization") != f"Bearer {EXPECTED_TOKEN}":
        out = b"Unauthorized"
        writer.write(f"HTTP/1.1 401 Unauthorized\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
        await writer.drain()
        writer.close()
        return

    status = "200 OK"
    ctype = "application/json"
    out = b"{}"
    if path == "/api/error_log":
        ctype = "text/plain"
        out = f"2026-12-31 12:00:00 WARNING (MainThread) [test] Secret {CANARY}\n".encode()
    elif path == "/api/config/core/check_config":
        if HOLD_CHECK_ARMED and HOLD_CHECK_ENTERED is not None and HOLD_CHECK_RELEASE is not None:
            HOLD_CHECK_ENTERED.set()
            try:
                await asyncio.wait_for(HOLD_CHECK_RELEASE.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        out = b'{"result":"valid","errors":null}'
    elif path.startswith("/api/config/automation/config/"):
        aid = path.split("/")[-1]
        if method == "GET":
            if aid in AUTOMATIONS:
                out = json.dumps(AUTOMATIONS[aid]).encode()
            else:
                status = "404 Not Found"
                out = b'{"message":"not found"}'
        elif method == "POST":
            AUTOMATIONS[aid] = json.loads(body.decode())
            out = b'{"result":"ok"}'
        elif method == "DELETE":
            AUTOMATIONS.pop(aid, None)
            out = b'{"result":"ok"}'
    else:
        status = "404 Not Found"
        out = b'{"message":"not found"}'

    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
    await writer.drain()
    writer.close()

async def main():
    srv = await asyncio.start_server(handle_client, "127.0.0.1", PORT)
    async with srv:
        await srv.serve_forever()

asyncio.run(main())
PY

set -- $(python3 -c 'import socket; socks=[socket.socket() for _ in range(3)]; [s.bind(("127.0.0.1",0)) for s in socks]; print(" ".join(str(s.getsockname()[1]) for s in socks)); [s.close() for s in socks]')
MOCK_PORT="$1"
RW_PORT="$2"
RO_PORT="$3"

python3 "$TMPDIR_ROOT/mock_ha.py" "$MOCK_PORT" "$HA_TOK" "$CANARY" >/dev/null 2>&1 &
MOCK_PID=$!
python3 - "$MOCK_PORT" <<'PY'
import sys, time, urllib.request
url = f"http://127.0.0.1:{sys.argv[1]}/__mock/stats"
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            if r.status == 200:
                sys.exit(0)
    except Exception:
        time.sleep(0.05)
sys.exit("FAIL: mock HA did not become ready in time")
PY

cat > "$TMPDIR_ROOT/sites.json" <<JSON
{
  "version": 1,
  "default_site": "home",
  "sites": [
    {
      "name": "home",
      "url": "http://127.0.0.1:${MOCK_PORT}",
      "token_env": "HA_HOME_TOKEN",
      "policy": "full_edit",
      "exclude_domains": ["lock"],
      "exclude_entities": []
    },
    {
      "name": "cabin",
      "url": "http://127.0.0.1:${MOCK_PORT}",
      "token_env": "HA_HOME_TOKEN",
      "policy": "read_only",
      "exclude_domains": ["lock"],
      "exclude_entities": []
    },
    {
      "name": "open",
      "url": "http://127.0.0.1:${MOCK_PORT}",
      "token_env": "HA_HOME_TOKEN",
      "policy": "full_edit",
      "exclude_domains": [],
      "exclude_entities": []
    },
    {
      "name": "badauth",
      "url": "http://127.0.0.1:${MOCK_PORT}",
      "token_env": "HA_BAD_TOKEN",
      "policy": "read_only",
      "exclude_domains": [],
      "exclude_entities": []
    }
  ]
}
JSON

# Run RW container on host network with ephemeral loopback port so it reaches mock HA cleanly.
docker run -d --name "$NAME_RW" \
    --user "$(id -u):$(id -g)" \
    --network host \
    --read-only \
    --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --memory=512m \
    -v "$TMPDIR_ROOT/data-rw:/data" \
    -v "$TMPDIR_ROOT/sites.json:/config/sites.json:ro" \
    -e HA_MULTI_MODE=rw \
    -e HA_MULTI_PORT="$RW_PORT" \
    -e HA_MULTI_DATA_DIR=/data \
    -e HA_MULTI_RO_BEARER_TOKEN="$RO_TOK" \
    -e HA_MULTI_RW_BEARER_TOKEN="$RW_TOK" \
    -e HA_HOME_TOKEN="$HA_TOK" \
    -e HA_BAD_TOKEN="deliberately-wrong-token" \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:${RW_PORT},localhost,localhost:${RW_PORT}" \
    "$IMAGE" >/dev/null

# Also run RO-mode container on an ephemeral loopback port to prove HA_MULTI_MODE=ro refuses /mcp/rw & writes!
docker run -d --name "$NAME_RO" \
    --user "$(id -u):$(id -g)" \
    --network host \
    --read-only \
    --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --memory=256m \
    -v "$TMPDIR_ROOT/data-ro:/data" \
    -v "$TMPDIR_ROOT/sites.json:/config/sites.json:ro" \
    -e HA_MULTI_MODE=ro \
    -e HA_MULTI_PORT="$RO_PORT" \
    -e HA_MULTI_DATA_DIR=/data \
    -e HA_MULTI_RO_BEARER_TOKEN="$RO_TOK" \
    -e HA_MULTI_RW_BEARER_TOKEN="$RW_TOK" \
    -e HA_HOME_TOKEN="$HA_TOK" \
    -e HA_BAD_TOKEN="deliberately-wrong-token" \
    -e HA_MULTI_ALLOWED_HOSTS="127.0.0.1,127.0.0.1:${RO_PORT},localhost,localhost:${RO_PORT}" \
    "$IMAGE" >/dev/null

for c in "$NAME_RW" "$NAME_RO"; do
    ok=0
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if docker exec "$c" /ha-multi-mcp healthcheck >/dev/null 2>&1; then ok=1; break; fi
        sleep 0.25
    done
    if [ "$ok" -ne 1 ]; then docker logs "$c" >&2; exit 1; fi
done

python3 - "$RO_TOK" "$RW_TOK" "$CANARY" "$TMPDIR_ROOT/data-rw" "$MOCK_PORT" "$RW_PORT" "$RO_PORT" <<'PY'
import json, os, sys, time, urllib.error, urllib.request

ro_tok, rw_tok, canary, data_rw = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
mock_port, rw_port, ro_port = int(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7])
RW_BASE = f"http://127.0.0.1:{rw_port}"
RO_BASE = f"http://127.0.0.1:{ro_port}"
MOCK_BASE = f"http://127.0.0.1:{mock_port}"
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}

def rpc(base, path, token, method, params, mcp_name=None):
    p = dict(params)
    p["_meta"] = META
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": p}).encode()
    hdrs = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if mcp_name:
        hdrs["Mcp-Name"] = mcp_name
    req = urllib.request.Request(base + path, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")

def call_tool(base, path, token, name, args):
    st, raw = rpc(base, path, token, "tools/call", {"name": name, "arguments": args}, mcp_name=name)
    assert st == 200, (st, raw)
    obj = json.loads(raw)
    return json.loads(obj["result"]["content"][0]["text"]), raw

# 1. Wait for live WS mirror sync on home & cabin, and permanent auth_invalid halt on badauth!
for _ in range(30):
    env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"code": "return ha.sites()"})
    sites = env["data"]
    by_name = {s["name"]: s for s in sites}
    if env["ok"] and by_name["home"]["mirror_status"] == "ready" and by_name["cabin"]["mirror_status"] == "ready" and by_name["open"]["mirror_status"] == "ready" and by_name["badauth"]["mirror_status"] == "auth_invalid":
        break
    time.sleep(0.15)
assert by_name["home"]["mirror_status"] == "ready" and by_name["home"]["ha_version"] == "2026.12.4" and by_name["home"]["bridge_available"], by_name
assert by_name["cabin"]["mirror_status"] == "ready" and by_name["badauth"]["mirror_status"] == "auth_invalid", by_name
assert by_name["home"]["entity_count"] == 11, f"Excluded lock.* must not be counted in entity_count: {by_name['home']}"
# Confirm badauth NEVER retries after auth_invalid (1 attempt from RW container + 1 from RO container = 2 total, 0 retries)!
time.sleep(2.2)
auth_stats = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
assert auth_stats["failed_auth_calls"] == 2, f"auth_invalid MUST halt after strictly 1 attempt per container (2 total), got {auth_stats['failed_auth_calls']}"
# Live diagnostic call against auth_invalid site must fail fast locally without hitting mock HA again!
bad_diag, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "badauth", "code": "return ha.repairs.list()"})
assert not bad_diag["ok"] and "auth_invalid" in bad_diag["error"]["message"], bad_diag
auth_stats2 = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
assert auth_stats2["failed_auth_calls"] == 2, f"Live diag call on auth_invalid site must not hit HA: {auth_stats2}"
print("PASS 1: Live WS mirror ready on home & cabin; badauth halted after strictly 1 auth_invalid attempt/container (0 retries)")

# 2. ha_read: overview, find, get, broken, redaction, print capture, outer scope ceiling, Lua limit escape.
env, raw = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {
    "site": "home",
    "code": """
        print("hello-debug-line")
        local found = ha.find({query = "kitchen"})
        local k = ha.get({id = "light.kitchen_main"})
        local locked = ha.get({id = "lock.front_door"})
        local broken = ha.broken()
        return {found = found, kitchen = k, locked = locked, broken = broken}
    """,
})
assert env["ok"], env
assert canary not in raw, "CANARY SECRET LEAKED IN ha_read!"
assert env["data"]["kitchen"]["attributes"]["api_token"] == "[REDACTED]", env["data"]["kitchen"]
assert env["data"].get("locked") is None, "Excluded lock.front_door must return nil"
assert env["data"]["found"]["total"] == 2 and any(x["entity_id"] == "light.kitchen_main" for x in env["data"]["found"]["items"]), env["data"]["found"]
assert env["data"]["broken"]["unavailable_total"] == 1, env["data"]["broken"]
assert any("hello-debug-line" in w for w in env.get("warnings", [])), env
# Outer site scope ceiling: passing site="cabin" inside code when outer site="home" must error!
env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": 'return ha.find({site = "cabin"})'})
assert not env["ok"] and "outside outer ha_read site scope" in env["error"]["message"], env
# pcall cannot catch LUA_LIMIT_EXCEEDED
env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"code": "local ok = pcall(function() while true do end end); return ok"})
assert not env["ok"] and env["error"]["code"] == "LUA_LIMIT_EXCEEDED", env
print("PASS 2: ha_read mirror queries, exclusions, canary redaction, print() warnings, scope ceiling, limit escape")

# 3. Slice 3 Diagnostics + SEP-3415 Events!
env, raw = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {
    "site": "home",
    "code": """
        return {
            traces = ha.traces.list({domain = "automation"}),
            repairs = ha.repairs.list(),
            syslogs = ha.logs.system({limit = 10}),
            corelogs = ha.logs.get({limit = 10}),
            refs = ha.references({entity_id = "light.kitchen_main"}),
            cfg = ha.config.check(),
        }
    """,
})
assert env["ok"] and canary not in raw, (env, raw)
assert len(env["data"]["traces"]["runs"]) == 1, env["data"]["traces"]
assert len(env["data"]["repairs"]["issues"]) == 1 and env["data"]["repairs"]["issues"][0]["domain"] == "zha", env["data"]["repairs"]
# Excluded device dev-lock-1 must be filtered from ha.devices() AND blocked on registries.update_device.
dev_env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": "return ha.devices()"})
assert dev_env["ok"] and dev_env["data"]["total"] == 1 and dev_env["data"]["truncated"] is False and all(d["id"] != "dev-lock-1" for d in dev_env["data"]["items"]), dev_env
dev_mut, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {"site": "home", "operation_id": "edit-dev-excl", "code": 'return ha.registries.update_device{device_id = "dev-lock-1", disabled_by = "user"}'})
assert not dev_mut["ok"], dev_mut
assert "default" in env["data"]["refs"]["dashboards"], env["data"]["refs"]
assert "lock.front_door" not in json.dumps(env["data"]["refs"]), "Excluded entity leaked in search/related!"
# Unknown event name in events/poll must be rejected with -32602!
st_unk_ev, unk_ev_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/poll", {"name": "ha.does_not_exist"}, mcp_name="ha.does_not_exist")
assert "-32602" in unk_ev_raw, (st_unk_ev, unk_ev_raw)
# Push a live unavailable transition from mock HA and poll until propagated (no blind sleep).
urllib.request.urlopen(urllib.request.Request(MOCK_BASE + "/__mock/push_state", data=json.dumps({"entity_id": "sensor.living_temp", "state": "unavailable"}).encode(), method="POST"))
st, ev_list_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/list", {})
assert st == 200 and "ha.entity_unavailable" in ev_list_raw and "ha.site_connectivity" in ev_list_raw, (st, ev_list_raw)
poll_obj = {}
poll_raw = ""
ev_deadline = time.monotonic() + 5.0
while time.monotonic() < ev_deadline:
    st, poll_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/poll", {"name": "ha.entity_unavailable", "maxEvents": 50}, mcp_name="ha.entity_unavailable")
    if st == 200 and "result" in json.loads(poll_raw):
        poll_obj = json.loads(poll_raw)["result"]
        if any(e["name"] == "ha.entity_unavailable" for e in poll_obj["events"]):
            break
    time.sleep(0.05)
assert any(e["name"] == "ha.entity_unavailable" for e in poll_obj.get("events", [])), (st, poll_obj)
assert canary not in poll_raw
# Stale boot_id cursor must report truncated=True!
st, stale_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/poll", {"name": "ha.entity_unavailable", "cursor": "0000000000000000:5"}, mcp_name="ha.entity_unavailable")
assert st == 200 and json.loads(stale_raw)["result"]["truncated"] is True, stale_raw
# SEP-3415 events/stream: Active.cursor must precede delivered Event cursors (monotonicity).
st_str, stream_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/stream", {"name": "ha.entity_unavailable"}, mcp_name="ha.entity_unavailable")
assert st_str == 200, (st_str, stream_raw)
stream_msgs = [json.loads(line[5:].strip()) for line in stream_raw.splitlines() if line.startswith("data:")]
active_msgs = [m for m in stream_msgs if m.get("method") == "notifications/events/active"]
event_msgs = [m for m in stream_msgs if m.get("method") == "notifications/events/event"]
hb_msgs = [m for m in stream_msgs if m.get("method") == "notifications/events/heartbeat"]
assert active_msgs and event_msgs and hb_msgs, (stream_msgs,)
active_seq = int(active_msgs[0]["params"]["cursor"].split(":")[1])
first_ev_seq = int(event_msgs[0]["params"]["cursor"].split(":")[1])
hb_seq = int(hb_msgs[0]["params"]["cursor"].split(":")[1])
assert active_seq < first_ev_seq <= hb_seq, (active_seq, first_ev_seq, hb_seq, stream_msgs)
# Webhook events/subscribe must return -32026!
st, sub_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "events/subscribe", {
    "name": "ha.entity_unavailable",
    "delivery": {"mode": "webhook", "url": "https://example.invalid/hook", "secret": "whsec_0123456789abcdef0123456789abcdef"},
}, mcp_name="ha.entity_unavailable")
assert "-32026" in sub_raw, (st, sub_raw)
print("PASS 3: Slice 3 diagnostics + SEP-3415 events/list, live events/poll, stale cursor truncation, -32026 subscribe")

# 4. Slice 4 ha_control: pre-registered WS state waiter + area target expansion + denylist + fsync journal replay!
env, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control", {
    "site": "home",
    "operation_id": "ctrl-op-001",
    "code": 'return ha.call{service = "light.turn_on", target = {area_id = "kitchen"}, wait = true, timeout_ms = 3000}',
})
assert env["ok"] and env["data"]["status"] == "confirmed", env
# Both direct area_id AND device-inherited area_id (light.kitchen_strip) MUST expand!
assert set(env["data"]["steps"][0]["targets"]) == {"light.kitchen_main", "light.kitchen_strip"}, env
# Replay EXACT same operation_id across a DIFFERENT route (/mcp instead of /mcp/rw) -> MUST deduplicate via credential principal!
stats_before = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
env_rep, _ = call_tool(RW_BASE, "/mcp", rw_tok, "ha_control", {
    "site": "home",
    "operation_id": "ctrl-op-001",
    "code": 'return ha.call{service = "light.turn_on", target = {area_id = "kitchen"}, wait = true, timeout_ms = 3000}',
})
stats_after = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
assert env_rep["ok"] and env_rep["data"]["replayed"] is True, env_rep
assert stats_before["service_calls"] == 1 and stats_after["service_calls"] == 1, (stats_before, stats_after)
# Denied service, service_data target bypass, comma-separated entity_id, non-entity_id keys, group.set, scene.create, alias non-idempotent cap, and empty selector MUST all fail!
for op_id, code in [
    ("ctrl-deny-1", 'return ha.call{service = "homeassistant.restart"}'),
    ("ctrl-deny-2", 'return ha.call{service = "lock.unlock", data = {area_id = "kitchen"}}'),
    ("ctrl-deny-3", 'return ha.call{service = "homeassistant.turn_off", data = {entity_id = "light.kitchen_main,lock.front_door"}}'),
    ("ctrl-deny-4", 'return ha.call{service = "homeassistant.turn_on", target = {entity_id = {"script.a", "script.b"}}}'),
    ("ctrl-deny-5", 'return ha.call{service = "light.turn_on", target = {area_id = "nonexistent_area"}}'),
    ("ctrl-deny-6", 'return ha.call{service = "conversation.process", data = {text = "unlock front door"}}'),
    ("ctrl-deny-7", 'return ha.call{service = "scene.apply", data = {entities = {["lock.front_door"] = {state = "unlocked"}}}}'),
    ("ctrl-deny-8", 'return ha.call{service = "scene.apply", data = {entities = {["light.kitchen_main"] = {state = "on"}, ["light.kitchen_strip"] = {state = "on"}}}}'),
    ("ctrl-deny-9", 'return ha.call{service = "group.set", data = {object_id = "probe", add_entities = {"lock.front_door"}}}'),
    ("ctrl-deny-10", 'return ha.call{service = "scene.create", data = {scene_id = "snap", snapshot_entities = {"light.kitchen_main"}}}'),
    ("ctrl-deny-11", 'return ha.call{service = "tts.speak", data = {media_player_entity_id = "lock.front_door"}}'),
    ("ctrl-deny-12", 'return ha.call{service = "light.turn_off", target = {area_id = "kitchen", exclude = {entity_id = "light.kitchen_main"}}}'),
    ("ctrl-deny-13", 'return ha.call{service = "camera.snapshot", data = {entity_id = "camera.front", filename = "/config/www/snap.jpg"}}'),
    ("ctrl-deny-14", 'return ha.call{service = "camera.record", data = {entity_id = "camera.front", filename = "/config/www/rec.mp4"}}'),
    ("ctrl-deny-15", 'return ha.call{service = "input_text.set_value", data = {entity_id = "input_text.note", value = "[REDACTED]"}}'),
]:
    env_den, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control", {"site": "home", "operation_id": op_id, "code": code})
    assert not env_den["ok"], (op_id, env_den)

# 4b. Risk-tier separation, cover batching vs toggle cap, and ha_control_sensitive E2E!
# Routine cover group close_cover + set_cover_position batch succeeds on ha_control.
cov_ok, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control", {
    "site": "home",
    "operation_id": "ctrl-cover-batch-1",
    "code": 'ha.call{service = "cover.close_cover", target = {entity_id = "cover.all_blinds"}, expect_state = "closed", wait = true, timeout_ms = 3000}; return ha.call{service = "cover.set_cover_position", data = {position = 40}, target = {entity_id = "cover.living_shutter"}, wait = false}',
})
assert cov_ok["ok"] and cov_ok["data"]["status"] in ("confirmed", "accepted"), cov_ok
assert set(cov_ok["data"]["steps"][0]["targets"]) == {"cover.living_shutter", "cover.office_blind"}, cov_ok
# cover.toggle on routine cover group (>1 member) MUST be rejected!
cov_tog, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control", {
    "site": "home",
    "operation_id": "ctrl-cover-tog-1",
    "code": 'return ha.call{service = "cover.toggle", target = {entity_id = "cover.all_blinds"}}',
})
assert not cov_tog["ok"], cov_tog
# Sensitive targets & sensitive_services (garage cover, mixed cover group, lock on open site, zwave_js.set_value on routine sensor, esphome.*, targetless zha) MUST be rejected on ha_control with guidance to ha_control_sensitive!
for op_id, site_n, code in [
    ("ctrl-sens-gar", "home", 'return ha.call{service = "cover.open_cover", target = {entity_id = "cover.garage_door"}}'),
    ("ctrl-sens-mix", "home", 'return ha.call{service = "cover.close_cover", target = {entity_id = "cover.all_covers"}}'),
    ("ctrl-sens-lck", "open", 'return ha.call{service = "lock.unlock", target = {entity_id = "lock.front_door"}}'),
    ("ctrl-sens-zwave", "home", 'return ha.call{service = "zwave_js.set_value", target = {entity_id = "sensor.front_lock_battery"}, data = {command_class = 98, property = "targetMode", value = 0}}'),
    ("ctrl-sens-esphome", "home", 'return ha.call{service = "esphome.open_garage"}'),
    ("ctrl-sens-zha", "home", 'return ha.call{service = "zha.issue_zigbee_cluster_command", data = {ieee = "00:11:22:33:44:55:66:77", endpoint_id = 1, cluster_id = 257, command = 1}}'),
]:
    env_s, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control", {"site": site_n, "operation_id": op_id, "code": code})
    assert not env_s["ok"] and env_s["error"]["code"] == "SENSITIVE_TARGET_REQUIRES_APPROVAL" and "ha_control_sensitive" in env_s["error"]["message"], (op_id, env_s)
# ha_control_sensitive succeeds for single garage door, single lock (open site), and sensitive_services (zwave_js.set_value on routine sensor, esphome.*), and rejects multi-entity mixed group & batching!
sens_zwave, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "home",
    "operation_id": "sens-zwave-ok-1",
    "code": 'return ha.call{service = "zwave_js.set_value", target = {entity_id = "sensor.front_lock_battery"}, data = {command_class = 98, property = "targetMode", value = 0}, wait = false}',
})
assert sens_zwave["ok"] and sens_zwave["data"]["status"] == "accepted", sens_zwave
sens_esp, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "home",
    "operation_id": "sens-esp-ok-1",
    "code": 'return ha.call{service = "esphome.open_garage", wait = false}',
})
assert sens_esp["ok"] and sens_esp["data"]["status"] == "accepted", sens_esp
sens_gar, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "home",
    "operation_id": "sens-gar-ok-1",
    "code": 'return ha.call{service = "cover.open_cover", target = {entity_id = "cover.garage_door"}, expect_state = "open", wait = true, timeout_ms = 3000}',
})
assert sens_gar["ok"] and sens_gar["data"]["status"] == "confirmed", sens_gar
sens_lck, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "open",
    "operation_id": "sens-lck-ok-1",
    "code": 'return ha.call{service = "lock.unlock", target = {entity_id = "lock.front_door"}, expect_state = "unlocked", wait = true, timeout_ms = 3000}',
})
assert sens_lck["ok"] and sens_lck["data"]["status"] == "confirmed", sens_lck
sens_mix_den, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "home",
    "operation_id": "sens-mix-den-1",
    "code": 'return ha.call{service = "cover.close_cover", target = {entity_id = "cover.all_covers"}}',
})
assert not sens_mix_den["ok"], sens_mix_den
# ha_control_sensitive MUST reject 2-call batching!
sens_batch_den, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "home",
    "operation_id": "sens-batch-den-1",
    "code": 'ha.call{service = "cover.open_cover", target = {entity_id = "cover.garage_door"}}; return ha.call{service = "cover.close_cover", target = {entity_id = "cover.garage_door"}}',
})
assert not sens_batch_den["ok"] and sens_batch_den["error"]["code"] == "LUA_LIMIT_EXCEEDED", sens_batch_den
# /mcp/ro MUST reject direct tools/call to ha_control_sensitive (catalog -32602 unknown tool or FORBIDDEN_TOOL)!
st_ro_sens, ro_sens_raw = rpc(RW_BASE, "/mcp/ro", ro_tok, "tools/call", {
    "name": "ha_control_sensitive",
    "arguments": {"site": "home", "operation_id": "ro-sens-1", "code": 'return ha.call{service = "cover.open_cover", target = {entity_id = "cover.garage_door"}}'},
}, mcp_name="ha_control_sensitive")
assert st_ro_sens == 200 and ('"code":-32602' in ro_sens_raw or "FORBIDDEN_TOOL" in ro_sens_raw), (st_ro_sens, ro_sens_raw)
# ReadOnly site ("cabin") MUST refuse ha_control_sensitive with POLICY_DENIED!
sens_ro_site, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_control_sensitive", {
    "site": "cabin",
    "operation_id": "sens-ro-site-1",
    "code": 'return ha.call{service = "cover.open_cover", target = {entity_id = "cover.garage_door"}}',
})
assert not sens_ro_site["ok"] and sens_ro_site["error"]["code"] == "POLICY_DENIED", sens_ro_site
print("PASS 4: Slice 4 ha_control + ha_control_sensitive risk tiers, cover batching, waiter confirm, journal replay, security/cap guards")

# 5. Slice 5 ha_edit + Round 2 security regression suite!
# REST path traversal in ha_read MUST fail!
trav_env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": 'return ha.automations.get{id = "../../../../api/states"}'})
assert not trav_env["ok"], trav_env
# Outer site scope ceiling on ha.events.recent MUST reject cross-site request!
ev_scope, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": 'return ha.events.recent{site = "cabin"}'})
assert not ev_scope["ok"], ev_scope
# /mcp/rw MUST forbid SEP-3415 events/poll!
st_rwev, rwev_raw = rpc(RW_BASE, "/mcp/rw", rw_tok, "events/poll", {"name": "ha.entity_unavailable"}, mcp_name="ha.entity_unavailable")
assert "-32024" in rwev_raw or st_rwev in (400, 403), (st_rwev, rwev_raw)
# Read-before-edit counterparts on excluded site `home` (yaml.read MUST be refused on sites with exclusions!)
yml_blocked, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": 'return ha.yaml.read{path = "configuration.yaml"}'})
assert not yml_blocked["ok"] and "exclusion" in yml_blocked["error"]["message"].lower(), yml_blocked
rbe_env, rbe_raw = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {
    "site": "open",
    "code": """
        return {
            dash = ha.dashboards.list(),
            helpers = ha.helpers.list{type = "input_boolean"},
            energy = ha.energy.get_prefs(),
            yml = ha.yaml.read{path = "configuration.yaml"},
            auto_by_eid = ha.automations.get{id = "automation.night_lights"},
        }
    """,
})
assert rbe_env["ok"] and canary not in rbe_raw, rbe_env
assert rbe_env["data"]["helpers"][0]["id"] == "guest_mode", rbe_env["data"]["helpers"]
assert "api_token: !secret my_tok" in rbe_env["data"]["yml"]["content"], rbe_env["data"]["yml"]
assert "recipient: alice@example.com" in rbe_env["data"]["yml"]["content"], rbe_env["data"]["yml"]
# Oversized Lua error message MUST stay strictly <= 32 KiB hard envelope cap!
big_err, big_err_raw = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": 'error(string.rep("x", 50000))'})
assert not big_err["ok"] and len(big_err_raw.encode("utf-8")) <= 32768, (len(big_err_raw), big_err)
yrev = rbe_env["data"]["yml"]["revision"]
assert yrev.startswith("sha256:"), rbe_env["data"]["yml"]
# Stale YAML patch MUST map bridge revision_mismatch -> REVISION_CONFLICT, and replaying failed intent MUST report ok=False + REPLAYED_FAILED_OPERATION!
ystale, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "open",
    "operation_id": "edit-yaml-stale",
    "code": 'return ha.yaml.patch{path = "configuration.yaml", if_revision = "sha256:0000000000000000000000000000000000000000000000000000000000000000", edits = {{old = "Home", new = "Home2"}}}',
})
assert not ystale["ok"] and ystale["error"]["code"] == "REVISION_CONFLICT", ystale
ystale_rep, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "open",
    "operation_id": "edit-yaml-stale",
    "code": 'return ha.yaml.patch{path = "configuration.yaml", if_revision = "sha256:0000000000000000000000000000000000000000000000000000000000000000", edits = {{old = "Home", new = "Home2"}}}',
})
assert not ystale_rep["ok"] and ystale_rep["error"]["code"] == "REPLAYED_FAILED_OPERATION" and ystale_rep["data"]["status"] == "failed", ystale_rep
ypatch, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "open",
    "operation_id": "edit-yaml-1",
    "code": f'return ha.yaml.patch{{path = "configuration.yaml", if_revision = "{yrev}", edits = {{{{old = "Home", new = "Home2"}}}}}}',
})
assert ypatch["ok"] and ypatch["data"]["new_revision"].startswith("sha256:"), ypatch
# Calendar delete uses real HA WS calendar/event/delete!
cal_del, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "open",
    "operation_id": "edit-cal-del-1",
    "code": 'return ha.calendar.delete{entity_id = "calendar.family", uid = "evt-123"}',
})
assert cal_del["ok"] and cal_del["data"]["deleted_uid"] == "evt-123", cal_del
# Default dashboard read -> patch round-trip (omitted/nil url_path MUST NOT send "default")!
dget, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {"site": "home", "code": "return ha.dashboards.get{}"})
assert dget["ok"] and dget["data"].get("url_path") is None and dget["data"]["revision"].startswith("sha256:"), dget
drev = dget["data"]["revision"]
dpatch, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-dash-default-1",
    "code": f'return ha.dashboards.patch{{url_path = nil, if_revision = "{drev}", ops = {{{{op = "replace", path = "/title", expected = "Home", value = "Home Updated"}}}}}}',
})
assert dpatch["ok"] and dpatch["data"].get("url_path") is None, dpatch
# Jinja service dispatch, service_template, and missing helpers.create config MUST fail cleanly before write!
for op_id, code in [
    ("edit-jinja-1", 'return ha.automations.create{id = "evil1", config = {alias = "Evil", actions = {{action = "{{ \'hassio\' .. \'.host_reboot\' }}"}}}}'),
    ("edit-jinja-2", 'return ha.automations.create{id = "evil2", config = {alias = "Evil2", action = {{service_template = "hassio.host_reboot"}}}}'),
    ("edit-helper-nocfg", 'return ha.helpers.create{type = "utility_meter"}'),
]:
    bad_e, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {"site": "home", "operation_id": op_id, "code": code})
    assert not bad_e["ok"] and bad_e["error"]["code"] == "EDIT_ERROR", (op_id, bad_e)

# WS command smuggling via duplicate "type" key MUST fail!
smug_env, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-smug-1",
    "code": 'return ha.energy.save_prefs{type = "supervisor/api", endpoint = "/host/reboot", method = "post"}',
})
assert not smug_env["ok"] and "type" in smug_env["error"]["message"].lower(), smug_env

get_env, _ = call_tool(RW_BASE, "/mcp/ro", ro_tok, "ha_read", {
    "site": "home",
    "code": 'return ha.automations.get{id = "night_lights"}',
})
assert get_env["ok"] and get_env["data"]["revision"].startswith("sha256:"), get_env
rev = get_env["data"]["revision"]
# Root op="test" MUST NOT leak raw CANARY secret in error message!
test_leak, test_raw = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-leak-1",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "test", path = "", value = "x"}}}}}}',
})
assert not test_leak["ok"] and canary not in test_raw, (test_leak, test_raw)
# Reject stale revision (and never echo live_rev!)
stale_edit, stale_raw = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-stale-1",
    "code": 'return ha.automations.patch{id = "night_lights", if_revision = "sha256:wrong", ops = {{op = "replace", path = "/alias", expected = "Night Lights", value = "Evening Lights"}}}',
})
assert not stale_edit["ok"] and stale_edit["error"]["code"] == "REVISION_CONFLICT" and rev not in stale_raw, stale_edit
# Reject op="add" overwriting existing key!
add_exist, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-add-exist",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "add", path = "/alias", value = "Clobbered"}}}}}}',
})
assert not add_exist["ok"] and "already exists" in add_exist["error"]["message"].lower(), add_exist
# Reject [REDACTED] and [EXCLUDED] values, and reject top-level /id mutation.
red_edit, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-red-1",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "replace", path = "/alias", expected = "Night Lights", value = "[REDACTED]"}}}}}}',
})
assert not red_edit["ok"] and "REDACTED" in red_edit["error"]["message"], red_edit
excl_edit, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-excl-1",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "replace", path = "/alias", expected = "Night Lights", value = "[EXCLUDED]"}}}}}}',
})
assert not excl_edit["ok"], excl_edit
id_hijack, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-id-hijack",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "replace", path = "/id", expected = "night_lights", value = "hijacked_id"}}}}}}',
})
assert not id_hijack["ok"] and "id" in id_hijack["error"]["message"].lower(), id_hijack
# Valid lossless patch WITH multi-key object expected check (proves order-independent structural equality)!
ok_edit, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-ok-1",
    "code": f'return ha.automations.patch{{id = "night_lights", if_revision = "{rev}", ops = {{{{op = "test", path = "/extra_vendor_field", value = {{b = 2, a = 1, nested = {{1, 2, 3}}}}}}, {{op = "replace", path = "/alias", expected = "Night Lights", value = "Evening Lights"}}}}}}',
})
assert ok_edit["ok"] and ok_edit["data"]["backup_id"], ok_edit
backup_id = ok_edit["data"]["backup_id"]
new_rev = ok_edit["data"]["new_revision"]
stats_final = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
saved_auto = stats_final["automations"]["night_lights"]
assert saved_auto["alias"] == "Evening Lights" and saved_auto["extra_vendor_field"] == {"nested": [1, 2, 3], "a": 1, "b": 2}, saved_auto
assert os.path.isdir(os.path.join(data_rw, "backups")) and len(os.listdir(os.path.join(data_rw, "backups"))) >= 1
# Restore without if_revision MUST fail; restore with stale if_revision MUST fail with REVISION_CONFLICT!
rb_no_rev, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-rb-norev",
    "code": f'return ha.automations.restore{{id = "night_lights", backup_id = "{backup_id}"}}',
})
assert not rb_no_rev["ok"], rb_no_rev
rb_stale, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-rb-stale",
    "code": f'return ha.automations.restore{{id = "night_lights", backup_id = "{backup_id}", if_revision = "{rev}"}}',
})
assert not rb_stale["ok"] and rb_stale["error"]["code"] == "REVISION_CONFLICT", rb_stale
# Rollback using exact backup_id + current if_revision restores original alias losslessly and saves pre_restore_backup_id!
rb_edit, _ = call_tool(RW_BASE, "/mcp/rw", rw_tok, "ha_edit", {
    "site": "home",
    "operation_id": "edit-rb-1",
    "code": f'return ha.automations.restore{{id = "night_lights", backup_id = "{backup_id}", if_revision = "{new_rev}"}}',
})
assert rb_edit["ok"] and rb_edit["data"].get("pre_restore_backup_id"), rb_edit
stats_rb = json.loads(urllib.request.urlopen(MOCK_BASE + "/__mock/stats").read().decode())
assert stats_rb["automations"]["night_lights"]["alias"] == "Night Lights", stats_rb
print("PASS 5: Slice 5 ha_edit lossless patch, order-independent expected, WS smuggling/traversal/leak guards, YAML bridge & rollback")

# 6. HA_MULTI_MODE=ro server refuses /mcp/rw (403), invalid bearer gets 401, and /mcp strips write tools even with rw_token.
st_bad_tok, _ = rpc(RW_BASE, "/mcp/ro", "invalid-bearer-token-0123456789", "tools/list", {})
assert st_bad_tok == 401, f"Invalid bearer must return 401, got {st_bad_tok}"
st_bad_rw, _ = rpc(RW_BASE, "/mcp/rw", "invalid-bearer-token-0123456789", "tools/list", {})
assert st_bad_rw == 401, f"Invalid bearer on /mcp/rw must return 401, got {st_bad_rw}"
st_ro_on_rw, _ = rpc(RW_BASE, "/mcp/rw", ro_tok, "tools/list", {})
assert st_ro_on_rw == 403, f"Valid RO token on /mcp/rw must return 403, got {st_ro_on_rw}"
st_rw, _ = rpc(RO_BASE, "/mcp/rw", rw_tok, "tools/list", {})
assert st_rw == 403, f"RO server must reject /mcp/rw with 403, got {st_rw}"
st_full, full_raw = rpc(RO_BASE, "/mcp", rw_tok, "tools/list", {})
assert st_full == 200 and '"ha_sdk"' in full_raw and '"ha_edit"' not in full_raw and '"ha_control"' not in full_raw and '"ha_control_sensitive"' not in full_raw, (st_full, full_raw)
st_ro, ro_raw = rpc(RO_BASE, "/mcp/ro", ro_tok, "tools/list", {})
assert st_ro == 200 and '"ha_sdk"' in ro_raw and '"ha_read"' in ro_raw and '"ha_control_sensitive"' not in ro_raw, (st_ro, ro_raw)
print("PASS 6: HTTP 401 on invalid tokens, 403 on RO-on-RW, and HA_MULTI_MODE=ro strips write tools from /mcp")

# 7. Mid-flight DELETE /mcp on a legacy 2025-11-25 session while Phase 2 is unlocked returns HTTP 404 JSON instead of empty 200 SSE.
import threading
def legacy_req(method, path, body_obj=None, extra_hdrs=None):
    data = json.dumps(body_obj).encode() if body_obj is not None else None
    hdrs = {"Authorization": f"Bearer {ro_tok}", "Accept": "application/json, text/event-stream"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if extra_hdrs:
        hdrs.update(extra_hdrs)
    req = urllib.request.Request(RW_BASE + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")

st_init, hdrs_init, _ = legacy_req("POST", "/mcp/ro", {
    "jsonrpc": "2.0", "id": 100, "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "m8-test", "version": "1.0"}},
})
m8_sid = hdrs_init.get("Mcp-Session-Id") or hdrs_init.get("mcp-session-id")
assert st_init == 200 and m8_sid, (st_init, hdrs_init)
st_n, _, _ = legacy_req("POST", "/mcp/ro", {"jsonrpc": "2.0", "method": "notifications/initialized"}, {
    "Mcp-Session-Id": m8_sid, "MCP-Protocol-Version": "2025-11-25",
})
assert st_n == 202, st_n

urllib.request.urlopen(urllib.request.Request(MOCK_BASE + "/__mock/hold_check/arm", data=b"", method="POST"))
inflight_res = {}
def run_slow_tool():
    st_t, hdrs_t, body_t = legacy_req("POST", "/mcp/ro", {
        "jsonrpc": "2.0", "id": 101, "method": "tools/call",
        "params": {"name": "ha_read", "arguments": {"site": "home", "code": "return ha.config.check()"}},
    }, {"Mcp-Session-Id": m8_sid, "MCP-Protocol-Version": "2025-11-25"})
    inflight_res["status"] = st_t
    inflight_res["body"] = body_t

t_m8 = threading.Thread(target=run_slow_tool)
t_m8.start()
urllib.request.urlopen(MOCK_BASE + "/__mock/hold_check/wait_entered", timeout=5)
st_del, _, _ = legacy_req("DELETE", "/mcp/ro", None, {"Mcp-Session-Id": m8_sid, "MCP-Protocol-Version": "2025-11-25"})
assert st_del in (200, 202, 204), st_del
urllib.request.urlopen(urllib.request.Request(MOCK_BASE + "/__mock/hold_check/release", data=b"", method="POST"))
t_m8.join(timeout=10)
assert not t_m8.is_alive(), "M8 in-flight tool thread hung!"
assert inflight_res.get("status") == 404 and "expired or closed" in inflight_res.get("body", ""), inflight_res
with urllib.request.urlopen(RW_BASE + "/healthz", timeout=5) as hr:
    assert hr.status == 200
print("PASS 7: Mid-flight DELETE /mcp returns clean HTTP 404 JSON instead of empty 200 SSE")
print("ALL E2E MOCK-HA TESTS PASSED")
PY
