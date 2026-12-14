#!/usr/bin/env python3
"""What is actually in a snapshot's bytes — a composition measurement for V3.

V2 halved the blind write's bytes by removing an observation it did not need. The
remaining large item was the *blind read*: the accessibility tree was rendered
**twice** into one result — once as machine JSON (``structuredContent.refs``) and
once as an indented text fence. This measures the composition so the claim can be
checked rather than assumed.

V3 landed: the text blocks are now a one-line header, a compact one-line-per-ref
index and the page text — the tree is not re-rendered. The pre-V3 baselines were
taken with this same script at commit ``ee3ab43`` (check that commit out and re-run
to reproduce)::

    30-link list          10,474 B → 5,308 B   (text block 6,367 → 1,201)
    small form             1,381 B →   950 B   (text block   824 →   393)
    3-input grid           1,003 B →   850 B   (text block   512 →   359)
    12 identical buttons   2,131 B → 2,893 B   (the +762 B is the container hint)

The last row is the one honest cost: the old indented fence conveyed which row a
button sat in *by indentation only*, and `structuredContent` carried no hierarchy
at all. Restoring that information machine-readably costs ~63 B per ambiguous
element — and stops an agent from clicking the wrong "Add to cart".

It also reports what the *remaining* cut would buy (drop the ref index entirely)
and what the container hints cost.

Read-only against the isolated stack. Nothing here touches :9222.

Usage
-----
    .venv/bin/python scripts/velocity_snapshot_diet_probe.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import velocity_turn_account as v0  # noqa: E402
from mcp_live_driver import CallRecord, LiveServer, LiveTools  # noqa: E402

# The production formatting, so this cannot drift from what ships.
from comex_mcp.adapters import _compact_ref_line, _fence, _snapshot_header  # noqa: E402

ROUTES = (
    ("/list", "30-link list"),
    ("/form", "small form"),
    ("/grid", "3-input grid"),
    ("/shop", "12 repeated buttons"),
)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


async def _measure(tools: LiveTools, base: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for route, label in ROUTES:
        handle = await v0._open(tools, f"{base}{route}?diet={label}")
        snap: CallRecord = await tools.call("snapshot", {"target": handle})
        sc = snap.structured
        refs = sc.get("refs") or []
        page_text = str(sc.get("page_text") or "")

        field_bytes: Counter = Counter()
        for entry in refs:
            for key, value in entry.items():
                field_bytes[key] += _size({key: value})

        header = _snapshot_header(sc)
        index = "\n".join(_compact_ref_line(e) for e in refs)
        # The floor: what `content` would cost with no ref index at all.
        floor_a = len(header) + len(_fence(page_text, "PAGE_TEXT"))

        rows.append({
            "label": label,
            "content_bytes": snap.content_bytes,
            "structured_bytes": _size(sc),
            "text_bytes": len(snap.text),
            "refs": len(refs),
            "refs_bytes": _size(refs),
            "page_text_bytes": len(page_text),
            "field_bytes": dict(field_bytes.most_common()),
            "header_bytes": len(header),
            "index_bytes": len(index),
            "hinted": sum(1 for e in refs if e.get("context")),
            "hint_bytes": field_bytes.get("context", 0),
            "floor_a": floor_a,
            "sample_lines": [_compact_ref_line(e) for e in refs[:3]],
        })
        await v0._close(tools, handle)
    return rows


def main() -> int:
    fixtures = v0.FixtureServer().start()
    try:
        with LiveServer(cdp_url=v0.DEFAULT_CDP, client_name="diet-probe") as live:
            print(live.banner())
            rows = live.run(lambda tools: _measure(tools, fixtures.base))
    finally:
        fixtures.stop()

    print()
    for row in rows:
        total = row["content_bytes"]
        struct = row["structured_bytes"]
        text = row["text_bytes"]
        print(f"— {row['label']}: content={total} B  (model-visible, V3)")
        print(f"      structured JSON  {struct:>6} B  {100.0 * struct / total:5.1f}%")
        print(f"      text block       {text:>6} B  {100.0 * text / total:5.1f}%  "
              f"(header + ref index + page text)")
        print(f"      refs={row['refs']} ({row['refs_bytes']} B inside the JSON), "
              f"page_text={row['page_text_bytes']} B")
        for key, value in row["field_bytes"].items():
            print(f"        refs[].{key:<8} {value:>6} B  {100.0 * value / total:5.1f}% of the call")
        if row["hinted"]:
            print(f"      container hints: {row['hinted']}/{row['refs']} refs "
                  f"({row['hint_bytes']} B) — paid only where labels collide")
            for line in row["sample_lines"]:
                print(f"        {line}")
        else:
            print(f"      container hints: none needed "
                  f"(every role+name is unique, so the index costs nothing extra)")
        print(f"      → floor: drop the ref index too = {row['floor_a']} B  "
              f"({100.0 * (total - row['floor_a']) / total:5.1f}% smaller than V3)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
