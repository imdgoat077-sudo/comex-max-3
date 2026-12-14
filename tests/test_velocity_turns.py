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


# ── V3 — the snapshot payload diet ───────────────────────────────────────────
#
# `structuredContent` already carries every ref as JSON. Re-rendering that same
# tree as an indented text fence duplicated 51-61% of every snapshot's model-visible
# bytes (measured on real pages by scripts/velocity_snapshot_diet_probe.py: a 30-link
# page was 10,474 B, of which 6,367 B was the tree rendered a second time). The text
# view is now a one-line header plus a compact one-line-per-ref index, so a client
# that reads only `content` can still address every element — but the tree is not
# re-listed.


def _reads(tree):
    """The AX read is allowed to happen more than once (settle, retry)."""
    return [tree, tree, tree]


def _content_text(resp):
    return "\n".join(b.get("text", "") for b in resp["result"]["content"])


def _nested_tree():
    """A nested tree with text nodes the old tree fence would have re-listed."""
    return [
        {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Page"},
         "childIds": ["2"], "backendDOMNodeId": 1, "properties": []},
        {"nodeId": "2", "role": {"value": "navigation"}, "name": {"value": "Menu"},
         "childIds": ["3", "4"], "backendDOMNodeId": 2, "properties": []},
        {"nodeId": "3", "role": {"value": "StaticText"}, "name": {"value": "Home"},
         "childIds": [], "backendDOMNodeId": 3, "properties": []},
        {"nodeId": "4", "role": {"value": "link"}, "name": {"value": "Pricing"},
         "childIds": [], "backendDOMNodeId": 4,
         "properties": [{"name": "url", "value": {"value": "https://example.com/pricing"}}]},
    ]


async def test_snapshot_content_does_not_re_render_the_tree(tmp_path):
    """The text view must not duplicate the indentation and text nodes of the JSON."""
    env = env_with(tmp_path, ax_reads=_reads(_nested_tree()), page_text="Welcome home")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    assert resp["result"]["isError"] is False
    text = _content_text(resp)

    # the ref is still addressable from the text view...
    assert "e1 link" in text and "Pricing" in text
    # ...but the tree's own scaffolding is gone
    assert "RootWebArea" not in text and "StaticText" not in text
    assert not any(line.startswith(("  ", "- ")) for line in text.splitlines())
    # the header still describes the observation
    assert "COMEX snapshot" in text and "refs=1" in text
    # the href is not repeated: it is the largest field in the machine form
    assert "https://example.com/pricing" not in text
    assert resp["result"]["structuredContent"]["refs"][0]["href"] == "https://example.com/pricing"


async def test_snapshot_content_lists_every_ref_for_a_content_only_client(tmp_path):
    """A client that reads only `content` must still see every addressable element."""
    env = env_with(tmp_path, ax_reads=_reads(AX_TREE), page_text="hello")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    text = _content_text(resp)
    for entry in resp["result"]["structuredContent"]["refs"]:
        assert entry["ref"] in text and entry["role"] in text


async def test_snapshot_text_tracks_refs_not_irrelevant_nodes(tmp_path):
    """The falsifier: the text view is a ref index, so non-ref nodes must not inflate it.

    Under the old full-tree fence, 30 extra ``StaticText`` nodes added ~30 lines to
    the text block. Under the diet they add nothing, because the text view lists only
    what can be addressed.
    """
    def build(text_nodes):
        nodes = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Page"},
                  "childIds": [str(i) for i in range(2, 12 + text_nodes)],
                  "backendDOMNodeId": 1, "properties": []}]
        nid = 2
        for i in range(10):
            nodes.append({"nodeId": str(nid), "role": {"value": "link"},
                          "name": {"value": f"Item {i}"}, "childIds": [],
                          "backendDOMNodeId": nid,
                          "properties": [{"name": "url", "value": {"value": f"/i/{i}"}}]})
            nid += 1
        for i in range(text_nodes):
            nodes.append({"nodeId": str(nid), "role": {"value": "StaticText"},
                          "name": {"value": f"paragraph {i}"}, "childIds": [],
                          "backendDOMNodeId": nid, "properties": []})
            nid += 1
        return nodes

    async def text_len(sub, text_nodes):
        env = env_with(tmp_path / sub, ax_reads=_reads(build(text_nodes)), page_text="x")
        ctx = ctx_for(env.auth.mint("v3"))
        handle = await open_tab(env, ctx)
        resp = await call(env, ctx, "snapshot", {"target": handle})
        refs = resp["result"]["structuredContent"]["refs"]
        assert len(refs) == 10, refs
        return len(_content_text(resp))

    lean = await text_len("lean", 0)
    fat = await text_len("fat", 30)
    assert abs(fat - lean) < 200, f"30 text nodes changed the text view by {fat - lean} B"


