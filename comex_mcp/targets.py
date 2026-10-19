"""
Explicit, non-deterministic tab handles.

MCP 2026-07-28 has no protocol session (axis 1, findings 2/3/29): a server that
needs state must return an explicit handle from a creation call and accept it on
later calls. A handle is a *name, not a capability* (axis 1, finding 43), so it
must be

* non-deterministic (unguessable),
* **bound to the caller** (possession is not authentication — a handle issued to
  client A is rejected for client B),
* expiring, and
* re-resolvable after a client restart via a durable fallback (``url@index``).

This module is pure stdlib and holds no browser state — only a table of handles.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from comex_mcp.errors import ToolExecutionError

DEFAULT_HANDLE_TTL_S = 1800.0


@dataclass
class TabHandle:
    handle: str
    client_id: str
    tab_id: str
    worker_id: str
    lease_token: str
    target_id: Optional[str] = None
    url: Optional[str] = None
    index: int = 0
    session_id: Optional[str] = None
    issued_at: float = 0.0
    expires_at: float = 0.0

    def expired(self, now: float) -> bool:
        return now >= self.expires_at

    def fallback(self) -> str:
        """A durability key a restarted client can present to re-attach."""
        url = self.url or ""
        return f"{url}@{self.index}"

    def public(self) -> Dict[str, object]:
        return {
            "handle": self.handle,
            "tab_id": self.tab_id,
            "target_id": self.target_id,
            "url": self.url,
            "index": self.index,
            "fallback": self.fallback(),
            "expires_at": self.expires_at,
            "session_id": self.session_id,
        }


class TargetRegistry:
    """Server-side table of live, caller-bound tab handles."""

    def __init__(self, *, now: Optional[Callable[[], float]] = None, default_ttl: float = DEFAULT_HANDLE_TTL_S) -> None:
        self._now = now or time.monotonic
        self._default_ttl = float(default_ttl)
        self._handles: Dict[str, TabHandle] = {}

    # ── issuance ────────────────────────────────────────────────────────────
    def issue(
        self,
        *,
        client_id: str,
        tab_id: str,
        worker_id: str,
        lease_token: str,
        target_id: Optional[str] = None,
        url: Optional[str] = None,
        index: int = 0,
        session_id: Optional[str] = None,
        ttl: Optional[float] = None,
    ) -> TabHandle:
        if not client_id or not tab_id or not worker_id or not lease_token:
            raise ToolExecutionError("BACKEND_UNAVAILABLE", "Cannot issue a handle without client, tab, worker and lease.", data={"client_id": client_id})
        now = self._now()
        ttl_s = self._default_ttl if ttl is None else max(0.0, float(ttl))
        handle = TabHandle(
            handle=secrets.token_urlsafe(24),
            client_id=str(client_id),
            tab_id=str(tab_id),
            worker_id=str(worker_id),
            lease_token=str(lease_token),
            target_id=target_id,
            url=url,
            index=int(index),
            session_id=session_id,
            issued_at=now,
            expires_at=now + ttl_s,
        )
        self._handles[handle.handle] = handle
        return handle

    # ── resolution ──────────────────────────────────────────────────────────
    def resolve(self, handle: str, client_id: str) -> TabHandle:
        """
        Return the handle if it exists, is unexpired, **and belongs to the caller**.

        A mismatch is reported exactly like an unknown handle so a hostile local
        process learns nothing from guessing (axis 1, finding 43).
        """
        if not handle or not isinstance(handle, str):
            raise ToolExecutionError("TARGET_NOT_BOUND", "A non-empty `target` handle is required.")
        entry = self._handles.get(handle)
        now = self._now()
        if entry is None:
            raise ToolExecutionError("TARGET_NOT_BOUND", "Unknown tab handle.", data={"target": handle})
        if entry.client_id != str(client_id):
            raise ToolExecutionError(
                "TARGET_NOT_BOUND",
                "That tab handle is not bound to this client.",
                data={"target": handle},
            )
        if entry.expired(now):
            self._handles.pop(handle, None)
            raise ToolExecutionError(
                "TARGET_EXPIRED",
                "That tab handle has expired.",
                data={"target": handle, "fallback": entry.fallback()},
            )
        return entry

    def revoke(self, handle: str) -> bool:
        return self._handles.pop(handle, None) is not None

    def revoke_for_tab(self, tab_id: str) -> int:
        doomed = [h for h, e in self._handles.items() if e.tab_id == tab_id]
        for h in doomed:
            self._handles.pop(h, None)
        return len(doomed)

    def reattach(self, client_id: str, fallback: str) -> Optional[TabHandle]:
        """
        Find a live handle for ``client_id`` matching a ``url@index`` fallback.

        Used when a client restarts and lost its handle string but kept the
        durable fallback. Returns ``None`` when nothing matches.
        """
        if not fallback or "@" not in fallback:
            return None
        url, _, idx = fallback.rpartition("@")
        try:
            index = int(idx)
        except ValueError:
            return None
        now = self._now()
        for entry in self._handles.values():
            if entry.client_id != str(client_id):
                continue
            if entry.expired(now):
                continue
            if entry.url == url and entry.index == index:
                return entry
        return None

    def list_for_client(self, client_id: str) -> List[TabHandle]:
        now = self._now()
        return [e for e in self._handles.values() if e.client_id == str(client_id) and not e.expired(now)]
