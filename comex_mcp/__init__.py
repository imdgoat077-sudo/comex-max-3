"""
Comex browser-control MCP server (server side).

Named ``comex_mcp``, not ``mcp``, on purpose: the official MCP Python SDK owns the
import name ``mcp`` (``ClientSession``, ``mcp.client.streamable_http``). The
velocity battery uses that SDK as an MCP *client*, so this server package must not
shadow it.

Layering (each layer is independently importable and testable):

* :mod:`comex_mcp.protocol`   — JSON-RPC envelopes and version negotiation
* :mod:`comex_mcp.catalog`    — the deterministic ``tools/list`` document
* :mod:`comex_mcp.adapters`   — the four tools, routed through ComexToolService
* :mod:`comex_mcp.server`     — the dispatcher
* :mod:`comex_mcp.http`       — the loopback ASGI transport
* :mod:`comex_mcp.stdio`      — the shim an agent's MCP config launches
* :mod:`comex_mcp.wiring`     — assembling a runtime against the live service
"""

__all__ = [
    "adapters",
    "auth",
    "catalog",
    "discovery",
    "errors",
    "http",
    "protocol",
    "refs",
    "server",
    "stdio",
    "targets",
    "untrusted",
    "wiring",
]
