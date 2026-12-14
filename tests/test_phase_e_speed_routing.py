"""Tests for Phase E Increment E1:
1. Unified deterministic routing across services/execution_router.py and src/agents/IntentClassifier.js
2. Multi-source compare/gather requests routed to execution="program", topology="A2"
3. Turn-0 timing metadata (execution_route_latency_ms, execution_route, topology)
4. Generic return-shape signatures in run_browser_harness compact docstring (<=12 lines)
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_service as _as
from services.execution_router import RouteRequest, classify_ui_intent, route_deterministic


@pytest.mark.parametrize(
    "prompt",
    [
        "Compare Sony XM5 prices across Amazon and Flipkart",
        "Compare the latest stable version, release date, and top 2 headline features across FastAPI, Express.js, and Hono from their official docs/releases, then output a compact comparison table",
        "Gather release notes from https://example.com/a and https://example.com/b",
        "Compare pricing versus features across Redis, Valkey, and Dragonfly",
    ],
)
def test_e1_multi_source_compare_routes_to_program_a2_fast(prompt):
    t0 = time.perf_counter()
    dec, borderline = route_deterministic(RouteRequest(task=prompt))
    ui = classify_ui_intent(prompt)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert dec.execution == "program"
    assert not borderline
    assert ui["execution"] == "program"
    assert ui["topology"] == "A2"
    assert ui["intent"] == "research"
    assert ui["source"] == "deterministic"
    assert elapsed_ms < 5.0


def test_e1_interactive_multi_site_still_keeps_a3_typed():
    prompt = "Book the cheapest ticket across two portals and fill out checkout details"
    dec, _ = route_deterministic(RouteRequest(task=prompt))
    ui = classify_ui_intent(prompt)
    assert dec.execution == "typed"
    assert ui["topology"] == "A3"


def test_e1_js_and_python_router_parity():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    prompts = [
        "Open youtube for me",
        "Compare Sony XM5 prices across Amazon and Flipkart",
        "Compare the latest stable version, release date, and top 2 headline features across FastAPI, Express.js, and Hono",
        "Gather info from https://a.test/one and https://b.test/two",
        "Book the cheapest ticket across two sites and submit checkout",
        "Go to Wikipedia and find out when the Eiffel Tower was completed",
    ]
    js_url = (ROOT / "src" / "agents" / "IntentClassifier.js").as_uri()
    script = (
        f"import {{ classifyIntent }} from {json.dumps(js_url)};\n"
        f"const prompts = {json.dumps(prompts)};\n"
        "const out = [];\n"
        "for (const p of prompts) out.push(await classifyIntent(p));\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    js_results = json.loads(proc.stdout)
    assert len(js_results) == len(prompts)

    for prompt, js_res in zip(prompts, js_results):
        py_res = classify_ui_intent(prompt)
        assert js_res["intent"] == py_res["intent"], (prompt, js_res, py_res)
        assert js_res["target"] == py_res["target"], (prompt, js_res, py_res)
        assert js_res["topology"] == py_res["topology"], (prompt, js_res, py_res)
        assert js_res["execution"] == py_res["execution"], (prompt, js_res, py_res)
        assert js_res["source"] == "deterministic"
        assert js_res["latency_ms"] < 5.0


async def test_e1_turn0_logs_route_latency_and_program_mode_for_compare():
    seen_prompts = []

    @_as.tool
    def run_browser_harness(code: str, timeout_s: int = 90) -> str:
        """Run harness."""
        return "ok"

    async def fake_ainvoke(msgs):
        seen_prompts.append(msgs)
        return AIMessage(content="done", tool_calls=[])

    llm = MagicMock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock(side_effect=fake_ainvoke)

    with patch.object(_as, "_make_llm", return_value=llm), \
         patch.object(_as, "_make_agent_loop_context", return_value=MagicMock()), \
         patch.object(_as, "_build_browser_tools", return_value=[run_browser_harness]):
        res = await _as.execute_agent_loop(
            task="Compare FastAPI, Express.js, and Hono latest version and release date",
            default_cdp_url="http://x",
            use_graph=False,
        )

    timing = res.metadata["timing"]
    assert timing["execution_route"] == "program"
    assert timing["topology"] == "A2"
    assert 0.0 <= timing["execution_route_latency_ms"] < 50.0
    assert res.metadata["execution_route"]["execution"] == "program"
    assert res.metadata["execution_route"]["topology"] == "A2"
    human_txt = [m.content for m in seen_prompts[0] if getattr(m, "type", "") == "human"][-1]
    assert "[EXECUTION_MODE: program" in human_txt
    assert "fast_fetch / run_parallel_tabs" in human_txt


def test_e1_harness_docstring_documents_generic_return_keys():
    tools = {
        t.name: t
        for t in _as._build_browser_tools(
            _svc=MagicMock(),
            _svc_ctx=MagicMock(),
            tab_id="active_tab",
            step_ref={"value": 0},
        )
    }
    desc = tools["run_browser_harness"].description
    lines = [ln for ln in desc.strip().splitlines() if ln.strip()]
    assert len(lines) <= 12
    for key in ("{url, ok, status, text, json, headers, elapsed_ms, error}", "{url, ok, data, error, elapsed_ms}"):
        assert key in desc, f"missing return shape {key}"
    # No site- or task-specific hints
    for forbidden in ("github", "fastapi", "express", "hono", "stars"):
        assert forbidden not in desc.lower()


# ── Increment E2: Orchestrator Cutoffs & Backend tab_helper_* Cleanup ──────────


def test_e2_generic_delegation_boundary_and_tightened_cutoffs():
    import services.orchestrator as _orch

    assert _orch.STRAGGLER_GRACE_FACTOR == pytest.approx(1.25)
    assert _orch.STRAGGLER_MIN_GRACE_S == pytest.approx(4.0)
    assert _orch.STRAGGLER_MAX_GRACE_S == pytest.approx(10.0)
    assert _orch.STRAGGLER_EARLY_CONVERGENCE_COUNT == 2

    assert "fast_fetch" in _orch._DECOMPOSE_SYSTEM_PROMPT
    assert "run_parallel_tabs" in _orch._DECOMPOSE_SYSTEM_PROMPT
    assert "fast_fetch" in _as.DELEGATION_PROMPT
    assert "run_parallel_tabs" in _as.DELEGATION_PROMPT

    tools = {t.name: t for t in _as._build_delegation_tools(MagicMock())}
    start_desc = tools["start_agent"].description
    assert "fast_fetch" in start_desc and "run_parallel_tabs" in start_desc
    assert "interactive" in start_desc.lower()


async def test_e2_early_convergence_stops_remaining_stragglers_after_two_complete(monkeypatch):
    import services.orchestrator as _orch

    monkeypatch.setattr(_orch, "STRAGGLER_MIN_GRACE_S", 0.15)
    monkeypatch.setattr(_orch, "STRAGGLER_GRACE_FACTOR", 0.0)
    monkeypatch.setattr(_orch, "STRAGGLER_EARLY_CONVERGENCE_COUNT", 2)

    stopped = []

    def fast_worker():
        async def fn(ctx, svc):
            await asyncio.sleep(0.05)
            return _orch.WorkerResult(findings="fast ok", success=True)
        return fn

    def slow_worker(name):
        async def fn(ctx, svc):
            stop = ctx.metadata["soft_stop"]
            await asyncio.wait_for(stop.wait(), timeout=3.0)
            stopped.append(name)
            return _orch.WorkerResult(findings="partial", success=True, stopped_early="converged")
        return fn

    orch = _orch.MultiAgentOrchestrator(
        tool_service=MagicMock(),
        lease_registry=_orch.ServerTabLeaseRegistry(),
        target_registry=_orch.ServerTabTargetRegistry(),
    )
    run = orch.create_run("compare", [
        _orch.OrchestratorTask(id="w1", description="W1", task_fn=fast_worker()),
        _orch.OrchestratorTask(id="w2", description="W2", task_fn=fast_worker()),
        _orch.OrchestratorTask(id="w3", description="W3", task_fn=slow_worker("w3")),
        _orch.OrchestratorTask(id="w4", description="W4", task_fn=slow_worker("w4")),
    ])
    t0 = time.monotonic()
    await asyncio.wait_for(orch.execute_run(run), timeout=4.0)
    elapsed = time.monotonic() - t0
    assert sorted(stopped) == ["w3", "w4"]
    assert elapsed < 1.5


async def test_e2_close_agent_tab_closes_electron_and_cdp_fallback(monkeypatch):
    from services import tab_provisioning as tp

    ui_calls = []
    cdp_calls = []

    class _FakeWS:
        def __init__(self):
            self._replies = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def send(self, raw):
            msg = json.loads(raw)
            cdp_calls.append(msg)
            self._replies.append(json.dumps({"id": msg["id"], "result": {}}))

        async def recv(self):
            return self._replies.pop(0)

    async def fake_eval(ui_ws, expr):
        ui_calls.append(expr)
        if "getTabInfo" in expr:
            return {"tabId": "tab_helper_9", "targetId": "TGT_9"}
        return True

    monkeypatch.setattr(tp, "_find_ui_target_ws", lambda _url: "ws://ui")
    monkeypatch.setattr(tp, "_evaluate_in_ui", fake_eval)
    monkeypatch.setattr(tp, "_list_cdp_targets", lambda _url: [{"id": "TGT_9"}])
    monkeypatch.setattr(tp, "_browser_ws_url", lambda _url: "ws://browser")
    monkeypatch.setattr(tp.websockets, "connect", lambda *a, **k: _FakeWS())

    ok = await tp.close_agent_tab("tab_helper_9", cdp_base_url="http://127.0.0.1:9222")
    assert ok is True
    assert any("close-tab" in c and "tab_helper_9" in c for c in ui_calls)
    assert any(m.get("method") == "Target.closeTarget" and m.get("params") == {"targetId": "TGT_9"} for m in cdp_calls)


async def test_e2_helper_cleanup_closes_research_tabs_preserves_explicit_result_and_handles_stop(monkeypatch):
    from services import orchestrator as _orch

    closed = []

    async def fake_close_agent_tab(tab_id, target_id=None, cdp_base_url="http://127.0.0.1:9222"):
        closed.append((tab_id, target_id))
        return True

    monkeypatch.setattr("services.tab_provisioning.close_agent_tab", fake_close_agent_tab)

    async def noop_emit(_et, _d):
        return None

    # 1. Pure comparison/research task closes ALL helper tabs (result_tab_id is None)
    mgr_research = _as.HelperAgentManager(noop_emit, task_text="Compare FastAPI, Express, and Hono")
    t1 = _orch.OrchestratorTask(
        id="h1",
        description="H1",
        url="https://fastapi.tiangolo.com/",
        assigned_tab_id="tab_helper_1",
        metadata={"target_id": "TGT_1"},
        result=_orch.WorkerResult(findings="ok", success=True, source_urls=["https://fastapi.tiangolo.com/"]),
    )
    t2 = _orch.OrchestratorTask(
        id="h2",
        description="H2",
        url="https://hono.dev/",
        assigned_tab_id="tab_helper_2",
        metadata={"target_id": "TGT_2"},
        result=_orch.WorkerResult(findings="ok", success=True, source_urls=["https://hono.dev/"]),
    )
    f1 = asyncio.Future()
    f1.set_result(_orch.AggregatedResult(summary="", final_answer="f1"))
    f2 = asyncio.Future()
    f2.set_result(_orch.AggregatedResult(summary="", final_answer="f2"))
    mgr_research._helpers = {
        "helper-1": {"task": "t1", "run": _orch.OrchestrationRun(id="r1", user_request="u1", tasks={"h1": t1}), "future": f1},
        "helper-2": {"task": "t2", "run": _orch.OrchestrationRun(id="r2", user_request="u2", tasks={"h2": t2}), "future": f2},
    }
    assert mgr_research.should_keep_result_tab() is False
    rep = mgr_research.tab_report("See https://fastapi.tiangolo.com/", keep_result_tab=False)
    assert rep == {"agent_tab_ids": ["tab_helper_1", "tab_helper_2"], "result_tab_id": None}
    closed_ids = await mgr_research.cleanup_tabs("See https://fastapi.tiangolo.com/", keep_result_tab=False)
    assert closed_ids == ["tab_helper_1", "tab_helper_2"]
    assert ("tab_helper_1", "TGT_1") in closed and ("tab_helper_2", "TGT_2") in closed

    # 2. Explicit visible open task preserves only result_tab_id and closes the other helper
    closed.clear()
    mgr_vis = _as.HelperAgentManager(noop_emit, task_text="Open github.com and keep the page open")
    mgr_vis._helpers = {
        "helper-1": {"task": "t1", "run": _orch.OrchestrationRun(id="r1", user_request="u1", tasks={"h1": t1}), "future": f1},
        "helper-2": {"task": "t2", "run": _orch.OrchestrationRun(id="r2", user_request="u2", tasks={"h2": t2}), "future": f2},
    }
    assert mgr_vis.should_keep_result_tab() is True
    closed_vis = await mgr_vis.cleanup_tabs("Opened https://hono.dev/", keep_result_tab=True)
    assert closed_vis == ["tab_helper_1"]
    assert closed == [("tab_helper_1", "TGT_1")]

    # 3. Orchestrator shutdown / cancellation closes running helper tabs deterministically
    closed.clear()
    mgr_cancel = _as.HelperAgentManager(noop_emit, task_text="Open https://example.com")
    running_fut = asyncio.Future()
    t3 = _orch.OrchestratorTask(
        id="h3",
        description="H3",
        assigned_tab_id="tab_helper_3",
        metadata={"target_id": "TGT_3"},
    )
    run3 = _orch.OrchestrationRun(id="r3", user_request="u3", tasks={"h3": t3})
    fake_orch = MagicMock()

    def _cancel(rid):
        if not running_fut.done():
            running_fut.set_result(_orch.AggregatedResult(summary="", final_answer="cancelled"))
        return True

    fake_orch.cancel_run.side_effect = _cancel
    monkeypatch.setattr(_as, "_get_orchestrator", lambda: fake_orch)
    mgr_cancel._helpers = {"helper-3": {"task": "t3", "run": run3, "future": running_fut}}
    await mgr_cancel.shutdown(grace_s=0.5)
    assert ("tab_helper_3", "TGT_3") in closed


# ── Increment E3: Monotonic Prefix-Cache-Safe _compact_tool_history ──────────


def test_e3_compact_tool_history_watermark_never_mutates_prior_prefix():
    msgs = [
        HumanMessage(content="task"),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
        ToolMessage(content="A" * 1000, tool_call_id="1"),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "2"}]),
        ToolMessage(content="B" * 1000, tool_call_id="2"),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "3"}]),
        ToolMessage(content="C" * 1000, tool_call_id="3"),
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "4"}]),
        ToolMessage(content="D" * 1000, tool_call_id="4"),
    ]
    wm: dict[str, int] = {}
    stub1 = _as._compact_tool_history(msgs, compacted_upto=0, watermark_out=wm)
    assert stub1 == 2
    assert wm["upto"] == 5  # covers ToolMessage at index 4 + 1
    head_snap = [(type(m).__name__, m.content) for m in msgs[:wm["upto"]]]

    # Replace index 2 artificially to prove later compaction never touches < compacted_upto
    sentinel_obj = msgs[2]
    msgs.extend([
        AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "5"}]),
        ToolMessage(content="E" * 1000, tool_call_id="5"),
    ])
    wm2: dict[str, int] = {}
    stub2 = _as._compact_tool_history(msgs, compacted_upto=wm["upto"], watermark_out=wm2)
    assert stub2 == 1
    assert wm2["upto"] == 7
    assert [(type(m).__name__, m.content) for m in msgs[:wm["upto"]]] == head_snap
    assert msgs[2] is sentinel_obj  # untouched exact object identity < compacted_upto
    assert msgs[6].content.startswith("[earlier tool result omitted: 1000 chars")


async def test_e3_monotonic_watermark_preserves_prefix_across_navigations_and_epochs(monkeypatch):
    monkeypatch.setattr(_as, "COMPACT_EPOCH_STEPS", 4)
    snapshots = []
    step_num = {"n": 0}

    @_as.tool
    def browser_read() -> str:
        """Read big block."""
        return ("R" + str(step_num["n"])) * 600

    @_as.tool
    def browser_navigate(url: str) -> str:
        """Navigate."""
        return f"Navigated {url}"

    async def fake_ainvoke(msgs):
        snapshots.append([(type(m).__name__, m.content) for m in msgs])
        n = step_num["n"]
        step_num["n"] += 1
        if n in (2, 3, 5):
            return AIMessage(
                content="",
                tool_calls=[{"name": "browser_navigate", "args": {"url": f"https://example.com/{n}"}, "id": f"c{n}"}],
                response_metadata={"token_usage": {"prompt_tokens": 500, "completion_tokens": 20, "total_tokens": 520, "cache_read_input_tokens": 300}},
            )
        if n < 9:
            return AIMessage(
                content="",
                tool_calls=[{"name": "browser_read", "args": {}, "id": f"c{n}"}],
                usage_metadata={"input_tokens": 500, "output_tokens": 20, "total_tokens": 520, "input_token_details": {"cache_read": 400}},
            )
        return AIMessage(
            content="final summary",
            tool_calls=[],
            response_metadata={"token_usage": {"prompt_tokens": 500, "completion_tokens": 10, "total_tokens": 510, "cached_tokens": 450}},
        )

    llm = MagicMock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock(side_effect=fake_ainvoke)

    with patch.object(_as, "_make_llm", return_value=llm), \
         patch.object(_as, "_make_agent_loop_context", return_value=MagicMock()), \
         patch.object(_as, "_build_browser_tools", return_value=[browser_read, browser_navigate]):
        res = await _as.execute_agent_loop(
            task="Multi-turn inspect across pages",
            default_cdp_url="http://x",
            use_graph=False,
            max_tool_calls=15,
        )

    assert len(snapshots) == 10
    # Epoch 1 non-epoch turns (steps 0..3), even with browser_navigate at steps 2 & 3, must stay strictly append-only!
    for s in (1, 2, 3):
        prev = snapshots[s - 1]
        assert snapshots[s][:len(prev)] == prev, f"step {s} broke append-only prefix despite no epoch tick"

    # Step 4 hits COMPACT_EPOCH_STEPS=4 -> compacts older results; steps 5..7 (including navigate at 5) stay append-only!
    for s in (5, 6, 7):
        prev = snapshots[s - 1]
        assert snapshots[s][:len(prev)] == prev, f"step {s} broke append-only prefix inside epoch 2"

    # Across Epoch 2 tick (step 8), the already-compacted head up to Epoch 1's watermark stays byte-identical!
    first_tool_count_in_s4 = max(i for i, (_, c) in enumerate(snapshots[4]) if "omitted" in str(c)) + 1
    assert snapshots[8][:first_tool_count_in_s4] == snapshots[4][:first_tool_count_in_s4]
    assert snapshots[9][:first_tool_count_in_s4] == snapshots[4][:first_tool_count_in_s4]

    assert res.metadata["timing"]["prefix_compactions"] == 2
    assert res.metadata["timing"]["compacted_upto"] >= first_tool_count_in_s4
    # Summed across cache_read_input_tokens (3*300), input_token_details.cache_read (6*400), cached_tokens (450)
    assert res.metadata["timing"]["token_usage"]["cached_tokens"] == 3750


# ── Phase F1: Static Prefix Trim + Canonical-Hash Microloop Guardrail ────────


def test_f1_turn0_static_prefix_within_cache_safe_bounds():
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from graph.tools import (
        make_read_artifact_tool,
        make_save_artifact_tool,
        make_save_skill_tool,
        make_save_user_memory_tool,
        make_search_memory_tool,
    )

    tools = _as._build_browser_tools(
        _svc=MagicMock(),
        _svc_ctx=MagicMock(),
        tab_id="active_tab",
        step_ref={"value": 0},
    )
    gs = MagicMock()
    tools += [
        make_search_memory_tool(gs, "a", {"value": 0}, set(), legacy_mode=True),
        make_save_artifact_tool(gs, "a", {"value": 0}, legacy_mode=True),
        make_read_artifact_tool(gs, "a", {"value": 0}, legacy_mode=True),
        make_save_user_memory_tool(gs, "a", {"value": 0}),
        make_save_skill_tool(gs, "a", {"value": 0}),
    ]
    tools += _as._build_group_tab_tools("fg-1", "g-1", lambda *a: None)
    assert len(tools) == 24

    schemas_json = json.dumps([convert_to_openai_tool(t) for t in tools])
    total_chars = len(_as.SYSTEM_PROMPT) + len(schemas_json)
    assert 16500 <= total_chars <= 20500, f"Turn-0 static prefix {total_chars} out of [16500, 20500]"

    tool_map = {t.name: t for t in tools}
    assert "cookies=False" in tool_map["run_browser_harness"].description


def test_f1_canonical_hash_microloop_guard_unit_and_latency():
    guard = _as._MicroloopGuard(window_size=8, repeat_threshold=3)

    t0 = time.perf_counter()
    # Canonical args equality + ms jitter normalization
    h1 = _as._canonical_tool_step_hash("browser_click", {"b": 2, "a": 1}, "Clicked in 14ms. Page changed: no.")
    h2 = _as._canonical_tool_step_hash("browser_click", {"a": 1, "b": 2}, "Clicked in 29ms. Page changed: no.")
    assert h1 == h2

    # Changed DOM/result hash differs -> no false trigger
    assert guard.record("browser_click", {"ref": 5}, "Page changed: no.") is None
    assert guard.record("browser_click", {"ref": 5}, "Page changed: yes.") is None

    # Interleaved alternating A, B, A, B, A inside sliding window triggers once at 3rd repeat
    assert guard.record("browser_click", {"selector": "#x"}, "Page changed: no.") is None
    assert guard.record("browser_scroll", {"delta_y": 300}, "Page did not move") is None
    assert guard.record("browser_click", {"selector": "#x"}, "Page changed: no.") is None
    nudge = guard.record("browser_click", {"selector": "#x"}, "Page changed: no.")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert nudge is not None and "[MICROLOOP DETECTED]" in nudge
    assert "browser_click" in nudge
    assert elapsed_ms < 2.0
    # Repeated 4th hit for same hash does not spam duplicate nudge
    assert guard.record("browser_click", {"selector": "#x"}, "Page changed: no.") is None


async def test_f1_execute_agent_loop_injects_microloop_nudge_on_zero_delta_repeats():
    seen_turns = []
    call_n = {"v": 0}

    @_as.tool
    def browser_click(selector: str = "") -> str:
        """Click."""
        return "Clicked #go. Page changed: no."

    async def fake_ainvoke(msgs):
        seen_turns.append([(type(m).__name__, m.content) for m in msgs])
        n = call_n["v"]
        call_n["v"] += 1
        if n < 3:
            return AIMessage(
                content="",
                tool_calls=[{"name": "browser_click", "args": {"selector": "#go"}, "id": f"k{n}"}],
            )
        return AIMessage(content="Pivoted after microloop nudge.", tool_calls=[])

    llm = MagicMock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock(side_effect=fake_ainvoke)

    with patch.object(_as, "_make_llm", return_value=llm), \
         patch.object(_as, "_make_agent_loop_context", return_value=MagicMock()), \
         patch.object(_as, "_build_browser_tools", return_value=[browser_click]):
        res = await _as.execute_agent_loop(
            task="Click go button",
            default_cdp_url="http://x",
            use_graph=False,
            max_tool_calls=10,
        )

    assert "Pivoted after microloop nudge." in str(res)
    assert res.metadata["microloop_nudges"] == 1
    assert res.metadata["timing"]["microloop_nudges"] == 1
    # Turn 3 prompt saw the injected [MICROLOOP DETECTED] strategy-shift nudge
    assert any("[MICROLOOP DETECTED]" in c for role, c in seen_turns[3] if role == "HumanMessage")


