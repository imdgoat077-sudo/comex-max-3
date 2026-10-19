#!/usr/bin/env python
"""
Read-only connectivity probe for the LIVE Comex MCP endpoint.

Confirms that the running service really serves MCP, which protocol version it
speaks, and which tools it currently exposes. It makes no browser change: no tab
is opened, nothing is clicked, no model is called. The client token is read from
the token file and never printed.

    .venv/bin/python scripts/mcp_live_status.py [client-name]

Not part of the pytest suite — it talks to the user's real browser service.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

sys.path.insert(0, ".")

from comex_mcp.discovery import read_discovery_file
from comex_mcp.http import client_token_files


def post(url: str, token: str, payload: dict, timeout: float = 10.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8") or "{}")


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else "opencode"

    doc = read_discovery_file()
    if not doc or not doc.get("url"):
        print("No discovery file — is the Comex service running?")
        return 1
    url = doc["url"]
    print(f"discovery : {url} (pid={doc.get('pid')}, v{doc.get('version')})")

    token = None
    try:
        with open(client_token_files([name])[name], "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        pass
    if not token:
        print(f"No token file for client '{name}'.")
        return 1

    try:
        status, body = post(url, token, {
            "jsonrpc": "2.0", "id": 1, "method": "server/discover",
            "params": {"_meta": {"protocolVersion": "2025-11-25"}},
        })
    except Exception as exc:
        print(f"Could not reach the endpoint: {type(exc).__name__}: {exc}")
        return 1

    print(f"HTTP      : {status}")
    result = body.get("result") or {}
    info = result.get("serverInfo") or {}
    print(f"server    : {info.get('name')} v{info.get('version')}")
    print(f"versions  : {result.get('protocolVersions') or result.get('protocolVersion')}")

    _, listed = post(url, token, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/list",
        "params": {"_meta": {"protocolVersion": "2025-11-25"}},
    })
    tools = (listed.get("result") or {}).get("tools") or []
    print(f"tools     : {sorted(t['name'] for t in tools)}")

    # Read-only: list the tabs already leased to this client. Opens/closes nothing.
    _, tabs = post(url, token, {
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "tab", "arguments": {"target": "", "action": "list"},
                   "_meta": {"protocolVersion": "2025-11-25"}},
    })
    body = (tabs.get("result") or {}).get("structuredContent") or {}
    for t in (body.get("tabs") or []):
        print(f"leased tab: {t.get('handle')} url={t.get('url')}")
    if not body.get("tabs"):
        print("leased tab: (none for this client — read-only; nothing was opened)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
