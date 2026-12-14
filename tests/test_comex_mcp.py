"""
Tests for the Comex browser-control MCP server (``comex_mcp``).

These are the tests the original implementation never wrote. They run with a
fake ``ComexToolService`` and a fake lease registry, so they touch no browser, no
CDP port and no network — the dispatcher is pure.

Covered here:
* the wire contract (version negotiation ``-32022``, dual-era ``initialize``,
  deterministic ``tools/list``, the two error channels)
* authorization (per-client tokens, the app token is never a credential, scopes)
* tab-handle safety (caller binding, expiry, re-attach fallback)
* the read/act path (bounded a11y snapshot with ``eN`` refs, batched act,
  and a no-op that is reported as ``no-op`` rather than ``success``)
"""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

import pytest

from comex_mcp.adapters import McpAdapters, RequestContext
from comex_mcp.auth import ClientTokenRegistry, KNOWN_SCOPES
from comex_mcp.discovery import read_discovery_file, write_discovery_file
from comex_mcp.errors import ToolExecutionError
from comex_mcp.protocol import (
    LATEST_PROTOCOL_VERSION,
    META_PROTOCOL_VERSION_KEY,
    UNSUPPORTED_PROTOCOL_VERSION,
    canonical_json,
)
from comex_mcp.refs import RefRegistry
from comex_mcp.server import McpServer
from comex_mcp.targets import TargetRegistry
from comex_mcp.untrusted import fence

# ── fakes ────────────────────────────────────────────────────────────────────

AX_TREE = [
    {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Test Page"},
     "childIds": ["2", "3"], "backendDOMNodeId": 1, "properties": []},
    {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Submit"},
     "childIds": [], "backendDOMNodeId": 42, "properties": []},
    {"nodeId": "3", "role": {"value": "textbox"}, "name": {"value": "Search"},
     "childIds": [], "backendDOMNodeId": 43, "properties": [{"name": "value", "value": {"value": ""}}]},
]

#: The same page after a click that really changed something (one new link).
AX_TREE_CHANGED = AX_TREE + [
    {"nodeId": "4", "role": {"value": "link"}, "name": {"value": "Results"},
     "childIds": [], "backendDOMNodeId": 44, "properties": []},
]


class FakeResult:
    def __init__(self, data=None, *, success=True, error_code=None, error_message=None, retryable=False):
        self.data = data if data is not None else {}
        self.success = success
        self.error_code = error_code
        self.error_message = error_message
        self.retryable = retryable


class FakeService:
    """A stand-in for ComexToolService: records calls, returns canned results."""

    def __init__(self, *, ax_tree=None, page_changed=True, fail_click=None, click_tree=None):
        self.ax_tree = ax_tree if ax_tree is not None else AX_TREE
        self.page_changed = page_changed
        self.fail_click = fail_click
        #: When set, a click swaps the page's tree, so a structural delta exists.
        self.click_tree = click_tree
        self.calls = []

    async def cdp(self, context, method, params=None):
        self.calls.append(("cdp", method))
        if method == "Accessibility.getFullAXTree":
            return FakeResult({"nodes": self.ax_tree})
        if method == "DOM.resolveNode":
            return FakeResult({"object": {"objectId": "obj-1"}})
        if method == "Runtime.callFunctionOn":
            return FakeResult({"result": {"value": "tok"}})
        return FakeResult({})

    async def click(self, context, selector):
        self.calls.append(("click", selector))
        if self.fail_click:
            return FakeResult(success=False, error_code=self.fail_click,
                              error_message="no such element", retryable=False)
        if self.click_tree is not None:
            self.ax_tree = self.click_tree
        return FakeResult({"page_changed": self.page_changed, "selector": selector})

    async def type(self, context, selector, text, clear_first=True, submit=False):
        self.calls.append(("type", selector, text))
        return FakeResult({"page_changed": self.page_changed, "typed": text})

    async def select_option(self, context, selector, value):
        return FakeResult({"page_changed": self.page_changed})

    async def press_keys(self, context, keys=None, text=None, **kw):
        self.calls.append(("press_keys", tuple(keys or ())))
        return FakeResult({"page_changed": self.page_changed})

    async def scroll(self, context, delta_y=0, delta_x=0, selector=None, **kw):
        # Record the selector: a ref/role-scoped scroll must scroll *that* element.
        self.calls.append(("scroll", selector))
        return FakeResult({"page_changed": self.page_changed})

    async def wait_for(self, context, condition, timeout_ms=5000):
        return FakeResult({"page_changed": self.page_changed})

    async def navigate(self, context, url):
        self.calls.append(("navigate", url))
        return FakeResult({"page_changed": True, "url": url})


