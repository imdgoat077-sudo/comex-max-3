#!/usr/bin/env python3
"""What is actually in a snapshot's bytes? A composition measurement for V3.

V2 halved the blind write's bytes by removing an observation it did not need. The
remaining large item is the *blind read*: ~11.5 kB of model-visible content for
one page. V3 wants to diet that payload, but only if the bytes are *waste*. This
measures the composition so the claim can be checked rather than assumed:

  * how much is the ref list vs the page text;
  * within the refs, what each field costs (name / value / href / role);
  * what a tighter snapshot would actually save.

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


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


async def _measure(tools: LiveTools, base: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for route, label in (("/list", "30-link list"), ("/form", "small form"), ("/grid", "3-input grid")):
        handle = await v0._open(tools, f"{base}{route}?diet={label}")
        snap: CallRecord = await tools.call("snapshot", {"target": handle})
        sc = snap.structured
        refs = sc.get("refs") or []
        text = str(sc.get("page_text") or "")

        field_bytes: Counter = Counter()
        for entry in refs:
            for key, value in entry.items():
                field_bytes[key] += _size({key: value})

        rows.append({
            "label": label,
            "content_bytes": snap.content_bytes,
            "structured_bytes": _size(sc),
            "text_bytes": len(snap.text),
            "refs": len(refs),
            "refs_bytes": _size(refs),
            "page_text_bytes": len(text),
            "field_bytes": dict(field_bytes.most_common()),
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
        print(f"— {row['label']}: content={total} B")
        print(f"      structured JSON {struct:>6} B  {100.0 * struct / total:5.1f}%")
        print(f"      text block      {text:>6} B  {100.0 * text / total:5.1f}%  "
              f"(the same tree, rendered again)")
        print(f"      refs={row['refs']} ({row['refs_bytes']} B inside the JSON), "
              f"page_text={row['page_text_bytes']} B")
        for key, value in row["field_bytes"].items():
            share = (100.0 * value / total) if total else 0.0
            print(f"        refs[].{key:<6} {value:>6} B  {share:5.1f}% of the call")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
