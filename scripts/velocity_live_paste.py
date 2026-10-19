#!/usr/bin/env python
"""
Live proof: an MCP client can write a Google Sheets cell and *prove* it.

The blocker this closes: an earlier attempt typed into ``.cell-input``, pressed
Enter, reported success, and left the cell empty. This script writes with the
five-tool surface (in-process, real browser — see ``scripts/mcp_live_driver.py``)
and verifies three independent ways:

1. **in-call** — one ``act`` call writes three cells *and* carries an ``expect``
   that reads the cell back, so a single call is write-plus-proof. The check is
   *cell-attributed*: it reads the name box as well as the formula bar, so it
   cannot pass while a different cell is active.
2. **in-page** — a fresh ``snapshot``; the accessibility tree exposes the active
   cell's value on the formula-bar node, so the committed value is readable.
   The name-box/formula-bar split fails closed: an ambiguous split is reported
   as "unknown" rather than guessed.
3. **out-of-band** — Google's own ``gviz`` export of the document, read through
   the same tools. This is the authoritative check: it does not depend on what
   the page tells us about itself. It is checked *positionally* — the markers
   must land in one row, in consecutive columns — because a substring search
   would not prove where a value went, and a leftover from an earlier run would
   satisfy it.

Markers carry a fresh random nonce, so nothing from a previous run can be
mistaken for this run's evidence.

It also documents a failure mode it found: writing into ``#t-formula-bar-input``
reports ``verification: confirmed`` while committing nothing.

    .venv/bin/python scripts/velocity_live_paste.py
    .venv/bin/python scripts/velocity_live_paste.py --text "a\tb\tc" --keep-tab
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.mcp_live_driver import LiveServer, LiveTools

#: The throwaway sheet created on 2026-10-19 for this test. Never the user's.
DEFAULT_SHEET = ("https://docs.google.com/spreadsheets/d/"
                 "1Yu3rG563jM5owDIgWt8qAJZzQtOs2p0oKeTdd4DJa3k/edit")


def _formula_bar_js(cell: str, value: str) -> str:
    """Read-only, **cell-attributed** check: the name box must read `cell` and the
    formula bar must read `value`, in one expression.

    The first clause is the point. An earlier version checked only the value, so
    it would have passed while a *different* cell was active — it asserted a
    value, never a cell. `document.getElementById` is unusable in an `expect`:
    V8 refuses it under `throwOnSideEffect` (measured 2026-10-19), so the DOM is
    reached through `document.querySelector`.
    """
    return (
        "((nb,fb)=>{"
        " const addr = (nb && nb.value!==undefined) ? String(nb.value).trim() : null;"
        " const raw = fb ? ((fb.value!==undefined && fb.value!==null) ? fb.value : fb.textContent) : null;"
        " const val = (raw===null || raw===undefined) ? null : String(raw).trim();"
        f" return addr === {json.dumps(cell.upper())} && val === {json.dumps(value)};"
        " })"
        "(document.querySelector('#t-name-box'), document.querySelector('#t-formula-bar-input'))"
    )


async def select_cell(tools: LiveTools, handle: str, cell: str) -> Dict[str, Any]:
    """Select a cell through the name box — the only addressable cell surface."""
    call = await tools.call("act", {
        "target": handle, "diff": "none",
        "actions": [
            {"op": "click", "selector": "#t-name-box"},
            {"op": "type", "selector": "#t-name-box", "text": cell, "submit": True},
        ],
    })
    return {"verification": call.structured.get("verification"), "cause": call.cause}


def _name_and_formula(refs: List[Dict[str, Any]], cell: str) -> Tuple[Optional[str], Optional[str]]:
    """Split Sheets' unnamed textboxes: the name box shows the address, the formula
    bar shows the active cell's committed value.

    Measured on the live page (2026-10-19) the toolbar presents, in AX order::

        e52 textbox name='' value='A1'                <- the name box
        e54 textbox name='' value='<the cell value>'  <- the formula bar
        e58 textbox name=''                            <- no `value` property
        e60 textbox name=''                            <- no `value` property

    so the rule is: the name box is the unnamed textbox whose value *is* the
    address, and the formula bar is the next unnamed textbox after it that
    carries a value at all. Fails closed — an address that never appeared, or no
    following value-bearing box, yields ``None`` instead of a guess, because a
    wrong pick would make a check pass that should have failed.
    """
    boxes = [r for r in refs
             if r.get("role") == "textbox" and not (r.get("name") or "").strip()]
    index = next((i for i, r in enumerate(boxes)
                  if str(r.get("value") or "").strip() == cell.upper()), None)
    if index is None:
        return None, None
    after = [r for r in boxes[index + 1:] if "value" in r]
    if not after:
        return boxes[index].get("value"), None
    return boxes[index].get("value"), after[0].get("value")


async def read_cells(tools: LiveTools, handle: str, cells: List[str]) -> Dict[str, Optional[str]]:
    """In-page verification: one snapshot per cell, value straight from the AX tree."""
    out: Dict[str, Optional[str]] = {}
    for cell in cells:
        await select_cell(tools, handle, cell)
        snap = await tools.call("snapshot", {"target": handle})
        _, value = _name_and_formula(snap.structured.get("refs") or [], cell)
        out[cell] = value
    return out


def _gviz_position_js(markers: List[str]) -> str:
    """A read-only boolean asserting the markers occupy one row, consecutive columns.

    This is the out-of-band check's whole point, and it has to run *in the page*
    because the exported table's text arrives through the accessibility tree as
    flattened text — there is no raw HTML on the MCP surface to parse. A boolean
    is what the `expect` channel returns, so the assertion is encoded as one:
    each marker's cell must be the previous marker's cell plus one `td`, and all
    of them must share a parent `<tr>`.

    A substring search over the page could not say any of this — it would pass
    for a marker sitting in the wrong column, in the wrong row, or left over from
    an earlier run.
    """
    return (
        "((want)=>{"
        " const tds = [].slice.call(document.querySelectorAll('td'));"
        " const at = (m)=>{ for (let i=0;i<tds.length;i++){"
        "   if (tds[i].textContent.trim() === m) return i; } return -1; };"
        " const idx = want.map(at);"
        " if (idx.some((i)=> i < 0)) return false;"
        " for (let k=1;k<idx.length;k++){"
        "   if (idx[k] !== idx[k-1] + 1) return false;"
        "   if (tds[idx[k]].parentNode !== tds[idx[k-1]].parentNode) return false; }"
        " return true;"
        " })(" + json.dumps(markers) + ")"
    )


async def gviz_check(tools: LiveTools, sheet_id: str, markers: List[str],
                     gid: str = "0", attempts: int = 3) -> Dict[str, Any]:
    """Out-of-band verification through Google's own export endpoint.

    The export is a fresh tab whose load is asynchronous — the first read can
    land on ``about:blank`` — so this retries the *read* (never a write) and
    reports how many attempts it took.
    """
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:html&gid={gid}"
    opened = await tools.call("tab", {"target": "", "action": "new", "url": url})
    handle = opened.structured.get("handle")
    if not handle:
        return {"met": None, "attempts": 0, "detail": "the export tab never opened", "sample": ""}
    try:
        result: Dict[str, Any] = {"met": None, "attempts": 0, "detail": "", "sample": ""}
        for attempt in range(1, attempts + 1):
            result["attempts"] = attempt
            await asyncio.sleep(1.2)
            act = await tools.call("act", {
                "target": handle,
                "actions": [{"op": "wait", "condition": {"settle": True},
                             "expect": {"js": _gviz_position_js(markers)}}],
            })
            steps = act.structured.get("steps") or []
            expect = next((s["expect"] for s in steps
                           if isinstance(s.get("expect"), dict)), {})
            result["met"] = expect.get("met")
            result["detail"] = expect.get("detail") or ""
            if result["met"] is True:
                snap = await tools.call("snapshot", {"target": handle, "max_bytes": 40000})
                result["sample"] = (snap.structured.get("page_text") or "")[:300].replace("\n", " ")
                return result
        return result
    finally:
        await tools.call("tab", {"target": handle, "action": "close"})


async def verify_all(tools: LiveTools, args: argparse.Namespace, handle: str, sheet_id: str,
                     cells: List[str], markers: List[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"cells": cells, "markers": markers, "handle": handle}

    # ── 1. write three cells and verify the read-back, in ONE call ───────────
    # Tab commits a cell and moves right; the trailing Enter commits the last one.
    press_text = "\t".join(markers) + "\n"
    verify_cell, verify_value = cells[-1], markers[-1]
    single = await tools.call("act", {
        "target": handle, "diff": "summary",
        "actions": [
            {"op": "click", "selector": "#t-name-box"},
            {"op": "type", "selector": "#t-name-box", "text": cells[0], "submit": True},
            {"op": "press", "text": press_text},
            {"op": "click", "selector": "#t-name-box"},
            {"op": "type", "selector": "#t-name-box", "text": verify_cell, "submit": True},
            {"op": "wait", "condition": {"settle": True},
             "expect": {"js": _formula_bar_js(verify_cell, verify_value)}},
        ],
    })
    steps = single.structured.get("steps") or []
    expects = [s.get("expect") for s in steps if isinstance(s.get("expect"), dict)]
    out["one_call"] = {
        "verification": single.structured.get("verification"),
        "cause": single.cause,
        "expect": expects[0] if expects else None,
        "steps": [s.get("op") for s in steps],
    }
    print(f"\n  1) one call: verification={out['one_call']['verification']} "
          f"expect={out['one_call']['expect']}")

    # ── 2. in-page read-back, one snapshot per cell ─────────────────────────
    inpage = await read_cells(tools, handle, cells)
    out["in_page"] = inpage
    out["in_page_ok"] = [c for c in cells if inpage.get(c) == markers[cells.index(c)]]
    print(f"  2) in-page  : " + ", ".join(f"{c}={inpage.get(c)!r}" for c in cells))

    # ── 3. out-of-band export, checked positionally ─────────────────────────
    located = await gviz_check(tools, sheet_id, markers)
    out["out_of_band"] = located
    print(f"  3) out-of-band: met={located['met']} attempts={located['attempts']} "
          f"detail={located['detail']!r}")

    # ── 4. the confirming lie: formula-bar write ────────────────────────────
    lie_cell = "A9"
    await select_cell(tools, handle, lie_cell)
    lie = await tools.call("act", {
        "target": handle, "diff": "summary",
        "actions": [{"op": "type", "selector": "#t-formula-bar-input",
                     "text": "LIEMARK", "submit": True}],
    })
    lie_read = await read_cells(tools, handle, [lie_cell])
    out["formula_bar_lie"] = {
        "reported_verification": lie.structured.get("verification"),
        "actually_written": lie_read.get(lie_cell),
    }
    print(f"  4) formula-bar write reported verification="
          f"{out['formula_bar_lie']['reported_verification']} "
          f"but {lie_cell}={lie_read.get(lie_cell)!r}")

    out["tool_calls"] = tools.report()
    return out


async def main_flow(tools: LiveTools, args: argparse.Namespace) -> Dict[str, Any]:
    values = args.text.split("\t")
    anchor = args.cell
    col = re.match(r"([A-Za-z]+)(\d+)", anchor)
    if col is None:
        raise SystemExit(f"--cell must look like A1, got {anchor!r}")
    row = col.group(2)
    cells = [f"{chr(ord(col.group(1).upper()) + i)}{row}" for i in range(len(values))]
    markers = [v.strip() for v in values]

    opened = await tools.call("tab", {"target": "", "action": "new", "url": args.sheet_url})
    if opened.is_error:
        raise SystemExit(f"could not open the sheet: {opened.cause} {opened.text}")
    handle = opened.structured["handle"]
    try:
        await asyncio.sleep(args.settle_s)
        snap = await tools.call("snapshot", {"target": handle})
        url = snap.structured.get("url") or ""
        match = re.search(r"/d/([^/]+)", url)
        if not match:
            raise SystemExit(f"the sheet never loaded (url={url!r})")
        sheet_id = match.group(1)
        refs = snap.structured.get("refs") or []
        print(f"  sheet ready: {len(refs)} refs, {snap.structured.get('bytes')}B, "
              f"id={sheet_id[:12]}…")
        return await verify_all(tools, args, handle, sheet_id, cells, markers)
    finally:
        # Always release the leased tab, even if a step above raised.
        if not args.keep_tab:
            await tools.call("tab", {"target": handle, "action": "close"})


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sheet-url", default=DEFAULT_SHEET)
    parser.add_argument("--cell", default="A1")
    parser.add_argument("--text", default=None, help="tab-separated values")
    parser.add_argument("--settle-s", type=float, default=3.0)
    parser.add_argument("--keep-tab", action="store_true")
    parser.add_argument("--cdp", default="http://127.0.0.1:9222",
                        help="CDP endpoint; defaults to the LIVE browser on :9222, which is "
                             "the point of this proof — it needs the user's signed-in session")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.text is None:
        # A fresh nonce, so no value from any earlier run can be mistaken for
        # this run's evidence.
        nonce = secrets.token_hex(4)
        args.text = f"cmx{nonce}a\tcmx{nonce}b\tcmx{nonce}c"

    # This is the one sanctioned live run: it writes to a scratch sheet inside the
    # user's own signed-in Google session, which is the only place the claim can
    # be tested. The scope is bounded to three cells of a throwaway document.
    with LiveServer(cdp_url=args.cdp, allow_live=True) as live:
        print(live.banner())
        report = live.run(lambda tools: main_flow(tools, args))

    if args.json:
        print(json.dumps(report, indent=2, default=str))

    print("\n  == tool call account ==")
    print(json.dumps(report.get("tool_calls") or {}, indent=2))

    located = report.get("out_of_band") or {}
    out_of_band = located.get("met") is True
    page_ok = len(report["in_page_ok"]) == len(report["cells"])
    in_call = (report.get("one_call") or {}).get("expect") or {}
    print(f"\n  PASS={out_of_band and page_ok}  "
          f"(out-of-band positional={out_of_band}, in-page={page_ok}, "
          f"in-call expect met={in_call.get('met')})")
    return 0 if (out_of_band and page_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
