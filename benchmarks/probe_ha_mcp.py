#!/usr/bin/env python3
"""Direct LAN MCP latency and payload probe for ha-mcp vs ha-multi-mcp.

Read-only probe measuring protocol handshake, tools/list catalog size,
entity search, overview, state lookup, and repeated latency percentiles.
Reads credentials from environment variables or local config without printing secrets.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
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


def _validate_http_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(f"Unsupported or invalid HTTP URL: {url!r}")


def parse_sse_or_json(body: str | bytes) -> dict[str, Any]:
    text = body.decode("utf-8", "replace").strip() if isinstance(body, bytes) else body.strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Expected JSON object response, got {type(parsed).__name__}")
        return parsed
    for line in text.splitlines():
        if line.startswith("data:"):
            part = line[5:].strip()
            if part.startswith("{"):
                parsed = json.loads(part)
                if not isinstance(parsed, dict):
                    raise RuntimeError(
                        f"Expected JSON object in SSE payload, got {type(parsed).__name__}"
                    )
                return parsed
    raise RuntimeError("Response body did not contain a JSON-RPC object")


def validate_call_response(
    status: int,
    raw_bytes: bytes,
    *,
    expected_id: int,
    mode: str,
    task_id: str,
) -> dict[str, Any]:
    """Validate HTTP status, JSON-RPC envelope, MCP result, and ha-multi ok flag."""
    if status != 200:
        raise RuntimeError(f"Task {task_id!r} failed with HTTP status {status}")
    try:
        parsed = parse_sse_or_json(raw_bytes)
    except json.JSONDecodeError as err:
        raise RuntimeError(f"Task {task_id!r} returned invalid JSON: {err}") from err

    if parsed.get("id") != expected_id:
        raise RuntimeError(
            f"Task {task_id!r} returned mismatched JSON-RPC id: "
            f"expected {expected_id!r}, got {parsed.get('id')!r}"
        )
    if "error" in parsed:
        raise RuntimeError(f"Task {task_id!r} returned JSON-RPC error: {parsed['error']!r}")
    result = parsed.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"Task {task_id!r} missing JSON-RPC result object")
    if result.get("isError") is True:
        raise RuntimeError(f"Task {task_id!r} returned MCP tool error: {result!r}")

    if mode == "ha-multi":
        content = result.get("content")
        if not isinstance(content, list) or not content:
            raise RuntimeError(f"Task {task_id!r} returned empty ha-multi content")
        first = content[0]
        text = first.get("text") if isinstance(first, dict) else None
        if not isinstance(text, str):
            raise RuntimeError(f"Task {task_id!r} missing text payload in ha-multi content")
        try:
            envelope = json.loads(text)
        except json.JSONDecodeError as err:
            raise RuntimeError(
                f"Task {task_id!r} returned non-JSON ha-multi tool text: {err}"
            ) from err
        if not isinstance(envelope, dict) or envelope.get("ok") is not True:
            raise RuntimeError(
                f"Task {task_id!r} returned unsuccessful ha-multi envelope: {envelope!r}"
            )

    return parsed


def measure_tools_list(parsed: dict[str, Any], raw_body: bytes) -> dict[str, int]:
    """Serializer-neutral tools/list sizes; keep identical to probe_ha_multi.py.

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


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float = 30.0,
) -> tuple[int, float, dict[str, str], bytes]:
    _validate_http_url(url)
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    t0 = time.perf_counter()
    with _OPENER.open(req, timeout=timeout) as resp:
        raw_bytes = resp.read()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, dt_ms, dict(resp.headers), raw_bytes