class FakeLease:
    def __init__(self, worker_id, tab_id):
        self.worker_id = worker_id
        self.tab_id = tab_id
        self.lease_token = f"lease_{worker_id}"


class FakeLeaseRegistry:
    """Mimics ServerTabLeaseRegistry: trusted-issuer and trusted-caller gated."""

    def __init__(self):
        self.leases = {}

    def acquire_lease(self, *, worker_id, tab_id, cdp_ws_url=None, canonical_target_id=None,
                      ttl_seconds=None, trusted_issuer=False, metadata=None):
        if not trusted_issuer:
            raise PermissionError("leases require a trusted issuer")
        if worker_id in self.leases and self.leases[worker_id].tab_id != tab_id:
            raise PermissionError("tab already leased")
        self.leases[worker_id] = FakeLease(worker_id, tab_id)
        return self.leases[worker_id]

    def revoke_lease(self, worker_id, tab_id=None, trusted_caller=False):
        if not trusted_caller:
            raise PermissionError("revocation requires a trusted caller")
        return self.leases.pop(worker_id, None) is not None


class FakeProvisioner:
    def __init__(self):
        self.opened = []
        self.closed = []

    async def open(self, *, tab_id, url, label):
        self.opened.append((tab_id, url, label))
        return {"tab_id": tab_id, "target_id": f"tgt-{tab_id}", "ws_url": f"ws://127.0.0.1/{tab_id}", "url": url}

    async def describe(self, tab_id):
        return None

    async def close(self, tab_id):
        self.closed.append(tab_id)

    async def list_tabs(self):
        return []


def fake_context_factory(**kwargs):
    return SimpleNamespace(**kwargs)


def make_env(tmp_path, **svc_kwargs):
    service = FakeService(**svc_kwargs)
    leases = FakeLeaseRegistry()
    targets = TargetRegistry()
    refs = RefRegistry(spill_dir=str(tmp_path / "spill"))
    auth = ClientTokenRegistry()
    provisioner = FakeProvisioner()
    adapters = McpAdapters(
        service_provider=lambda: service,
        targets=targets,
        refs=refs,
        auth=auth,
        lease_registry=leases,
        context_factory=fake_context_factory,
        provisioner=provisioner,
    )
    server = McpServer(adapters=adapters)
    return SimpleNamespace(service=service, leases=leases, targets=targets, refs=refs,
                           auth=auth, provisioner=provisioner, adapters=adapters, server=server)


def ctx_for(cred, scopes=None):
    return RequestContext(
        client_id=cred.client_id,
        client_name=cred.client_name,
        scopes=set(KNOWN_SCOPES if scopes is None else scopes),
    )


async def rpc(server, ctx, method, params=None, *, rid=1, version=LATEST_PROTOCOL_VERSION):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    merged = dict(params) if isinstance(params, dict) else {}
    if params is not None and not isinstance(params, dict):
        merged = {}
    if version is not None:
        meta = dict(merged.get("_meta") or {})
        meta.setdefault(META_PROTOCOL_VERSION_KEY, version)
        merged["_meta"] = meta
    if merged or params is not None:
        msg["params"] = merged
    return (await server.handle(msg, ctx)).response


# ── wire contract ────────────────────────────────────────────────────────────

async def test_tools_list_is_byte_identical_across_calls_and_servers(tmp_path):
    a = make_env(tmp_path)
    b = make_env(tmp_path)
    ctx = ctx_for(a.auth.mint("claude-code"))
    first = await rpc(a.server, ctx, "tools/list")
    second = await rpc(a.server, ctx, "tools/list")
    other = await rpc(b.server, ctx_for(b.auth.mint("cursor")), "tools/list")
    assert canonical_json(first["result"]) == canonical_json(second["result"])
    assert canonical_json(first["result"]) == canonical_json(other["result"])


