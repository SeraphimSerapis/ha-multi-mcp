#!/usr/bin/env python3
"""Read-only head-to-head LAN latency & payload benchmark for ha-multi-mcp vs ha-mcp.

Measures:
  - initialize / server/discover
  - tools/list (/mcp/ro and /mcp)
  - ha.overview{site='<site>'}
  - ha.find{site='<site>', query='kitchen light'}
  - ha.get{site='<site>', id='sun.sun'}
  - ha.broken{site='<site>', group_by='integration'}

Never prints bearer tokens or HA access tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _validate_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Unsupported or invalid base URL: {base_url!r}")
    return base_url.rstrip("/")


def _resolve_bearer(bearer: str | None, bearer_file: str | None, bearer_env: str) -> str:
    if bearer:
        return bearer
    if bearer_file:
        raw_lines = [
            line.strip()
            for line in Path(bearer_file).read_text(encoding="utf-8-sig").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        found: str | None = None
        for line in raw_lines:
            match = _ENV_LINE_RE.match(line)
            if match and match.group(1) == bearer_env:
                found = match.group(2).strip().strip("\"'")
        if found is None and len(raw_lines) == 1 and "=" not in raw_lines[0]:
            found = raw_lines[0].strip()
        if found:
            return found
        raise ValueError(f"Bearer token {bearer_env!r} not found in {bearer_file!r}")
    env_val = os.environ.get(bearer_env, "").strip()
    if env_val:
        return env_val
    raise ValueError("Provide --bearer, --bearer-file, or set --bearer-env")


def _json_object(text: str, what: str) -> dict[str, Any]:
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Expected JSON object in {what}, got {type(parsed).__name__}")
    return parsed


def _tool_envelope(raw: str) -> dict[str, Any]:
    """Decode the ha-multi JSON envelope carried in a tools/call text content block."""
    text = _json_object(raw, "tools/call response")["result"]["content"][0]["text"]
    if not isinstance(text, str):
        raise RuntimeError("tools/call content[0].text is not a string")
    return _json_object(text, "ha-multi tool envelope")


def measure_tools_list(parsed: dict[str, Any], raw_body: bytes) -> dict[str, int]:
    """Serializer-neutral tools/list sizes; keep identical to probe_ha_mcp.py.

    raw_body_bytes is the HTTP body as sent (framing and whitespace vary per server),
    compact_wire_bytes re-serializes the JSON-RPC response without whitespace, and
    tools_json_bytes is json.dumps(tools) with default separators.
    """
    result = parsed.get("result")
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list):
        raise RuntimeError("tools/list response missing result.tools array")
    compact = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    tools_json = json.dumps(tools).encode("utf-8")
    return {
        "tool_count": len(tools),
        "raw_body_bytes": len(raw_body),
        "compact_wire_bytes": len(compact),
        "tools_json_bytes": len(tools_json),
        "approx_tokens_div4": len(tools_json) // 4,
    }


def mcp_post(
    base_url: str,
    path: str,
    bearer: str,
    body: dict[str, Any],
    method_hdr: str | None = None,
    name_hdr: str | None = None,
) -> tuple[int, float, str]:
    clean_base = _validate_base_url(base_url)
    data = json.dumps(body).encode()
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
    }
    if method_hdr:
        headers["Mcp-Method"] = method_hdr
    if name_hdr:
        headers["Mcp-Name"] = name_hdr
    req = urllib.request.Request(clean_base + path, data=data, headers=headers, method="POST")
    t0 = time.perf_counter()
    with _OPENER.open(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "replace")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, dt_ms, raw


def call_tool(
    base_url: str,
    path: str,
    bearer: str,
    tool_name: str,
    arguments: dict[str, Any],
    rpc_id: int,
) -> tuple[int, float, str]:
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments, "_meta": meta},
    }
    return mcp_post(base_url, path, bearer, body, "tools/call", tool_name)


def wait_mirror_ready(
    base_url: str,
    bearer: str,
    site: str,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_seen: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        st, _, raw = call_tool(base_url, "/mcp/ro", bearer, "ha_sdk", {"query": "sites"}, 1)
        if st == 200:
            env = _tool_envelope(raw)
            for entry in env.get("data", {}).get("sites", []):
                if isinstance(entry, dict) and entry.get("name") == site:
                    last_seen = entry
                    if entry.get("mirror_status") == "ready":
                        return entry
        time.sleep(0.25)
    raise RuntimeError(
        f"Mirror for site '{site}' did not reach ready within {timeout_s}s; last_seen={last_seen}"
    )


def bench_call(
    base_url: str,
    bearer: str,
    tool_name: str,
    arguments: dict[str, Any],
    reps: int,
) -> dict[str, float | int]:
    times: list[float] = []
    last_bytes = 0
    for i in range(reps):
        st, dt, raw = call_tool(base_url, "/mcp/ro", bearer, tool_name, arguments, 100 + i)
        if st != 200:
            raise RuntimeError(f"{tool_name} returned HTTP {st}: {raw[:300]}")
        env = _tool_envelope(raw)
        if not env.get("ok"):
            raise RuntimeError(f"{tool_name} error: {env}")
        times.append(dt)
        last_bytes = len(raw.encode("utf-8"))
    s_times = sorted(times)
    p95_idx = min(len(s_times) - 1, int(len(s_times) * 0.95))
    return {
        "cold_ms": round(times[0], 2),
        "p50_ms": round(statistics.median(times), 2),
        "p95_ms": round(s_times[p95_idx], 2),
        "max_ms": round(max(times), 2),
        "resp_bytes": last_bytes,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:18767")
    ap.add_argument("--bearer", default=None, help="Optional explicit bearer token")
    ap.add_argument(
        "--bearer-env",
        default="HA_MULTI_RO_BEARER_TOKEN",
        help="Env var name holding bearer token (or key name inside --bearer-file)",
    )
    ap.add_argument(
        "--bearer-file",
        default=None,
        help="Optional 0600 env file or single-line token file containing the bearer token",
    )
    ap.add_argument("--site", default="home")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument(
        "--diag",
        action="store_true",
        help="Also run read-only live diagnostic probes (single-shot, N=1 each, not percentiles)",
    )
    args = ap.parse_args()

    base_url = _validate_base_url(args.base_url)
    bearer = _resolve_bearer(args.bearer, args.bearer_file, args.bearer_env)

    site_info = wait_mirror_ready(base_url, bearer, args.site)
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    st_d, dt_d, _ = mcp_post(
        base_url,
        "/mcp/ro",
        bearer,
        {"jsonrpc": "2.0", "id": 2, "method": "server/discover", "params": {"_meta": meta}},
        "server/discover",
    )
    st_l, dt_l, raw_l = mcp_post(
        base_url,
        "/mcp/ro",
        bearer,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {"_meta": meta}},
        "tools/list",
    )
    tools_list = measure_tools_list(_json_object(raw_l, "tools/list response"), raw_l.encode())

    site = args.site
    out: dict[str, Any] = {
        "era": "2026-07-28",
        "site_mirror": {
            "name": site_info["name"],
            "ha_version": site_info["ha_version"],
            "mirror_status": site_info["mirror_status"],
            "entity_count": site_info["entity_count"],
            "device_count": site_info["device_count"],
            "state_count": site_info["state_count"],
            "bridge_available": site_info["bridge_available"],
        },
        "discover_ms": round(dt_d, 2),
        "discover_status": st_d,
        "tools_list_ro": {"status": st_l, "ms": round(dt_l, 2), **tools_list},
        "calls": {
            "ha_overview": bench_call(
                base_url,
                bearer,
                "ha_read",
                {"site": site, "code": f"return ha.overview{{site='{site}'}}"},
                args.reps,
            ),
            "ha_find_kitchen_light": bench_call(
                base_url,
                bearer,
                "ha_read",
                {
                    "site": site,
                    "code": f"return ha.find{{site='{site}', query='kitchen light', limit=10}}",
                },
                args.reps,
            ),
            "ha_get_sun": bench_call(
                base_url,
                bearer,
                "ha_read",
                {"site": site, "code": f"return ha.get{{site='{site}', id='sun.sun'}}"},
                args.reps,
            ),
            "ha_broken": bench_call(
                base_url,
                bearer,
                "ha_read",
                {
                    "site": site,
                    "code": (
                        f"return ha.broken{{site='{site}', group_by='integration', limit=50}}"
                    ),
                },
                args.reps,
            ),
        },
    }
    if args.diag:
        diag_probes = {
            "traces_list": (
                f"return ha.traces.list{{site='{site}', domain='automation', limit=5}}"
            ),
            "repairs_list": f"return ha.repairs.list{{site='{site}'}}",
            "logs_system": f"return ha.logs.system{{site='{site}', limit=5}}",
            "history_sun": (
                f"return ha.history.get{{site='{site}', ids={{'sun.sun'}}, "
                "hours=6, max_samples=10}"
            ),
            "references_sun": f"return ha.references{{site='{site}', entity_id='sun.sun'}}",
            "supervisor_addons": f"return ha.supervisor.addons.list{{site='{site}'}}",
        }
        diag_out: dict[str, Any] = {}
        for k, code in diag_probes.items():
            st, dt, raw = call_tool(
                base_url,
                "/mcp/ro",
                bearer,
                "ha_read",
                {"site": site, "code": code},
                300,
            )
            env = _tool_envelope(raw) if st == 200 else {"ok": False, "http": st}
            ok = env.get("ok") is True
            error = env.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            diag_out[k] = {
                "ok": ok,
                "n": 1,
                "ms": round(dt, 2),
                "resp_bytes": len(raw.encode("utf-8")),
                "error": None if ok else message,
            }
        out["live_diag_probes"] = {"n": 1, "probes": diag_out}
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
