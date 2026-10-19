"""
Per-client authorization for the Comex MCP server.

Axis 1 (findings 40/42/44) and axis 4 (finding 20/21): the single master secret
``COMEX_INTERNAL_APP_TOKEN`` *is* the authority to touch the browser. It must
never be handed to a client. Instead the MCP layer mints per-client scoped
tokens on the ``/agent/cursor/notify`` precedent (a scoped context token, not the
app token), verifies them on every request, and never forwards them anywhere
(no token passthrough).

A credential is a token string plus a server-side record. Possession of a token
is authentication for *that client only*; it does not grant another client's
handles.
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

from comex_mcp.errors import ToolExecutionError

DEFAULT_TOKEN_TTL_S = 12 * 3600.0

#: Scopes the adapters check before running. One per tool.
KNOWN_SCOPES: Set[str] = {"session", "tab", "snapshot", "act", "run"}


@dataclass
class ClientCredential:
    token: str
    client_id: str
    client_name: str
    scopes: Set[str] = field(default_factory=set)
    issued_at: float = 0.0
    expires_at: float = 0.0

    def expired(self, now: float) -> bool:
        return now >= self.expires_at

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def _app_token() -> str:
    return (os.getenv("COMEX_INTERNAL_APP_TOKEN") or "").strip()


class ClientTokenRegistry:
    """Mints and verifies per-client scoped tokens. Never stores the app token."""

    def __init__(self, *, now: Optional[Callable[[], float]] = None, default_ttl: float = DEFAULT_TOKEN_TTL_S) -> None:
        self._now = now or time.monotonic
        self._default_ttl = float(default_ttl)
        self._creds: Dict[str, ClientCredential] = {}

    def mint(
        self,
        client_name: str,
        *,
        scopes: Optional[List[str]] = None,
        ttl: Optional[float] = None,
        client_id: Optional[str] = None,
        token: Optional[str] = None,
    ) -> ClientCredential:
        name = (client_name or "").strip() or "unknown-client"
        granted = set(scopes) if scopes is not None else set(KNOWN_SCOPES)
        unknown = granted - KNOWN_SCOPES
        if unknown:
            raise ToolExecutionError("SCOPE_DENIED", f"Unknown scope(s): {sorted(unknown)}.")
        app = _app_token()
        if token and isinstance(token, str) and token.strip() and token.strip() != app:
            chosen_token = token.strip()
        else:
            while True:
                chosen_token = secrets.token_urlsafe(32)
                # Defence in depth: never mint anything equal to the master secret.
                if chosen_token != app and chosen_token not in self._creds:
                    break
        now = self._now()
        ttl_s = self._default_ttl if ttl is None else max(0.0, float(ttl))
        cred = ClientCredential(
            token=chosen_token,
            client_id=client_id or f"cli_{secrets.token_hex(6)}",
            client_name=name,
            scopes=granted,
            issued_at=now,
            expires_at=now + ttl_s,
        )
        self._creds[chosen_token] = cred
        return cred

    def verify(self, token: Optional[str]) -> ClientCredential:
        """
        Validate a bearer token. Fails closed on missing, unknown, expired, or
        app-token tokens (the app token is not, and never becomes, a client token).
        """
        if not token or not isinstance(token, str):
            raise ToolExecutionError("UNAUTHORIZED", "Missing client token.")
        candidate = token.strip()
        if candidate and candidate == _app_token():
            # Never accept the master secret as a client credential.
            raise ToolExecutionError("UNAUTHORIZED", "The internal application token is not a client credential.")
        cred = self._creds.get(candidate)
        if cred is None:
            raise ToolExecutionError("UNAUTHORIZED", "Unknown or revoked client token.")
        if cred.expired(self._now()):
            self._creds.pop(candidate, None)
            raise ToolExecutionError("UNAUTHORIZED", "Client token expired.")
        return cred

    def revoke(self, token: str) -> bool:
        return self._creds.pop(token, None) is not None

    def revoke_client(self, client_id: str) -> int:
        doomed = [t for t, c in self._creds.items() if c.client_id == client_id]
        for t in doomed:
            self._creds.pop(t, None)
        return len(doomed)

    def require_scope(self, cred: ClientCredential, scope: str) -> None:
        if not cred.has_scope(scope):
            raise ToolExecutionError(
                "SCOPE_DENIED",
                f"Client '{cred.client_name}' is not scoped for '{scope}'.",
                data={"scope": scope, "granted": sorted(cred.scopes)},
            )