async def test_tools_list_has_exactly_five_tools_each_with_schemas(tmp_path):
    env = make_env(tmp_path)
    result = (await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/list"))["result"]
    names = [t["name"] for t in result["tools"]]
    assert names == ["act", "run", "session", "snapshot", "tab"]
    for tool in result["tools"]:
        assert tool["inputSchema"]["type"] == "object"
        assert "outputSchema" in tool


async def test_unsupported_version_returns_32022_with_supported_list(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/list", version="1999-01-01")
    assert "result" not in resp
    assert resp["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert resp["error"]["data"]["requested"] == "1999-01-01"
    assert LATEST_PROTOCOL_VERSION in resp["error"]["data"]["supported"]


async def test_missing_version_is_served_as_latest(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/list", version=None)
    assert "error" not in resp
    assert resp["result"]["resultType"] == "complete"


async def test_legacy_initialize_returns_legacy_shape_then_serves(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("cursor"))
    init = await rpc(env.server, ctx, "initialize",
                     {"protocolVersion": "2025-06-18", "capabilities": {}},
                     version=None)
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert "resultType" not in init["result"]  # legacy clients do not understand it
    listed = await rpc(env.server, ctx, "tools/list", version="2025-06-18")
    assert len(listed["result"]["tools"]) == 5


async def test_server_discover_lists_protocol_versions(tmp_path):
    env = make_env(tmp_path)
    result = (await rpc(env.server, ctx_for(env.auth.mint("x")), "server/discover"))["result"]
    assert result["serverInfo"]["name"] == "comex-mcp"
    assert LATEST_PROTOCOL_VERSION in result["protocolVersions"]


async def test_unknown_method_is_a_protocol_error(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "does/not/exist")
    assert resp["error"]["code"] == -32601


async def test_unknown_tool_is_a_protocol_error(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/call",
                     {"name": "launch_missiles", "arguments": {}})
    assert resp["error"]["code"] == -32602
    assert "launch_missiles" in resp["error"]["message"]


async def test_missing_required_argument_is_a_protocol_error(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/call",
                     {"name": "snapshot", "arguments": {}})
    assert resp["error"]["code"] == -32602
    assert "target" in resp["error"]["message"]


async def test_act_requires_actions_or_fields(tmp_path):
    env = make_env(tmp_path)
    resp = await rpc(env.server, ctx_for(env.auth.mint("x")), "tools/call",
                     {"name": "act", "arguments": {"target": "h"}})
    assert resp["error"]["code"] == -32602
    assert "actions" in resp["error"]["message"] and "fields" in resp["error"]["message"]


async def test_notification_produces_no_response(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    resp = (await env.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, ctx)).response
    assert resp is None


async def test_parse_error_is_minus_32700(tmp_path):
    env = make_env(tmp_path)
    resp = (await env.server.handle_raw("{not json", ctx_for(env.auth.mint("x")))).response
    assert resp["error"]["code"] == -32700


# ── the two error channels ───────────────────────────────────────────────────

async def test_tool_execution_failure_is_iserror_result_not_protocol_error(tmp_path):
    env = make_env(tmp_path, fail_click="ELEMENT_NOT_FOUND")
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    snapshot = await rpc(env.server, ctx, "tools/call",
                         {"name": "snapshot", "arguments": {"target": handle}})
    assert snapshot["result"]["isError"] is False

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {"target": handle,
                                                   "actions": [{"op": "click", "ref": "e1"}]}})
    assert "error" not in resp, "tool failures must not be JSON-RPC errors"
    result = resp["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["cause"] == "ELEMENT_NOT_FOUND"
    assert result["structuredContent"]["recovery"]


async def test_scope_denied_when_client_lacks_the_scope(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("readonly", scopes=["snapshot"]), scopes=["snapshot"])
    resp = await rpc(env.server, ctx, "tools/call", {"name": "act", "arguments": {"target": "h", "actions": [{"op": "click"}]}})
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["cause"] == "SCOPE_DENIED"


# ── authorization ────────────────────────────────────────────────────────────

async def test_app_token_is_never_a_client_credential(tmp_path, monkeypatch):
    monkeypatch.setenv("COMEX_INTERNAL_APP_TOKEN", "super-secret-app-token")
    registry = ClientTokenRegistry()
    registry.mint("x")
    with pytest.raises(ToolExecutionError) as exc:
        registry.verify("super-secret-app-token")
    assert exc.value.cause == "UNAUTHORIZED"


async def test_expired_client_token_is_rejected(tmp_path):
    clock = [1000.0]
    registry = ClientTokenRegistry(now=lambda: clock[0], default_ttl=10.0)
    cred = registry.mint("x")
    clock[0] += 11.0
    with pytest.raises(ToolExecutionError) as exc:
        registry.verify(cred.token)
    assert exc.value.cause == "UNAUTHORIZED"


async def test_unknown_client_token_is_rejected():
    registry = ClientTokenRegistry()
    with pytest.raises(ToolExecutionError):
        registry.verify("not-a-real-token")


# ── tab-handle safety ────────────────────────────────────────────────────────

async def test_handle_is_bound_to_the_issuing_client(tmp_path):
    env = make_env(tmp_path)
    alice = ctx_for(env.auth.mint("alice"))
    handle = await open_tab(env, alice)
    mallory = ctx_for(env.auth.mint("mallory"))
    resp = await rpc(env.server, mallory, "tools/call",
                     {"name": "snapshot", "arguments": {"target": handle}})
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["cause"] == "TARGET_NOT_BOUND"


async def test_expired_handle_reports_target_expired(tmp_path):
    clock = [0.0]
    targets = TargetRegistry(now=lambda: clock[0], default_ttl=10.0)
    handle = targets.issue(client_id="c1", tab_id="t1", worker_id="w1",
                           lease_token="lease", url="https://x/", index=2)
    clock[0] += 11.0
    with pytest.raises(ToolExecutionError) as exc:
        targets.resolve(handle.handle, "c1")
    assert exc.value.cause == "TARGET_EXPIRED"
    assert exc.value.data["fallback"] == "https://x/@2"


async def test_handle_reattaches_by_url_index_fallback(tmp_path):
    targets = TargetRegistry()
    targets.issue(client_id="c1", tab_id="t1", worker_id="w1",
                  lease_token="lease", url="https://example.com/", index=1)
    found = targets.reattach("c1", "https://example.com/@1")
    assert found is not None and found.tab_id == "t1"
    assert targets.reattach("c2", "https://example.com/@1") is None, "a fallback must not cross clients"


# ── read path: snapshot ──────────────────────────────────────────────────────

async def test_snapshot_renders_refs_and_fences_untrusted_text(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    result = resp["result"]
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert structured["generation"]
    refs = {r["ref"]: r["role"] for r in structured["refs"]}
    assert refs.get("e1") == "button" and refs.get("e2") == "textbox"
    # page text must arrive fenced as untrusted data with a nonce
    text = result["content"][0]["text"]
    assert "UNTRUSTED SNAPSHOT START" in text and "END" in text
    # ...and the ref index must be addressable from it (V3: the text view keeps the
    # refs, but must not re-render the indented tree that structuredContent already
    # carries — see tests/test_velocity_turns.py, "V3 — the snapshot payload diet").
    assert "e1 button" in text and "Submit" in text
    assert not any(line.startswith(("  ", "- ")) for line in text.splitlines())


async def test_snapshot_never_touches_raw_cdp_outside_allowlist(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    from nervous.page_io import CDP_ALLOWED
    methods = [c[1] for c in env.service.calls if c[0] == "cdp"]
    assert methods, "snapshot made no CDP calls"
    assert all(m in CDP_ALLOWED for m in methods), f"out-of-allowlist CDP: {methods}"


# ── act path ─────────────────────────────────────────────────────────────────

async def test_act_batches_actions_and_reports_confirmed(tmp_path):
    # A click that really changes the structure is `confirmed`; `page_changed`
    # alone is not enough (see test_act_noop_with_page_changed_is_still_noop).
    env = make_env(tmp_path, page_changed=True, click_tree=AX_TREE_CHANGED)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {
                         "target": handle,
                         "actions": [{"op": "click", "ref": "e1"}],
                         "fields": [{"ref": "e2", "text": "hello"}],
                     }})
    structured = resp["result"]["structuredContent"]
    assert structured["verification"] == "confirmed"
    ops = [s["op"] for s in structured["steps"]]
    assert ops == ["click", "type"]
    # both the ref click and the ref field went through the service
    service_ops = [c[0] for c in env.service.calls if c[0] in ("click", "type")]
    assert service_ops == ["click", "type"]


async def test_act_noop_is_not_reported_as_success(tmp_path):
    env = make_env(tmp_path, page_changed=False)
    env.service.ax_tree = AX_TREE
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {"target": handle,
                                                   "actions": [{"op": "click", "ref": "e1"}]}})
    structured = resp["result"]["structuredContent"]
    assert structured["ok"] is True
    assert structured["verification"] == "no-op", "a click that changed nothing must not read as confirmed"


async def test_act_with_fields_only_is_accepted(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {"target": handle,
                                                   "fields": [{"ref": "e2", "text": "q"}]}})
    assert "error" not in resp and resp["result"]["isError"] is False


