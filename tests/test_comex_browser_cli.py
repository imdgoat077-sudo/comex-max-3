"""
Targeted tests for the CLI batch path (scripts/comex_browser_cli.py).

These exercise the dry-run default, the execute path against a local stub HTTP server (no browser,
no Comex app), bounded readback and spill-to-file, loopback enforcement, and secret redaction.

Run only these:
    .venv/bin/python -m pytest tests/test_comex_browser_cli.py -q
"""

from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CLI_PATH = REPO / "scripts" / "comex_browser_cli.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("comex_browser_cli", CLI_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


cli = _load_cli()


class _StubMcp:
    """A local stand-in for the MCP endpoint. Records the request; returns a large text result."""

    def __init__(self, *, is_error: bool = False, text_size: int = 9_000):
        self.requests: list[dict] = []
        self.auth: list[str | None] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                outer.requests.append(body)
                outer.auth.append(self.headers.get("Authorization"))
                payload = json.dumps({
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "isError": is_error,
                        "structuredContent": {"ok": not is_error, "ops": {"navigate": 3}},
                        "content": [{"type": "text", "text": "ran\n" + ("x" * text_size)}],
                    },
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/mcp"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def script_file(tmp_path: Path):
    p = tmp_path / "probe.py"
    p.write_text("print('bulk work')\n", encoding="utf-8")
    return p


# ── dry run is the default and touches nothing ────────────────────────────────────────────────────
def test_dry_run_is_default_and_sends_nothing(script_file, capsys):
    # port 1 is not listening: if the CLI tried to connect, this would fail with exit 3
    rc = cli.main([str(script_file), "--endpoint-url", "http://127.0.0.1:1/mcp"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[dry-run]" in out
    assert "nothing was executed" in out


def test_dry_run_wins_over_execute(script_file, capsys):
    rc = cli.main([str(script_file), "--execute", "--dry-run", "--endpoint-url", "http://127.0.0.1:1/mcp"])
    assert rc == 0
    assert "[dry-run]" in capsys.readouterr().out


# ── execute path against the stub ─────────────────────────────────────────────────────────────────
def test_execute_posts_tool_call_spills_and_bounds(script_file, tmp_path, capsys):
    out = tmp_path / "result.json"
    token = tmp_path / "token"
    token.write_text("stub-token-abcdefghijklmnop\n", encoding="utf-8")
    with _StubMcp(text_size=9_000) as stub:
        rc = cli.main([
            str(script_file), "--execute", "--target", "tab-7", "--timeout", "300",
            "--description", "nightly extract",
            "--endpoint-url", stub.url, "--token-file", str(token), "--out", str(out), "--json",
        ])
    captured = capsys.readouterr().out
    summary = json.loads(captured)
    assert rc == 0, captured
    assert summary["ok"] is True
    assert summary["truncated"] is True                      # 9k result, 4k inline cap
    assert summary["total_chars"] > summary["inline_chars"]
    assert summary["structured"] == {"ok": True, "ops": {"navigate": 3}}
    assert out.exists() and out.stat().st_size > 8_000       # full result spilled, not truncated

    body = stub.requests[0]
    assert body["method"] == "tools/call"
    assert body["params"]["name"] == "run"
    assert body["params"]["arguments"]["target"] == "tab-7"
    assert body["params"]["arguments"]["code"] == "print('bulk work')\n"
    assert body["params"]["arguments"]["timeout_s"] == 300
    assert body["params"]["arguments"]["label"] == "nightly extract"
    assert stub.auth[0] == "Bearer stub-token-abcdefghijklmnop"


def test_iserror_result_fails_with_exit_1(script_file, tmp_path, capsys):
    with _StubMcp(is_error=True) as stub:
        rc = cli.main([str(script_file), "--execute", "--endpoint-url", stub.url,
                       "--out", str(tmp_path / "r.json")])
    assert rc == 1
    assert "FAILED" in capsys.readouterr().out


def test_timeout_is_clamped(script_file, tmp_path, capsys):
    with _StubMcp() as stub:
        rc = cli.main([str(script_file), "--execute", "--timeout", "99999",
                       "--endpoint-url", stub.url, "--out", str(tmp_path / "r.json")])
    assert rc == 0
    assert stub.requests[0]["params"]["arguments"]["timeout_s"] == cli.MAX_TIMEOUT_S


# ── safety gates ──────────────────────────────────────────────────────────────────────────────────
def test_non_loopback_endpoint_is_refused(script_file, capsys):
    rc = cli.main([str(script_file), "--endpoint-url", "http://example.com/mcp"])
    assert rc == 3
    assert "non-loopback" in capsys.readouterr().err


def test_missing_endpoint_exits_3(script_file, monkeypatch, capsys):
    for name in ("COMEX_MCP_ENDPOINT", "COMEX_MCP_ENDPOINT_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home-for-this-test")
    rc = cli.main([str(script_file)])
    assert rc == 3
    assert "no MCP endpoint found" in capsys.readouterr().err


def test_endpoint_discovery_file_is_read(tmp_path, monkeypatch, capsys):
    discovery = tmp_path / "runtime.json"
    discovery.write_text(json.dumps({"url": "http://127.0.0.1:9239/mcp"}), encoding="utf-8")
    monkeypatch.setenv("COMEX_MCP_ENDPOINT_FILE", str(discovery))
    monkeypatch.delenv("COMEX_MCP_ENDPOINT", raising=False)
    script = tmp_path / "s.py"
    script.write_text("pass\n", encoding="utf-8")
    rc = cli.main([str(script)])
    assert rc == 0
    assert "http://127.0.0.1:9239/mcp" in capsys.readouterr().out


def test_oversize_script_is_rejected(script_file, capsys):
    script_file.write_text("#" * (cli.MAX_SCRIPT_CHARS + 1), encoding="utf-8")
    rc = cli.main([str(script_file), "--endpoint-url", "http://127.0.0.1:1/mcp"])
    assert rc == 2
    assert "Split it into several scripts" in capsys.readouterr().err


# ── secrets never print ───────────────────────────────────────────────────────────────────────────
def test_redaction_covers_credential_shapes():
    samples = {
        "Bearer sk-abcdefghijklmnopqrstuvwxyz012345": "<redacted:",
        "AIzaSyA1234567890abcdefghijklmnopqrstuv": "<redacted:google>",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789": "<redacted:github>",
        "AKIAIOSFODNN7EXAMPLE": "<redacted:aws>",
    }
    for raw, marker in samples.items():
        assert marker in cli.redact_text(raw), raw


def test_token_and_page_secret_never_reach_stdout(script_file, tmp_path, capsys):
    token = tmp_path / "token"
    token.write_text("supersecret-token-value-000000\n", encoding="utf-8")
    script_file.write_text("print('key sk-abcdefghijklmnopqrstuvwxyz012345')\n", encoding="utf-8")
    with _StubMcp(text_size=100) as stub:
        rc = cli.main([str(script_file), "--execute", "--print-request",
                       "--endpoint-url", stub.url, "--token-file", str(token),
                       "--out", str(tmp_path / "r.json")])
    printed = capsys.readouterr().out
    assert rc == 0
    assert "supersecret-token-value-000000" not in printed
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in printed


def test_parse_response_handles_jsonrpc_error():
    ok, text, structured = cli.parse_response({"error": {"code": -32601, "message": "no such tool"}}, 200)
    assert ok is False
    assert "no such tool" in text
    assert structured is None


def test_self_test_entry_point_exits_zero(capsys):
    assert cli.main(["--self-test"]) == 0
    assert "self-test: ok" in capsys.readouterr().out