def summarize(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    p95_idx = min(len(ordered) - 1, max(0, round(0.95 * (len(ordered) - 1))))
    return {
        "cold_ms": round(samples[0], 2),
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": round(ordered[p95_idx], 2),
        "max_ms": round(ordered[-1], 2),
    }


def probe_server(
    url: str,
    bearer: str | None,
    era: str,
    calls: list[tuple[str, str, dict[str, Any]]],
    reps: int,
    *,
    mode: str = "ha-multi",
) -> dict[str, Any]:
    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if bearer:
        base_headers["Authorization"] = f"Bearer {bearer}"

    sid: str | None = None
    out: dict[str, Any] = {"era": era, "calls": {}}

    if era == "2025-11-25":
        st, dt, hdrs, init_bytes = post_json(
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "ha-multi-bench", "version": "0.1"},
                },
            },
            base_headers,
        )
        validate_call_response(st, init_bytes, expected_id=1, mode="protocol", task_id="initialize")
        sid = hdrs.get("Mcp-Session-Id") or hdrs.get("mcp-session-id")
        out["initialize_ms"] = round(dt, 2)
        out["initialize_status"] = st
        h2 = dict(base_headers)
        if sid:
            h2["Mcp-Session-Id"] = sid
        h2["MCP-Protocol-Version"] = "2025-11-25"
        post_json(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, h2)
        list_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        }
        list_headers = h2
    else:
        meta = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        list_headers = dict(base_headers)
        list_headers["MCP-Protocol-Version"] = "2026-07-28"
        list_headers["Mcp-Method"] = "tools/list"
        list_payload = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {"_meta": meta},
        }

    st, dt, _, raw_bytes = post_json(url, list_payload, list_headers)
    parsed = validate_call_response(
        st, raw_bytes, expected_id=2, mode="protocol", task_id="tools/list"
    )
    out["tools_list"] = {"status": st, "ms": round(dt, 2), **measure_tools_list(parsed, raw_bytes)}

    req_id = 100
    for task_id, tool_name, arguments in calls:
        samples: list[float] = []
        last_bytes = 0
        for _ in range(reps):
            req_id += 1
            if era == "2025-11-25":
                h = dict(list_headers)
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
            else:
                h = dict(base_headers)
                h["MCP-Protocol-Version"] = "2026-07-28"
                h["Mcp-Method"] = "tools/call"
                h["Mcp-Name"] = tool_name
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": arguments,
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                }
            cst, cdt, _, craw_bytes = post_json(url, payload, h)
            validate_call_response(
                cst,
                craw_bytes,
                expected_id=req_id,
                mode=mode,
                task_id=task_id,
            )
            samples.append(cdt)
            last_bytes = len(craw_bytes)
        out["calls"][task_id] = {
            "tool": tool_name,
            **summarize(samples),
            "resp_bytes": last_bytes,
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url-env", required=True, help="Env var holding target MCP URL")
    parser.add_argument("--bearer-env", default="", help="Optional env var holding bearer token")
    parser.add_argument("--era", choices=["2025-11-25", "2026-07-28"], default="2025-11-25")
    parser.add_argument("--mode", choices=["ha-mcp", "ha-multi"], default="ha-multi")
    parser.add_argument("--site", default="home", help="Target site name for ha-multi mode")
    parser.add_argument("--reps", type=int, default=5)
    args = parser.parse_args()

    url = os.environ[args.url_env]
    bearer = os.environ.get(args.bearer_env) if args.bearer_env else None
    calls: list[tuple[str, str, dict[str, Any]]]
    if args.mode == "ha-mcp":
        calls = [
            ("overview", "ha_get_overview", {}),
            ("find", "ha_search", {"query": "kitchen light"}),
            ("get_state", "ha_get_state", {"entity_id": "sun.sun"}),
        ]
    else:
        s = args.site
        calls = [
            ("overview", "ha_read", {"site": s, "code": f"return ha.overview{{site='{s}'}}"}),
            (
                "find",
                "ha_read",
                {"site": s, "code": f"return ha.find{{site='{s}',query='kitchen light'}}"},
            ),
            (
                "get_state",
                "ha_read",
                {"site": s, "code": f"return ha.get{{site='{s}',id='sun.sun'}}"},
            ),
        ]
    result = probe_server(url, bearer, args.era, calls, args.reps, mode=args.mode)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
