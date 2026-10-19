"""
Comex browser-control MCP server — the JSON-RPC dispatcher.

This is the piece that turns :mod:`comex_mcp.adapters` into a servable MCP
endpoint. It is deliberately **stdlib-only and transport-free** so the same
dispatcher backs both the HTTP mount and the stdio shim, and so it can be tested
without a browser, a socket, or a running agent service.

Wire rules enforced here (axis 1; see :mod:`comex_mcp.protocol`):

* **Stateless.** No ``initialize`` is *required*. Every request carries its own
  protocol version in ``_meta``. A version we do not speak is answered with
  ``-32022`` and the full ``supported`` list so the client self-heals.
* **Dual-era.** A client that still sends a legacy ``initialize`` (the official
  Python SDK does) gets a legacy-shaped result and is then served normally.
* **Two error channels.** Protocol faults are JSON-RPC ``error`` objects; tool
  failures are ``isError: true`` results carrying a cause and a recovery step.
* **No connection state.** The credential is the only per-caller state, and it
  arrives on every call. There is no session id to forget.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from comex_mcp.adapters import AdapterOutcome, McpAdapters, RequestContext
from comex_mcp.catalog import TOOLS, TOOL_NAMES, tools_list_document
from comex_mcp.errors import ToolExecutionError
from comex_mcp.protocol import (
    ALL_ACCEPTED_VERSIONS,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    LATEST_PROTOCOL_VERSION,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SERVER_CAPABILITIES,
    SERVER_INFO,
    SERVER_INSTRUCTIONS,
    canonical_json,
    error_response,
    extract_requested_version,
    is_legacy_version,
    negotiate_version,
    result_response,
    supported_versions_document,
    tool_result,
    unsupported_version_error,
)

#: Tools the dispatcher knows how to route, mapped to their adapter method name.
_TOOL_ADAPTERS: Dict[str, str] = {
    "act": "act",
    "run": "run",
    "session": "session",
    "snapshot": "snapshot",
    "tab": "tab",
}

#: Required top-level keys per tool, mirroring the ``required`` list in the
#: published ``inputSchema``. A cheap pre-flight so a malformed call fails with a
#: named cause before any browser work starts (the adapter still validates the rest).
_REQUIRED_KEYS: Dict[str, tuple[str, ...]] = {
    "act": ("target",),
    "run": ("target", "steps"),
    "session": ("target",),
    "snapshot": ("target",),
    "tab": ("target", "action"),
}

#: Tools that need at least one of a set of keys (mirrors an ``anyOf`` in the schema).
_ANY_OF_KEYS: Dict[str, tuple[str, ...]] = {
    "act": ("actions", "fields"),
}


@dataclass
class DispatchResult:
    """A single JSON-RPC envelope to write back, or ``None`` for a notification."""

    response: Optional[Dict[str, Any]]
    http_status: int = 200


class McpServer:
    """Routes JSON-RPC messages to the five adapters over an explicit credential."""

    def __init__(
        self,
        *,
        adapters: McpAdapters,
        now: Optional[Callable[[], float]] = None,
        server_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._adapters = adapters
        self._now = now or time.monotonic
        self._server_info = dict(server_info or SERVER_INFO)

    # ── public entry points ─────────────────────────────────────────────────
    async def handle(self, message: Any, ctx: RequestContext) -> DispatchResult:
        """
        Handle one decoded JSON-RPC message. Never raises: every failure is
        returned as an envelope, so a transport can always write a response.
        """
        if not isinstance(message, dict):
            return DispatchResult(error_response(None, INVALID_REQUEST, "Request must be a JSON object."))

        request_id = message.get("id")
        is_notification = "id" not in message

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return DispatchResult(error_response(request_id, INVALID_REQUEST, "Missing or invalid `method`."))

        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return DispatchResult(error_response(request_id, INVALID_PARAMS, "`params` must be an object."))

        # Notifications are fire-and-forget: act (or ignore) but never answer.
        if is_notification:
            return DispatchResult(None)

        # Version negotiation — modern clients only (legacy `initialize` carries
        # its own version in params and is exempted below).
        if method != "initialize":
            requested = extract_requested_version(message)
            negotiated = negotiate_version(requested)
            if negotiated is None:
                return DispatchResult(unsupported_version_error(requested, request_id))
            legacy = is_legacy_version(requested)
        else:
            legacy = True

        try:
            if method == "initialize":
                return DispatchResult(self._handle_initialize(request_id, message))
            if method == "server/discover":
                return DispatchResult(result_response(request_id, self._discover(legacy=legacy)))
            if method == "tools/list":
                return DispatchResult(result_response(request_id, self._list_tools(legacy=legacy)))
            if method == "tools/call":
                return DispatchResult(await self._call_tool(request_id, params, ctx, legacy=legacy))
            if method in ("ping", "health"):
                return DispatchResult(result_response(request_id, {"ok": True}))
            return DispatchResult(
                error_response(request_id, METHOD_NOT_FOUND, f"Method not found: {method}.")
            )
        except ToolExecutionError as exc:
            # A tool-layer failure surfaced outside a tool call (e.g. scope check).
            return DispatchResult(self._tool_error(request_id, exc, legacy=legacy))
        except Exception as exc:  # pragma: no cover - last-resort guard
            return DispatchResult(
                error_response(request_id, INTERNAL_ERROR, f"Internal error: {type(exc).__name__}: {exc}")
            )

    async def handle_raw(self, raw: str, ctx: RequestContext) -> DispatchResult:
        """Handle a raw JSON string. Parse failures become ``-32700``."""
        import json

        try:
            message = json.loads(raw)
        except (ValueError, TypeError) as exc:
            return DispatchResult(error_response(None, PARSE_ERROR, f"Parse error: {exc}"))
        return await self.handle(message, ctx)

    # ── method handlers ─────────────────────────────────────────────────────
    def _discover(self, *, legacy: bool) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "serverInfo": self._server_info,
            "capabilities": SERVER_CAPABILITIES,
            "instructions": SERVER_INSTRUCTIONS,
            "protocolVersions": supported_versions_document(),
            "protocolVersion": LATEST_PROTOCOL_VERSION,
        }
        if not legacy:
            body["resultType"] = "complete"
        return body

    def _handle_initialize(self, request_id: Any, message: Dict[str, Any]) -> Dict[str, Any]:
        """
        Legacy handshake. We accept any legacy version we list, and answer in the
        legacy shape (no ``resultType``) because such a client predates it.
        """
        requested = extract_requested_version(message) or LATEST_PROTOCOL_VERSION
        if requested not in ALL_ACCEPTED_VERSIONS:
            return unsupported_version_error(requested, request_id)
        result = {
            "protocolVersion": requested,
            "capabilities": SERVER_CAPABILITIES,
            "serverInfo": self._server_info,
            "instructions": SERVER_INSTRUCTIONS,
        }
        return result_response(request_id, result)

    def _list_tools(self, *, legacy: bool) -> Dict[str, Any]:
        document = tools_list_document()
        if legacy:
            return document
        out = dict(document)
        out.setdefault("resultType", "complete")
        return out

    async def _call_tool(
        self,
        request_id: Any,
        params: Dict[str, Any],
        ctx: RequestContext,
        *,
        legacy: bool,
    ) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOL_ADAPTERS:
            return error_response(
                request_id,
                INVALID_PARAMS,
                f"Unknown tool: {name!r}.",
                {"allowed": TOOL_NAMES},
            )

        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return error_response(request_id, INVALID_PARAMS, "`arguments` must be an object.")

        missing = [k for k in _REQUIRED_KEYS.get(name, ()) if k not in arguments]
        # `tab` legitimately allows an empty target for new/list.
        if name == "tab" and arguments.get("action") in ("new", "list"):
            missing = [k for k in missing if k != "target"]
        if missing:
            return error_response(
                request_id,
                INVALID_PARAMS,
                f"{name}: missing required argument(s): {', '.join(missing)}.",
                {"required": list(_REQUIRED_KEYS.get(name, ()))},
            )
        any_of = _ANY_OF_KEYS.get(name)
        if any_of and not any(k in arguments for k in any_of):
            return error_response(
                request_id,
                INVALID_PARAMS,
                f"{name}: at least one of {', '.join(any_of)} is required.",
                {"anyOf": list(any_of)},
            )

        method = getattr(self._adapters, _TOOL_ADAPTERS[name], None)
        if method is None:  # pragma: no cover - catalog and dispatcher disagree
            return error_response(request_id, INTERNAL_ERROR, f"Adapter for '{name}' is not implemented.")

        try:
            outcome: AdapterOutcome = await method(ctx, arguments)
        except ToolExecutionError as exc:
            return self._tool_error(request_id, exc, legacy=legacy)

        # Every tool's outputSchema declares `ok` as required, and real MCP
        # clients validate structuredContent against it. Guarantee it here so no
        # adapter can return an invalid result by omission (the real SDK rejects
        # such a result outright — see scripts/mcp_http_smoke.py).
        structured = dict(outcome.structured)
        structured.setdefault("ok", True)

        return result_response(
            request_id,
            tool_result(
                structured=structured,
                text_blocks=outcome.text,
                is_error=False,
                legacy=legacy,
                extra_content=outcome.extra_content or None,
            ),
        )

    @staticmethod
    def _tool_error(request_id: Any, exc: ToolExecutionError, *, legacy: bool) -> Dict[str, Any]:
        return result_response(
            request_id,
            tool_result(
                structured=exc.to_structured(),
                text_blocks=[exc.to_text()],
                is_error=True,
                legacy=legacy,
            ),
        )

    # ── discovery helpers ───────────────────────────────────────────────────
    def deterministic_tools_digest(self) -> str:
        """A stable digest of the tool catalog, for drift tests and cache keys."""
        return canonical_json(TOOLS)


def new_request_id() -> str:
    return f"req_{secrets.token_hex(6)}"