#!/usr/bin/env python
"""
Run real tasks against the LIVE Comex browser through its MCP endpoint.

    .venv/bin/python scripts/comex_mcp_live.py google
    .venv/bin/python scripts/comex_mcp_live.py arxiv
    .venv/bin/python scripts/comex_mcp_live.py flipkart
    .venv/bin/python scripts/comex_mcp_live.py memory

Every call goes through the same five MCP tools the code agents use (``tab``,
``snapshot``, ``act``, ``run``), over the loopback HTTP endpoint, with a scoped
client token read from the token file and never printed. Nothing is hard-coded:
the URL comes from the discovery file and the token from ``~/.comex/mcp/tokens``.

This is the path that has never been exercised against the real browser before.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

sys.path.insert(0, ".")

from comex_mcp.discovery import read_discovery_file
from comex_mcp.http import client_token_files

PROTOCOL = "2025-11-25"


class LiveMcp:
    def __init__(self, client: str = "opencode") -> None:
        doc = read_discovery_file()
        if not doc or not doc.get("url"):
            raise SystemExit("No discovery file — is the Comex service running?")
        self.url = doc["url"]
        with open(client_token_files([client])[client], "r", encoding="utf-8") as fh:
            self.token = fh.read().strip()
        self._id = 0
        self.timings: List[Dict[str, Any]] = []

    def _post(self, payload: dict, timeout: float = 120.0) -> Dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")

    def call(self, method: str, params: Optional[dict] = None, *, timeout: float = 120.0) -> Dict[str, Any]:
        self._id += 1
        merged = dict(params or {})
        meta = dict(merged.get("_meta") or {})
        meta.setdefault("protocolVersion", PROTOCOL)
        merged["_meta"] = meta
        t0 = time.perf_counter()
        body = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": merged}, timeout=timeout)
        dt = (time.perf_counter() - t0) * 1000.0
        self.timings.append({"method": method, "ms": round(dt, 1)})
        if "error" in body:
            raise RuntimeError(f"protocol error: {body['error']}")
        return body.get("result") or {}

    def tool(self, name: str, arguments: dict, *, timeout: float = 120.0) -> Dict[str, Any]:
        t0 = time.perf_counter()
        result = self.call("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        dt = (time.perf_counter() - t0) * 1000.0
        # annotate the last timing with the tool name
        if self.timings:
            self.timings[-1]["tool"] = name
        if result.get("isError"):
            structured = result.get("structuredContent") or {}
            raise RuntimeError(f"{name} failed: [{structured.get('cause')}] {structured.get('message')}")
        return result.get("structuredContent") or {}

    # ── convenience ──────────────────────────────────────────────────────────
    def new_tab(self, url: str) -> str:
        out = self.tool("tab", {"target": "", "action": "new", "url": url})
        handle = out.get("handle")
        if not handle:
            raise RuntimeError(f"tab new returned no handle: {out}")
        return str(handle)

    def snapshot(self, handle: str, *, max_bytes: int = 40000, attempts: int = 5) -> Dict[str, Any]:
        """Read the a11y tree, retrying through the server's own navigation guard.

        A fresh page (or a just-submitted form) can be mid-load; the server answers
        ``ACTION_BLOCKED`` until the document settles. Rather than fail, settle and
        retry — the live browser's load races the read.
        """
        last = "unknown"
        for _ in range(attempts):
            res = self.call("tools/call", {"name": "snapshot",
                                           "arguments": {"target": handle, "max_bytes": max_bytes}})
            if res.get("isError"):
                structured = res.get("structuredContent") or {}
                cause = structured.get("cause")
                last = f"[{cause}] {structured.get('message')}"
                if cause == "ACTION_BLOCKED":
                    try:
                        self.wait_idle(handle)
                    except Exception:
                        pass
                    time.sleep(0.75)
                    continue
                raise RuntimeError(f"snapshot failed: {last}")
            structured = dict(res.get("structuredContent") or {})
            # The fenced page text is a content block, not part of structuredContent.
            structured["_text"] = "".join(
                str(b.get("text", "")) for b in (res.get("content") or []) if isinstance(b, dict)
            )
            return structured
        raise RuntimeError(f"snapshot failed after {attempts} attempts: {last}")

    def wait_idle(self, handle: str, *, timeout_ms: int = 15000) -> Dict[str, Any]:
        """The page must be idle before a read/action; navigation races the read."""
        return self.wait_condition(handle, {"type": "idle"}, timeout_ms=timeout_ms)

    def wait_condition(self, handle: str, condition: dict, *, timeout_ms: int = 20000) -> Dict[str, Any]:
        return self.tool("act", {"target": handle,
                                 "actions": [{"op": "wait", "condition": condition}],
                                 "timeout_ms": timeout_ms})

    def refs_by_role(self, snap: Dict[str, Any], *roles: str) -> List[Dict[str, Any]]:
        wanted = set(roles)
        return [r for r in (snap.get("refs") or []) if r.get("role") in wanted]

    def live_url(self, handle: str) -> str:
        """Read location.href through the MCP surface (the snapshot's `url` is stale)."""
        out = self.wait_condition(handle, {"type": "js", "expression": "location.href"}, timeout_ms=5000)
        for step in out.get("steps") or []:
            res = step.get("result")
            if isinstance(res, dict) and res.get("detail"):
                return str(res["detail"]).replace("expression -> ", "")
        return "(unknown)"

    def text_of(self, snap: Dict[str, Any], limit: int = 4000) -> str:
        return str(snap.get("page_text") or snap.get("_text") or "")[:limit]


def task_google(mcp: LiveMcp) -> int:
    print("[1/4] open Google")
    handle = mcp.new_tab("https://www.google.com/")
    print(f"      handle={handle}")
    mcp.wait_idle(handle)

    print("[2/4] snapshot the page and find the search box")
    snap = mcp.snapshot(handle)
    print(f"      snap: nodes={snap.get('node_count')} bytes={snap.get('bytes')} "
          f"truncated={snap.get('truncated')} url={snap.get('url')} refs={len(snap.get('refs') or [])}")
    boxes = mcp.refs_by_role(snap, "searchbox", "textbox", "combobox")
    if not boxes:
        print("      no search box found in the a11y tree; all refs:")
        for r in snap.get("refs") or []:
            print(f"        {r.get('ref'):>4} {r.get('role'):<12} {str(r.get('name'))[:70]!r}")
        print("      --- page text ---")
        print(mcp.text_of(snap, 2500) or "(empty)")
        return 1
    ref = boxes[0]["ref"]
    print(f"      search box ref={ref} name={boxes[0].get('name')!r}")

    print("[3/4] type the query and submit (one batched act)")
    out = mcp.tool("act", {
        "target": handle,
        "fields": [{"ref": ref, "text": "browser MCP server benchmark", "submit": True}],
    })
    print(f"      verification={out.get('verification')}")
    print(f"      live url after submit: {mcp.live_url(handle)}")

    print("[4/4] wait for the results container, then snapshot the results")
    mcp.wait_condition(handle, {"type": "selector", "selector": "#search", "state": "visible"},
                       timeout_ms=25000)
    mcp.wait_idle(handle)
    # Give Google's results DOM time to commit to the a11y tree.
    time.sleep(3.0)
    link_out = mcp.wait_condition(handle, {"type": "js", "expression": "document.querySelectorAll('a').length"},
                                  timeout_ms=5000)
    print(f"      js link count: {link_out}")
    print(f"      live url after wait:    {mcp.live_url(handle)}")
    results = mcp.snapshot(handle, max_bytes=80000)
    links = [r for r in (results.get("refs") or []) if r.get("role") == "link"]
    print(f"      result page: {results.get('node_count')} nodes, {len(links)} links, url={results.get('url')}")
    print("      top links:")
    for link in links[:8]:
        print(f"        - {link.get('name')!r} -> {link.get('href')}")
    print("      --- page text (first 1500 chars) ---")
    print(mcp.text_of(results, 1500))
    return 0


def task_arxiv(mcp: LiveMcp) -> int:
    print("[1/3] open arXiv search")
    handle = mcp.new_tab("https://arxiv.org/search/?query=browser+agent&searchtype=all")
    mcp.wait_idle(handle)
    time.sleep(4.0)
    snap = None
    for _ in range(3):
        snap = mcp.snapshot(handle, max_bytes=80000)
        if (snap.get("page_text") or "").strip():
            break
        time.sleep(2.0)
    print(f"      {snap.get('node_count')} nodes, page_text={len(snap.get('page_text') or '')} chars")
    print("      --- page text (first 1200 chars) ---")
    print(mcp.text_of(snap, 1200))
    return 0


def task_flipkart(mcp: LiveMcp) -> int:
    print("[1/3] open a Flipkart search")
    handle = mcp.new_tab("https://www.flipkart.com/search?q=laptop")
    mcp.wait_idle(handle)
    time.sleep(4.0)
    snap = None
    for _ in range(3):
        snap = mcp.snapshot(handle, max_bytes=80000)
        if (snap.get("page_text") or "").strip():
            break
        time.sleep(2.0)
    print(f"      {snap.get('node_count')} nodes, page_text={len(snap.get('page_text') or '')} chars")
    print("      --- page text (first 1200 chars) ---")
    print(mcp.text_of(snap, 1200))
    return 0


def task_memory() -> int:
    print("[1/1] graph memory follow-up (read-only, via the agent service)")
    import urllib.request

    with urllib.request.urlopen("http://127.0.0.1:8000/agent/graph/stats", timeout=15) as resp:
        stats = json.loads(resp.read().decode("utf-8"))
    print(f"      graph stats: {json.dumps(stats, ensure_ascii=False)[:400]}")
    return 0


TASKS = {
    "google": task_google,
    "arxiv": task_arxiv,
    "flipkart": task_flipkart,
    "memory": lambda mcp: task_memory(),
}


def main() -> int:
    which = sys.argv[1] if len(sys.argv) > 1 else "google"
    if which not in TASKS:
        print(f"unknown task '{which}'; choose from {sorted(TASKS)}")
        return 2
    mcp = LiveMcp()
    print(f"connected to {mcp.url}")
    t0 = time.perf_counter()
    try:
        rc = TASKS[which](mcp)
    except (RuntimeError, urllib.error.URLError) as exc:
        print(f"FAIL: {exc}")
        rc = 1
    total = (time.perf_counter() - t0) * 1000.0
    print()
    print("=== TIMINGS (ms) ===")
    for t in mcp.timings:
        tool = t.get("tool")
        label = f"{t['method']}" + (f" [{tool}]" if tool else "")
        print(f"  {label:32s} {t['ms']:8.1f}")
    print(f"  {'TOTAL':32s} {total:8.1f}")
    # persist
    out = {
        "task": which,
        "total_ms": round(total, 1),
        "calls": mcp.timings,
    }
    path = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "mcp_live_timings.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # append to a list of runs
    runs = []
    if os.path.exists(path):
        try:
            runs = json.loads(open(path).read())
            if not isinstance(runs, list):
                runs = [runs]
        except Exception:
            runs = []
    runs.append(out)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(runs, fh, indent=2, ensure_ascii=False)
    print(f"  saved -> {os.path.abspath(path)}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
