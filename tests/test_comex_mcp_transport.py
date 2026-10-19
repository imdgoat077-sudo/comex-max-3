"""
Transport and wiring tests for the Comex MCP server.

Exercises the ASGI app with a hand-rolled scope/receive/send triple (no HTTP
client dependency) and the stdio shim's configuration resolution. The runtime is
built through :func:`comex_mcp.wiring.build_runtime` with fakes, so these tests
also cover the builder itself.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from comex_mcp import stdio as stdio_mod
from comex_mcp.http import client_token_files, make_asgi_app
from comex_mcp.protocol import LATEST_PROTOCOL_VERSION, META_PROTOCOL_VERSION_KEY
from comex_mcp.wiring import build_runtime

from test_comex_mcp import FakeLeaseRegistry, FakeProvisioner, FakeService, fake_context_factory


def build_fake_runtime(**svc_kwargs):
    service = FakeService(**svc_kwargs)
    runtime = build_runtime(
        service_provider=lambda: service,
        lease_registry=FakeLeaseRegistry(),
        context_factory=fake_context_factory,
        provisioner=FakeProvisioner(),
        cdp_url="http://127.0.0.1:9222",
    )
    return runtime, service


async def call_asgi(app, *, method="POST", headers=None, body=None, path="/mcp"):
    """Drive an ASGI app once and return (status, headers, parsed_body)."""
    raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 5555),
    }
    sent = {"status": None, "headers": [], "body": b""}

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = message["headers"]
        elif message["type"] == "http.response.body":
            sent["body"] += message.get("body", b"")

    await app(scope, receive, send)
    parsed = json.loads(sent["body"].decode()) if sent["body"] else None
    return sent["status"], sent["headers"], parsed


def auth_headers(token):
    return {"authorization": f"Bearer {token}"}


def rpc_body(method, params=None, rid=1):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if method != "initialize":
        msg["params"] = dict(params or {}, _meta={META_PROTOCOL_VERSION_KEY: LATEST_PROTOCOL_VERSION})
    elif params:
        msg["params"] = params
    return msg


# ── authentication ───────────────────────────────────────────────────────────

async def test_post_without_token_is_401():
    runtime, _ = build_fake_runtime()
    status, _, body = await call_asgi(make_asgi_app(runtime), body=rpc_body("tools/list"))
    assert status == 401
    assert body["error"]["code"] == -32001


async def test_post_with_unknown_token_is_401():
    runtime, _ = build_fake_runtime()
    status, _, _ = await call_asgi(make_asgi_app(runtime),
                                   headers=auth_headers("nope"),
                                   body=rpc_body("tools/list"))
    assert status == 401


async def test_app_token_is_rejected_as_a_client_token(monkeypatch):
    monkeypatch.setenv("COMEX_INTERNAL_APP_TOKEN", "the-app-secret")
    runtime, _ = build_fake_runtime()
    status, _, _ = await call_asgi(make_asgi_app(runtime),
                                   headers=auth_headers("the-app-secret"),
                                   body=rpc_body("tools/list"))
    assert status == 401


# ── success path ─────────────────────────────────────────────────────────────

async def test_valid_token_lists_five_tools():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    status, _, body = await call_asgi(make_asgi_app(runtime),
                                      headers=auth_headers(cred.token),
                                      body=rpc_body("tools/list"))
    assert status == 200
    assert [t["name"] for t in body["result"]["tools"]] == ["act", "run", "session", "snapshot", "tab"]


async def test_tab_new_over_http_returns_a_handle():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("claude-code")
    status, _, body = await call_asgi(
        make_asgi_app(runtime),
        headers=auth_headers(cred.token),
        body=rpc_body("tools/call", {"name": "tab", "arguments": {"target": "", "action": "new", "url": "https://example.com/"}}),
    )
    assert status == 200
    assert body["result"]["structuredContent"]["handle"]


# ── origin / method guards ───────────────────────────────────────────────────

async def test_foreign_origin_is_refused():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    status, _, _ = await call_asgi(make_asgi_app(runtime),
                                   headers={**auth_headers(cred.token), "origin": "https://evil.example"},
                                   body=rpc_body("tools/list"))
    assert status == 403


async def test_loopback_origin_is_allowed():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    status, _, _ = await call_asgi(make_asgi_app(runtime),
                                   headers={**auth_headers(cred.token), "origin": "http://localhost:5173"},
                                   body=rpc_body("tools/list"))
    assert status == 200


async def test_get_is_405():
    runtime, _ = build_fake_runtime()
    status, headers, _ = await call_asgi(make_asgi_app(runtime), method="GET")
    assert status == 405
    assert (b"allow", b"POST") in headers


# ── batch + notifications ────────────────────────────────────────────────────

async def test_batch_request_returns_an_array():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    batch = [rpc_body("tools/list", rid=1), rpc_body("server/discover", rid=2)]
    status, _, body = await call_asgi(make_asgi_app(runtime),
                                      headers=auth_headers(cred.token), body=batch)
    assert status == 200
    assert isinstance(body, list) and len(body) == 2
    assert {r["id"] for r in body} == {1, 2}


async def test_notification_returns_202_with_no_envelope():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    status, _, body = await call_asgi(make_asgi_app(runtime),
                                      headers=auth_headers(cred.token),
                                      body={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202
    assert body == {}


async def test_malformed_json_is_400():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("cursor")
    status, _, body = await call_asgi(make_asgi_app(runtime),
                                      headers=auth_headers(cred.token), body=b"{not json")
    assert status == 400
    assert body["error"]["code"] == -32700


# ── wiring ───────────────────────────────────────────────────────────────────

async def test_mint_client_scopes_are_enforced_over_http():
    runtime, _ = build_fake_runtime()
    cred = runtime.mint_client("readonly", scopes=["snapshot"])
    status, _, body = await call_asgi(
        make_asgi_app(runtime),
        headers=auth_headers(cred.token),
        body=rpc_body("tools/call", {"name": "act", "arguments": {"target": "h", "actions": [{"op": "click"}]}}),
    )
    assert status == 200
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["cause"] == "SCOPE_DENIED"


def test_build_runtime_default_cdp_url_is_not_used_when_injected():
    runtime, _ = build_fake_runtime()
    assert runtime.cdp_url == "http://127.0.0.1:9222"
    assert runtime.auth is not None and runtime.targets is not None


# ── stdio configuration resolution ───────────────────────────────────────────

def test_stdio_resolves_url_from_env(monkeypatch):
    monkeypatch.setenv("COMEX_MCP_URL", "http://127.0.0.1:9999/mcp")
    assert stdio_mod.resolve_url() == "http://127.0.0.1:9999/mcp"


def test_stdio_resolves_token_from_env(monkeypatch):
    monkeypatch.setenv("COMEX_MCP_CLIENT_TOKEN", "tok-abc")
    assert stdio_mod.resolve_token() == "tok-abc"


def test_stdio_resolves_token_from_token_file(monkeypatch, tmp_path):
    monkeypatch.delenv("COMEX_MCP_CLIENT_TOKEN", raising=False)
    monkeypatch.setenv("COMEX_MCP_DIR", str(tmp_path))
    monkeypatch.setenv("COMEX_MCP_CLIENT_NAME", "codex")
    # client_token_files points at ~/.comex/mcp/tokens, so write there via HOME override
    monkeypatch.setenv("HOME", str(tmp_path))
    path = client_token_files(["codex"])["codex"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("file-token\n")
    assert stdio_mod.resolve_token() == "file-token"


def test_stdio_resolves_url_from_discovery_file(monkeypatch, tmp_path):
    monkeypatch.delenv("COMEX_MCP_URL", raising=False)
    from comex_mcp.wiring import publish_endpoint

    publish_endpoint(host="127.0.0.1", port=9123, path=str(tmp_path / "runtime.json"))
    monkeypatch.setenv("COMEX_MCP_ENDPOINT_FILE", str(tmp_path / "runtime.json"))
    assert stdio_mod.resolve_url() == "http://127.0.0.1:9123/mcp"
