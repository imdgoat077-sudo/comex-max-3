"""Tests for Phase 1 speed & routing improvements:
1. Epoch-batched KV-prefix preservation & cached_tokens telemetry in execute_agent_loop
2. Deterministic IntentClassifier / /agent/route replacement + program-mode hint
3. Spine-Branch orchestrator straggler cutoffs (12s min / 1.35x / 25s cap) & compact WORKER_REPLY_FORMAT
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_service as _as
import services.orchestrator as _orch
from services.execution_router import classify_ui_intent, extract_navigable_target


async def test_epoch_compaction_keeps_prefix_byte_identical_between_epochs(monkeypatch):
    monkeypatch.setattr(_as, "COMPACT_EPOCH_STEPS", 4)
    seen_snapshots = []
    call_idx = {"n": 0}

    @_as.tool
    def browser_read() -> str:
        """Read big block."""
        return "Z" * 1200

    async def fake_ainvoke(msgs):
        # Record snapshot of all ToolMessage contents before this turn
        seen_snapshots.append([m.content for m in msgs if isinstance(m, ToolMessage)])
        n = call_idx["n"]
        call_idx["n"] += 1
        if n < 5:
            return AIMessage(
                content="",
                tool_calls=[{"name": "browser_read", "args": {}, "id": f"c{n}"}],
                usage_metadata={"input_tokens": 1000, "output_tokens": 20, "total_tokens": 1020,
                                "input_token_details": {"cache_read": 800}},
            )
        return AIMessage(
            content="done",
            tool_calls=[],
            usage_metadata={"input_tokens": 1000, "output_tokens": 10, "total_tokens": 1010,
                            "input_token_details": {"cache_read": 900}},
        )

    llm = MagicMock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock(side_effect=fake_ainvoke)

    with patch.object(_as, "_make_llm", return_value=llm), \
         patch.object(_as, "_make_agent_loop_context", return_value=MagicMock()), \
         patch.object(_as, "_build_browser_tools", return_value=[browser_read]):
        res = await _as.execute_agent_loop(
            task="inspect slowly", default_cdp_url="http://x", use_graph=False, max_tool_calls=10,
        )

    # Steps 0..3: zero stubbing, earlier ToolMessages remain verbatim byte-identical!
    assert seen_snapshots[1] == ["Z" * 1200]
    assert seen_snapshots[2] == ["Z" * 1200, "Z" * 1200]
    assert seen_snapshots[3] == ["Z" * 1200, "Z" * 1200, "Z" * 1200]
    # Step 4 hits COMPACT_EPOCH_STEPS == 4 -> older (>2) turns compacted in one batch!
    assert seen_snapshots[4][0].startswith("[earlier tool result omitted: 1200 chars")
    assert seen_snapshots[4][1].startswith("[earlier tool result omitted: 1200 chars")
    assert seen_snapshots[4][2:] == ["Z" * 1200, "Z" * 1200]
    assert res.metadata["timing"]["prefix_compactions"] == 1
    assert res.metadata["timing"]["token_usage"]["cached_tokens"] == 4900


async def test_epoch_compaction_triggers_after_navigate_and_injects_program_hint():
    seen_prompts = []
    call_idx = {"n": 0}

    @_as.tool
    def browser_extract() -> str:
        """Extract."""
        return "E" * 1200

    @_as.tool
    def browser_navigate(url: str) -> str:
        """Navigate."""
        return f"Navigated {url}"

    async def fake_ainvoke(msgs):
        seen_prompts.append(msgs)
        n = call_idx["n"]
        call_idx["n"] += 1
        if n == 0:
            return AIMessage(content="", tool_calls=[{"name": "browser_extract", "args": {}, "id": "t0"}])
        if n == 1:
            return AIMessage(content="", tool_calls=[{"name": "browser_extract", "args": {}, "id": "t1"}])
        if n == 2:
            return AIMessage(content="", tool_calls=[{"name": "browser_navigate", "args": {"url": "https://b.test"}, "id": "t2"}])
        return AIMessage(content="ok", tool_calls=[])

    llm = MagicMock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock(side_effect=fake_ainvoke)

    with patch.object(_as, "_make_llm", return_value=llm), \
         patch.object(_as, "_make_agent_loop_context", return_value=MagicMock()), \
         patch.object(_as, "_build_browser_tools", return_value=[browser_extract, browser_navigate]):
        res = await _as.execute_agent_loop(
            task="Draw a detailed flowchart with 20 boxes on Excalidraw",
            default_cdp_url="http://x",
            use_graph=False,
        )

    assert res.metadata["execution_route"]["execution"] == "program"
    first_human = [m.content for m in seen_prompts[0] if getattr(m, "type", "") == "human"][-1]
    assert "[EXECUTION_MODE: program" in first_human
    # Phase E3: intermediate browser_navigate on step 2 must NOT prematurely bust KV prefix before COMPACT_EPOCH_STEPS!
    step3_tools = [m.content for m in seen_prompts[3] if isinstance(m, ToolMessage)]
    assert step3_tools[0] == "E" * 1200
    assert res.metadata["timing"]["prefix_compactions"] == 0


def test_deterministic_router_and_agent_route_endpoint():
    assert extract_navigable_target("Open youtube and play lo-fi") == "https://www.youtube.com"
    assert extract_navigable_target("Go to https://nodejs.org/en/docs") == "https://nodejs.org/en/docs"

    vis = classify_ui_intent("Open youtube for me")
    assert vis["intent"] == "visible_browser_task" and vis["target"] == "https://www.youtube.com"
    assert vis["source"] == "deterministic" and vis["latency_ms"] < 5.0

    multi = classify_ui_intent("Compare Sony XM5 prices across Amazon and Flipkart")
    assert multi["intent"] == "research" and multi["target"] is None
    assert multi["execution"] == "program" and multi["topology"] == "A2"

    from fastapi.testclient import TestClient
    client = TestClient(_as.app)
    resp = client.post("/agent/route", json={"task": "Draw a detailed architecture diagram on excalidraw"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["execution"] == "program" and body["intent"] == "visible_browser_task"
    assert body["target"] == "https://excalidraw.com"


def test_orchestrator_phase1_defaults_and_fast_llm():
    assert _orch.STRAGGLER_GRACE_FACTOR == pytest.approx(1.25)
    assert _orch.STRAGGLER_MIN_GRACE_S == pytest.approx(4.0)
    assert _orch.STRAGGLER_MAX_GRACE_S == pytest.approx(10.0)
    assert _orch.STRAGGLER_EARLY_CONVERGENCE_COUNT == 2
    assert "<=200-token artifact" in _orch.WORKER_REPLY_FORMAT
    assert 'read: "full page" or "listing only"' in _orch.WORKER_REPLY_FORMAT

    called = []
    with patch.object(_as, "_make_llm", side_effect=lambda m=None: called.append(m) or MagicMock()):
        _as._get_orchestrator_llm()
    assert called == [_as.WORKER_MODEL_NAME]


async def test_straggler_grace_is_capped_at_max_when_min_is_real(monkeypatch):
    monkeypatch.setattr(_orch, "STRAGGLER_MIN_GRACE_S", 1.0)
    monkeypatch.setattr(_orch, "STRAGGLER_GRACE_FACTOR", 100.0)
    monkeypatch.setattr(_orch, "STRAGGLER_MAX_GRACE_S", 1.1)
    waited = {}

    async def quick(ctx, svc):
        await asyncio.sleep(0.1)
        return _orch.WorkerResult(findings="ok", success=True)

    async def slow(ctx, svc):
        stop = ctx.metadata["soft_stop"]
        t0 = asyncio.get_running_loop().time()
        await asyncio.wait_for(stop.wait(), timeout=5.0)
        waited["s"] = asyncio.get_running_loop().time() - t0
        return _orch.WorkerResult(findings="partial", success=True, stopped_early="capped")

    orch = _orch.MultiAgentOrchestrator(
        tool_service=MagicMock(),
        lease_registry=_orch.ServerTabLeaseRegistry(),
        target_registry=_orch.ServerTabTargetRegistry(),
    )
    run = orch.create_run("q", [
        _orch.OrchestratorTask(id="a", description="A", task_fn=quick),
        _orch.OrchestratorTask(id="b", description="B", task_fn=slow),
    ])
    await asyncio.wait_for(orch.execute_run(run), timeout=4.0)
    assert 0.9 <= waited["s"] <= 1.8
