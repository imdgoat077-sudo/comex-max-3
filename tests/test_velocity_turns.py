"""
Velocity Plan v3, phase V1 — tests that pin the four fixes that delete retry turns.

Each test names the defect it pins. They run with scripted fakes: no browser, no
CDP port, no network.

* settle before observing          (``snapshot`` no longer races a page load)
* the tree-empty retry              (one retry, server-side, not a client turn)
* honest verification               (a liveness probe is not a confirmation)
* recoverable ``stale_ref``         (the fresh refs ride along in the failure)
* a DOM supplement for sparse trees (one read is enough on real sites)
* ``paste`` for rich editors        (synthetic keys are dropped by grid editors)
* a ``settle`` wait type            (``idle`` can never fire on a canvas app)
"""

from __future__ import annotations

import json

import pytest

from comex_mcp.errors import ToolExecutionError
from test_comex_mcp import AX_TREE, FakeResult, FakeService, ctx_for, make_env, open_tab, rpc


# ── a fake that can answer settle / supplement / expectation evaluations ─────

_DOM_LINK = {"selector": "#go", "role": "link", "name": "More results",
             "href": "https://example.com/more", "disabled": False}


class ScriptedService(FakeService):
    """FakeService plus marker-dispatched ``Runtime.evaluate``."""

    def __init__(self, *, ax_reads=None, dom_entries=None, expect_value=None,
                 page_text="", focus_state="focused", dom_ref_name=None, settle_url=None,
                 expect_exception=False, **kw):
        super().__init__(**kw)
        #: When True, the expectation evaluation returns a V8 error instead of a value,
        #: the way `throwOnSideEffect` refuses a side-effecting read.
        self.expect_exception = expect_exception
        #: None → use FakeService's default tree. A list is consumed one read per call;
        #: an entry that is an Exception is raised (to simulate a mid-navigation read).
        self.ax_reads = list(ax_reads) if ax_reads is not None else None
        self.dom_entries = dom_entries if dom_entries is not None else []
        self.expect_value = expect_value if expect_value is not None else {"met": True}
        self.page_text = page_text
        self.focus_state = focus_state
        #: What the DOM-ref identity check should report for the target's label.
        self.dom_ref_name = dom_ref_name
        self.settle_url = settle_url if settle_url is not None else "https://example.com/"
        self.expressions = []
        self.eval_params = []

    async def cdp(self, context, method, params=None):
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            self.calls.append(("cdp", method))
            self.expressions.append(expr)
            self.eval_params.append(dict(params or {}))
            if "MutationObserver" in expr:
                url = self.settle_url
                if isinstance(url, list):
                    url = url.pop(0) if len(url) > 1 else url[0]
                return FakeResult({"result": {"value": {"settled": True, "reason": "quiet",
                                                        "waited_ms": 8, "url": url}}})
            if "a[href],button,input" in expr:
                return FakeResult({"result": {"value": {"entries": self.dom_entries, "dom_nodes": 200}}})
            if "{met:" in expr:
                if self.expect_exception:
                    return FakeResult({"exceptionDetails": {"text": "Refused to evaluate"},
                                       "result": {"type": "object", "subtype": "error",
                                                  "description": "Error: Refused to evaluate"}})
                return FakeResult({"result": {"value": self.expect_value}})
            if "activeElement" in expr:
                return FakeResult({"result": {"value": self.focus_state}})
            if "e.getAttribute('aria-label') || e.getAttribute('title')" in expr:
                name = self.dom_ref_name
                if name is None and self.dom_entries:
                    name = self.dom_entries[0].get("name", "")
                return FakeResult({"result": {"value": str(name or "").lower()}})
            if "document.body ? document.body.innerText" in expr:
                return FakeResult({"result": {"value": self.page_text}})
            return FakeResult({"result": {"value": None}})
        if method == "Accessibility.getFullAXTree" and self.ax_reads is not None:
            self.calls.append(("cdp", method))
            if not self.ax_reads:
                return FakeResult({"nodes": []})
            item = self.ax_reads.pop(0)
            if isinstance(item, Exception):
                raise item
            return FakeResult({"nodes": item})
        return await super().cdp(context, method, params)


def env_with(tmp_path, **kw):
    env = make_env(tmp_path)
    service = ScriptedService(**kw)
    env.service = service
    env.adapters._service = lambda: service
    return env


def cdp_methods(env):
    return [c[1] for c in env.service.calls if c[0] == "cdp"]


async def call(env, ctx, name, arguments):
    return await rpc(env.server, ctx, "tools/call", {"name": name, "arguments": arguments})