async def test_act_rejects_more_than_fifteen_batched_items(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {"target": handle,
                                                   "actions": [{"op": "click", "ref": "e1"}] * 16}})
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["cause"] == "VALIDATION_ERROR"


async def test_act_on_stale_ref_says_stale(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "act", "arguments": {"target": handle,
                                                   "actions": [{"op": "click", "ref": "e999"}]}})
    assert resp["result"]["structuredContent"]["cause"] == "STALE_REF"


# ── run (composite) ──────────────────────────────────────────────────────────

async def test_run_executes_a_whole_chain_in_one_call(tmp_path):
    env = make_env(tmp_path, page_changed=True, click_tree=AX_TREE_CHANGED)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {
                         "target": handle,
                         "steps": [
                             {"op": "navigate", "url": "https://example.org/"},
                             {"op": "snapshot"},
                             {"op": "act", "actions": [{"op": "click", "ref": "e1"}]},
                         ],
                     }})
    assert "error" not in resp, resp
    structured = resp["result"]["structuredContent"]
    assert structured["ok"] is True
    assert structured["verification"] == "confirmed"
    assert [s["op"] for s in structured["steps"]] == ["navigate", "snapshot", "act"]
    assert structured["failed_step"] is None
    # the navigate really reached the service (no new primitive was invented)
    assert "navigate" in [c[0] for c in env.service.calls]


