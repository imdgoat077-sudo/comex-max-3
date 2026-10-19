#!/usr/bin/env python
"""
Drive the Comex MCP tools against a real browser, in-process.

Why this exists
---------------
Both shipped MCP transports are *proxies* to whichever build a long-running
process happened to load:

* ``python -m comex_mcp stdio`` forwards each message to the loopback endpoint
  named in the discovery file (see ``comex_mcp/stdio.py``).
* ``/mcp`` on the agent service is served by the backend process itself.

So an uncommitted change to the adapters cannot be exercised live without
restarting the backend — which is never done. This driver boots a *second* MCP
server inside this process: its own loopback port, its own throwaway graph
database, pointed at the same browser over CDP and driven by the official MCP
SDK client. The running app is not restarted and its memory is not touched.

    .venv/bin/python scripts/mcp_live_driver.py tools
    .venv/bin/python scripts/mcp_live_driver.py call --tool tab --args '{"action":"list"}'
    .venv/bin/python scripts/mcp_live_driver.py call --tool session --args '{"target":"<handle>"}'
    .venv/bin/python scripts/mcp_live_driver.py sequence --file /tmp/steps.json

As a library::

    from scripts.mcp_live_driver import LiveServer
    with LiveServer(cdp_url="http://127.0.0.1:9333") as live:
        calls = live.run(my_async_task)      # my_async_task(tools) -> result

Every call is recorded (duration, argument bytes, result bytes, error cause), so
"how many turns did that task cost" is answerable from the same object that runs
it.

Environment
-----------
``COMEX_LIVE_CDP``        CDP endpoint to drive (default http://127.0.0.1:9333)
``COMEX_LIVE_GRAPH_DIR``  directory for the throwaway graph DB (default: temp)

Safety: the default endpoint is the **isolated** benchmark stack (:9333), never
the user's window. Pointing this driver at the live browser (:9222) mutates real
pages, so it is refused unless the caller says ``allow_live=True`` — a literal
opt-in at the call site, not a flag a shell history can lose. The one sanctioned
live use is the Sheets paste proof, which passes it for a reason it states.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CDP = os.environ.get("COMEX_LIVE_CDP", "http://127.0.0.1:9333")

#: The user's real, logged-in browser. Driving it clicks real buttons on real
#: pages, so it is reachable only through an explicit `allow_live=True`.
LIVE_CDP_HINTS = ("127.0.0.1:9222", "localhost:9222")


def _is_live(cdp_url: str) -> bool:
    return any(hint in cdp_url for hint in LIVE_CDP_HINTS)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@dataclass
class CallRecord:
    """One MCP tool call, measured the way a client pays for it.

    The byte figures are **model-visible content**, which is the token-relevant
    quantity the turn account is about: ``arg_bytes`` is what the model emitted
    (the serialised tool arguments) and ``content_bytes`` is what it must read
    back (the structured result plus the text blocks). They are deliberately not
    wire sizes: HTTP headers, chunk framing and the JSON-RPC envelope are not
    included, and the transport streams responses so no honest per-call wire
    figure is available here.
    """

    tool: str
    args: Dict[str, Any]
    ms: float
    arg_bytes: int
    content_bytes: int
    is_error: bool
    cause: Optional[str] = None
    verification: Optional[str] = None
    structured: Dict[str, Any] = field(default_factory=dict)
    text: str = ""

    def summary(self) -> str:
        flag = "ERR" if self.is_error else "ok "
        extra = f" cause={self.cause}" if self.cause else ""
        extra += f" verification={self.verification}" if self.verification else ""
        return (f"{flag} {self.tool:<8} {self.ms:8.1f}ms  "
                f"->{self.arg_bytes:>7}B <-{self.content_bytes:>7}B{extra}")


class LiveTools:
    """Recording façade over one MCP client session. All methods are async."""

    def __init__(self, session: Any) -> None:
        self._session = session
        self.calls: List[CallRecord] = []

    @property
    def retries(self) -> int:
        """A retry is any call that follows an error for the same logical step."""
        n, previous_failed = 0, False
        for call in self.calls:
            if previous_failed:
                n += 1
            previous_failed = call.is_error
        return n

    async def call(self, tool: str, args: Optional[Dict[str, Any]] = None) -> CallRecord:
        payload = dict(args or {})
        raw = json.dumps(payload, ensure_ascii=False, default=str)
        t0 = time.perf_counter()
        try:
            result = await self._session.call_tool(tool, payload)
            error: Optional[BaseException] = None
        except BaseException as exc:  # transport/protocol fault, not a tool failure
            result, error = None, exc
        ms = (time.perf_counter() - t0) * 1000.0

        if error is not None:
            record = CallRecord(tool=tool, args=payload, ms=ms,
                                arg_bytes=len(raw), content_bytes=0, is_error=True,
                                cause=type(error).__name__, text=str(error))
            self.calls.append(record)
            return record

        structured = dict(getattr(result, "structured_content", None) or {})
        text = "\n".join(getattr(block, "text", "") or "" for block in (getattr(result, "content", None) or []))
        record = CallRecord(
            tool=tool,
            args=payload,
            ms=ms,
            arg_bytes=len(raw),
            content_bytes=len(json.dumps(structured, ensure_ascii=False, default=str)) + len(text),
            is_error=bool(getattr(result, "is_error", False)),
            cause=structured.get("cause"),
            verification=structured.get("verification"),
            structured=structured,
            text=text,
        )
        self.calls.append(record)
        return record

    async def tools(self) -> List[Dict[str, Any]]:
        listing = await self._session.list_tools()
        return [{"name": t.name, "description": t.description,
                 "schema_chars": len(json.dumps(getattr(t, "input_schema", {}) or {}, ensure_ascii=False, default=str))}
                for t in listing.tools]

    def report(self) -> Dict[str, Any]:
        return {
            "calls": len(self.calls),
            "retries": self.retries,
            "arg_bytes": sum(c.arg_bytes for c in self.calls),
            "content_bytes": sum(c.content_bytes for c in self.calls),
            # Sum of per-call latency. NOT the task's wall clock: it excludes
            # inter-turn sleeps and client-side processing. `LiveServer.run` times
            # the real end-to-end figure separately.
            "total_call_ms": round(sum(c.ms for c in self.calls), 1),
            "errors": [c.summary() for c in self.calls if c.is_error],
        }


class LiveServer:
    """An in-process MCP server (own port, own graph DB) over the real service."""

    #: One server per process. `agent_service.GRAPH_DB_PATH` and its `graph_store`
    #: bind at *import*, so a second instance in the same process would silently
    #: reuse the first one's database — the isolation would be nominal. `_boot`
    #: rebinds the store instead, and this guard makes the intent explicit.
    _instance: Optional["LiveServer"] = None

    def __init__(self, *, cdp_url: str = DEFAULT_CDP, graph_dir: Optional[str] = None,
                 client_name: str = "live-driver", timeout_s: float = 300.0,
                 scopes: Optional[Any] = None, allow_live: bool = False) -> None:
        self.cdp_url = cdp_url
        self.graph_dir = graph_dir or tempfile.mkdtemp(prefix="comex-live-probe-")
        self._owns_graph_dir = graph_dir is None
        self.client_name = client_name
        self.timeout_s = timeout_s
        #: Explicit scopes, so the account reflects what a real client is granted
        #: rather than a wildcard. None keeps the registry default.
        self.scopes = scopes
        self._server = None
        self._thread: Optional[threading.Thread] = None
        #: The store this process had before `_boot` rebound it, so a host process
        #: is left as it was found.
        self._prior_store: Any = None
        self._prior_store_path: str = ""
        if _is_live(cdp_url) and not allow_live:
            raise PermissionError(
                f"{cdp_url} is the user's live browser; driving it mutates real pages. "
                "Use the isolated stack (:9333), or pass allow_live=True if this really "
                "is the sanctioned live test."
            )
        self.port = 0
        self.url = ""
        self.wall_ms = 0.0

    # ── lifecycle ───────────────────────────────────────────────────────────
    def _boot(self) -> None:
        # These must be set before agent_service is imported: it reads them at
        # module scope (agent_service.py:88-89).
        os.environ["CDP_URL"] = self.cdp_url
        os.environ["GRAPH_DB_PATH"] = str(Path(self.graph_dir) / "graph.db")
        os.chdir(ROOT)

        import uvicorn
        import agent_service
        from graph import AgentGraphStore
        from comex_mcp.http import make_asgi_app
        from comex_mcp.wiring import build_runtime

        # Rebind the graph store explicitly. `agent_service` binds it at import
        # from the env var and caches its service singleton, so an instance built
        # after the first would otherwise share the first instance's database. The
        # store takes a single-writer lock, so an existing store is closed only
        # when it points somewhere else — never reopened over itself.
        target = os.path.abspath(str(Path(self.graph_dir) / "graph.db"))
        existing = getattr(agent_service, "graph_store", None)
        existing_path = os.path.abspath(str(getattr(existing, "db_path", "") or "")) if existing else ""
        # Remember what this process had, so `__exit__` can put it back. Without
        # this the host process is left holding a store whose directory was just
        # deleted — harmless for a one-shot CLI, corrupting for a long-lived one.
        self._prior_store = existing
        self._prior_store_path = existing_path
        if existing is None or existing_path != target:
            if existing is not None:
                try:
                    existing.close()
                except Exception:
                    pass
            agent_service.graph_store = AgentGraphStore(target)
        agent_service._comex_tool_service = None

        self.runtime = build_runtime()          # real service, real lease registry
        self.token = self.runtime.mint_client(self.client_name, scopes=self.scopes).token
        app = make_asgi_app(self.runtime)
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 20
        while not self._server.started and time.time() < deadline:
            time.sleep(0.05)
        if not self._server.started:
            raise RuntimeError("in-process MCP server did not start")

    def __enter__(self) -> "LiveServer":
        try:
            self._boot()
        except BaseException:
            # A failed boot must not leave its throwaway database behind: `__exit__`
            # never runs when `__enter__` raises.
            if self._owns_graph_dir:
                shutil.rmtree(self.graph_dir, ignore_errors=True)
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)
        # Drop the CDP websockets this process opened, then the throwaway database.
        try:
            from nervous import cdp_session

            for name in ("close_all_sessions", "reset_sessions", "shutdown"):
                closer = getattr(cdp_session, name, None)
                if callable(closer):
                    closer()
                    break
        except Exception:
            pass
        # Put the host process's own store back before the directory disappears,
        # so a caller that keeps running is not left pointing at a deleted file.
        if self._prior_store is not None and self._prior_store_path:
            try:
                import agent_service

                agent_service.graph_store = self._prior_store
                agent_service._comex_tool_service = None
            except Exception:
                pass
        if self._owns_graph_dir:
            shutil.rmtree(self.graph_dir, ignore_errors=True)

    def banner(self) -> str:
        live = "LIVE USER BROWSER" if _is_live(self.cdp_url) else "isolated/window"
        return (f"[mcp-live] cdp={self.cdp_url} ({live})  port={self.port}  "
                f"graph={self.graph_dir}")

    # ── driving ─────────────────────────────────────────────────────────────
    def run(self, fn: Callable[[LiveTools], Awaitable[Any]]) -> Any:
        """Open one client session and await ``fn(tools)``. Returns fn's value."""
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        url, token, timeout = self.url, self.token, self.timeout_s

        async def runner() -> Any:
            started = time.perf_counter()
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                          timeout=timeout) as http:
                async with streamable_http_client(url, http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        value = await fn(LiveTools(session))
            # True end-to-end wall clock, including any sleeps `fn` performed.
            self.wall_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return value

        return asyncio.run(runner())


# ── CLI ─────────────────────────────────────────────────────────────────────

def _cmd_tools(live: LiveServer, args: argparse.Namespace) -> int:
    async def task(tools: LiveTools) -> Dict[str, Any]:
        listed = await tools.tools()
        return {"tools": listed, "catalog_chars": len(json.dumps(listed, ensure_ascii=False))}

    out = live.run(task)
    print(live.banner())
    for t in out["tools"]:
        print(f"  {t['name']:<9} schema={t['schema_chars']:>6}B")
    print(json.dumps({"tool_count": len(out["tools"]), "note": "schemas above are inputSchema only"}, indent=2))
    return 0


def _cmd_call(live: LiveServer, args: argparse.Namespace) -> int:
    payload = json.loads(args.args or "{}")

    async def task(tools: LiveTools) -> CallRecord:
        return await tools.call(args.tool, payload)

    record = live.run(task)
    print(live.banner())
    print(record.summary())
    print(json.dumps(record.structured, indent=2, ensure_ascii=False, default=str)[:4000])
    return 1 if record.is_error else 0


def _cmd_sequence(live: LiveServer, args: argparse.Namespace) -> int:
    steps = json.loads(Path(args.file).read_text())
    if isinstance(steps, dict):
        steps = steps.get("steps", [])

    async def task(tools: LiveTools) -> Dict[str, Any]:
        for step in steps:
            call = await tools.call(step["tool"], step.get("args") or {})
            print("  " + call.summary(), flush=True)
            if call.is_error and step.get("stop_on_error", True):
                break
        return tools.report()

    report = live.run(task)
    print(live.banner())
    print(json.dumps(report, indent=2))
    return 1 if report["errors"] else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Drive Comex MCP tools in-process.")
    parser.add_argument("--cdp", default=DEFAULT_CDP, help="CDP endpoint to drive")
    parser.add_argument("--graph-dir", default=os.environ.get("COMEX_LIVE_GRAPH_DIR"))
    parser.add_argument("--allow-live-browser", action="store_true",
                        help="permit :9222 (the user's window); mutates real pages")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("tools", help="list tools the in-process server advertises")

    p_call = sub.add_parser("call", help="issue exactly one tool call")
    p_call.add_argument("--tool", required=True)
    p_call.add_argument("--args", default="{}")

    p_seq = sub.add_parser("sequence", help="issue a scripted list of tool calls")
    p_seq.add_argument("--file", required=True)

    args = parser.parse_args(argv)
    with LiveServer(cdp_url=args.cdp, graph_dir=args.graph_dir,
                    allow_live=args.allow_live_browser) as live:
        handler = {"tools": _cmd_tools, "call": _cmd_call, "sequence": _cmd_sequence}[args.command]
        return handler(live, args)


if __name__ == "__main__":
    raise SystemExit(main())
