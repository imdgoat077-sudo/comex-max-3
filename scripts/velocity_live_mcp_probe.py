#!/usr/bin/env python3
"""Prove V2 end to end through the *exact* path a code agent uses.

Every other probe in this repo either:
  * runs the adapters in-process (``velocity_v2_probe.py``), so it never exercises
    the transport an agent's MCP config actually launches; or
  * fakes the browser (``mcp_stdio_smoke.py``), so it never exercises a real AX tree.

This one launches the real ``python -m comex_mcp stdio`` shim as a subprocess,
lets it discover the endpoint from the real ``~/.comex/mcp/runtime.json``, and
turn every request into a loopback HTTP call served by whichever backend is
running. It then drives the real browser that backend is bound to.

So the chain under test is exactly the shipped one:

    agent -> `python -m comex_mcp stdio` -> discovery file -> POST /mcp -> browser

It is READ-ONLY about the app and non-destructive about the browser: every page
it opens is a **local fixture** on 127.0.0.1 (no real site, no login), and every
tab it opens it closes. Driving the user's window still mutates it, so it refuses
to run without the explicit ``--allow-live-browser`` flag at the call site.

    .venv/bin/python scripts/velocity_live_mcp_probe.py --allow-live-browser
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import velocity_turn_account as v0  # noqa: E402  (reuse fixtures, not a copy)

#: Two buttons sharing an accessible name; a click appends `#hit` to the body.
_DUP = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Dup</title></head><body>
<h1>Dup</h1>
<button id="a" onclick="document.body.insertAdjacentHTML('beforeend','<div id=hit>clicked</div>')">Save</button>
<button id="b" onclick="document.body.insertAdjacentHTML('beforeend','<div id=hit>clicked</div>')">Save</button>
</body></html>"""

