"""
Endpoint discovery file, mirroring neo's ``~/.browserclaw/runtime.json`` idea.

Clients must not hard-code a port (axis 1, finding 44; the plan's "Discovery"
row). On bind the server writes a small JSON document containing the loopback
URL, the process id and the mount path. Written atomically with ``0600`` perms
because it advertises a way to reach the user's real browser.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any, Dict, Optional

SCHEMA_VERSION = 1
DEFAULT_DIR = os.path.join(os.path.expanduser("~"), ".comex", "mcp")
DEFAULT_FILENAME = "runtime.json"


def default_dir() -> str:
    override = (os.getenv("COMEX_MCP_DIR") or "").strip()
    return override or DEFAULT_DIR


def default_path() -> str:
    override = (os.getenv("COMEX_MCP_ENDPOINT_FILE") or "").strip()
    return override or os.path.join(default_dir(), DEFAULT_FILENAME)


def write_discovery_file(
    *,
    host: str = "127.0.0.1",
    port: int,
    path: Optional[str] = None,
    mount_path: str = "/mcp",
    server_name: str = "comex-mcp",
    server_version: str = "0.1.0",
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """Write the discovery document atomically; returns the absolute path."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("The MCP endpoint must bind loopback; refusing to advertise a non-loopback host.")
    target = path or default_path()
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)

    document: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "server": server_name,
        "version": server_version,
        "transport": "streamable-http",
        "host": host,
        "port": int(port),
        "path": mount_path,
        "url": f"http://{host}:{int(port)}{mount_path}",
        "pid": os.getpid(),
        "started_at": time.time(),
        "nonce": secrets.token_hex(8),
    }
    if extra:
        document.update(extra)

    tmp = f"{target}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(document, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
    finally:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return os.path.abspath(target)


def read_discovery_file(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    target = path or default_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
