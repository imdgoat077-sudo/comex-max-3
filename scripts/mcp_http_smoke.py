#!/usr/bin/env python
"""
End-to-end interop smoke test for the Comex MCP server.

Proves the server is reachable and correct over a *real socket* by the *official
MCP SDK client* — the same transport a code agent (Claude Code, Cursor, ...)
uses. Runs entirely in-process with a fake ComexToolService, so it needs no
browser and no live agent service.

    .venv/bin/python scripts/mcp_http_smoke.py

Exits 0 on success, non-zero on the first failed assertion. Not part of the
pytest suite because it binds a socket; pytest covers the same app in-process.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, ".")

from comex_mcp.http import make_asgi_app
from comex_mcp.wiring import build_runtime

AX_TREE = [
    {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Smoke"},
     "childIds": ["2"], "backendDOMNodeId": 1, "properties": []},
    {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Go"},
     "childIds": [], "backendDOMNodeId": 9, "properties": []},
]


class FakeResult:
    def __init__(self, data=None, success=True):
        self.data = data or {}
        self.success = success
        self.error_code = None
        self.error_message = None
        self.retryable = False


class FakeService:
    def __init__(self):
        self.clicked = False

    async def cdp(self, context, method, params=None):
        if method == "Accessibility.getFullAXTree":
            nodes = list(AX_TREE)
            if self.clicked:
                # A click must produce a real structural delta for `confirmed`;
                # an unchanged tree is honestly reported as `no-op`. The node needs
                # an interactive role, since the delta compares *refs*.
                nodes.append({"nodeId": "3", "role": {"value": "link"},
                              "name": {"value": "Clicked"}, "childIds": [],
                              "backendDOMNodeId": 10, "properties": []})
            return FakeResult({"nodes": nodes})
        if method == "DOM.resolveNode":
            return FakeResult({"object": {"objectId": "o1"}})
        return FakeResult({"result": {"value": "t"}})

    async def click(self, context, selector):
        self.clicked = True
        return FakeResult({"page_changed": True})

    async def type(self, context, selector, text, clear_first=True, submit=False):
        return FakeResult({"page_changed": True})


class FakeLease:
    def __init__(self, w, t):
        self.worker_id, self.tab_id, self.lease_token = w, t, f"lease_{w}"


class FakeLeaseRegistry:
    def __init__(self):
        self.leases = {}

    def acquire_lease(self, *, worker_id, tab_id, cdp_ws_url=None, canonical_target_id=None,
                      ttl_seconds=None, trusted_issuer=False, metadata=None):
        if not trusted_issuer:
            raise PermissionError("untrusted")
        self.leases[worker_id] = FakeLease(worker_id, tab_id)
        return self.leases[worker_id]

    def revoke_lease(self, worker_id, tab_id=None, trusted_caller=False):
        if not trusted_caller:
            raise PermissionError("untrusted")
        return self.leases.pop(worker_id, None) is not None


class FakeProvisioner:
    async def open(self, *, tab_id, url, label):
        return {"tab_id": tab_id, "target_id": f"tgt-{tab_id}", "ws_url": f"ws://x/{tab_id}", "url": url}

    async def close(self, tab_id):
        return None


def fake_context_factory(**kwargs):
    return SimpleNamespace(**kwargs)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> int:
    try:
        import uvicorn
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except Exception as exc:
        print(f"SKIP: cannot import the MCP SDK or uvicorn: {exc}")
        return 0

    runtime = build_runtime(
        service_provider=lambda: FakeService(),
        lease_registry=FakeLeaseRegistry(),
        context_factory=fake_context_factory,
        provisioner=FakeProvisioner(),
        cdp_url="http://127.0.0.1:9222",
    )
    token = runtime.mint_client("smoke-test").token
    app = make_asgi_app(runtime)

    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        print("FAIL: server did not start")
        return 1

    async def run_client() -> int:
        import httpx2

        failures = []
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with streamable_http_client(url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    init = await session.initialize()
                    print(f"  initialize -> server={init.server_info.name} v{init.server_info.version} "
                          f"protocol={init.protocol_version}")
                    if init.server_info.name != "comex-mcp":
                        failures.append("serverInfo.name mismatch")

                    tools = await session.list_tools()
                    names = sorted(t.name for t in tools.tools)
                    print(f"  tools/list  -> {names}")
                    if names != ["act", "run", "session", "snapshot", "tab"]:
                        failures.append(f"unexpected tool set: {names}")

                    opened = await session.call_tool("tab", {"target": "", "action": "new",
                                                             "url": "https://example.com/"})
                    handle = (opened.structured_content or {}).get("handle")
                    print(f"  tab(new)    -> handle={bool(handle)} isError={opened.is_error}")
                    if opened.is_error or not handle:
                        failures.append("tab new did not return a handle")

                    snap = await session.call_tool("snapshot", {"target": handle})
                    refs = (snap.structured_content or {}).get("refs", [])
                    print(f"  snapshot    -> {len(refs)} refs, isError={snap.is_error}")
                    if snap.is_error or not refs:
                        failures.append("snapshot returned no refs")

                    acted = await session.call_tool("act", {"target": handle,
                                                            "actions": [{"op": "click", "ref": refs[0]["ref"]}]})
                    verification = (acted.structured_content or {}).get("verification")
                    print(f"  act(click)  -> verification={verification} isError={acted.is_error}")
                    if verification != "confirmed":
                        failures.append(f"expected confirmed, got {verification}")

                    bad = await session.call_tool("snapshot", {"target": "not-a-handle"})
                    cause = (bad.structured_content or {}).get("cause")
                    print(f"  bad target  -> isError={bad.is_error} cause={cause}")
                    if not bad.is_error or cause != "TARGET_NOT_BOUND":
                        failures.append("bad handle did not fail with TARGET_NOT_BOUND")

                    # The composite: one call runs a whole chain, and the official
                    # SDK validates its structuredContent against outputSchema.
                    ran = await session.call_tool("run", {
                        "target": handle,
                        "steps": [{"op": "snapshot"}, {"op": "read", "ref": refs[0]["ref"]}],
                    })
                    stepped = (ran.structured_content or {}).get("steps", [])
                    print(f"  run(chain)  -> steps={[s.get('op') for s in stepped]} isError={ran.is_error}")
                    if ran.is_error or [s.get("op") for s in stepped] != ["snapshot", "read"]:
                        failures.append("run did not execute the chain")

        if failures:
            for f in failures:
                print(f"FAIL: {f}")
            return 1
        print("PASS: real MCP SDK client drove the server end to end")
        return 0

    try:
        code = asyncio.run(run_client())
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(f"FAIL: client raised {type(exc).__name__}: {exc}")
        code = 1
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