async def test_run_stops_at_the_first_failure_and_keeps_partial_steps(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {
                         "target": handle,
                         "steps": [
                             {"op": "snapshot"},
                             {"op": "act", "actions": [{"op": "click", "ref": "e999"}]},
                             {"op": "snapshot"},
                         ],
                     }})
    # A failed step is a TOOL fault, not a protocol fault: a well-formed isError result.
    assert "error" not in resp
    structured = resp["result"]["structuredContent"]
    assert structured["ok"] is False
    assert structured["failed_step"] == 1
    assert structured["cause"] == "STALE_REF"
    assert structured["verification"] == "unavailable"
    # the successful first step is preserved, and the third never ran
    assert [s["index"] for s in structured["steps"]] == [0, 1]
    assert structured["steps"][1]["ok"] is False


async def test_run_read_step_is_cdp_free_and_returns_the_last_seen_value(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    # a snapshot names e1 the "Submit" button
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    cdp_before = [c for c in env.service.calls if c[0] == "cdp"]

    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {"target": handle,
                                                   "steps": [{"op": "read", "ref": "e1"}]}})
    structured = resp["result"]["structuredContent"]
    assert structured["steps"][0]["result"]["role"] == "button"
    assert structured["steps"][0]["result"]["name"] == "Submit"
    # read never touched CDP
    assert [c for c in env.service.calls if c[0] == "cdp"] == cdp_before