async def primed(tmp_path, **kw):
    """An env with an open tab and one snapshot already taken."""
    env = env_with(tmp_path, **kw)
    ctx = ctx_for(env.auth.mint("velocity"))
    handle = await open_tab(env, ctx)
    await call(env, ctx, "snapshot", {"target": handle})
    return env, ctx, handle


# ── V1.1 settle before observing ─────────────────────────────────────────────

async def test_snapshot_settles_before_reading_the_tree(tmp_path):
    env = env_with(tmp_path, page_text="hello")
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    assert resp["result"]["isError"] is False
    methods = cdp_methods(env)
    assert "Accessibility.getFullAXTree" in methods
    assert methods.index("Runtime.evaluate") < methods.index("Accessibility.getFullAXTree"), \
        "the settle must run before the tree is read"
    assert any("MutationObserver" in e for e in env.service.expressions)


async def test_snapshot_settle_can_be_switched_off(tmp_path):
    env = env_with(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    await call(env, ctx, "snapshot", {"target": handle, "settle": False})
    assert not any("MutationObserver" in e for e in env.service.expressions)


async def test_snapshot_retries_once_when_the_tree_is_empty(tmp_path):
    env = env_with(tmp_path, ax_reads=[[], AX_TREE])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    assert resp["result"]["isError"] is False
    assert cdp_methods(env).count("Accessibility.getFullAXTree") == 2, "must retry exactly once"
    assert resp["result"]["structuredContent"]["refs"], "the retry must yield the real refs"


async def test_snapshot_reports_the_cause_when_both_reads_fail(tmp_path):
    blocked = ToolExecutionError("ACTION_BLOCKED", "overlay intercepted the read")
    env = env_with(tmp_path, ax_reads=[blocked, blocked])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["cause"] == "ACTION_BLOCKED"


# ── V1.1b a DOM supplement when the tree is sparse ───────────────────────────
async def test_snapshot_supplements_a_sparse_tree_from_the_dom(tmp_path):
    env = env_with(tmp_path, dom_entries=[_DOM_LINK])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    sc = resp["result"]["structuredContent"]
    assert sc["dom_supplemented"] is True
    dom_refs = [r for r in sc["refs"] if r.get("source") == "dom"]
    assert [r["selector"] for r in dom_refs] == ["#go"]


async def test_dom_supplement_does_not_duplicate_what_the_tree_already_has(tmp_path):
    dup = {"selector": "#submit", "role": "button", "name": "Submit"}
    fresh = {"selector": "#next", "role": "link", "name": "Next"}
    env = env_with(tmp_path, dom_entries=[dup, fresh])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    sc = (await call(env, ctx, "snapshot", {"target": handle}))["result"]["structuredContent"]
    names = [r["name"] for r in sc["refs"]]
    assert names.count("Submit") == 1, "the a11y entry already covers it"
    assert "Next" in names


async def test_a_dom_ref_is_dispatched_by_its_own_selector(tmp_path):
    env = env_with(tmp_path, dom_entries=[_DOM_LINK])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    sc = (await call(env, ctx, "snapshot", {"target": handle}))["result"]["structuredContent"]
    dom_ref = next(r["ref"] for r in sc["refs"] if r.get("source") == "dom")

    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": dom_ref}]})
    assert resp["result"]["isError"] is False
    clicks = [c for c in env.service.calls if c[0] == "click"]
    assert clicks and clicks[-1][1] == "#go", "a DOM ref must not need a backend node id"


async def test_snapshot_retries_when_the_tree_belongs_to_the_previous_document(tmp_path):
    """Chromium commits the AX tree across IPC: a non-empty tree can still be the
    previous document's. The URL is the tell."""
    old = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Old"},
            "childIds": ["2"], "backendDOMNodeId": 1,
            "properties": [{"name": "url", "value": {"value": "https://old.example/"}}]},
           {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Old Button"},
            "childIds": [], "backendDOMNodeId": 7, "properties": []}]
    new = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "New"},
            "childIds": ["2"], "backendDOMNodeId": 1,
            "properties": [{"name": "url", "value": {"value": "https://example.com/"}}]},
           {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Submit"},
            "childIds": [], "backendDOMNodeId": 42, "properties": []}]
    env = env_with(tmp_path, ax_reads=[old, new], settle_url="https://example.com/")
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    sc = (await call(env, ctx, "snapshot", {"target": handle}))["result"]["structuredContent"]
    assert cdp_methods(env).count("Accessibility.getFullAXTree") == 2, "the previous document's tree must be rejected"
    assert [r["name"] for r in sc["refs"]] == ["Submit"], "refs must come from the live document"