async def test_snapshot_content_records_truncation_and_the_spill(tmp_path):
    """If the tree was truncated, the text view must say so and where the rest is.

    ``max_bytes`` is clamped to a 256-byte floor (``refs.py``), so the tree has to be
    genuinely large before anything spills.
    """
    big = _nested_tree()
    for i in range(40):
        nid = 100 + i
        big.append({"nodeId": str(nid), "role": {"value": "link"},
                    "name": {"value": f"A long descriptive link label number {i}"},
                    "childIds": [], "backendDOMNodeId": nid,
                    "properties": [{"name": "url", "value": {"value": f"/section/{i}/page"}}]})
    big[0]["childIds"] = ["2"] + [str(100 + i) for i in range(40)]

    env = env_with(tmp_path, ax_reads=_reads(big), page_text="x")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle, "max_bytes": 256})
    structured = resp["result"]["structuredContent"]
    text = _content_text(resp)
    assert structured["truncated"] is True and structured["spilled_to"]
    assert "truncated=true" in text and structured["spilled_to"] in text


async def test_snapshot_text_can_drop_the_ref_index_entirely(tmp_path, monkeypatch):
    """The wider cut is one flag away, and documented rather than implied."""
    import comex_mcp.adapters as adapters

    monkeypatch.setattr(adapters, "SNAPSHOT_TEXT_INCLUDES_REF_INDEX", False)
    env = env_with(tmp_path, ax_reads=_reads(AX_TREE), page_text="hello")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    text = _content_text(resp)
    assert "COMEX snapshot" in text and "hello" in text
    assert not any(line.startswith("e") for line in text.splitlines())


# agy's review of the diet (V3) flagged the one thing the flat index loses: the old
# indented fence was the ONLY carrier of container nesting, so two elements that
# differ only by which row/card they sit in become indistinguishable. That is a
# turn-waster. The fix pays for an ancestor hint only where it is load-bearing.


def _ambiguous_shop():
    """Two `Add to cart` buttons that only their container can tell apart."""
    return [
        {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Shop"},
         "childIds": ["2", "4"], "backendDOMNodeId": 1, "properties": []},
        {"nodeId": "2", "role": {"value": "group"}, "name": {"value": "iPhone 15"},
         "childIds": ["3"], "backendDOMNodeId": 2, "properties": []},
        {"nodeId": "3", "role": {"value": "button"}, "name": {"value": "Add to cart"},
         "childIds": [], "backendDOMNodeId": 3, "properties": []},
        {"nodeId": "4", "role": {"value": "group"}, "name": {"value": "Pixel 9"},
         "childIds": ["5"], "backendDOMNodeId": 4, "properties": []},
        {"nodeId": "5", "role": {"value": "button"}, "name": {"value": "Add to cart"},
         "childIds": [], "backendDOMNodeId": 5, "properties": []},
    ]


async def test_snapshot_disambiguates_identically_named_elements(tmp_path):
    """Two elements with the same role+name must stay tellable apart in one read."""
    env = env_with(tmp_path, ax_reads=_reads(_ambiguous_shop()), page_text="shop")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    refs = resp["result"]["structuredContent"]["refs"]
    assert [r["name"] for r in refs] == ["Add to cart", "Add to cart"]
    assert [r.get("context") for r in refs] == ['group "iPhone 15"', 'group "Pixel 9"']

    lines = [ln for ln in _content_text(resp).splitlines() if "Add to cart" in ln]
    assert len(lines) == 2 and len(set(lines)) == 2, lines