async def test_run_rejects_empty_and_oversized_step_lists(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    empty = await rpc(env.server, ctx, "tools/call",
                      {"name": "run", "arguments": {"target": handle, "steps": []}})
    assert empty["result"]["structuredContent"]["cause"] == "VALIDATION_ERROR"

    huge = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {"target": handle,
                                                   "steps": [{"op": "snapshot"}] * 41}})
    assert huge["result"]["structuredContent"]["cause"] == "VALIDATION_ERROR"


async def test_run_unknown_op_is_a_named_validation_error(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {"target": handle, "steps": [{"op": "eval"}]}})
    structured = resp["result"]["structuredContent"]
    assert structured["ok"] is False
    assert structured["cause"] == "VALIDATION_ERROR"
    assert structured["failed_step"] == 0
    # nothing ran: no CDP read, no service action
    assert env.service.calls == []


async def test_run_requires_the_act_scope(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("readonly"), scopes={"snapshot"})
    handle = await open_tab(env, ctx_for(env.auth.mint("owner")))
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "run", "arguments": {"target": handle, "steps": [{"op": "snapshot"}]}})
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["cause"] in ("SCOPE_DENIED", "TARGET_NOT_BOUND")


# ── session ──────────────────────────────────────────────────────────────────

async def test_session_start_get_stop_lifecycle(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    started = (await rpc(env.server, ctx, "tools/call",
                         {"name": "session", "arguments": {"target": handle, "name": "price-check"}}))
    sid = started["result"]["structuredContent"]["session_id"]
    assert sid.startswith("sess_")
    got = (await rpc(env.server, ctx, "tools/call", {"name": "session", "arguments": {"target": handle, "op": "get"}}))
    assert got["result"]["structuredContent"]["session_id"] == sid
    stopped = (await rpc(env.server, ctx, "tools/call", {"name": "session", "arguments": {"target": handle, "op": "stop"}}))
    assert stopped["result"]["structuredContent"]["stopped"] is True


# ── helpers / units ──────────────────────────────────────────────────────────

async def test_tab_list_is_empty_before_anything_is_opened(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    resp = await rpc(env.server, ctx, "tools/call", {"name": "tab", "arguments": {"target": "", "action": "list"}})
    assert resp["result"]["structuredContent"]["count"] == 0


def test_fence_nonce_is_unique_per_call():
    a = fence("hello", label="PAGE")
    b = fence("hello", label="PAGE")
    assert a != b
    assert "PAGE" in a


def test_discovery_file_is_loopback_only_and_0600(tmp_path):
    path = str(tmp_path / "runtime.json")
    written = write_discovery_file(host="127.0.0.1", port=9123, path=path)
    mode = stat.S_IMODE(os.stat(written).st_mode)
    assert mode == 0o600
    doc = read_discovery_file(written)
    assert doc["url"] == "http://127.0.0.1:9123/mcp"
    assert doc["transport"] == "streamable-http"
    with pytest.raises(ValueError):
        write_discovery_file(host="0.0.0.0", port=9123, path=path)


def test_normalize_diff_from_adapters_module():
    from comex_mcp.adapters import _normalize_diff
    assert _normalize_diff("none") == 0
    assert _normalize_diff("summary") == 20
    assert _normalize_diff(500) == 200
    assert _normalize_diff(0) == 0
    with pytest.raises(ToolExecutionError):
        _normalize_diff("sometimes")


async def test_every_tool_structured_result_satisfies_its_output_schema(tmp_path):
    """Every declared `required` output key must be present in a real result.

    The official MCP SDK validates `structuredContent` against `outputSchema`
    and rejects a tool result that omits a required key. This catches that
    client-side rejection here instead (it already found a real defect: `tab`
    and `session` did not emit the `ok` their schema required).
    """
    from comex_mcp.catalog import TOOLS

    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    calls = {
        "tab": {"target": "", "action": "list"},
        "session": {"target": handle, "op": "start", "name": "schema-check"},
        "snapshot": {"target": handle},
        "act": {"target": handle, "actions": [{"op": "click", "ref": "e1"}]},
        "run": {"target": handle, "steps": [{"op": "snapshot"}, {"op": "read", "ref": "e1"}]},
    }
    # prime a snapshot so act has a live ref
    await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})

    for tool in TOOLS:
        name = tool["name"]
        resp = await rpc(env.server, ctx, "tools/call", {"name": name, "arguments": calls[name]})
        assert "error" not in resp, f"{name}: {resp}"
        structured = resp["result"]["structuredContent"]
        required = tool["outputSchema"].get("required", [])
        missing = [k for k in required if k not in structured]
        assert not missing, f"{name} result missing required output key(s): {missing}"