async def test_snapshot_accepts_a_tree_that_reports_no_url(tmp_path):
    """Most trees omit the URL; not reporting one must not trigger a retry."""
    env = env_with(tmp_path, settle_url="https://example.com/")
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    assert resp["result"]["isError"] is False
    assert cdp_methods(env).count("Accessibility.getFullAXTree") == 1


async def test_a_dom_ref_that_no_longer_names_the_same_element_is_stale(tmp_path):
    """A CSS path can outlive the page and hit a different element. Acting on the
    wrong element is the worst outcome, so the identity is checked first."""
    env = env_with(tmp_path, dom_entries=[_DOM_LINK], dom_ref_name="Something else entirely")
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    sc = (await call(env, ctx, "snapshot", {"target": handle}))["result"]["structuredContent"]
    dom_ref = next(r["ref"] for r in sc["refs"] if r.get("source") == "dom")

    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": dom_ref}]})
    result = resp["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["cause"] == "STALE_REF"
    assert result["structuredContent"]["details"]["refs_fresh"], "recovery must be in the same turn"
    assert not [c for c in env.service.calls if c[0] == "click"], "the wrong element must never be clicked"


async def test_scoped_snapshot_is_not_supplemented(tmp_path):
    env = env_with(tmp_path, dom_entries=[_DOM_LINK])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await call(env, ctx, "snapshot", {"target": handle})
    sc = (await call(env, ctx, "snapshot", {"target": handle, "scope": "e1"}))["result"]["structuredContent"]
    assert sc["dom_supplemented"] is False
    assert not [r for r in sc["refs"] if r.get("source") == "dom"]


# ── V1.2 honest verification ─────────────────────────────────────────────────

async def test_act_noop_with_page_changed_is_still_noop(tmp_path):
    env, ctx, handle = await primed(tmp_path, page_changed=True)
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": "e1"}]})
    sc = resp["result"]["structuredContent"]
    assert sc["verification"] == "no-op", "a liveness probe must never read as confirmed"
    assert sc["page_changed"] is True, "the liveness hint is still reported, just not as proof"


async def test_act_structural_change_confirms(tmp_path):
    env, ctx, handle = await primed(tmp_path, page_changed=True, click_tree=AX_TREE + [
        {"nodeId": "9", "role": {"value": "link"}, "name": {"value": "New"},
         "childIds": [], "backendDOMNodeId": 99, "properties": []},
    ])
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": "e1"}]})
    assert resp["result"]["structuredContent"]["verification"] == "confirmed"


async def test_a_navigation_confirms_even_when_the_structure_matches(tmp_path):
    """A URL change is a real, verifiable effect; structure alone would call it a no-op."""
    env = env_with(tmp_path, page_changed=True, settle_url=["https://a.example/", "https://b.example/"])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    await call(env, ctx, "snapshot", {"target": handle})

    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": "e1"}]})
    sc = resp["result"]["structuredContent"]
    assert sc["verification"] == "confirmed"
    assert sc["delta"]["url_changed"] == {"from": "https://a.example/", "to": "https://b.example/"}


async def test_act_expectation_pass_confirms_without_a_structural_change(tmp_path):
    env, ctx, handle = await primed(tmp_path, page_changed=False, expect_value={"met": True})
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "expect": {"text_contains": "Done"}}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["verification"] == "confirmed"
    assert sc["steps"][0]["expect"]["met"] is True


async def test_act_expectation_failure_is_a_noop_with_a_recovery(tmp_path):
    env, ctx, handle = await primed(tmp_path, page_changed=True, expect_value={"met": False})
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "expect": {"text_contains": "Done"}}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["verification"] == "no-op"
    assert sc["expectations_failed"], "the failed check must be named"
    assert sc["recovery"], "the client must learn what to do without another turn"
    assert sc["refs_fresh"], "and it can retry against these refs immediately"


async def test_an_expectation_runs_read_only(tmp_path):
    env, ctx, handle = await primed(tmp_path, expect_value={"met": True})
    await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "expect": {"js": "location.pathname === '/'"}}],
    })
    # every expectation expression must have been evaluated engine-restricted;
    # `throwOnSideEffect` makes V8 refuse anything that could change the page.
    expectation_params = [
        p for e, p in zip(env.service.expressions, env.service.eval_params)
        if "{met:" in e
    ]
    assert expectation_params, "no expectation expression was evaluated"
    assert all(p.get("throwOnSideEffect") is True for p in expectation_params), \
        "an expectation must be read-only, never a code channel"


