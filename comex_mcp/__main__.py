"""
Entry point: ``python -m comex_mcp stdio`` (or ``serve`` to print the config an
MCP client should use).

    python -m comex_mcp stdio          # the shim an agent's MCP config launches
    python -m comex_mcp url            # print the advertised endpoint URL
"""

from __future__ import annotations

import sys


def main(argv: list | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args else "stdio"

    if mode == "stdio":
        from comex_mcp.stdio import main as stdio_main

        return stdio_main(args[1:])

    if mode in ("url", "endpoint"):
        from comex_mcp.discovery import read_discovery_file

        doc = read_discovery_file()
        if not doc:
            sys.stderr.write("No discovery file yet; is the Comex service running?\n")
            return 1
        print(doc.get("url", ""))
        return 0

    sys.stderr.write(f"Usage: python -m comex_mcp [stdio|url]\n")
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
