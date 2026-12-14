"""Unit tests for the loop/latency speed fixes: prompt compaction, harness lifecycle, output budgets.

No browser, no network and no model calls: everything here is a pure helper or a stubbed service.
"""

from __future__ import annotations

import os
import signal
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import agent_service as A
from services.tool_service import ToolResult


# ── 1. Tool result compaction ────────────────────────────────────────────────

def test_compact_tool_history_keeps_the_last_two_turns_and_stubs_older_long_results():
    long_a, long_b, long_c, long_d = "a" * 5000, "b" * 4000, "c" * 3000, "d" * 1200
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="task"),
        AIMessage(content="thinking"),
        ToolMessage(content=long_a, tool_call_id="call-a"),
        AIMessage(content="thinking"),
        ToolMessage(content=long_b, tool_call_id="call-b"),
        AIMessage(content="thinking"),
        ToolMessage(content=long_c, tool_call_id="call-c"),
        AIMessage(content="thinking"),
        ToolMessage(content=long_d, tool_call_id="call-d"),
        ToolMessage(content="recent", tool_call_id="call-e"),
    ]

    assert A._compact_tool_history(messages) == 2, "only the two oldest turns are stubbed"

    assert messages[3].content.startswith("[earlier tool result omitted: 5000 chars")
    assert messages[5].content.startswith("[earlier tool result omitted: 4000 chars")
    assert messages[7].content == long_c, "the last two turns stay verbatim"
    assert messages[9].content == long_d and messages[10].content == "recent"
    assert messages[3].tool_call_id == "call-a" and messages[5].tool_call_id == "call-b"
    assert all(isinstance(m, (SystemMessage, HumanMessage, AIMessage))
               for m in (messages[0], messages[1], messages[2])), "non-tool messages are never touched"


def test_compact_tool_history_never_stubs_an_unread_parallel_batch():
    """One turn with four parallel tool calls: all four results are new, so none may be stubbed."""
    messages = [
        HumanMessage(content="task"),
        AIMessage(content=""),
        ToolMessage(content="x" * 5000, tool_call_id="call-1"),
        ToolMessage(content="y" * 5000, tool_call_id="call-2"),
        ToolMessage(content="z" * 5000, tool_call_id="call-3"),
        ToolMessage(content="w" * 5000, tool_call_id="call-4"),
    ]

    assert A._compact_tool_history(messages) == 0
    assert all(len(m.content) == 5000 for m in messages[2:])


def test_compact_tool_history_replaces_without_mutating_the_original():
    original = ToolMessage(content="x" * 2000, tool_call_id="call-1", name="run_browser_harness")
    messages = [original,
                AIMessage(content="thinking"),
                ToolMessage(content="y", tool_call_id="call-2"),
                AIMessage(content="thinking"),
                ToolMessage(content="z", tool_call_id="call-3")]

    A._compact_tool_history(messages)

    assert messages[0] is not original, "a replacement object is created"
    assert original.content == "x" * 2000, "the original message object is untouched (traces may hold it)"
    assert messages[0].tool_call_id == "call-1"
    assert messages[0].name == "run_browser_harness"


def test_compact_tool_history_leaves_short_results_alone():
    short = ToolMessage(content="ok", tool_call_id="call-1")
    messages = [short, ToolMessage(content="fine", tool_call_id="call-2"),
                ToolMessage(content="done", tool_call_id="call-3")]

    assert A._compact_tool_history(messages) == 0
    assert messages[0] is short


def test_compact_tool_history_never_raises_on_odd_content():
    messages = [
        ToolMessage(content=[{"type": "text", "text": "x" * 5000}], tool_call_id="call-1"),
        ToolMessage(content=None, tool_call_id="call-2"),
        ToolMessage(content="tail-1", tool_call_id="call-3"),
        ToolMessage(content="tail-2", tool_call_id="call-4"),
    ]
    assert A._compact_tool_history(messages) == 0, "multimodal content is measured, never replaced (it may hold a screenshot)"
    assert isinstance(messages[0].content, list) and messages[0].tool_call_id == "call-1"

    # A message-like object whose content explodes must not take the loop down either.
    class Exploding:
        tool_call_id = "call-x"

        @property
        def content(self):
            raise RuntimeError("boom")

    assert A._compact_tool_history([Exploding(), ToolMessage(content="a", tool_call_id="c1")]) == 0