# ── V1.3 recoverable stale_ref ───────────────────────────────────────────────

async def test_stale_ref_error_carries_the_fresh_refs(tmp_path):
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": "e999"}]})
    result = resp["result"]
    assert result["isError"] is True
    sc = result["structuredContent"]
    assert sc["cause"] == "STALE_REF"
    assert sc["details"]["refs_fresh"], "recovery must not cost another call"
    assert sc["details"]["generation"]


async def test_stale_ref_without_any_snapshot_says_so(tmp_path):
    env = env_with(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": "e1"}]})
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "STALE_REF"
    assert sc["details"]["refs_fresh"] == []
    assert "snapshot" in sc["recovery"].lower()


# ── V2.1 paste: the rich-editor path ─────────────────────────────────────────

async def test_paste_inserts_text_without_clicking(tmp_path):
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "paste", "ref": "e1", "text": "hello world"}],
    })
    assert resp["result"]["isError"] is False
    assert "Input.insertText" in cdp_methods(env)
    assert not [c for c in env.service.calls if c[0] == "click"], "paste must not click the target"
    assert any("activeElement" in e for e in env.service.expressions), "it must focus first"


async def test_paste_with_submit_presses_enter(tmp_path):
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "paste", "ref": "e1", "text": "q", "submit": True}],
    })
    assert resp["result"]["isError"] is False
    assert "press_keys" in [c[0] for c in env.service.calls]


async def test_paste_reports_a_missing_target_without_a_second_turn(tmp_path):
    env, ctx, handle = await primed(tmp_path, focus_state="missing")
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "paste", "ref": "e1", "text": "x"}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "ELEMENT_NOT_FOUND"
    assert sc["details"]["selector"]


async def test_paste_requires_text(tmp_path):
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "paste", "ref": "e1"}]})
    assert resp["result"]["structuredContent"]["cause"] == "VALIDATION_ERROR"


# ── the catalog contract ─────────────────────────────────────────────────────

def test_catalog_exposes_the_new_verbs_within_the_size_budget():
    from comex_mcp.catalog import TOOLS, tools_list_document

    act = next(t for t in TOOLS if t["name"] == "act")
    item = act["inputSchema"]["properties"]["actions"]["items"]["properties"]
    assert "paste" in item["op"]["enum"]
    assert item["expect"]["additionalProperties"] is False
    assert "expect" in act["inputSchema"]["properties"]["fields"]["items"]["properties"]

    snapshot = next(t for t in TOOLS if t["name"] == "snapshot")
    assert "settle" in snapshot["inputSchema"]["properties"]
    assert "dom_supplemented" in snapshot["outputSchema"]["properties"]

    size = len(json.dumps(tools_list_document()))
    assert size <= 12000, f"the catalog grew past its 12,000-char budget: {size}"


# ── V1.4 a wait that can succeed on a canvas app ─────────────────────────────

class ChurnCdp:
    """A canvas app: readyState is complete, but text and node counts churn forever."""

    def __init__(self):
        self.n = 0

    async def send(self, method, params=None):
        expr = str((params or {}).get("expression") or "")
        self.n += 1
        if "innerText.length" in expr:
            return {"result": {"type": "object",
                               "value": ["complete", 1000 + self.n, 900, 4000 + self.n, "https://sheets.example/"]}}
        if "scrollHeight" in expr:
            return {"result": {"type": "object", "value": ["complete", "https://sheets.example/", 900]}}
        return {"result": {"type": "object", "value": None}}


def test_settle_is_a_recognized_wait_type():
    from nervous.page_io import _WAIT_TYPES, normalize_wait_condition

    assert "settle" in _WAIT_TYPES
    assert normalize_wait_condition({"type": "settle"})["type"] == "settle"
    assert normalize_wait_condition({"settle": True})["type"] == "settle"


async def test_idle_times_out_but_settle_succeeds_on_a_canvas_app():
    from nervous.page_io import wait_for

    idle = await wait_for(ChurnCdp(), None, {"type": "idle"}, timeout_ms=400, poll_ms=50)
    assert idle["met"] is False
    assert "settle" in (idle.get("hint") or ""), "the timeout must point at the working alternative"

    settled = await wait_for(ChurnCdp(), None, {"type": "settle", "quiet_ms": 150},
                             timeout_ms=3000, poll_ms=50)
    assert settled["met"] is True
    assert settled["detail"] == "structure settled"


