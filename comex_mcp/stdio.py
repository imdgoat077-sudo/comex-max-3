"""
stdio shim: the process a code agent (Claude Code, Cursor, Codex, OpenCode,
Antigravity) launches from its MCP config.

It speaks newline-delimited JSON-RPC on stdin/stdout and forwards each message to
the loopback HTTP endpoint advertised by the discovery file. It holds no browser
state and no authority of its own: the client token it presents is scoped, and
the internal app token never appears here.

Why a proxy instead of running in-process: the browser has exactly one authority
(the Comex service). Many agents may connect, but they must all go through it, so
the shim is deliberately thin.

Configuration (all optional except the token source):

* ``COMEX_MCP_URL``            — endpoint; else read from the discovery file
* ``COMEX_MCP_CLIENT_NAME``    — token file to read (default ``claude-code``)
* ``COMEX_MCP_CLIENT_TOKEN``   — token value; overrides the token file
* ``COMEX_MCP_TIMEOUT_S``      — per-request HTTP timeout (default 300)
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from comex_mcp.discovery import read_discovery_file
from comex_mcp.http import client_token_files
from comex_mcp.protocol import INTERNAL_ERROR, error_response

DEFAULT_CLIENT_NAME = "claude-code"


def resolve_url(explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        return explicit
    env_url = (os.getenv("COMEX_MCP_URL") or "").strip()
    if env_url:
        return env_url
    doc = read_discovery_file()
    if doc and doc.get("url"):
        return str(doc["url"])
    return None


def resolve_token(client_name: Optional[str] = None) -> Optional[str]:
    env_token = (os.getenv("COMEX_MCP_CLIENT_TOKEN") or "").strip()
    if env_token:
        return env_token
    name = (client_name or os.getenv("COMEX_MCP_CLIENT_NAME") or DEFAULT_CLIENT_NAME).strip()
    path = client_token_files([name])[name]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _post(url: str, token: str, payload: Any, timeout_s: float) -> Any:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - loopback only
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else None


def main(argv: Optional[list] = None) -> int:
    try:
        timeout_s = float(os.getenv("COMEX_MCP_TIMEOUT_S") or 300)
    except ValueError:
        timeout_s = 300.0

    url = resolve_url()
    token = resolve_token()
    if sys.stdin.isatty():
        if not url:
            sys.stderr.write(
                "comex-mcp stdio: no endpoint. Start the Comex service (or set COMEX_MCP_URL).\n")
            return 2
        if not token:
            sys.stderr.write(
                "comex-mcp stdio: no client token. Mint one on the Comex service, or set "
                "COMEX_MCP_CLIENT_TOKEN.\n")
            return 2

    out = sys.stdout
    lines_seen = 0
    for line in sys.stdin:
        lines_seen += 1
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except (ValueError, TypeError) as exc:
            out.write(json.dumps(error_response(None, -32700, f"Parse error: {exc}")) + "\n")
            out.flush()
            continue

        is_notification = isinstance(message, dict) and "id" not in message
        msg_id = message.get("id") if isinstance(message, dict) else None

        # Dynamically re-resolve URL and token on each request so tokens/ports
        # updated after stdio.py started are picked up automatically.
        url = resolve_url()
        token = resolve_token()
        if not url:
            if not is_notification:
                out.write(
                    json.dumps(
                        error_response(
                            msg_id,
                            INTERNAL_ERROR,
                            "Comex service is not running yet (no MCP endpoint discovered).",
                        )
                    )
                    + "\n"
                )
                out.flush()
            continue
        if not token:
            if not is_notification:
                out.write(
                    json.dumps(
                        error_response(
                            msg_id,
                            INTERNAL_ERROR,
                            "Comex service is not ready (no client token found).",
                        )
                    )
                    + "\n"
                )
                out.flush()
            continue

        try:
            response = _post(url, token, message, timeout_s)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else str(exc)
            response = error_response(
                msg_id,
                INTERNAL_ERROR,
                f"Comex MCP endpoint returned HTTP {exc.code}: {detail[:300]}",
            )
        except Exception as exc:  # noqa: BLE001 - transport failure to the agent
            response = error_response(
                msg_id,
                INTERNAL_ERROR,
                f"Comex MCP endpoint unreachable: {type(exc).__name__}: {exc}",
            )

        if is_notification and not response:
            continue
        if response is None:
            continue
        out.write(json.dumps(response, ensure_ascii=False) + "\n")
        out.flush()

    if lines_seen == 0:
        if not url:
            sys.stderr.write(
                "comex-mcp stdio: no endpoint. Start the Comex service (or set COMEX_MCP_URL).\n")
            return 2
        if not token:
            sys.stderr.write(
                "comex-mcp stdio: no client token. Mint one on the Comex service, or set "
                "COMEX_MCP_CLIENT_TOKEN.\n")
            return 2

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