async def test_a_nameless_container_still_disambiguates(tmp_path):
    """Measured shape: identical buttons in rows that have no accessible name.

    A name-only rule produced zero hints here, leaving every ref identical.
    """
    tree = [
        {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Shop"},
         "childIds": ["2", "5"], "backendDOMNodeId": 1, "properties": []},
        {"nodeId": "2", "role": {"value": "listitem"}, "name": {"value": ""},
         "childIds": ["3", "4"], "backendDOMNodeId": 2, "properties": []},
        {"nodeId": "3", "role": {"value": "StaticText"}, "name": {"value": "Product 3"},
         "childIds": [], "backendDOMNodeId": 3, "properties": []},
        {"nodeId": "4", "role": {"value": "button"}, "name": {"value": "Add to cart"},
         "childIds": [], "backendDOMNodeId": 4, "properties": []},
        {"nodeId": "5", "role": {"value": "listitem"}, "name": {"value": ""},
         "childIds": ["6", "7"], "backendDOMNodeId": 5, "properties": []},
        {"nodeId": "6", "role": {"value": "StaticText"}, "name": {"value": "Product 4"},
         "childIds": [], "backendDOMNodeId": 6, "properties": []},
        {"nodeId": "7", "role": {"value": "button"}, "name": {"value": "Add to cart"},
         "childIds": [], "backendDOMNodeId": 7, "properties": []},
    ]
    env = env_with(tmp_path, ax_reads=_reads(tree), page_text="shop")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    refs = resp["result"]["structuredContent"]["refs"]
    assert [r.get("context") for r in refs] == ['listitem "Product 3"', 'listitem "Product 4"']

    lines = [ln for ln in _content_text(resp).splitlines() if "Add to cart" in ln]
    assert len(lines) == 2 and len(set(lines)) == 2, lines


async def test_snapshot_omits_the_container_hint_when_labels_are_unique(tmp_path):
    """No collision → no hint → the diet costs nothing on an ordinary page."""
    env = env_with(tmp_path, ax_reads=_reads(AX_TREE), page_text="hi")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    refs = resp["result"]["structuredContent"]["refs"]
    assert refs and all("context" not in r for r in refs)
    assert "(in " not in _content_text(resp)


async def test_the_container_hint_is_capped(tmp_path):
    """A hint is a disambiguator, not a transcript: it must not re-inflate the read."""
    long_name = "Product card with a very verbose accessible name " * 3
    tree = _ambiguous_shop()
    tree[1]["name"]["value"] = long_name
    tree[3]["name"]["value"] = long_name

    env = env_with(tmp_path, ax_reads=_reads(tree), page_text="x")
    ctx = ctx_for(env.auth.mint("v3"))
    handle = await open_tab(env, ctx)

    resp = await call(env, ctx, "snapshot", {"target": handle})
    contexts = [r["context"] for r in resp["result"]["structuredContent"]["refs"]]
    assert all(len(c) <= 80 and c.endswith('..."') for c in contexts), contexts


# ── Step 2: Deterministic settle state machine & `until` unit tests ─────────

async def test_settle_no_effect_short_circuits_at_t_first():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed = FakeEffectFeed(start_t=10.0)
    out = await run_two_stage_settle(
        feed, seq0=feed.current_seq(), t0=feed.now(), action_kinds=["click"]
    )
    assert out.status == "no_effect"
    assert out.reason == "no_effect"
    assert 490.0 <= out.waited_ms <= 520.0


async def test_settle_type_debounce_caught_within_t_first():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed = FakeEffectFeed(start_t=0.0)
    # Debounced search fires DOM update at 620ms (> 500ms click, < 700ms type T_first)
    feed.schedule_event(0.620, "mutation", dirty=("n_results",))
    out = await run_two_stage_settle(
        feed, seq0=feed.current_seq(), t0=0.0, action_kinds=["type"]
    )
    assert out.status == "ok"
    assert out.reason == "quiet"
    assert 750.0 <= out.waited_ms <= 820.0


async def test_settle_type_readback_confirms_without_mutation():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed = FakeEffectFeed(start_t=0.0)
    raf_called = False

    async def _readback():
        return True

    async def _raf():
        nonlocal raf_called
        raf_called = True

    out = await run_two_stage_settle(
        feed,
        seq0=feed.current_seq(),
        t0=0.0,
        action_kinds=["type"],
        value_readback_fn=_readback,
        wait_raf_fn=_raf,
    )
    assert out.status == "ok"
    assert out.first_effect_kind == "value_readback"
    assert raf_called is True


