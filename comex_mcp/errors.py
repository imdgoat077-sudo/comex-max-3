"""
Tool-execution errors for the Comex MCP server.

Axis 1, finding 27: two error channels exist and they must not be confused.

* A **protocol error** (unknown tool, malformed request) is a JSON-RPC ``error``.
* A **tool execution error** is a normal result with ``isError: true``. It must
  name its cause and its recovery so a model can self-correct in the same turn
  instead of spending another inference round. It must never be a bare traceback.

Every adapter raises :class:`ToolExecutionError`; the server turns it into an
``isError`` result. Nothing here leaks a stack trace to the client.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

#: Named causes, paired with the one recovery step a client should take.
#: Keys are stable machine-readable tokens (the service's own error codes are
#: reused verbatim so the two layers agree on vocabulary).
CAUSE_RECOVERY: Dict[str, str] = {
    # ComexToolService error codes
    "UNAUTHORIZED": "Re-authenticate this client; the handle or token is not authorized for this target.",
    "TARGET_RESOLUTION_FAILED": "Open or select a tab with the `tab` tool and use the returned handle.",
    "CANONICAL_TARGET_MISMATCH": "The tab changed under the lease. Call `tab` with action=list, select the tab again, and retry.",
    "DEADLINE_EXCEEDED": "Retry with a larger timeout_ms, or split the action into smaller steps.",
    "CANCELLED": "Re-issue the call; the previous request was cancelled.",
    "OPERATION_FAILED": "Retry once; if it persists, take a fresh `snapshot` and act on current refs.",
    "VALIDATION_ERROR": "Fix the arguments to match the tool inputSchema and retry.",
    "ACTION_BLOCKED": "The nervous system blocked the dispatch (overlay, off-screen, duplicated or unstable target). Take a fresh `snapshot` and act on a current ref.",
    "NOT_IMPLEMENTED": "This capability is not built in this server yet.",
    # MCP-layer causes
    "STALE_REF": "Call `snapshot` again and act on a ref from the current tree.",
    "ELEMENT_NOT_FOUND": "Call `snapshot` again and target a ref that exists now.",
    "NO_OP": "The action changed nothing. Re-check the ref and the page with a fresh `snapshot`.",
    "TARGET_NOT_BOUND": "That handle is unknown, expired, or was issued to a different client. Call `tab`/`session` to get a handle bound to this client.",
    "TARGET_EXPIRED": "The handle expired. Re-attach with `tab` action=select (fallback `url@index`) or start a new `session`.",
    "BACKEND_UNAVAILABLE": "The Comex browser service is not reachable. Make sure the Comex app is running, then retry.",
    "SCOPE_DENIED": "This client token is not scoped for that tool. Use a token that includes the required scope.",
    "NO_SESSION": "Start a run with the `session` tool (op=start) before acting.",
    "UNKNOWN_TOOL": "Use one of the tool names from `tools/list`.",
}


class ToolExecutionError(Exception):
    """A self-correctable tool failure carrying a named cause and a recovery step."""

    def __init__(
        self,
        cause: str,
        message: str,
        *,
        recovery: Optional[str] = None,
        retryable: bool = False,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.cause = str(cause)
        self.message = str(message)
        self.recovery = recovery or CAUSE_RECOVERY.get(self.cause, "Retry once; if it persists, take a fresh `snapshot`.")
        self.retryable = bool(retryable)
        self.data = dict(data or {})

    def to_structured(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "cause": self.cause,
            "message": self.message,
            "recovery": self.recovery,
            "retryable": self.retryable,
        }
        if self.data:
            payload["details"] = self.data
        return payload

    def to_text(self) -> str:
        return f"[{self.cause}] {self.message}\nRecovery: {self.recovery}"


def from_tool_result(res: Any) -> ToolExecutionError:
    """
    Map a failed ``ToolResult`` from :mod:`services.tool_service` onto a
    :class:`ToolExecutionError`, preserving the service's error code as the cause.
    """
    code = getattr(res, "error_code", None)
    code_val = code.value if hasattr(code, "value") else (str(code) if code is not None else "OPERATION_FAILED")
    message = getattr(res, "error_message", None) or "operation failed"
    retryable = bool(getattr(res, "retryable", False))
    evidence = getattr(res, "evidence", None)
    data: Dict[str, Any] = {}
    if isinstance(evidence, dict) and evidence:
        data["evidence"] = evidence
    return ToolExecutionError(code_val, str(message), retryable=retryable, data=data)