# ── V1.5 an adversarial audit's findings, each pinned ────────────────────────
#
# A "false confirm" is the worst error this server can make: the client stops
# looking, so a silent failure becomes permanent. These pin the audit's fixes.

_NEW_LINK = {"nodeId": "9", "role": {"value": "link"}, "name": {"value": "New"},
             "childIds": [], "backendDOMNodeId": 99, "properties": []}


async def test_act_without_a_baseline_snapshot_cannot_claim_success(tmp_path):
    """No snapshot means no baseline. Treating every node as 'added' would report a
    confident success for any action, including one that did nothing."""
    env = env_with(tmp_path, page_changed=True, click_tree=AX_TREE + [_NEW_LINK])
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)  # deliberately no snapshot

    resp = await call(env, ctx, "act", {
        "target": handle, "actions": [{"op": "click", "selector": "#go"}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["verification"] == "unavailable"
    assert sc["delta"]["status"] == "no-baseline"
    assert "snapshot" in sc["recovery"].lower()


async def test_act_with_diff_none_is_unavailable_not_noop(tmp_path):
    """`no-op` claims an observation. With no measurement there is none."""
    env, ctx, handle = await primed(tmp_path, page_changed=True)
    resp = await call(env, ctx, "act", {
        "target": handle, "diff": "none", "actions": [{"op": "click", "ref": "e1"}],
    })
    assert resp["result"]["structuredContent"]["verification"] == "unavailable"


async def test_run_keeps_a_confirmed_step_when_a_later_step_measures_nothing(tmp_path):
    """A trailing `wait` runs with diff=none. It must not undo an earlier success,
    or a working chain looks inert and the client retries for nothing."""
    env, ctx, handle = await primed(tmp_path, page_changed=True, page_text="ready",
                                    click_tree=AX_TREE + [_NEW_LINK])
    resp = await call(env, ctx, "run", {"target": handle, "steps": [
        {"op": "act", "actions": [{"op": "click", "ref": "e1"}]},
        {"op": "wait", "condition": {"text": "ready"}},
    ]})
    sc = resp["result"]["structuredContent"]
    assert sc["step_count"] == 2
    assert sc["steps"][0]["result"]["verification"] == "confirmed"
    assert sc["verification"] == "confirmed"


async def test_an_expectation_that_cannot_run_is_not_counted_as_failed(tmp_path):
    """V8 refusing the read is 'cannot tell', never 'it did not happen'."""
    env, ctx, handle = await primed(tmp_path, page_changed=False, expect_exception=True)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "expect": {"js": "noop()"}}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["steps"][0]["expect"]["met"] is None, "an unreadable check is not a failure"
    assert "expectations_failed" not in sc, "it must not be blamed on the expectation"
    assert sc["verification"] == "no-op", "the measured delta stands on its own"


async def test_scoped_snapshot_with_a_ref_needs_a_previous_snapshot(tmp_path):
    """`scope='e1'` must resolve as a ref, never silently degrade to a text search."""
    env = env_with(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle, "scope": "e1"})
    sc = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True
    assert sc["cause"] == "STALE_REF"
    assert sc["details"]["scope"] == "e1"


def test_reason_settle_is_honoured_not_downgraded_to_idle():
    """The docstring advertises `{'reason': 'settle'}`; the idle fallback used to
    swallow it."""
    from nervous.page_io import normalize_wait_condition

    assert normalize_wait_condition({"reason": "settle"})["type"] == "settle"
    assert normalize_wait_condition({"reason": "whatever"})["type"] == "idle"


async def test_paste_refuses_to_type_into_whatever_else_has_focus(tmp_path):
    """insertText goes to the focused element. Without focus, the text would land
    somewhere else and still report success."""
    env, ctx, handle = await primed(tmp_path, focus_state="not-focused")
    resp = await call(env, ctx, "act", {
        "target": handle, "actions": [{"op": "paste", "ref": "e1", "text": "x"}],
    })
    sc = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True
    assert sc["cause"] == "ELEMENT_NOT_FOCUSABLE"
    assert "Input.insertText" not in cdp_methods(env), "nothing may be inserted"


async def test_a_dom_ref_whose_element_now_says_nothing_is_stale(tmp_path):
    """An empty label cannot confirm identity; dispatching anyway is the worst case."""
    from test_velocity_turns import _DOM_LINK

    env, ctx, handle = await primed(tmp_path, dom_entries=[_DOM_LINK], dom_ref_name="")
    ref = [r for r in (await call(env, ctx, "snapshot", {"target": handle}))["result"]
           ["structuredContent"]["refs"] if r.get("source") == "dom"][0]["ref"]
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "ref": ref}]})
    assert resp["result"]["structuredContent"]["cause"] == "STALE_REF"


