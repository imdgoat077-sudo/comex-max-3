"""
Assemble a ready-to-serve Comex MCP server.

Everything the server needs is injected, so the same builder serves production
(via lazy defaults that reach the live agent service) and tests (via fakes). The
defaults import :mod:`agent_service` helpers *lazily* so importing ``comex_mcp``
never drags in FastAPI, Kuzu or a CDP socket.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from comex_mcp.adapters import McpAdapters
from comex_mcp.auth import ClientTokenRegistry
from comex_mcp.discovery import write_discovery_file
from comex_mcp.refs import RefRegistry
from comex_mcp.server import McpServer
from comex_mcp.targets import TargetRegistry

#: Loopback by construction; the MCP surface must never be reachable off-box.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class McpRuntime:
    """A constructed MCP server plus the registries a transport needs."""

    def __init__(
        self,
        *,
        server: McpServer,
        adapters: McpAdapters,
        auth: ClientTokenRegistry,
        targets: TargetRegistry,
        refs: RefRegistry,
        cdp_url: str,
    ) -> None:
        self.server = server
        self.adapters = adapters
        self.auth = auth
        self.targets = targets
        self.refs = refs
        self.cdp_url = cdp_url

    def mint_client(self, name: str, scopes: Optional[list] = None, *, token: Optional[str] = None):
        """Mint a scoped per-client token. The app token is never reused for this."""
        return self.auth.mint(name, scopes=scopes, token=token)


def build_runtime(
    *,
    service_provider: Optional[Callable[[], Any]] = None,
    lease_registry: Any = None,
    context_factory: Optional[Callable[..., Any]] = None,
    provisioner: Any = None,
    cdp_url: Optional[str] = None,
    session_ttl: float = 1800.0,
    now: Optional[Callable[[], float]] = None,
) -> McpRuntime:
    """
    Build the MCP runtime.

    Omitted dependencies default to the live service: ``ComexToolService`` via
    ``agent_service._get_tool_service``, the shared lease registry, and the
    authoritative ``create_tool_execution_context`` factory.
    """
    if service_provider is None:
        service_provider = _default_service_provider
    if cdp_url is None:
        cdp_url = _default_cdp_url()
    if lease_registry is None:
        from nervous.action_policy import get_lease_registry

        lease_registry = get_lease_registry()
    if context_factory is None:
        context_factory = _default_context_factory

    targets = TargetRegistry(now=now)
    refs = RefRegistry()
    auth = ClientTokenRegistry(now=now)
    adapters = McpAdapters(
        service_provider=service_provider,
        targets=targets,
        refs=refs,
        auth=auth,
        lease_registry=lease_registry,
        context_factory=context_factory,
        provisioner=provisioner,
        cdp_url=cdp_url,
        now=now,
        session_ttl=session_ttl,
    )
    server = McpServer(adapters=adapters, now=now)
    return McpRuntime(server=server, adapters=adapters, auth=auth,
                      targets=targets, refs=refs, cdp_url=cdp_url)


# ── lazy production defaults ─────────────────────────────────────────────────

def _default_service_provider() -> Any:
    from agent_service import _get_tool_service

    return _get_tool_service()


def _default_context_factory(**kwargs: Any) -> Any:
    """
    Build an authoritative execution context for one MCP action.

    Uses ``create_tool_execution_context`` directly (not the narrower agent-loop
    helper) so ``timeout_seconds`` and — critically — ``permitted_operations``
    are preserved: the context must be unable to run an operation the tool did
    not declare.
    """
    from nervous.action_policy import get_lease_registry
    from services.tool_service import create_tool_execution_context, get_context_authority

    return create_tool_execution_context(
        task_id=kwargs["task_id"],
        run_id=kwargs.get("run_id"),
        target_tab=kwargs["target_tab"],
        worker_id=kwargs.get("worker_id"),
        worker_token=kwargs.get("worker_token"),
        trusted_server_context=False,
        timeout_seconds=kwargs.get("timeout_seconds"),
        permitted_operations=kwargs.get("permitted_operations"),
        lease_registry=get_lease_registry(),
        context_authority=get_context_authority(),
        agent_id=f"mcp:{kwargs.get('worker_id') or 'client'}",
    )


def _default_cdp_url() -> str:
    try:
        from agent_service import CDP_URL

        return CDP_URL
    except Exception:  # pragma: no cover - agent_service should import cleanly
        import os

        return os.getenv("CDP_URL", "http://127.0.0.1:9222")


def publish_endpoint(*, host: str, port: int, mount_path: str = "/mcp",
                     path: Optional[str] = None) -> str:
    """Write the discovery document for a freshly bound endpoint."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing to advertise a non-loopback MCP host: {host!r}")
    return write_discovery_file(host=host, port=port, mount_path=mount_path, path=path)
