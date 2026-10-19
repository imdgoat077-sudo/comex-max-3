#!/usr/bin/env python3
"""Real-browser probe of V2's addressing rules, against Chromium's own AX tree.

The unit tests pin the *logic* of each refusal against a canned accessibility tree.
A canned tree cannot show that Chromium actually reports the role/name the logic keys
on, nor that a real ambiguous page really fails closed. This probe does that on the
isolated stack and prints PASS/FAIL.

Two deliberate choices:

* the fixture routes it needs are injected into the V0 account's own
  ``FixtureServer``, so no page is duplicated and ``velocity_turn_account.py`` is
  untouched;
* "an ambiguous target clicked nothing" is proved from the *page*, not from the
  status code — the buttons append ``#hit`` to the body when clicked, so an
  unchanged body text is direct evidence that no dispatch happened.

Nothing here touches :9222 (``LiveServer`` refuses it without ``allow_live=True``).

Usage
-----
    .venv/bin/python scripts/velocity_v2_probe.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Tuple

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import velocity_turn_account as v0  # noqa: E402  (reuse the fixtures, not a copy)
from mcp_live_driver import LiveServer, LiveTools  # noqa: E402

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


async def _probe(tools: LiveTools, base: str) -> List[Tuple[str, bool, str]]:
    out: List[Tuple[str, bool, str]] = []

    # 1. Happy path on a real tree: the `aria-label` becomes the accessible name and
    #    the whole write is tab + act, with no snapshot. The window opens *before*
    #    the tab, so the counted calls are the ones the client really pays.
    before = len(tools.calls)
    handle = await v0._open(tools, f"{base}/grid?probe=grid")
    acted = await tools.call("act", {
        "target": handle,
        "actions": [
            {"op": "click", "role": "textbox", "name": "Cell A1"},
            {"op": "press", "text": "alpha\tbeta\tgamma", "expect": {"js": GRID_EXPECT}},
        ],
    })
    calls = len(tools.calls) - before
    out.append((
        "aria-label resolves; the write needs no snapshot (2 calls)",
        (not acted.is_error) and acted.verification == "confirmed" and calls == 2,
        f"calls={calls} v={acted.verification} cause={acted.cause}",
    ))
    await v0._close(tools, handle)

    # 2. Ambiguity must fail closed — and must not have dispatched.
    handle = await v0._open(tools, f"{base}/dup?probe=dup")
    ambiguous = await tools.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "button", "name": "Save"}],
    })
    details = ambiguous.structured.get("details") or {}
    after = await tools.call("snapshot", {"target": handle})
    body = str(after.structured.get("page_text") or "")
    out.append((
        "an ambiguous role+name fails closed and clicks nothing",
        bool(ambiguous.is_error) and ambiguous.cause == "AMBIGUOUS_TARGET"
        and int(details.get("match_count") or 0) == 2 and "clicked" not in body,
        f"cause={ambiguous.cause} matches={details.get('match_count')} "
        f"body_clicked={'clicked' in body}",
    ))
    await v0._close(tools, handle)

    # 3. A non-interactive target is refused: role+name is never stronger than a ref.
    handle = await v0._open(tools, f"{base}/heading?probe=heading")
    heading = await tools.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "heading", "name": "Signup"}],
    })
    h_roles = (heading.structured.get("details") or {}).get("roles")
    out.append((
        "a non-interactive role+name is refused",
        bool(heading.is_error) and heading.cause == "TARGET_NOT_INTERACTIVE"
        and h_roles == ["heading"],
        f"cause={heading.cause} roles={h_roles} "
        f"recovery={(heading.structured.get('recovery') or '')[:60]!r}",
    ))

    # 4. A miss hands back addressable, interactive candidates for an in-turn retry.
    miss = await tools.call("act", {
        "target": handle, "actions": [{"op": "click", "role": "button", "name": "Nope"}],
    })
    candidates = (miss.structured.get("details") or {}).get("candidates") or []
    out.append((
        "a miss returns interactive candidates for an in-turn retry",
        bool(miss.is_error) and miss.cause == "ELEMENT_NOT_FOUND"
        and {"role": "button", "name": "Go"} in candidates
        and not any(c.get("role") == "heading" for c in candidates),
        f"cause={miss.cause} candidates={candidates}",
    ))
    await v0._close(tools, handle)

    return out


def main() -> int:
    fixtures = v0.FixtureServer().start()
    results: List[Tuple[str, bool, str]] = []
    try:
        with LiveServer(cdp_url=v0.DEFAULT_CDP, client_name="v2-probe") as live:
            print(live.banner())
            results = live.run(lambda tools: _probe(tools, fixtures.base))
    finally:
        fixtures.stop()

    print()
    failed = 0
    for name, ok, detail in results:
        failed += 0 if ok else 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\nPASS={failed == 0}  {len(results) - failed}/{len(results)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