def test_the_ref_registry_is_bounded_and_deletes_evicted_spills(tmp_path):
    from comex_mcp.refs import RefRegistry, SnapshotState

    registry = RefRegistry()
    registry.MAX_STATES = 3
    spill = tmp_path / "snapshot.txt"
    spill.write_text("a very large tree")

    for i in range(5):
        state = SnapshotState(generation=f"g{i}", created_at=float(i))
        if i == 0:
            state.spilled_to = str(spill)
        registry.store("client", f"tab{i}", state)

    assert len(registry._states) == 3, "the registry must not grow without bound"
    assert not spill.exists(), "an evicted snapshot's spill file must be deleted"


def test_replacing_a_snapshot_keeps_the_old_spill_readable(tmp_path):
    """An `act` re-snapshots, but the *client* may still be reading the path the
    previous response returned. Deleting on supersession breaks that read; spills
    are collected by age and count instead (adversarial audit, finding e)."""
    from comex_mcp.refs import RefRegistry, SnapshotState

    registry = RefRegistry()
    spill = tmp_path / "old.txt"
    spill.write_text("old")
    registry.store("client", "tab",
                   SnapshotState(generation="g1", created_at=1.0, spilled_to=str(spill)))
    registry.store("client", "tab", SnapshotState(generation="g2", created_at=2.0))

    assert spill.exists(), "a superseded spill must survive until its reader is done"


def test_the_spill_pruner_collects_old_files_and_never_the_new_one(tmp_path):
    from comex_mcp.refs import _prune_spills
    import os
    import time as _time

    for i in range(5):
        path = tmp_path / f"snapshot-g{i}-dead.txt"
        path.write_text("x")
        os.utime(path, (1000.0 + i, 1000.0 + i))
    fresh = tmp_path / "snapshot-gnew-c0de.txt"
    fresh.write_text("x")
    os.utime(fresh, (_time.time(), _time.time()))

    _prune_spills(str(tmp_path), keep=str(fresh), ttl_s=10.0, max_files=100)
    assert fresh.exists(), "the file just written is never collected"
    assert not any(p.name.startswith("snapshot-g0") for p in tmp_path.iterdir())

    # ...and the count cap trims the oldest even when everything is fresh.
    _prune_spills(str(tmp_path), keep=str(fresh), ttl_s=1e9, max_files=1)
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == [fresh.name]


async def test_run_does_not_hide_a_later_no_op_behind_an_earlier_confirmed(tmp_path):
    """The chain's *last meaningful* step decides. A trailing step that measured
    and found nothing is real negative evidence, not noise to be discarded."""
    env, ctx, handle = await primed(tmp_path, page_changed=True, click_tree=AX_TREE + [_NEW_LINK],
                                    expect_value={"met": False})
    resp = await call(env, ctx, "run", {"target": handle, "steps": [
        {"op": "act", "actions": [{"op": "click", "ref": "e1"}]},
        {"op": "act", "actions": [{"op": "click", "ref": "e1",
                                   "expect": {"js": "false"}}]},
    ]})
    sc = resp["result"]["structuredContent"]
    assert sc["steps"][0]["result"]["verification"] == "confirmed"
    assert sc["steps"][1]["result"]["verification"] == "no-op"
    assert sc["verification"] == "no-op", "a failed later expectation must not be masked"
    assert sc["expectations_failed"]


async def test_an_unavailable_expect_is_reported_but_never_as_a_failure(tmp_path):
    """"Could not evaluate" must be visible without drilling into `steps[]`, and
    must not be counted in `expectations_failed`."""
    env, ctx, handle = await primed(tmp_path, page_changed=False, expect_exception=True)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "expect": {"js": "nope()"}}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["expectations_unavailable"][0]["met"] is None
    assert "expectations_failed" not in sc
    assert "querySelector" in sc["recovery"]


# ── V2.2 role+name addressing: the observation that is no longer needed ──────
#
# V0 measured the blind write at three calls: tab + snapshot + act. The ref only
# exists once an observation has created it. An accessible role+name is authored
# in advance, so the same write needs no observation at all — and the node is
# still dispatched by tag, exactly like a ref, so nothing downstream changes.