async def open_tab(env, ctx):
    """Open a fake tab through the server and return its handle string."""
    resp = await rpc(env.server, ctx, "tools/call",
                     {"name": "tab", "arguments": {"target": "", "action": "new", "url": "https://example.com/"}})
    assert "error" not in resp, resp
    return resp["result"]["structuredContent"]["handle"]


async def test_act_with_ref_and_diff_includes_cdp_in_permitted_operations(tmp_path):
    class CdpPermAssertService(FakeService):
        async def cdp(self, context, method, params=None):
            assert hasattr(context, "permitted_operations")
            assert "cdp" in context.permitted_operations
            return await super().cdp(context, method, params)

    service = CdpPermAssertService(click_tree=AX_TREE_CHANGED)
    env = make_env(tmp_path)
    env.adapters._service = lambda: service
    ctx = ctx_for(env.auth.mint("test-client"))
    handle = await open_tab(env, ctx)

    # Prime snapshot to get ref e1
    snap_resp = await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    assert snap_resp["result"]["isError"] is False

    # Act with ref and diff="summary"
    act_resp = await rpc(
        env.server,
        ctx,
        "tools/call",
        {
            "name": "act",
            "arguments": {
                "target": handle,
                "actions": [{"op": "click", "ref": "e1"}],
                "diff": "summary",
            },
        },
    )
    assert act_resp["result"]["isError"] is False
    assert act_resp["result"]["structuredContent"]["verification"] == "confirmed"


async def test_snapshot_scope_ref_returns_non_empty_subtree(tmp_path):
    env = make_env(tmp_path)
    ctx = ctx_for(env.auth.mint("test-client"))
    handle = await open_tab(env, ctx)

    # Prime initial snapshot
    snap1 = await rpc(env.server, ctx, "tools/call", {"name": "snapshot", "arguments": {"target": handle}})
    assert snap1["result"]["isError"] is False
    assert snap1["result"]["structuredContent"]["node_count"] >= 1
    assert any(r["ref"] == "e1" for r in snap1["result"]["structuredContent"]["refs"])

    # Scope to e1
    snap_scoped = await rpc(
        env.server,
        ctx,
        "tools/call",
        {"name": "snapshot", "arguments": {"target": handle, "scope": "e1"}},
    )
    assert snap_scoped["result"]["isError"] is False
    assert snap_scoped["result"]["structuredContent"]["node_count"] >= 1
    assert len(snap_scoped["result"]["content"][0]["text"]) > 0


async def test_default_provisioner_registers_and_unregisters_target_registry(monkeypatch):
    from comex_mcp.adapters import _DefaultProvisioner
    from nervous.action_policy import get_target_registry

    target_reg = get_target_registry()
    target_reg.reset()

    async def fake_open_agent_tab(tab_id, url, label, cdp_url):
        return "target-123", "ws://127.0.0.1:9222/devtools/page/target-123"

    closed_status = []
    async def fake_set_agent_tab_status(tab_id, status, cdp_url):
        closed_status.append((tab_id, status))

    monkeypatch.setattr("services.tab_provisioning.open_agent_tab", fake_open_agent_tab)
    monkeypatch.setattr("services.tab_provisioning.set_agent_tab_status", fake_set_agent_tab_status)

    prov = _DefaultProvisioner(cdp_url="http://127.0.0.1:9222")
    res = await prov.open(tab_id="tab-mcp-1", url="https://example.com", label="MCP Tab")
    assert res["tab_id"] == "tab-mcp-1"
    assert target_reg.lookup_tab_target("tab-mcp-1") == ("target-123", "ws://127.0.0.1:9222/devtools/page/target-123")

    await prov.close("tab-mcp-1")
    assert target_reg.lookup_tab_target("tab-mcp-1") is None
    assert closed_status == [("tab-mcp-1", "completed")]
