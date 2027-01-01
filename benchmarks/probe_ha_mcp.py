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


def parse_sse_or_json(body: str) -> dict[str, Any]:
    text = body.strip()
    if text.startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:"):
            part = line[5:].strip()
            if part.startswith("{"):
                return json.loads(part)
    return {"raw_bytes": len(body)}


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float = 30.0,
) -> tuple[int, float, dict[str, str], str]:
    _validate_http_url(url)
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    t0 = time.perf_counter()
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return resp.status, dt_ms, dict(resp.headers), raw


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
    calls: list[tuple[str, dict[str, Any]]],
    reps: int,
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
        st, dt, hdrs, _ = post_json(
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

    st, dt, _, raw = post_json(url, list_payload, list_headers)
    parsed = parse_sse_or_json(raw)
    tools = parsed.get("result", {}).get("tools", [])
    catalog_json = json.dumps(tools)
    out["tools_list"] = {
        "status": st,
        "ms": round(dt, 2),
        "tool_count": len(tools),
        "catalog_bytes": len(catalog_json),
        "approx_tokens_div4": len(catalog_json) // 4,
    }

    req_id = 100
    for name, arguments in calls:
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
                    "params": {"name": name, "arguments": arguments},
                }
            else:
                h = dict(base_headers)
                h["MCP-Protocol-Version"] = "2026-07-28"
                h["Mcp-Method"] = "tools/call"
                h["Mcp-Name"] = name
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {
                        "name": name,
                        "arguments": arguments,
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        },
                    },
                }
            _, cdt, _, craw = post_json(url, payload, h)
            samples.append(cdt)
            last_bytes = len(craw)
        out["calls"][name] = {**summarize(samples), "resp_bytes": last_bytes}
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
    if args.mode == "ha-mcp":
        calls = [
            ("ha_get_overview", {}),
            ("ha_search", {"query": "kitchen light"}),
            ("ha_get_state", {"entity_id": "sun.sun"}),
        ]
    else:
        s = args.site
        calls = [
            ("ha_read", {"site": s, "code": f"return ha.overview{{site='{s}'}}"}),
            ("ha_read", {"site": s, "code": f"return ha.find{{site='{s}',query='kitchen light'}}"}),
            ("ha_read", {"site": s, "code": f"return ha.get{{site='{s}',id='sun.sun'}}"}),
        ]
    print(json.dumps(probe_server(url, bearer, args.era, calls, args.reps), indent=2))


if __name__ == "__main__":
    main()