class ResolvingService(ScriptedService):
    """Records which backend node a `role`/`name` resolution landed on."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.resolved_backends = []

    async def cdp(self, context, method, params=None):
        if method == "DOM.resolveNode":
            self.resolved_backends.append((params or {}).get("backendNodeId"))
        return await super().cdp(context, method, params)


def ax_with(*nodes):
    """A tree of RootWebArea plus (role, name, backendDOMNodeId) triples."""
    tree = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Page"},
             "childIds": [], "backendDOMNodeId": 1, "properties": []}]
    for i, (role, name, backend) in enumerate(nodes, start=2):
        tree.append({"nodeId": str(i), "role": {"value": role}, "name": {"value": name},
                     "childIds": [], "backendDOMNodeId": backend, "properties": []})
    return tree


def clicks(env):
    return [c for c in env.service.calls if c[0] == "click"]


async def test_role_name_addressing_needs_no_snapshot(tmp_path):
    """The whole point: the target is named without being observed first.

    No `snapshot` is taken, so there is no ref registry state at all — if the
    action had needed a ref it would fail with STALE_REF. It succeeds, and the
    click lands on a node tagged inside this same call.
    """
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Submit", 42)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)  # deliberately NO snapshot

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Submit"}],
    })
    assert resp["result"]["isError"] is False
    assert env.adapters._refs.state_for(ctx.client_id, handle) is None, \
        "the point is that no snapshot was needed"
    assert "Accessibility.getFullAXTree" in cdp_methods(env), "resolved against the a11y tree"
    assert len(clicks(env)) == 1
    assert clicks(env)[0][1].startswith('[data-comex-mcp-ref="'), \
        "the node must be tagged and dispatched exactly like a ref"


async def test_the_role_and_name_are_case_and_space_insensitive(tmp_path):
    """An accessible name is human text; a stray case or space must not cost a turn."""
    env = env_with(tmp_path, ax_tree=ax_with(("button", "  Submit  ", 42)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "Button", "name": "submit"}],
    })
    assert resp["result"]["isError"] is False


async def test_an_ambiguous_role_name_is_refused_with_candidates(tmp_path):
    """Clicking the wrong element is the worst outcome, so ambiguity must fail closed."""
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Save", 10), ("button", "Save", 11)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Save"}],
    })
    sc = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True
    assert sc["cause"] == "AMBIGUOUS_TARGET"
    assert sc["details"]["match_count"] == 2
    assert len(sc["details"]["candidates"]) == 2
    assert "nth" in sc["recovery"]
    assert not clicks(env), "an ambiguous target must never be clicked"


async def test_nth_picks_the_second_match(tmp_path):
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Save", 10), ("button", "Save", 11)))
    env.service = ResolvingService(ax_tree=ax_with(("button", "Save", 10), ("button", "Save", 11)))
    env.adapters._service = lambda: env.service
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Save", "nth": 1}],
    })
    assert resp["result"]["isError"] is False
    assert env.service.resolved_backends == [11], "nth is 0-based over the matches"


async def test_a_missing_role_name_hands_back_addressable_candidates(tmp_path):
    """A miss must be correctable in the same turn, so it names what *is* there."""
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Submit", 42), ("textbox", "Search", 43)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Nope"}],
    })
    sc = resp["result"]["structuredContent"]
    assert resp["result"]["isError"] is True
    assert sc["cause"] == "ELEMENT_NOT_FOUND"
    candidates = sc["details"]["candidates"]
    assert {"role": "button", "name": "Submit"} in candidates
    assert all(c["name"] for c in candidates), \
        "an unnamed node is not addressable by name and must not be offered"
    assert not clicks(env)


async def test_an_out_of_range_nth_is_refused(tmp_path):
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Save", 10)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Save", "nth": 3}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "ELEMENT_NOT_FOUND"
    assert sc["details"]["match_count"] == 1
    assert not clicks(env)


async def test_a_ref_still_wins_when_both_are_given(tmp_path):
    """Precedence is explicit so a template cannot silently change the target."""
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1", "role": "button", "name": "Nothing"}],
    })
    assert resp["result"]["isError"] is False
    assert len(clicks(env)) == 1


async def test_an_action_with_no_addressing_names_all_three_ways(tmp_path):
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click"}]})
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "VALIDATION_ERROR"
    message = sc["message"]
    assert "ref" in message and "selector" in message and "role" in message


async def test_a_non_interactive_target_is_refused_for_a_click(tmp_path):
    """role+name must never be a *stronger* capability than a ref.

    A `snapshot` only ever refs ``INTERACTIVE_ROLES``, so a `heading` can never be
    aimed by ref. Without this rule a bare role could single out a container or the
    document root and click it — something no ref could do.
    """
    env = env_with(tmp_path, ax_tree=ax_with(("heading", "Signup", 77), ("button", "Go", 78)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "heading", "name": "Signup"}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "TARGET_NOT_INTERACTIVE"
    assert sc["details"]["roles"] == ["heading"]
    assert "selector" in sc["recovery"], "the client must be told how to aim at it"
    assert not clicks(env), "a non-interactive target must never be clicked"


async def test_the_interactive_rule_applies_to_typing_too(tmp_path):
    """It is a per-verb rule (click/type/select/paste), not only a click guard."""
    env = env_with(tmp_path, ax_tree=ax_with(("heading", "Signup", 77)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "type", "role": "heading", "name": "Signup", "text": "x"}],
    })
    assert resp["result"]["structuredContent"]["cause"] == "TARGET_NOT_INTERACTIVE"


async def test_a_bare_role_still_works_for_one_interactive_match(tmp_path):
    """The guard must not outlaw the useful case: a single match with no `name`."""
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Go", 78)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {"target": handle, "actions": [{"op": "click", "role": "button"}]})
    assert resp["result"]["isError"] is False
    assert len(clicks(env)) == 1


async def test_a_recovery_hint_never_offers_a_non_interactive_target(tmp_path):
    """A hint the action itself would reject is worse than no hint."""
    env = env_with(tmp_path, ax_tree=ax_with(("heading", "Signup", 77), ("button", "Go", 78)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Nope"}],
    })
    candidates = resp["result"]["structuredContent"]["details"]["candidates"]
    assert {"role": "button", "name": "Go"} in candidates
    assert not any(c["role"] == "heading" for c in candidates)


# ── the three defects an adversarial review found (each was a fail-open) ─────

async def test_an_empty_name_is_not_a_wildcard_for_unnamed_nodes(tmp_path):
    """`name=""` must not degrade into "any unnamed node of this role".

    Empty folds to empty, so a naive comparison lets `name=""` match every unnamed
    node — a fail-open in the one path that must fail closed. An empty label must
    be treated as *absent*, leaving the role alone to decide.
    """
    env = env_with(tmp_path, ax_tree=ax_with(("button", "", 91), ("button", "Go", 92)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": ""}],
    })
    sc = resp["result"]["structuredContent"]
    assert sc["cause"] == "AMBIGUOUS_TARGET", "two buttons remain; the empty name must not pick one"
    assert not clicks(env)


async def test_a_blank_name_alone_is_a_validation_error(tmp_path):
    """Nothing to match on at all is a client error, not a wildcard."""
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Go", 92)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "name": "   "}],
    })
    assert resp["result"]["structuredContent"]["cause"] == "VALIDATION_ERROR"
    assert not clicks(env)


async def test_two_ax_views_of_one_node_are_not_a_false_ambiguity(tmp_path):
    """AX can expose one element twice; that is one node, so it must not cost a turn.

    A container and its text child (or shadow-DOM representations) can share a
    `backendDOMNodeId`. Counting them as two matches is a *false* ambiguity — the
    client burns a turn on `nth` to reach the element it already named.
    """
    env = env_with(tmp_path, ax_tree=ax_with(("button", "Submit", 42), ("button", "Submit", 42)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "role": "button", "name": "Submit"}],
    })
    assert resp["result"]["isError"] is False, "one physical node must not read as ambiguous"
    assert len(clicks(env)) == 1


async def test_a_scoped_scroll_scrolls_the_target_not_the_window(tmp_path):
    """A ref/role-scoped scroll must scroll *that* element.

    `scroll` resolved a target and then dispatched `action['selector']` instead, so
    a scroll aimed by ref or by role+name silently scrolled the window — the wrong
    element, reported as fine.
    """
    env, ctx, handle = await primed(tmp_path)
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "scroll", "ref": "e1", "delta_y": 200}],
    })
    assert resp["result"]["isError"] is False
    scrolls = [c for c in env.service.calls if c[0] == "scroll"]
    assert scrolls, "the scroll must be dispatched"
    assert str(scrolls[0][1]).startswith('[data-comex-mcp-ref="'), \
        "the resolved selector must reach the service, not action['selector']"


async def test_a_scoped_scroll_is_also_interactive_only(tmp_path):
    """`scroll` resolves a target, so it follows the same rule as a click."""
    env = env_with(tmp_path, ax_tree=ax_with(("heading", "Feed", 71)))
    ctx = ctx_for(env.auth.mint("v2"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "scroll", "role": "heading", "name": "Feed", "delta_y": 200}],
    })
    assert resp["result"]["structuredContent"]["cause"] == "TARGET_NOT_INTERACTIVE"

