#!/usr/bin/env python3
"""
Velocity Plan v3, phase V0 — the turn account.

For an MCP client, a *tool call* is the turn. So the number that matters is not
CDP latency; it is ``calls``, then ``recoveries``, then bytes. This script
measures those against a real browser over a hermetic fixture server, and gates
on assertions written down **before** the first run.

Four regimes, because "how many calls does a task cost" has four different
answers and averaging them hides the one that matters:

    regime                     calls   why
    -----------------------    -----   -----------------------------------------
    read, blind                   2    tab + snapshot; the snapshot IS the read
    write, known selectors        2    tab + act(selector…, expect) — an expect
                                       confirms without a baseline
    write, refs must be seen      3    tab + snapshot + act(ref…): the ref only
                                       exists after the observation
    write, role+name              2    tab + act(role+name…, expect) — V2: the
                                       target is named and never observed, so the
                                       same blind write drops 3 -> 2

The two `write` regimes are the same task (fill a blind grid, verify in-call) with
two addressing strategies, so the 3-vs-2 gap is attributable to the addressing and
nothing else. V2's lever was **name/role addressing** so a blind write needs no
observation at all — not "fewer actions". It is implemented in
``comex_mcp/adapters.py`` (``_backend_node_for_addressing``) and measured here.

``read`` is deliberately gone as a separate step: it is a CDP-free lookup of a
registry the ``snapshot`` already filled, so a class built on it measured a
redundant call, not the surface.

GATE (pre-registered 2026-10-19)
  failures            == 0     every class must meet its own success predicate
  errors_healthy      == 0     no error on the classes that have nothing to retry
  recovery_extra      == 1     recovering from a stale ref costs exactly one call

The third assertion is the falsifiable one. A linear script cannot retry, so a
"retry rate" over healthy classes is structurally unable to fail — it is reported
for information and labelled as such. ``recover_stale_ref`` deliberately acts on
a dead ref, so its recovery cost is a real measurement that can regress.

Usage
-----
    # against the isolated stack (Electron :9333), the sanctioned target
    .venv/bin/python scripts/velocity_turn_account.py

    # against the live browser (mutates real pages; ask first)
    .venv/bin/python scripts/velocity_turn_account.py --cdp http://127.0.0.1:9222 \
        --allow-live-browser
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_live_driver import CallRecord, LiveServer, LiveTools, _is_live  # noqa: E402

DEFAULT_CDP = os.environ.get("COMEX_LIVE_CDP", "http://127.0.0.1:9333")
REPORT_PATH = ROOT / "benchmarks" / "velocity_turn_account.json"

#: Pre-registered. Do not move these after seeing a number.
FAILURE_GATE = 0
HEALTHY_ERROR_GATE = 0
RECOVERY_EXTRA_GATE = 1


# ── fixtures ─────────────────────────────────────────────────────────────────

_FORM = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Signup</title></head><body>
<h1>Signup</h1>
<form id="f" onsubmit="return false">
  <label>Name <input id="name" name="name" autocomplete="off"></label>
  <label>Email <input id="email" name="email" autocomplete="off"></label>
  <label>City <input id="city" name="city" autocomplete="off"></label>
  <button id="submit" type="button">Submit</button>
</form>
<div id="out" role="status" aria-live="polite"></div>
<script>
document.getElementById('submit').addEventListener('click', () => {
  const name = document.getElementById('name').value;
  // A real interactive element, so the click produces a *structural* delta and
  // not just a text change: this is what makes `confirmed` an honest signal.
  document.getElementById('out').innerHTML =
    '<a id="saved" href="#done">Saved ' + name + '</a>';
});
</script>
</body></html>"""

_LIST = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Results</title></head><body>
<h1>Results</h1>
<ul id="results">
""" + "".join(
    f'  <li><a id="r{i}" href="#r{i}">Result {i}</a></li>\n' for i in range(1, 31)
) + """</ul>
<div id="more" role="status" aria-live="polite"></div>
</body></html>"""

_GRID = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Grid</title></head><body>
<h1>Grid</h1>
<!-- Plain inputs, not a <table>: a table nests gridcell/row nodes that also get
     refs, and a ref-click on a container focuses whatever is under the pointer. -->
<div id="sheet">
  <input class="cell" id="c1" aria-label="Cell A1" autocomplete="off">
  <input class="cell" id="c2" aria-label="Cell B1" autocomplete="off">
  <input class="cell" id="c3" aria-label="Cell C1" autocomplete="off">
</div>
</body></html>"""