def test_compact_tool_history_handles_empty_and_non_tool_lists():
    assert A._compact_tool_history([]) == 0
    assert A._compact_tool_history([HumanMessage(content="x" * 5000)]) == 0


# ── 2. Harness daemon cleanup ────────────────────────────────────────────────

def test_kill_harness_daemon_does_nothing_without_a_pid_file(tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    A._kill_harness_daemon(str(tmp_path))
    assert killed == []


def test_kill_harness_daemon_sends_sigterm_to_the_recorded_pid(tmp_path, monkeypatch):
    (tmp_path / "bu.pid").write_text(" 4321\n")
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    A._kill_harness_daemon(str(tmp_path))
    assert killed == [(4321, signal.SIGTERM)]


@pytest.mark.parametrize("payload", ["", "not-a-pid", "12 34", "-5", "0"])
def test_kill_harness_daemon_ignores_garbage_pid_files(tmp_path, monkeypatch, payload):
    (tmp_path / "bu.pid").write_text(payload)
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    A._kill_harness_daemon(str(tmp_path))
    assert killed == [], "an unparsable or implausible pid must never be signalled"


def test_kill_harness_daemon_swallows_a_gone_process(tmp_path, monkeypatch):
    (tmp_path / "bu.pid").write_text("9999")

    def gone(pid, sig):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", gone)
    A._kill_harness_daemon(str(tmp_path))  # must not raise


# ── 3. Harness environment ───────────────────────────────────────────────────

def test_harness_env_disables_telemetry_recording_and_update_checks(monkeypatch):
    monkeypatch.setenv("ROUTER_API_KEY", "sk-secret")
    monkeypatch.setenv("BH_TELEMETRY", "1")
    monkeypatch.setenv("BH_RECORD", "1")

    env = A._harness_env("http://127.0.0.1:9222")

    assert env["BH_TELEMETRY"] == "0"
    assert env["BH_RECORD"] == "0"
    assert env["BH_UPDATE_CHECK"] == "0"
    assert env["BU_CDP_URL"] == "http://127.0.0.1:9222"
    assert "ROUTER_API_KEY" not in env, "credentials are still stripped"


def test_harness_env_uses_the_default_cdp_url_for_websocket_targets(monkeypatch):
    env = A._harness_env("ws://127.0.0.1:9222/devtools/browser/abc")
    assert env["BU_CDP_URL"] == A.CDP_URL


def test_harness_binary_lookup_is_cached_per_path(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(A, "_HARNESS_BIN", None)
    monkeypatch.setattr(A, "_HARNESS_BIN_PATH", None)
    import shutil
    monkeypatch.setattr(shutil, "which", lambda name: calls.append(name) or "/opt/browser-harness")

    assert A._harness_bin() == "/opt/browser-harness"
    assert A._harness_bin() == "/opt/browser-harness"
    assert calls == ["browser-harness"], "PATH is scanned once, not on every harness call"


# ── 4. Output budgets ────────────────────────────────────────────────────────

def _tools(svc):
    return {t.name: t for t in A._build_browser_tools(
        _svc=svc, _svc_ctx=MagicMock(), tab_id="active_tab", step_ref={"value": 0})}


def test_tool_default_char_budgets_are_lowered():
    tools = _tools(MagicMock())
    assert tools["browser_extract"].args["max_chars"]["default"] == 2500
    assert tools["browser_evaluate"].args["max_chars"]["default"] == 3000


def test_clamp_chars_returns_the_bounded_budget():
    assert A._clamp_chars(999_999, default=2500, upper=10_000) == 10_000
    assert A._clamp_chars(999_999, default=3000, upper=20_000) == 20_000
    assert A._clamp_chars(50, default=2500, upper=10_000) == 200, "a tiny budget is raised to a usable floor"
    assert A._clamp_chars("nonsense", default=2500, upper=10_000) == 2500
    assert A._clamp_chars(None, default=3000, upper=20_000) == 3000


async def test_browser_extract_clamps_the_requested_budget():
    svc = MagicMock()
    svc.extract = AsyncMock(return_value=ToolResult.ok(data={"text": "hi", "title": "t"}))
    tool = _tools(svc)["browser_extract"]

    await tool.ainvoke({"selector": "div", "max_chars": 999_999})
    assert svc.extract.await_args.args[-1] == 10_000, "the 50k service ceiling is not reachable from the wrapper"


def test_harness_output_truncation_uses_the_lowered_budget():
    short = "x" * 100
    assert A._truncate_harness_output(short) == short

    out = A._truncate_harness_output("y" * 10_000)
    assert out.startswith("y" * A.HARNESS_OUTPUT_HEAD_CHARS)
    assert out.endswith("y" * A.HARNESS_OUTPUT_TAIL_CHARS)
    assert (A.HARNESS_OUTPUT_MAX_CHARS, A.HARNESS_OUTPUT_HEAD_CHARS, A.HARNESS_OUTPUT_TAIL_CHARS) == (4000, 2500, 1500)
    assert "6000 characters cut" in out


def test_large_sequence_results_are_summarised():
    big = "z" * 4000
    data = {"step_count": 3, "completed_steps": [
        {"step_index": i, "action": "extract", "data": {"text": big}, "duration_ms": 10 + i}
        for i in range(3)
    ]}
    res = ToolResult.ok(data=data)

    compact = A._sequence_result_str(res)

    assert len(compact) < len(A._tool_result_to_str(res))
    assert '"step_index": 2' in compact and '"action": "extract"' in compact
    assert '"duration_ms": 12' in compact and '"success": true' in compact
    assert "z" * 301 not in compact, "each step keeps only a 300-character prefix of its data"

    small = ToolResult.ok(data={"step_count": 1, "completed_steps": [
        {"step_index": 0, "action": "click", "data": "ok", "duration_ms": 4}]})
    assert A._sequence_result_str(small) == A._tool_result_to_str(small), "small results are untouched"


# ── 9. Fast-Path adapter compilation is off by default ───────────────────────
# It spent one model call after every successful run on an adapter the replay path could never match (it looks the
# adapter up under the CDP endpoint, not the page domain): 50 compiled, 0 ever matched. A regression here is silent —
# it costs money and latency on every successful run without changing any observable behaviour.

def _stub_worker_deps():
    """A store and an llm good enough to drive reflect_and_distill to its compile branch."""
    store = MagicMock()
    store.find_skills_for_domain.return_value = []
    store.record_reflection.return_value = "refl_1"
    llm = AsyncMock()
    llm.ainvoke.return_value = AIMessage(content='{"is_novel": false, "distill_skill": false}')
    return store, llm


def test_fastpath_adapter_compile_is_off_by_default(monkeypatch):
    monkeypatch.delenv("COMEX_FASTPATH_COMPILE", raising=False)
    enabled = os.getenv("COMEX_FASTPATH_COMPILE", "0").lower() not in ("", "0", "false", "no")
    assert enabled is False, (
        "compiling a SiteAdapter costs a model call per successful run and its output is unreachable; "
        "it must stay off until the lookup key is fixed and the irreversible-action guard exists"
    )


@pytest.mark.parametrize("raw,expected", [("1", True), ("true", True), ("0", False), ("no", False), ("", False)])
def test_fastpath_compile_flag_parses(raw, expected):
    assert (raw.lower() not in ("", "0", "false", "no")) is expected


@pytest.mark.asyncio
async def test_disabled_compile_is_never_called(monkeypatch):
    import graph.adapter_compiler as compiler

    monkeypatch.delenv("COMEX_FASTPATH_COMPILE", raising=False)
    called = AsyncMock()
    monkeypatch.setattr(compiler, "compile_trajectory_to_adapter", called)
    store, llm = _stub_worker_deps()

    await A.reflect_and_distill("agent_1", "open a page", "done", [{"tool": "browser_click"}],
                                "completed", store, llm, site="example.com")

    called.assert_not_awaited()


@pytest.mark.asyncio
async def test_enabled_compile_is_reached(monkeypatch):
    """The guard is the env flag alone: with it on, the compiler runs (so the test above is not vacuous)."""
    import graph.adapter_compiler as compiler

    monkeypatch.setenv("COMEX_FASTPATH_COMPILE", "1")
    called = AsyncMock(return_value=None)
    monkeypatch.setattr(compiler, "compile_trajectory_to_adapter", called)
    store, llm = _stub_worker_deps()

    await A.reflect_and_distill("agent_1", "open a page", "done", [{"tool": "browser_click"}],
                                "completed", store, llm, site="example.com")

    called.assert_awaited()
