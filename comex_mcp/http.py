"""
HTTP transport for the Comex MCP server (streamable HTTP, JSON-RPC over POST).

A plain ASGI callable, so it mounts into the existing FastAPI service without
adding a framework dependency here, and can be exercised in tests with a
hand-rolled scope/receive/send triple.

Security posture (axis 1):

* Loopback only — the caller is expected to be a local code agent.
* Every request must carry a **client token** (``Authorization: Bearer`` or
  ``X-Comex-Client-Token``). The internal app token is not a client credential,
  so it is rejected by the registry.
* A present but foreign ``Origin`` is refused (DNS-rebinding defence). Native
  clients send no ``Origin`` and are allowed.
* The credential names the client; nothing else does. There is no session id.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import Response

from comex_mcp.adapters import RequestContext
from comex_mcp.errors import ToolExecutionError
from comex_mcp.protocol import (
    INVALID_REQUEST,
    PARSE_ERROR,
    error_response,
)
from comex_mcp.wiring import McpRuntime

#: Origins accepted, when an Origin header is present at all.
_LOOPBACK_ORIGIN_PREFIXES = ("http://localhost", "http://127.0.0.1", "https://localhost", "http://[::1]")


def _allowed_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True  # native agent clients do not send Origin
    return any(origin.startswith(p) for p in _LOOPBACK_ORIGIN_PREFIXES)


def _bearer(headers: Dict[str, str]) -> Optional[str]:
    raw = headers.get("authorization") or ""
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return headers.get("x-comex-client-token")


def make_asgi_app(runtime: McpRuntime) -> Callable[..., Awaitable[None]]:
    """Return an ASGI callable serving one MCP runtime."""

    async def app(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        method = scope.get("method", "GET").upper()

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}

        async def reply(status: int, body: Any, extra: Optional[List[tuple]] = None) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            base = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
            base += [(k if isinstance(k, bytes) else k.encode(),
                      v if isinstance(v, bytes) else v.encode()) for k, v in (extra or [])]
            await send({"type": "http.response.start", "status": status, "headers": base})
            await send({"type": "http.response.body", "body": payload})

        if method not in ("POST",):
            await reply(405, error_response(None, INVALID_REQUEST, "Use POST for MCP JSON-RPC."),
                        [(b"allow", b"POST")])
            return

        if not _allowed_origin(headers.get("origin")):
            await reply(403, error_response(None, INVALID_REQUEST, "Origin not allowed."))
            return

        # 1. Authenticate before parsing the body — the credential is the only state.
        try:
            credential = runtime.auth.verify(_bearer(headers))
        except ToolExecutionError as exc:
            await reply(401, {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32001, "message": exc.message, "data": exc.to_structured()}})
            return

        ctx = RequestContext(
            client_id=credential.client_id,
            client_name=credential.client_name,
            scopes=set(credential.scopes),
            credential=credential,
        )

        # 2. Read the body.
        body = b""
        while True:
            event = await receive()
            if event["type"] == "http.request":
                body += event.get("body", b"")
                if not event.get("more_body"):
                    break
            elif event["type"] == "http.disconnect":
                return

        text = body.decode("utf-8", "replace").strip()
        if not text:
            await reply(400, error_response(None, PARSE_ERROR, "Empty request body."))
            return

        try:
            decoded = json.loads(text)
        except (ValueError, TypeError) as exc:
            await reply(400, error_response(None, PARSE_ERROR, f"Parse error: {exc}"))
            return

        # 3. Dispatch (batch aware). Notifications produce no envelope.
        if isinstance(decoded, list):
            responses = []
            for message in decoded:
                result = await runtime.server.handle(message, ctx)
                if result.response is not None:
                    responses.append(result.response)
            if not responses:
                await reply(202, {})
                return
            await reply(200, responses)
            return

        result = await runtime.server.handle(decoded, ctx)
        if result.response is None:
            await reply(202, {})
            return
        await reply(200, result.response)

    return app


def mount_fastapi(app: Any, runtime: McpRuntime, *, mount_path: str = "/mcp",
                  on_bind: Optional[Callable[[], None]] = None) -> None:
    """
    Mount the MCP endpoint onto an existing FastAPI/Starlette app.

    The MCP surface is a single POST path. ``on_bind`` (e.g. writing the
    discovery file once the socket is known) is invoked on startup.
    """
    asgi = make_asgi_app(runtime)

    async def _endpoint(request: Request):  # pragma: no cover - exercised via the ASGI app

        scope = request.scope
        chunks: List[bytes] = []
        captured = {"status": 200, "headers": []}

        async def send(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["headers"] = message["headers"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await asgi(scope, request.receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in captured["headers"]}
        headers.pop("content-length", None)
        return Response(content=b"".join(chunks), status_code=captured["status"],
                        headers=headers)

    app.add_api_route(mount_path, _endpoint, methods=["POST"])
    if on_bind is not None:
        # `add_event_handler` is gone from recent FastAPI; `on_event` is the
        # form the rest of the service already uses.
        app.on_event("startup")(on_bind)


def client_token_files(names: List[str]) -> Dict[str, str]:
    """Absolute path of the token file a stdio shim reads for each client name."""
    import os

    from comex_mcp.discovery import default_dir

    base = os.path.join(default_dir(), "tokens")
    return {n: os.path.join(base, f"{n}.token") for n in names}