async def test_settle_hidden_tab_skips_raf_and_runs_sync_layout():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed = FakeEffectFeed(start_t=0.0)
    feed.schedule_event(0.020, "mutation", dirty=("n_sync",))
    calls = []

    async def _sync_layout():
        calls.append("layout")

    async def _wait_raf():
        calls.append("raf")

    out = await run_two_stage_settle(
        feed,
        seq0=feed.current_seq(),
        t0=0.0,
        action_kinds=["click"],
        hidden=True,
        sync_layout_fn=_sync_layout,
        wait_raf_fn=_wait_raf,
    )
    assert out.status == "ok"
    assert calls == ["layout"]
    assert out.waited_ms < 250.0


async def test_settle_scroll_and_canvas_exempt_from_no_effect():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed1 = FakeEffectFeed(start_t=0.0)
    out1 = await run_two_stage_settle(
        feed1, seq0=feed1.current_seq(), t0=0.0, action_kinds=["scroll"]
    )
    assert out1.status == "ok"
    assert out1.reason == "exempt"

    feed2 = FakeEffectFeed(start_t=0.0)
    polls = [0]

    async def _canvas_changed():
        polls[0] += 1
        return polls[0] >= 2

    out2 = await run_two_stage_settle(
        feed2,
        seq0=feed2.current_seq(),
        t0=0.0,
        action_kinds=["click"],
        canvas_target=True,
        canvas_changed_fn=_canvas_changed,
    )
    assert out2.status == "ok"
    assert out2.first_effect_kind == "canvas"


async def test_settle_busy_extends_and_cap_marks_unsettled_while_dialog_exits_fast():
    from comex_mcp.settle import FakeEffectFeed, run_two_stage_settle

    feed = FakeEffectFeed(start_t=0.0)
    feed.schedule_event(0.010, "busy", meta={"node": "spinner", "active": True})
    feed.schedule_event(0.400, "busy", meta={"node": "spinner", "active": False})
    feed.schedule_event(0.405, "mutation", dirty=("content",))
    out = await run_two_stage_settle(feed, seq0=0, t0=0.0, action_kinds=["click"])
    assert out.status == "ok"
    assert out.reason == "quiet"
    assert out.unsettled is False
    assert 520.0 <= out.waited_ms <= 620.0

    # Endless busy hits 1500ms cap cleanly
    feed_cap = FakeEffectFeed(start_t=0.0)
    feed_cap.schedule_event(0.010, "busy", meta={"node": "spinner", "active": True})
    out_cap = await run_two_stage_settle(feed_cap, seq0=0, t0=0.0, action_kinds=["click"])
    assert out_cap.reason == "cap"
    assert out_cap.unsettled is True

    # JS dialog returns immediately without waiting
    feed_dlg = FakeEffectFeed(start_t=0.0)
    feed_dlg.schedule_event(0.025, "dialog", meta={"type": "confirm", "message": "Sure?", "handled": "dismissed"})
    out_dlg = await run_two_stage_settle(feed_dlg, seq0=0, t0=0.0, action_kinds=["click"])
    assert out_dlg.reason == "dialog"
    assert out_dlg.dialog and out_dlg.dialog["type"] == "confirm"
    assert out_dlg.waited_ms < 80.0