_HEADING = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Heading</title></head><body>
<h1>Signup</h1>
<button id="go">Go</button>
</body></html>"""

v0.ROUTES["/dup"] = _DUP
v0.ROUTES["/heading"] = _HEADING

GRID_EXPECT = ("document.querySelector('#c1').value === 'alpha' && "
               "document.querySelector('#c2').value === 'beta' && "
               "document.querySelector('#c3').value === 'gamma'")

_ACT_PROTO = {"_meta": {"protocolVersion": "2025-11-25"}}


class Shim:
    """The real stdio shim, driven as an MCP client would drive it."""

    def __init__(self, client_name: str) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["COMEX_MCP_CLIENT_NAME"] = client_name
        # Force discovery + token-file resolution; never let a stale explicit URL win.
        env.pop("COMEX_MCP_URL", None)
        env.pop("COMEX_MCP_CLIENT_TOKEN", None)
        env.pop("COMEX_MCP_DIR", None)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "comex_mcp", "stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env, text=True, bufsize=1,
        )
        self._out: "queue.Queue[str]" = queue.Queue()
        self.stderr_lines: List[str] = []
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()
        self._id = 0
        self.call_ms: List[float] = []

    def _pump_out(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self._out.put(line)

    def _pump_err(self) -> None:
        for line in self.proc.stderr:  # type: ignore[union-attr]
            self.stderr_lines.append(line.rstrip())

    def _send(self, message: Dict[str, Any]) -> None:
        self.proc.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]

    def request(self, method: str, params: Optional[Dict[str, Any]] = None,
                timeout: float = 60.0) -> Dict[str, Any]:
        self._id += 1
        want = self._id
        t0 = time.perf_counter()
        self._send({"jsonrpc": "2.0", "id": want, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while True:
            remaining = max(0.0, deadline - time.time())
            try:
                line = self._out.get(timeout=remaining or 0.001)
            except queue.Empty:
                raise TimeoutError(f"no reply to {method} (id={want}) within {timeout}s")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != want:
                continue  # a notification or an out-of-order reply
            self.call_ms.append(round((time.perf_counter() - t0) * 1000.0, 1))
            return msg

    def call(self, tool: str, args: Dict[str, Any], timeout: float = 60.0) -> Dict[str, Any]:
        msg = self.request("tools/call",
                           {"name": tool, "arguments": args, **_ACT_PROTO}, timeout=timeout)
        return msg.get("result") or {}

    def close(self) -> None:
        try:
            self.proc.stdin.close()  # type: ignore[union-attr]
        except Exception:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass


def _sc(result: Dict[str, Any]) -> Dict[str, Any]:
    return dict(result.get("structuredContent") or {})


def _open(shim: Shim, url: str) -> str:
    handle = _sc(shim.call("tab", {"target": "", "action": "new", "url": url})).get("handle")
    if not handle:
        raise RuntimeError(f"tab(new) returned no handle for {url}")
    return str(handle)


def _open_closed(shim: Shim, url: str) -> None:
    try:
        h = _open(shim, url)
    except Exception:
        return
    shim.call("tab", {"target": h, "action": "close"})


def probe(shim: Shim, base: str, catalog_bytes: int,
          v2_advertised: bool) -> List[Tuple[str, bool, str]]:
    out: List[Tuple[str, bool, str]] = []

    # ── 0. the catalog the live backend actually serves ──────────────────────
    out.append((
        "the live endpoint advertises V2 addressing (role+name) within budget",
        v2_advertised and catalog_bytes <= 12000,
        f"catalog={catalog_bytes}B v2_role_name={v2_advertised}",
    ))

    # ── 1. happy path: a real AX name, resolved with NO snapshot ─────────────
    before = len(shim.call_ms)
    handle = _open(shim, f"{base}/grid?live=1")
    acted = shim.call("act", {
        "target": handle,
        "actions": [
            {"op": "click", "role": "textbox", "name": "Cell A1"},
            {"op": "press", "text": "alpha\tbeta\tgamma", "expect": {"js": GRID_EXPECT}},
        ],
    }, timeout=90.0)
    calls = len(shim.call_ms) - before  # tab(new) + this act
    sc = _sc(acted)
    met = None
    for step in sc.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("expect"), dict):
            met = step["expect"].get("met")
    out.append((
        "role+name resolves a real AX name and the write is 2 calls (tab + act, no snapshot)",
        (not acted.get("isError")) and sc.get("verification") == "confirmed"
        and met is True and calls == 2,
        f"calls={calls} verification={sc.get('verification')} expect.met={met} "
        f"cause={sc.get('cause')}",
    ))
    shim.call("tab", {"target": handle, "action": "close"})

    # ── 2. ambiguity fails closed and dispatches nothing ─────────────────────
    handle = _open(shim, f"{base}/dup?live=1")
    ambiguous = shim.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "button", "name": "Save"}],
    })
    adet = _sc(ambiguous).get("details") or {}
    after = _sc(shim.call("snapshot", {"target": handle}))
    body = str(after.get("page_text") or "")
    out.append((
        "an ambiguous role+name fails closed and clicks nothing",
        bool(ambiguous.get("isError")) and _sc(ambiguous).get("cause") == "AMBIGUOUS_TARGET"
        and int(adet.get("match_count") or 0) == 2 and "clicked" not in body,
        f"cause={_sc(ambiguous).get('cause')} matches={adet.get('match_count')} "
        f"page_clicked={'clicked' in body}",
    ))
    shim.call("tab", {"target": handle, "action": "close"})

    # ── 3. a non-interactive target is refused ───────────────────────────────
    handle = _open(shim, f"{base}/heading?live=1")
    heading = shim.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "heading", "name": "Signup"}],
    })
    hroles = (_sc(heading).get("details") or {}).get("roles")
    out.append((
        "a non-interactive role+name is refused",
        bool(heading.get("isError")) and _sc(heading).get("cause") == "TARGET_NOT_INTERACTIVE"
        and hroles == ["heading"],
        f"cause={_sc(heading).get('cause')} roles={hroles}",
    ))

    # ── 4. a miss hands back interactive candidates for an in-turn retry ─────
    miss = shim.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "button", "name": "Nope"}],
    })
    cands = (_sc(miss).get("details") or {}).get("candidates") or []
    out.append((
        "a miss returns interactive candidates for an in-turn retry",
        bool(miss.get("isError")) and _sc(miss).get("cause") == "ELEMENT_NOT_FOUND"
        and {"role": "button", "name": "Go"} in cands
        and not any(c.get("role") == "heading" for c in cands),
        f"cause={_sc(miss).get('cause')} candidates={cands}",
    ))
    shim.call("tab", {"target": handle, "action": "close"})

    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="V2 over the real stdio shim -> live backend.")
    ap.add_argument("--allow-live-browser", action="store_true",
                    help="permit the run against the live backend's browser (:9222)")
    ap.add_argument("--client", default="opencode", help="client token to present")
    args = ap.parse_args(argv)
    if not args.allow_live_browser:
        print("refusing to run: pass --allow-live-browser (drives the real browser)")
        return 2

    from comex_mcp.discovery import read_discovery_file
    doc = read_discovery_file() or {}
    print(f"[live-mcp] discovery -> {doc.get('url')} (pid={doc.get('pid')})")

    fixtures = v0.FixtureServer().start()
    shim = Shim(args.client)
    results: List[Tuple[str, bool, str]] = []
    t0 = time.perf_counter()
    try:
        init = shim.request("initialize",
                            {"protocolVersion": "2025-06-18", "capabilities": {}})
        server = (((init.get("result") or {}).get("serverInfo") or {}).get("name"))
        print(f"[live-mcp] initialize -> server={server}")

        listed = shim.request("tools/list", {"_meta": {"protocolVersion": "2025-11-25"}})
        tools = ((listed.get("result") or {}).get("tools") or [])
        by = {t["name"]: t for t in tools}
        act_props = ((((by.get("act") or {}).get("inputSchema") or {}).get("properties") or {})
                     .get("actions") or {}).get("items", {}).get("properties", {})
        catalog_bytes = len(json.dumps({"tools": tools}))
        v2 = all(k in act_props for k in ("role", "name", "nth"))
        print(f"[live-mcp] tools={sorted(by)} catalog={catalog_bytes}B v2={v2}")

        results = probe(shim, fixtures.base, catalog_bytes, v2)
    finally:
        shim.close()
        fixtures.stop()
    wall = round((time.perf_counter() - t0) * 1000.0, 1)

    print()
    failed = 0
    for name, ok, detail in results:
        failed += 0 if ok else 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\nPASS={failed == 0}  {len(results) - failed}/{len(results)}"
          f"  wall={wall}ms  calls={len(shim.call_ms)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