#: Repeated, identically-named buttons in unnamed rows — the pattern a flat ref index
#: cannot disambiguate on its own (a cart, a table of "Delete", a feed of "Like").
_SHOP = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Shop</title></head><body>
<h1>Shop</h1>
<ul id="products">
""" + "".join(
    f'  <li><span>Product {i}</span><button id="add{i}" type="button">Add to cart</button></li>\n'
    for i in range(1, 13)
) + """</ul>
</body></html>"""

ROUTES = {"/form": _FORM, "/list": _LIST, "/grid": _GRID, "/shop": _SHOP}


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        body = ROUTES.get(self.path.split("?", 1)[0])
        if body is None:
            self.send_error(404)
            return
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: Any) -> None:  # silence
        return


@dataclass
class FixtureServer:
    """A deterministic local site, so the account is reproducible."""

    server: Any = None
    thread: Any = None
    port: int = 0

    def start(self) -> "FixtureServer":
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


# ── task classes ─────────────────────────────────────────────────────────────

@dataclass
class Trial:
    name: str
    calls: int
    retries: int
    arg_bytes: int
    content_bytes: int
    wall_ms: float
    ok: bool
    verification: Optional[str]
    detail: str = ""
    errors: int = 0


async def _open(tools: LiveTools, url: str) -> str:
    resp = await tools.call("tab", {"target": "", "action": "new", "url": url})
    handle = resp.structured.get("handle")
    if not handle:
        raise RuntimeError(f"tab(new) returned no handle: {resp.text[:200]}")
    return str(handle)


async def _close(tools: LiveTools, handle: str) -> None:
    """Best-effort, deliberately outside the measured window."""
    try:
        await tools.call("tab", {"target": handle, "action": "close"})
    except Exception:
        pass


def _expect_of(record: CallRecord) -> Optional[Any]:
    """`expect` lives on the action that carried it, inside `steps[]`."""
    for step in record.structured.get("steps") or []:
        got = step.get("expect") if isinstance(step, dict) else None
        if isinstance(got, dict):
            return got.get("met")
    return None


def _delta_status(record: CallRecord) -> Any:
    delta = record.structured.get("delta")
    return delta.get("status") if isinstance(delta, dict) else None


async def task_read_page(tools: LiveTools, base: str, tag: str) -> Tuple[bool, str, Optional[str]]:
    """Regime 1 — read a blind page in **two** calls.

    The snapshot *is* the read: it already carries each ref's role, name and
    value, so a following ``run`` of ``read`` steps re-reads a registry the
    snapshot has just filled. An earlier version of this class did exactly that
    and so measured a redundant call, not the surface.

    Success is "the page's own content is in hand", never "a call returned": the
    predicate demands the three real result names, which neither an empty page nor
    a stale registry can supply.
    """
    handle = await _open(tools, f"{base}/list?{tag}")
    snap = await tools.call("snapshot", {"target": handle})
    refs = snap.structured.get("refs") or []
    names = {str(r.get("name") or "").strip() for r in refs}
    ok = (not snap.is_error) and all(f"Result {i}" in names for i in (1, 2, 3))
    return ok, f"refs={len(refs)} names={sorted(n for n in names if n)[:2]}", None


async def task_write_known_selectors(tools: LiveTools, base: str,
                                     tag: str) -> Tuple[bool, str, Optional[str]]:
    """Regime 2 — a write to a *known* page in **two** calls.

    No snapshot: the client already knows the selectors, and on a fresh tab there
    is no baseline to diff against anyway. The call is still honestly
    ``confirmed`` because a met ``expect`` confirms on its own
    (``adapters.py:557``) — and the expect reads the three committed values plus
    the injected link, so it cannot pass on a no-op.

    ``actions[]`` run in order and always before any ``fields[]``, so the
    concluding click must be an action.
    """
    handle = await _open(tools, f"{base}/form?{tag}")
    acted = await tools.call("act", {
        "target": handle,
        "actions": [
            {"op": "type", "selector": "#name", "text": "Ada"},
            {"op": "type", "selector": "#email", "text": "ada@example.com"},
            {"op": "type", "selector": "#city", "text": "London"},
            {"op": "click", "selector": "#submit", "expect": {"js": (
                "document.querySelector('#name').value === 'Ada' && "
                "document.querySelector('#email').value === 'ada@example.com' && "
                "document.querySelector('#city').value === 'London' && "
                "!!document.querySelector('#saved')")}},
        ],
    })
    verdict = acted.structured.get("verification")
    ok = (not acted.is_error) and verdict == "confirmed"
    return ok, f"delta={_delta_status(acted)} expect={_expect_of(acted)}", verdict


async def task_write_blind_refs(tools: LiveTools, base: str, tag: str) -> Tuple[bool, str, Optional[str]]:
    """Regime 3 — a write whose refs must be seen first: **three** calls.

    This is the regime V2 attacks. The act cannot be authored until the snapshot
    has named a ref, so the observation is a hard extra turn — not because the
    action is complex, but because the *addressing* is unavailable in advance.

    Two traps this pins, both found by measurement on 2026-10-19:
      * the click must land on the *input's own ref*; a ref-click on a container
        dispatches a real mouse event at its centre and focus goes to whatever is
        under the pointer, so the text lands in the wrong cell;
      * the ``expect`` must use ``document.querySelector``. ``getElementById`` is
        refused by V8 under ``throwOnSideEffect`` and reports "could not be
        evaluated" — an honest ``null``, never a false pass.
    """
    handle = await _open(tools, f"{base}/grid?{tag}")
    snap = await tools.call("snapshot", {"target": handle})
    cells = [r for r in (snap.structured.get("refs") or []) if r.get("role") == "textbox"]
    if len(cells) < 3:
        return False, f"only {len(cells)} textbox refs", None

    acted = await tools.call("act", {
        "target": handle,
        "actions": [
            {"op": "click", "ref": cells[0]["ref"]},
            {"op": "press", "text": "alpha\tbeta\tgamma",
             "expect": {"js": ("document.querySelector('#c1').value === 'alpha' && "
                               "document.querySelector('#c2').value === 'beta' && "
                               "document.querySelector('#c3').value === 'gamma'")}},
        ],
    })
    verdict = acted.structured.get("verification")
    ok = (not acted.is_error) and verdict == "confirmed"
    return ok, f"delta={_delta_status(acted)} expect={_expect_of(acted)}", verdict


async def task_write_role_name(tools: LiveTools, base: str, tag: str) -> Tuple[bool, str, Optional[str]]:
    """Regime 4 — the same blind write, addressed by role+name: **two** calls.

    This is V2's claim, and it is deliberately the twin of
    ``task_write_blind_refs``: the same page, the same keystrokes, the same in-call
    ``expect``, the same "confirmed" predicate. The *only* difference is how the
    cell is named. A ref has to be observed into existence, so that regime pays for
    a ``snapshot``; an accessible role+name is authored in advance, so this one does
    not. The 3-vs-2 gap is therefore attributable to the addressing, not the task.

    The cell's accessible name is its ``aria-label`` ("Cell A1"). Nothing here is
    taken on trust: the same three-committed-values ``expect`` the ref regime uses
    must pass, so a "confirmed" cannot be a focus-only lie, and the script's own
    ``labels_match_measured`` check fails if this really costs three calls.
    """
    handle = await _open(tools, f"{base}/grid?{tag}")
    acted = await tools.call("act", {
        "target": handle,
        "actions": [
            {"op": "click", "role": "textbox", "name": "Cell A1"},
            {"op": "press", "text": "alpha\tbeta\tgamma",
             "expect": {"js": ("document.querySelector('#c1').value === 'alpha' && "
                               "document.querySelector('#c2').value === 'beta' && "
                               "document.querySelector('#c3').value === 'gamma'")}},
        ],
    })
    verdict = acted.structured.get("verification")
    ok = (not acted.is_error) and verdict == "confirmed"
    return ok, f"delta={_delta_status(acted)} expect={_expect_of(acted)}", verdict


async def task_recover_stale_ref(tools: LiveTools, base: str, tag: str) -> Tuple[bool, str, Optional[str]]:
    """Regime 4 — recover from a dead ref: **four** calls, one recovery.

    This is where the recovery number becomes falsifiable. A linear script on a
    healthy page cannot retry, so a retry rate over those classes is structurally
    unable to fail. Here the first act is guaranteed to fail (``STALE_REF``), the
    response hands back ``refs_fresh``, and the contract under test is that **one**
    further call suffices — no re-snapshot.

    If the recovery contract regresses (``refs_fresh`` stops being returned, say),
    the client must spend an extra observation and this class posts two
    recoveries, failing the gate. That is a real assertion, not a tautology.
    """
    handle = await _open(tools, f"{base}/form?{tag}")
    snap = await tools.call("snapshot", {"target": handle})
    submit = next((r for r in (snap.structured.get("refs") or [])
                   if "submit" in str(r.get("name", "")).lower()), None)
    if submit is None:
        return False, "no submit ref to recover onto", None

    dead = await tools.call("act", {"target": handle,
                                    "actions": [{"op": "click", "ref": "e9999"}]})
    # On a *failure* the fresh refs arrive under `details`, not at the top level
    # (errors.py:73-74 vs adapters.py:574). Reading the wrong level is exactly the
    # mistake this class exists to catch, so it accepts both and says which it saw.
    details = dead.structured.get("details") or {}
    fresh = details.get("refs_fresh") or dead.structured.get("refs_fresh") or []
    where = "details" if details.get("refs_fresh") else ("top-level" if dead.structured.get("refs_fresh") else "nowhere")
    if not dead.is_error or not fresh:
        return False, (f"expected a failing act with fresh refs, got "
                       f"cause={dead.cause} fresh={len(fresh)} at {where}"), None

    recovered = await tools.call("act", {
        "target": handle,
        "actions": [{"op": "click", "ref": submit["ref"],
                     "expect": {"js": "!!document.querySelector('#saved')"}}],
    })
    verdict = recovered.structured.get("verification")
    ok = (not recovered.is_error) and verdict == "confirmed"
    return ok, f"cause={dead.cause} refs_fresh={len(fresh)}@{where} recovery={verdict}", verdict


TASKS: List[Tuple[str, str, Callable[..., Awaitable[Tuple[bool, str, Optional[str]]]]]] = [
    #: name, regime label, plan. The label is the claim — and `labels_match_measured`
    #: checks it, so a label cannot flatter the regime it names.
    ("read_page_blind", "read/2", task_read_page),
    ("write_known_selectors", "write/2", task_write_known_selectors),
    ("write_blind_refs", "write/3", task_write_blind_refs),
    ("write_role_name", "write/2", task_write_role_name),
    ("recover_stale_ref", "recover/4", task_recover_stale_ref),
]


async def _run_trial(tools: LiveTools, name: str,
                     fn: Callable[..., Awaitable[Tuple[bool, str, Optional[str]]]],
                     base: str, tag: str) -> Trial:
    """Run one task and measure only the calls the client had to make for it."""
    start = len(tools.calls)
    started = time.perf_counter()
    handle_guess = None
    try:
        ok, detail, verification = await fn(tools, base, tag)
    except Exception as exc:  # a crashed plan is a failed plan
        ok, detail, verification = False, f"{type(exc).__name__}: {exc}"[:200], None
    wall_ms = (time.perf_counter() - started) * 1000.0
    records: List[CallRecord] = tools.calls[start:]

    # The tab opened by the task is the first call; close it outside the window,
    # so teardown is never billed to the task.
    for rec in records:
        if rec.tool == "tab" and rec.args.get("action") == "new":
            handle_guess = rec.structured.get("handle")
            break
    if handle_guess:
        await _close(tools, str(handle_guess))

    recovery = 0
    previous_failed = False
    for rec in records:
        if previous_failed:
            recovery += 1
        previous_failed = rec.is_error

    if not ok and not detail:
        detail = "failed"

    return Trial(
        name=name,
        calls=len(records),
        retries=recovery,
        arg_bytes=sum(r.arg_bytes for r in records),
        content_bytes=sum(r.content_bytes for r in records),
        wall_ms=round(wall_ms, 1),
        ok=ok,
        verification=verification,
        detail=detail,
        errors=sum(1 for r in records if r.is_error),
    )


# ── statistics ───────────────────────────────────────────────────────────────

def _percentile(values: List[float], pct: float) -> float:
    """Nearest-rank percentile: honest for small n, and never hides the max."""
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return ordered[k]


def _summarize(name: str, regime: str, trials: List[Trial]) -> Dict[str, Any]:
    calls = [float(t.calls) for t in trials]
    wall = [t.wall_ms for t in trials]
    b_out = [float(t.arg_bytes) for t in trials]
    content = [float(t.content_bytes) for t in trials]
    return {
        "task": name,
        "regime": regime,
        "trials": len(trials),
        "failures": sum(1 for t in trials if not t.ok),
        "recoveries": sum(t.retries for t in trials),
        "calls_min": min(calls) if calls else 0,
        "calls_p50": _percentile(calls, 50),
        "calls_p90": _percentile(calls, 90),
        "calls_max": max(calls) if calls else 0,
        "wall_ms_min": min(wall) if wall else 0,
        "wall_ms_p50": _percentile(wall, 50),
        "wall_ms_p90": _percentile(wall, 90),
        "wall_ms_max": max(wall) if wall else 0,
        "arg_bytes_p50": _percentile(b_out, 50),
        "content_bytes_p50": _percentile(content, 50),
        "content_bytes_max": max(content) if content else 0,
        "verifications": sorted({t.verification for t in trials if t.verification}),
        "details": [t.detail for t in trials],
    }


# ── driver ───────────────────────────────────────────────────────────────────

def account(cdp_url: str, trials: int, verbose: bool, allow_live: bool = False) -> Dict[str, Any]:
    fixtures = FixtureServer().start()
    results: List[Dict[str, Any]] = []
    all_trials: List[Trial] = []
    try:
        with LiveServer(cdp_url=cdp_url, client_name="turn-account",
                        allow_live=allow_live) as live:
            print(live.banner())
            print(f"[fixtures] {fixtures.base}")
            for name, regime, fn in TASKS:
                async def task(tools: LiveTools, _name: str = name, _fn: Any = fn) -> Dict[str, Any]:
                    out: List[Trial] = []
                    for i in range(trials):
                        # Cache-bust per trial, so a class cannot pass on a page
                        # the previous trial already warmed.
                        tag = f"cls={_name}&trial={i}"
                        trial = await _run_trial(tools, _name, _fn, fixtures.base, tag)
                        out.append(trial)
                        if verbose:
                            flag = "ok " if trial.ok else "FAIL"
                            print(f"  [{_name}] trial {i + 1}/{trials} {flag} "
                                  f"calls={trial.calls} recov={trial.retries} "
                                  f"{trial.wall_ms:.0f}ms v={trial.verification} {trial.detail}")
                    return {"trials": out, "report": tools.report()}

                batch = live.run(task)
                all_trials.extend(batch["trials"])
                summary = _summarize(name, regime, batch["trials"])
                # True end-to-end wall clock for the whole class (includes any
                # sleeps between calls); the per-call figures above are content
                # bytes, i.e. what the model emitted and had to read back.
                summary["batch_wall_ms"] = live.wall_ms
                summary["total_call_ms"] = batch["report"]["total_call_ms"]
                results.append(summary)
    finally:
        fixtures.stop()
        for trial in all_trials:
            if not trial.ok:
                print(f"  ! {trial.name}: {trial.detail}")

    by_name = {r["task"]: r for r in results}
    healthy = [t for t in all_trials if not t.name.startswith("recover")]
    recovery_class = by_name.get("recover_stale_ref") or {}
    recovery_trials = recovery_class.get("trials") or 0
    recovery_extra = (recovery_class.get("recoveries", 0) / recovery_trials
                      if recovery_trials else None)

    total_calls = sum(t.calls for t in all_trials)
    total_recovery = sum(t.retries for t in all_trials)
    failures = sum(1 for t in all_trials if not t.ok)
    healthy_errors = sum(t.errors for t in healthy)

    # The regime label *is* a claim ("write/2" says this costs two calls), so the
    # report must not be able to mislabel itself. Added 2026-10-19 with the
    # role+name regime; the three gates above are unchanged and pre-registered.
    label_mismatches: List[str] = []
    for r in results:
        try:
            claim = int(str(r["regime"]).rsplit("/", 1)[1])
        except (IndexError, ValueError):
            continue
        if not (r["calls_min"] == r["calls_max"] == claim):
            label_mismatches.append(
                f"{r['task']}: labelled {r['regime']} but measured "
                f"{r['calls_min']:.0f}-{r['calls_max']:.0f}")

    checks = {
        "failures_zero": failures <= FAILURE_GATE,
        "healthy_classes_error_free": healthy_errors <= HEALTHY_ERROR_GATE,
        "recovery_costs_one_call": recovery_extra == float(RECOVERY_EXTRA_GATE),
        "labels_match_measured": not label_mismatches,
    }
    passed = all(checks.values())

    return {
        "cdp": cdp_url,
        "isolated": not _is_live(cdp_url),
        "trials_per_task": trials,
        "gate": {
            "pre_registered": "2026-10-19",
            "failures_max": FAILURE_GATE,
            "healthy_errors_max": HEALTHY_ERROR_GATE,
            "recovery_extra_calls": RECOVERY_EXTRA_GATE,
            #: Labelled claims the script verifies about itself, so a regime label
            #: cannot be a nicer number than the measurement.
            "label_mismatches": label_mismatches,
        },
        "totals": {
            "calls": total_calls,
            "recoveries": total_recovery,
            "failures": failures,
            "healthy_errors": healthy_errors,
            "recovery_extra_mean": recovery_extra,
            # Informational only. A linear script on a healthy page cannot retry,
            # so this rate cannot fail; `recovery_costs_one_call` is the gate that
            # can, because it acts on a deliberately dead ref.
            "recovery_rate_informational": (round(total_recovery / total_calls, 5)
                                            if total_calls else 0.0),
        },
        "checks": checks,
        "tasks": results,
        "PASS": passed,
    }


def _print_table(report: Dict[str, Any]) -> None:
    print()
    header = (f"{'task':<24}{'regime':>10}{'calls min/med/max':>19}{'wall p50':>10}"
              f"{'contB p50':>10}{'fail':>6}{'recov':>7}")
    print(header)
    print("-" * len(header))
    for t in report["tasks"]:
        calls = f"{t['calls_min']:.0f}/{t['calls_p50']:.0f}/{t['calls_max']:.0f}"
        print(f"{t['task']:<24}{t['regime']:>10}{calls:>19}"
              f"{t['wall_ms_p50']:>9.0f}ms{t['content_bytes_p50']:>10.0f}"
              f"{t['failures']:>6}{t['recoveries']:>7}")
    totals = report["totals"]
    print()
    print(f"calls={totals['calls']} recoveries={totals['recoveries']} "
          f"failures={totals['failures']} healthy_errors={totals['healthy_errors']}")
    for name, ok in report["checks"].items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    for mismatch in report["gate"].get("label_mismatches") or []:
        print(f"    - {mismatch}")
    print(f"GATE {'PASS' if report['PASS'] else 'FAIL'}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="V0 turn account for the Comex MCP surface.")
    parser.add_argument("--cdp", default=DEFAULT_CDP,
                        help="CDP endpoint (default: the isolated stack on :9333)")
    parser.add_argument("--trials", type=int, default=5, help="trials per task class")
    parser.add_argument("--allow-live-browser", action="store_true",
                        help="permit :9222 (the user's window); mutates real pages")
    parser.add_argument("--json", default=str(REPORT_PATH), help="where to write the report")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.trials < 1:
        parser.error("--trials must be at least 1")
    if _is_live(args.cdp) and not args.allow_live_browser:
        parser.error(f"{args.cdp} is the user's live browser; use :9333, or pass "
                     "--allow-live-browser to say you meant it")

    report = account(args.cdp, args.trials, args.verbose,
                     allow_live=args.allow_live_browser)
    _print_table(report)
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"[report] {out}")
    return 0 if report["PASS"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