async def test_periodic_noise_learns_ignores_tickers_guards_inputs_and_decays():
    from comex_mcp.settle import FakeEffectFeed, PeriodicNoiseFilter, run_two_stage_settle

    feed = FakeEffectFeed(start_t=0.0)
    # Carousel mutates twice in 3s lookback; #inp gets typed twice (input event immunity!)
    feed.push("mutation", t=1.0, dirty=("carousel",))
    feed.push("mutation", t=2.0, dirty=("carousel",))
    feed.push("input", t=1.2, dirty=("inp",))
    feed.push("mutation", t=1.2, dirty=("inp",))
    feed.push("input", t=1.8, dirty=("inp",))
    feed.push("mutation", t=1.8, dirty=("inp",))

    t0 = 2.5
    seq0 = feed.current_seq()
    # Ticker fires every 200ms after t0; real result lands once at 50ms.
    for dt in (0.04, 0.24, 0.44, 0.64):
        feed.schedule_event(t0 + dt, "mutation", dirty=("carousel",))
    feed.schedule_event(t0 + 0.05, "mutation", dirty=("list",))
    # Ignorable telemetry beacon shouldn't hold net_idle
    feed.schedule_event(t0 + 0.06, "net_start", meta={"request_id": "b1", "resource_type": "Beacon"})
    # Animation style-only change shouldn't count
    feed.schedule_event(t0 + 0.30, "mutation", dirty=("btn",), meta={"style_only": True})

    nf = PeriodicNoiseFilter()
    out = await run_two_stage_settle(
        feed, seq0=seq0, t0=t0, action_kinds=["click"], noise_filter=nf
    )
    assert out.status == "ok"
    assert out.reason == "quiet"
    assert "carousel" in nf.noisy_keys
    assert "inp" not in nf.noisy_keys
    assert out.waited_ms < 280.0

    # Verify decay after >= 4s quiet
    assert nf.is_noisy("carousel", now=2.5) is True
    assert nf.is_noisy("carousel", now=6.6) is False


async def test_adaptive_late_bind_catches_250ms_timer_and_exits_early_when_dead():
    from comex_mcp.settle import FakeEffectFeed, adaptive_late_bind

    # Case 1: 250ms async field (#f5) resolves cleanly well before 600ms cap
    feed1 = FakeEffectFeed(start_t=0.0)
    resolved = [False]

    def _spawn():
        resolved[0] = True
        feed1.push("mutation", t=0.250, dirty=("f5",))

    feed1.schedule(0.250, _spawn)

    async def _resolve1():
        return "#f5" if resolved[0] else None

    target, waited = await adaptive_late_bind(_resolve1, feed1, seq0=0)
    assert target == "#f5"
    assert 240.0 <= waited <= 280.0

    # Case 2: DOM mutated at 20ms then went quiet for 150ms -> exits early (~170-200ms), not 600ms
    feed2 = FakeEffectFeed(start_t=0.0)
    feed2.schedule_event(0.020, "mutation", dirty=("other",))

    async def _never():
        return None

    target2, waited2 = await adaptive_late_bind(_never, feed2, seq0=0)
    assert target2 is None
    assert waited2 <= 250.0


async def test_until_edge_triggered_fast_slow_side_and_navigation():
    from comex_mcp.settle import FakeEffectFeed, wait_until

    # 1. Fast bot (30ms, landed before wait_until starts): change vs base_pre minus acted -> 0ms match
    feed_fast = FakeEffectFeed(start_t=0.160)
    base_pre = {
        "url": "https://game.test/async",
        "page_text": "Your move · Bot played e7",  # stale earlier text!
        "regions": {"@board": {"e2": {"text": "wP"}, "e4": {"text": "·"}, "c7": {"text": "bP"}, "c5": {"text": "·"}}},
        "nodes": [{"role": "button", "name": "New Game"}],
    }
    now_fast = {
        "url": "https://game.test/async",
        "page_text": "Your move · Bot played e7",
        "regions": {"@board": {"e2": {"text": "·"}, "e4": {"text": "wP"}, "c7": {"text": "·"}, "c5": {"text": "bP"}}},
        "nodes": [{"role": "button", "name": "New Game"}],
        "view": "<board>",
    }

    async def _cap_fast():
        return now_fast

    res_fast = await wait_until(
        {"any_of": [{"label": "opp", "change": "@board"}], "timeout_ms": 3000, "stable": False},
        feed=feed_fast,
        seq0=0,
        base_pre=base_pre,
        capture_now_fn=_cap_fast,
        acted_ids={"e2", "e4"},
    )
    assert res_fast.matched == "opp"
    assert res_fast.waited_ms == 0.0
    assert res_fast.heuristic is True
    assert res_fast.delta and len(res_fast.delta["changed"]) == 2

    # 2. Stale text in base_pre MUST NOT edge-trigger; waits until new text arrives at 1500ms
    feed_slow = FakeEffectFeed(start_t=0.0)
    state_slow = {
        "url": "https://game.test/async",
        "page_text": "Your move · Bot played e7",
        "regions": {"@board": dict(base_pre["regions"]["@board"])},
        "nodes": [],
    }

    def _bot_moves():
        state_slow["page_text"] = "Checkmate"
        feed_slow.push("mutation", t=1.500, dirty=("status",))

    feed_slow.schedule(1.500, _bot_moves)

    async def _cap_slow():
        return state_slow

    res_slow = await wait_until(
        {
            "any_of": [
                {"label": "stale_old", "text": "Bot played e7"},  # already true in base_pre -> must ignore!
                {"label": "over", "text": "/checkmate|game over/i"},
            ],
            "timeout_ms": 3000,
            "stable": False,
        },
        feed=feed_slow,
        seq0=0,
        base_pre=base_pre,
        capture_now_fn=_cap_slow,
    )
    assert res_slow.matched == "over"
    assert 1490.0 <= res_slow.waited_ms <= 1760.0
    assert res_slow.heuristic is False

    # 3. Navigation: runs post_nav_settle_fn BEFORE matching; missing change region -> navigated=True
    feed_nav = FakeEffectFeed(start_t=0.0)
    feed_nav.push("nav", t=0.050)
    post_settled = [False]

    async def _post_nav_settle():
        post_settled[0] = True

    async def _cap_nav():
        assert post_settled[0] is True, "must settle new doc before evaluating predicates"
        return {"url": "https://game.test/done", "page_text": "Complete", "regions": {}, "nodes": []}

    res_nav = await wait_until(
        {"any_of": [{"label": "opp", "change": "@board"}], "timeout_ms": 3000, "stable": False},
        feed=feed_nav,
        seq0=0,
        base_pre=base_pre,
        capture_now_fn=_cap_nav,
        post_nav_settle_fn=_post_nav_settle,
    )
    assert res_nav.navigated is True
    assert res_nav.timed_out is False


