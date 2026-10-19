#!/usr/bin/env python
"""
End-to-end smoke test for the **stdio shim** — the exact process a code agent's
MCP config launches.

This is the path Claude Code, Cursor, Codex, OpenCode and Antigravity actually
use, and until now it was only covered by unit tests on its config resolution.
Here we launch ``python -m comex_mcp stdio`` as a real subprocess, speak
newline-delimited JSON-RPC on its stdin/stdout, and let the endpoint it proxies to
be a real HTTP socket. The URL comes from the discovery file and the token from
the token file, so both automation-free configuration paths are exercised.

    .venv/bin/python scripts/mcp_stdio_smoke.py

Exits 0 on success, non-zero on the first failed assertion. Not part of the
pytest suite because it binds a socket and forks a process.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, ".")

from comex_mcp.discovery import write_discovery_file
from comex_mcp.http import client_token_files, make_asgi_app
from comex_mcp.wiring import build_runtime

AX_TREE = [
    {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Stdio"},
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

    async def navigate(self, context, url):
        return FakeResult({"page_changed": True, "url": url})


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


class Shim:
    """Drives the stdio subprocess as an MCP client would."""

    def __init__(self, env: dict) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "comex_mcp", "stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, text=True, bufsize=1,
        )
        self._lines: "queue.Queue[str]" = queue.Queue()
        self.stderr_lines: list = []
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()

    def _pump_err(self) -> None:
        for line in self.proc.stderr:  # type: ignore[union-attr]
            self.stderr_lines.append(line.rstrip())

    def _pump(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self._lines.put(line)

    def send(self, message: dict) -> None:
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
            self.proc.stdin.flush()  # type: ignore[union-attr]
        except (BrokenPipeError, ValueError):
            pass  # the shim died; the failure is reported from the missing reply

    def recv(self, timeout: float = 15.0):
        try:
            return json.loads(self._lines.get(timeout=timeout))
        except queue.Empty:
            return None

    def close(self) -> None:
        try:
            self.proc.stdin.close()  # type: ignore[union-attr]
        except Exception:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass
        self.proc.wait(timeout=5)


def main() -> int:
    try:
        import uvicorn
    except Exception as exc:
        print(f"SKIP: cannot import uvicorn: {exc}")
        return 0

    runtime = build_runtime(
        service_provider=lambda: FakeService(),
        lease_registry=FakeLeaseRegistry(),
        context_factory=fake_context_factory,
        provisioner=FakeProvisioner(),
        cdp_url="http://127.0.0.1:9222",
    )
    token = runtime.mint_client("smoke-stdio").token
    app = make_asgi_app(runtime)

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        print("FAIL: server did not start")
        return 1

    failures = []
    tmp = tempfile.mkdtemp(prefix="comex-stdio-smoke-")
    # Both the discovery file and the token file live under the one configurable
    # root the shim reads, so this test never touches the user's real ~/.comex.
    write_discovery_file(port=port, path=os.path.join(tmp, "runtime.json"))

    env = dict(os.environ)
    env["COMEX_MCP_DIR"] = tmp
    env["COMEX_MCP_CLIENT_NAME"] = "smoke-stdio"
    os.environ["COMEX_MCP_DIR"] = tmp
    token_path = client_token_files(["smoke-stdio"])["smoke-stdio"]
    os.makedirs(os.path.dirname(token_path), exist_ok=True)
    with open(token_path, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.chmod(token_path, 0o600)

    shim = Shim(env)
    try:
        # 1) legacy handshake — exactly what the official SDK sends
        shim.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
        init = shim.recv()
        name = (((init or {}).get("result") or {}).get("serverInfo") or {}).get("name")
        print(f"  initialize  -> server={name}")
        if name != "comex-mcp":
            failures.append(f"initialize serverInfo mismatch: {init}")

        # 2) tools/list over the shim
        shim.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                   "params": {"_meta": {"protocolVersion": "2025-11-25"}}})
        listed = shim.recv()
        names = sorted(t["name"] for t in (((listed or {}).get("result") or {}).get("tools") or []))
        print(f"  tools/list  -> {names}")
        if names != ["act", "run", "session", "snapshot", "tab"]:
            failures.append(f"unexpected tool set over stdio: {names}")

        # 3) a real tool call, then the composite, end to end
        shim.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                   "params": {"name": "tab",
                              "arguments": {"target": "", "action": "new", "url": "https://example.com/"},
                              "_meta": {"protocolVersion": "2025-11-25"}}})
        opened = shim.recv()
        handle = ((opened or {}).get("result") or {}).get("structuredContent", {}).get("handle")
        print(f"  tab(new)    -> handle={bool(handle)}")
        if not handle:
            failures.append(f"tab new over stdio returned no handle: {opened}")

        shim.send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                   "params": {"name": "run",
                              "arguments": {"target": handle,
                                            "steps": [{"op": "navigate", "url": "https://example.com/next"},
                                                      {"op": "snapshot"}]},
                              "_meta": {"protocolVersion": "2025-11-25"}}})
        ran = shim.recv()
        steps = ((ran or {}).get("result") or {}).get("structuredContent", {}).get("steps", [])
        print(f"  run(chain)  -> steps={[s.get('op') for s in steps]}")
        if [s.get("op") for s in steps] != ["navigate", "snapshot"]:
            failures.append(f"run over stdio did not execute the chain: {ran}")

        # 4) a notification must produce no reply: the next line must be id=5
        shim.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        shim.send({"jsonrpc": "2.0", "id": 5, "method": "ping", "_meta": {"protocolVersion": "2025-11-25"}})
        ping = shim.recv()
        print(f"  notification-> next reply id={((ping or {}).get('id'))}")
        if (ping or {}).get("id") != 5:
            failures.append("a notification produced a spurious reply")
    finally:
        shim.close()
        server.should_exit = True

    if failures:
        for f in failures:
            print(f"FAIL: {f}")
        if shim.stderr_lines:
            print("shim stderr:")
            for line in shim.stderr_lines[-20:]:
                print(f"  {line}")
        return 1
    print("PASS: the stdio shim the agents launch drove the server end to end")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