def test_compute_delta_tracks_value_state_bounds_gt_8px_and_priority():
    from comex_mcp.adapters import _compute_delta
    from comex_mcp.refs import RefEntry, SnapshotState

    b = SnapshotState(
        generation="g1",
        entries={
            "e1": RefEntry(ref="e1", backend_node_id=10, role="textbox", name="Search", value="", bounds=(10, 10, 200, 30)),
            "e2": RefEntry(ref="e2", backend_node_id=11, role="checkbox", name="Agree", state=None, bounds=(10, 50, 16, 16)),
            "e3": RefEntry(ref="e3", backend_node_id=12, role="button", name="SmallMove", bounds=(10, 80, 80, 30)),
            "e4": RefEntry(ref="e4", backend_node_id=13, role="button", name="BigMove", bounds=(10, 120, 80, 30)),
        },
        order=["e1", "e2", "e3", "e4"],
    )
    a = SnapshotState(
        generation="g2",
        entries={
            "e1": RefEntry(ref="e1", backend_node_id=10, role="textbox", name="Search", value="hello", bounds=(10, 10, 200, 30)),
            "e2": RefEntry(ref="e2", backend_node_id=11, role="checkbox", name="Agree", state={"checked": True}, bounds=(10, 50, 16, 16)),
            "e3": RefEntry(ref="e3", backend_node_id=12, role="button", name="SmallMove", bounds=(15, 84, 80, 30)),  # <= 8px: ignored
            "e4": RefEntry(ref="e4", backend_node_id=13, role="button", name="BigMove", bounds=(10, 135, 80, 30)),   # 15px > 8px: reported
            "e5": RefEntry(ref="e5", backend_node_id=14, role="dialog", name="Confirm"),
            "e6": RefEntry(ref="e6", backend_node_id=15, role="button", name="Extra"),
        },
        order=["e6", "e1", "e2", "e3", "e4", "e5"],
    )
    delta = _compute_delta(b, a, limit=20)
    changed_refs = [c["ref"] for c in delta["changed_nodes"]]
    assert "e1" in changed_refs
    assert "e2" in changed_refs
    assert "e4" in changed_refs
    assert "e3" not in changed_refs, "<=8px layout jitter should be ignored"
    # Dialog should rank ahead of ordinary button in added_nodes
    assert [n["role"] for n in delta["added_nodes"]] == ["dialog", "button"]


async def test_run_returns_step_statuses_and_final_view(tmp_path):
    """`run()` surfaces step status lines plus the final-state view so callers skip follow-up snapshots."""
    env, ctx, handle = await primed(tmp_path, page_changed=True, click_tree=AX_TREE + [_NEW_LINK])
    resp = await call(env, ctx, "run", {
        "target": handle,
        "steps": [
            {"op": "snapshot"},
            {"op": "act", "actions": [{"op": "click", "ref": "e1"}]},
        ],
    })
    assert "error" not in resp
    txt = resp["result"]["content"][0]["text"]
    assert "[0] snapshot: ok" in txt
    assert "[1] act: ok" in txt
    assert "delta:" in txt
    assert "COMEX view" in txt


async def test_run_failure_returns_failed_step_and_state_at_point(tmp_path):
    """When `run()` stops on a mid-chain error, content includes prior steps, failed step, and current view."""
    env = env_with(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await call(env, ctx, "run", {
        "target": handle,
        "steps": [
            {"op": "snapshot"},
            {"op": "act", "actions": [{"op": "click", "ref": "e999"}]},
        ],
    })
    assert "error" not in resp
    txt = resp["result"]["content"][0]["text"]
    assert "run failed at step 1 (act): [STALE_REF]" in txt
    assert "[0] snapshot: ok" in txt
    assert "[1] act: FAIL [STALE_REF]" in txt
    assert 'button "Submit"' in txt


def test_run_text_truncation_includes_snapshot_pointer(tmp_path):
    from comex_mcp.refs import RefEntry, SnapshotState
    env = env_with(tmp_path)
    entries = {
        f"e{i}": RefEntry(ref=f"e{i}", backend_node_id=i, role="button", name=f"Action item button number {i} " + ("x" * 90))
        for i in range(1, 51)
    }
    big_state = SnapshotState(
        generation="g1",
        url="https://big.test/",
        page_text="y" * 3000,
        entries=entries,
        order=[f"e{i}" for i in range(1, 51)],
    )
    out = env.adapters._run_text_blocks(
        {"ok": True, "verification": "confirmed", "untrusted": False},
        [{"index": 0, "op": "act", "result": {"status": "ok", "verification": "confirmed"}}],
        big_state,
    )[0]
    assert len(out) <= 6500
    assert "truncated; call snapshot(scope=" in out


async def test_legacy_settle_flag_bypasses_two_stage_settle(tmp_path, monkeypatch):
    """`COMEX_MCP_SETTLE_MODE=legacy` keeps the old _SETTLE_JS path callable for A/B benchmarking."""
    from comex_mcp.settle import FakeEffectFeed
    monkeypatch.setenv("COMEX_MCP_SETTLE_MODE", "legacy")
    env, ctx, handle = await primed(tmp_path, page_changed=True, click_tree=AX_TREE + [_NEW_LINK])
    env.service.effect_feed = FakeEffectFeed()
    resp = await call(env, ctx, "act", {
        "target": handle,
        "actions": [{"op": "click", "ref": "e1"}],
    })
    sc = resp["result"]["structuredContent"]
    assert "settle" not in sc, "legacy mode must bypass two-stage settle metadata"
    assert sc["verification"] == "confirmed"


def test_noise_filter_resets_on_top_level_frame_navigation():
    from nervous.cdp_session import TabSessionContext

    class _DummyCdp:
        async def send(self, *_a, **_k):
            return {}

    ctx = TabSessionContext(tab_id="t1", target_id="tgt1", cdp_client=_DummyCdp())
    nf = ctx.effect_feed.noise_filter
    nf.observe_mutation("n1", 1.0)
    nf.observe_mutation("n1", 1.5)
    assert nf.is_noisy("n1", 2.0) is True
    ctx.on_cdp_notification("Page.frameNavigated", {"frame": {"id": "main", "url": "https://next.test/"}})
    assert nf.is_noisy("n1", 2.1) is False


async def test_tab_close_cleans_up_cdp_session_for_worker(tmp_path, monkeypatch):
    import nervous.cdp_session as cdp_mod
    cleaned = []

    async def _fake_cleanup(wid):
        cleaned.append(wid)

    monkeypatch.setattr(cdp_mod, "cleanup_worker_sessions", _fake_cleanup)
    env = env_with(tmp_path)
    ctx = ctx_for(env.auth.mint("x"))
    handle = await open_tab(env, ctx)
    resp = await call(env, ctx, "tab", {"target": handle, "action": "close"})
    assert "error" not in resp
    assert len(cleaned) == 1






