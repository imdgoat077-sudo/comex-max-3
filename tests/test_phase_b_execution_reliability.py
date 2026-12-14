"""Phase B tests: incremental verification for viewport provenance, input gates, lease fallback, and diagnostics."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nervous.page_io import (
    assess_viewport_state,
    ensure_layout_viewport,
    mark_synthetic_viewport,
    measure_viewport,
)


class _ViewportMockCDP:
    def __init__(self, width: float = 0.0, height: float = 0.0):
        self.width = width
        self.height = height
        self.calls = []

    async def send(self, method, params=None, *, session_id=None):
        self.calls.append((method, params))
        if method == "Emulation.setDeviceMetricsOverride":
            # Simulate Chrome reflecting emulated dimensions in subsequent Page.getLayoutMetrics
            self.width = float((params or {}).get("width") or 1280)
            self.height = float((params or {}).get("height") or 800)
            return {}
        if method == "Page.getLayoutMetrics":
            return {
                "cssVisualViewport": {"clientWidth": self.width, "clientHeight": self.height, "pageX": 0, "pageY": 0},
                "cssLayoutViewport": {"clientWidth": self.width, "clientHeight": self.height},
            }
        if method == "Runtime.evaluate":
            return {"result": {"value": 1.0}}
        return {}


async def test_b1_synthetic_override_never_grants_physical_viewport_or_input_permission():
    cdp = _ViewportMockCDP(width=0.0, height=0.0)

    # 1. Initially 0x0 -> physically unusable, input_permitted=False
    before = await assess_viewport_state(cdp)
    assert before["physical"]["width"] == 0.0
    assert before["physical"]["height"] == 0.0
    assert before["physical"]["physically_usable"] is False
    assert before["synthetic"] is None
    assert before["input_permitted"] is False

    # 2. Apply synthetic Emulation override -> Page.getLayoutMetrics now returns 1280x800!
    after = await ensure_layout_viewport(cdp, 1280, 800)
    assert cdp.width == 1280.0 and cdp.height == 800.0
    # Provenance prevents positive emulated metrics from spoofing physical usability
    assert after["physical"]["physically_usable"] is False
    assert after["physical"]["provenance"] == "cdp_emulated_unverified"
    assert after["physical"]["width"] == 0.0
    assert after["synthetic"] == {"width": 1280.0, "height": 800.0, "synthetic_override": True}
    assert after["input_permitted"] is False

    # 3. Direct measure_viewport also preserves input_permitted=False
    vp = await measure_viewport(cdp)
    assert vp["synthetic_override"] is True
    assert vp["physically_usable"] is False
    assert vp["input_permitted"] is False


async def test_b1_electron_view_bounds_and_attachment_crosscheck():
    cdp = _ViewportMockCDP(width=1280.0, height=800.0)

    # Attached & visible non-zero Electron WebContentsView -> physically usable
    ok_state = await assess_viewport_state(
        cdp,
        electron_view={"bounds": {"width": 1024, "height": 768}, "visible": True, "attached": True},
    )
    assert ok_state["physical"]["provenance"] == "electron_verified"
    assert ok_state["physical"]["physically_usable"] is True
    assert ok_state["input_permitted"] is True

    # Detached / hidden Electron WebContentsView -> inert even if CDP reports 1280x800
    detached_state = await assess_viewport_state(
        cdp,
        electron_view={"bounds": {"width": 1024, "height": 768}, "visible": False, "attached": False},
    )
    assert detached_state["physical"]["provenance"] == "electron_inert"
    assert detached_state["physical"]["physically_usable"] is False
    assert detached_state["input_permitted"] is False

    # If synthetic override was applied, Electron check still keeps input_permitted=False
    mark_synthetic_viewport(cdp, True, width=1280, height=800)
    emulated_state = await assess_viewport_state(
        cdp,
        electron_view={"bounds": {"width": 1024, "height": 768}, "visible": True, "attached": True},
    )
    assert emulated_state["physical"]["provenance"] == "cdp_emulated_unverified"
    assert emulated_state["input_permitted"] is False


async def test_b2_coordinate_pointer_blocked_on_synthetic_viewport_while_keyboard_allowed():
    from types import SimpleNamespace
    from nervous.action_policy import ServerTabLeaseRegistry, ServerTabTargetRegistry
    from services.tool_service import ComexToolService, ServerContextAuthorityRegistry, ToolErrorCode, create_tool_execution_context

    cdp = _ViewportMockCDP(width=0.0, height=0.0)
    await ensure_layout_viewport(cdp, 1280, 800)  # now CDP reports 1280x800, but synthetic_override=True

    # Build a minimal authorized session & context
    mouse_dispatches = []
    key_dispatches = []

    class _SessionMockCDP(_ViewportMockCDP):
        async def send(self, method, params=None, *, session_id=None):
            if method == "Input.dispatchMouseEvent":
                mouse_dispatches.append(params)
                return {}
            if method == "Input.dispatchKeyEvent":
                key_dispatches.append(params)
                return {}
            if method == "Runtime.evaluate":
                expr = (params or {}).get("expression", "")
                if "readyState" in expr:
                    return {"result": {"value": {"url": "https://example.com", "readyState": "complete", "dialogs": 0}}}
                return {"result": {"value": 1.0}}
            return await super().send(method, params, session_id=session_id)

    scdp = _SessionMockCDP(width=1280.0, height=800.0)
    mark_synthetic_viewport(scdp, True, width=1280, height=800)

    class _DummySession:
        def __init__(self):
            import asyncio
            self.tab_id = "tab-b2"
            self.target_id = "tgt-b2"
            self.cdp = scdp
            self.action_lock = asyncio.Lock()
            self.executor = SimpleNamespace(_visual_cursor_hook=None)
            self.tracker = SimpleNamespace(state=SimpleNamespace(document_generation=0, is_target_subtree_quiet=True))

    session = _DummySession()
    authority = ServerContextAuthorityRegistry()
    registry = ServerTabLeaseRegistry()
    target_registry = ServerTabTargetRegistry()
    target_registry.register_tab_target("tab-b2", "tgt-b2", "ws://127.0.0.1:9222/devtools/page/tgt-b2")
    ctx = create_tool_execution_context(
        task_id="task-b2",
        target_tab="tab-b2",
        trusted_server_context=True,
        permitted_operations=("pointer", "scroll", "press_keys"),
        lease_registry=registry,
        context_authority=authority,
    )

    svc = ComexToolService(
        target_resolver=lambda lease, tab, trusted_app_context=False: ("tgt-b2", "ws://127.0.0.1:9222/devtools/page/tgt-b2", None),
        session_resolver=lambda tab, ws, worker_id=None: session,
        lease_registry=registry,
        target_registry=target_registry,
        context_authority=authority,
    )

    # Coordinate pointer MUST be blocked on synthetic viewport, even though CDP reports 1280x800
    ptr_res = await svc.pointer(ctx, "click", 100.0, 200.0)
    assert ptr_res.success is False
    assert ptr_res.error_code == ToolErrorCode.ACTION_BLOCKED.value
    assert mouse_dispatches == []

    # Coordinate scroll (without selector) MUST also be blocked
    scr_res = await svc.scroll(ctx, delta_y=200.0)
    assert scr_res.success is False
    assert scr_res.error_code == ToolErrorCode.ACTION_BLOCKED.value

    # Keyboard press_keys MUST still succeed (does not require physical pointer viewport)
    key_res = await svc.press_keys(ctx, keys=["Enter"])
    assert key_res.success is True
    assert len(key_dispatches) > 0


async def test_b3_lease_bound_fallback_runs_only_after_lease_validation_and_keeps_mismatch_closed():
    import asyncio
    from types import SimpleNamespace
    from nervous.action_policy import ServerTabLeaseRegistry, ServerTabTargetRegistry
    from services.tool_service import (
        ComexToolService,
        ServerContextAuthorityRegistry,
        ToolErrorCode,
        ToolExecutionContext,
        create_tool_execution_context,
    )

    authority = ServerContextAuthorityRegistry()
    registry = ServerTabLeaseRegistry()
    target_registry = ServerTabTargetRegistry()
    target_registry.register_tab_target("tab-bound-1", "tgt-bound-1", "ws://127.0.0.1:9222/devtools/page/tgt-bound-1")

    seen_tabs = []

    class _DummySession:
        def __init__(self, tid):
            self.tab_id = tid
            self.target_id = "tgt-bound-1"
            self.cdp = _ViewportMockCDP(width=1280.0, height=800.0)
            self.action_lock = asyncio.Lock()
            self.executor = SimpleNamespace(_visual_cursor_hook=None)
            self.tracker = SimpleNamespace(state=SimpleNamespace(document_generation=0, is_target_subtree_quiet=True))

        async def inspect_elements(self, max_elements=50, **_kw):
            return {"title": "OK", "url": "https://example.com", "elements": [], "total_found": 0, "returned": 0}

    def _resolve(lease, tab, trusted=False):
        seen_tabs.append(tab)
        if tab == "tab-bound-1":
            return ("tgt-bound-1", "ws://127.0.0.1:9222/devtools/page/tgt-bound-1", None)
        return (None, None, f"Target tab '{tab}' could not be resolved.")

    svc = ComexToolService(
        target_resolver=_resolve,
        session_resolver=lambda tab, ws, worker_id=None: _DummySession(tab),
        lease_registry=registry,
        target_registry=target_registry,
        context_authority=authority,
    )

    # 1. Validated single-agent context with target_tab_id='active_tab' and concrete lease.tab_id='tab-bound-1'
    alias_ctx = create_tool_execution_context(
        task_id="task-b3",
        target_tab="active_tab",
        trusted_server_context=True,
        permitted_operations=("inspect",),
        lease_registry=registry,
        context_authority=authority,
    )
    alias_ctx.lease.tab_id = "tab-bound-1"
    res = await svc.inspect(alias_ctx, 10)
    assert res.success is True
    assert seen_tabs == ["tab-bound-1"]

    # 2. Worker trying to pass 'active_tab' MUST still fail closed at lease validation BEFORE fallback
    w_lease = registry.acquire_lease("w-b3", "tab-bound-1", canonical_target_id="tgt-bound-1", trusted_issuer=True)
    w_ctx = create_tool_execution_context(
        task_id="task-b3-w",
        target_tab="tab-bound-1",
        worker_id="w-b3",
        worker_token=w_lease.lease_token,
        permitted_operations=("inspect",),
        lease_registry=registry,
        context_authority=authority,
    )
    from dataclasses import replace
    w_ctx = replace(w_ctx, target_tab_id="active_tab")
    w_res = await svc.inspect(w_ctx, 10)
    assert w_res.success is False
    assert w_res.error_code == ToolErrorCode.UNAUTHORIZED.value

    # 3. Canonical target mismatch MUST still fail closed even after fallback
    alias_ctx.lease.canonical_target_id = "tgt-expected-other"
    mm_res = await svc.inspect(alias_ctx, 10)
    assert mm_res.success is False
    assert mm_res.error_code == ToolErrorCode.CANONICAL_TARGET_MISMATCH.value


async def test_b4_failure_diagnostics_enrich_evidence_without_replacing_original_error():
    import asyncio
    from types import SimpleNamespace
    from nervous.action_policy import ServerTabLeaseRegistry, ServerTabTargetRegistry
    from nervous.page_io import format_failure_diagnostic
    from services.tool_service import ComexToolService, ServerContextAuthorityRegistry, ToolErrorCode, create_tool_execution_context
    import agent_service as _as

    class _DiagMockCDP(_ViewportMockCDP):
        async def send(self, method, params=None, *, session_id=None):
            if method == "Runtime.evaluate":
                expr = (params or {}).get("expression", "")
                if "elementFromPoint" in expr:
                    return {
                        "result": {
                            "value": {
                                "viewport": {"w": 1280, "h": 800},
                                "target": {"found": True, "rect": {"x": 600, "y": 400, "w": 80, "h": 32},
                                           "computed": {"display": "block", "visibility": "visible", "opacity": "1", "pointerEvents": "auto"}},
                                "hit_point": [640, 416],
                                "blocker": {"tag": "div", "id": "cookie-modal", "className": "overlay", "text": "Accept all", "zIndex": "9999", "pointerEvents": "auto"},
                            }
                        }
                    }
                if "readyState" in expr:
                    return {"result": {"value": {"url": "https://example.com", "readyState": "complete", "dialogs": 0}}}
                return {"result": {"value": 1.0}}
            return await super().send(method, params, session_id=session_id)

    scdp = _DiagMockCDP(width=1280.0, height=800.0)

    class _BlockedSession:
        def __init__(self):
            self.tab_id = "tab-b4"
            self.target_id = "tgt-b4"
            self.cdp = scdp
            self.action_lock = asyncio.Lock()
            self.executor = SimpleNamespace(_visual_cursor_hook=None)
            self.tracker = SimpleNamespace(state=SimpleNamespace(document_generation=0, is_target_subtree_quiet=True))
            self.gate = SimpleNamespace(
                async_attempt=self._blocked_attempt,
            )

        async def resolve_and_bind(self, selector):
            return SimpleNamespace(selector=selector)

        async def _blocked_attempt(self, *_a, **_kw):
            return SimpleNamespace(
                decision=SimpleNamespace(
                    rule_name="OVERLAY_COVERED",
                    reason="Target obscured by modal",
                ),
                executed=False,
                handler_invoked=False,
            )

    authority = ServerContextAuthorityRegistry()
    registry = ServerTabLeaseRegistry()
    target_registry = ServerTabTargetRegistry()
    target_registry.register_tab_target("tab-b4", "tgt-b4", "ws://127.0.0.1:9222/devtools/page/tgt-b4")

    resolve_calls = []

    def _resolve(lease, tab, trusted=False):
        resolve_calls.append(tab)
        return ("tgt-b4", "ws://127.0.0.1:9222/devtools/page/tgt-b4", None)

    svc = ComexToolService(
        target_resolver=_resolve,
        session_resolver=lambda tab, ws, worker_id=None: _BlockedSession(),
        lease_registry=registry,
        target_registry=target_registry,
        context_authority=authority,
    )
    ctx = create_tool_execution_context(
        task_id="task-b4",
        target_tab="tab-b4",
        trusted_server_context=True,
        permitted_operations=("click",),
        lease_registry=registry,
        context_authority=authority,
    )

    res = await svc.click(ctx, "#submit-btn")
    assert res.success is False
    assert res.error_code == ToolErrorCode.ACTION_BLOCKED.value
    # Original error message is preserved verbatim
    assert "Click blocked by nervous system: OVERLAY_COVERED (Target obscured by modal)." == res.error_message
    # Diagnostics ran strictly on the single resolved session without any alternate-tab resolution
    assert resolve_calls == ["tab-b4"]
    diag = res.evidence.get("failure_diagnostic")
    assert diag["blocker"]["id"] == "cookie-modal"
    assert diag["viewport"] == {"w": 1280, "h": 800}

    # Agent formatter appends diagnostic alongside original error
    rendered = _as._describe_action_result(res, "Clicked #submit-btn", "browser_click")
    assert "OVERLAY_COVERED" in rendered
    assert "blocked at (640, 416) by <div#cookie-modal>" in rendered
    assert format_failure_diagnostic(diag).startswith("[Diagnostic:")


async def test_b5_clear_override_restores_physical_and_click_selector_enforces_pointer_gate_and_sequence_diag():
    import asyncio
    from types import SimpleNamespace
    from nervous.action_policy import ServerTabLeaseRegistry, ServerTabTargetRegistry
    from nervous.page_io import clear_layout_viewport
    from services.tool_service import ComexToolService, ServerContextAuthorityRegistry, ToolErrorCode, create_tool_execution_context

    # 1. Clear synthetic override restores physical state with fresh Electron metadata
    cdp = _ViewportMockCDP(width=0.0, height=0.0)
    syn_state = await ensure_layout_viewport(cdp, 1280, 800)
    assert syn_state["input_permitted"] is False
    assert syn_state["synthetic"]["synthetic_override"] is True

    cdp.width, cdp.height = 1024.0, 768.0
    restored = await clear_layout_viewport(
        cdp,
        electron_view={"bounds": {"width": 1024, "height": 768}, "visible": True, "attached": True},
    )
    assert restored["synthetic"] is None
    assert restored["physical"]["provenance"] == "electron_verified"
    assert restored["physical"]["physically_usable"] is True
    assert restored["input_permitted"] is True

    # 2. click(selector) dispatches pointer coordinates, so it blocks on synthetic 0x0 viewport;
    #    sequence failure attaches failure_diagnostic without replacing original error
    scdp = _ViewportMockCDP(width=1280.0, height=800.0)
    mark_synthetic_viewport(scdp, True, width=1280, height=800)

    class _DiagSeqCDP(_ViewportMockCDP):
        async def send(self, method, params=None, *, session_id=None):
            if method == "Runtime.evaluate":
                expr = (params or {}).get("expression", "")
                if "elementFromPoint" in expr:
                    return {"result": {"value": {"viewport": {"w": 1280, "h": 800}, "hit_point": [50, 60],
                                                 "blocker": {"tag": "div", "id": "seq-modal", "className": "", "text": "Close", "zIndex": "10", "pointerEvents": "auto"}}}}
                if "readyState" in expr:
                    return {"result": {"value": {"url": "https://example.com", "readyState": "complete", "dialogs": 0}}}
                return {"result": {"value": 1.0}}
            return await super().send(method, params, session_id=session_id)

    d_cdp = _DiagSeqCDP(width=1280.0, height=800.0)
    mark_synthetic_viewport(d_cdp, True, width=1280, height=800)

    class _SeqSession:
        def __init__(self):
            self.tab_id = "tab-b5"
            self.target_id = "tgt-b5"
            self.cdp = d_cdp
            self.action_lock = asyncio.Lock()
            self.executor = SimpleNamespace(_visual_cursor_hook=None)
            self.tracker = SimpleNamespace(state=SimpleNamespace(document_generation=0, is_target_subtree_quiet=True))

    authority = ServerContextAuthorityRegistry()
    registry = ServerTabLeaseRegistry()
    target_registry = ServerTabTargetRegistry()
    target_registry.register_tab_target("tab-b5", "tgt-b5", "ws://127.0.0.1:9222/devtools/page/tgt-b5")
    svc = ComexToolService(
        target_resolver=lambda lease, tab, trusted=False: ("tgt-b5", "ws://127.0.0.1:9222/devtools/page/tgt-b5", None),
        session_resolver=lambda tab, ws, worker_id=None: _SeqSession(),
        lease_registry=registry,
        target_registry=target_registry,
        context_authority=authority,
    )
    ctx = create_tool_execution_context(
        task_id="task-b5",
        target_tab="tab-b5",
        trusted_server_context=True,
        permitted_operations=("click", "perform_sequence", "pointer"),
        lease_registry=registry,
        context_authority=authority,
    )

    click_res = await svc.click(ctx, "#btn")
    assert click_res.success is False
    assert click_res.error_code == ToolErrorCode.ACTION_BLOCKED.value

    seq_res = await svc.perform_sequence(ctx, [{"action": "click_at", "x": 50, "y": 60}])
    assert seq_res.success is False
    assert seq_res.error_code == ToolErrorCode.ACTION_BLOCKED.value
    assert "physical viewport" in seq_res.error_message
    assert seq_res.evidence["failure_diagnostic"]["blocker"]["id"] == "seq-modal"


async def test_b6_electron_identity_mismatch_never_grants_physical_viewport():
    from nervous.page_io import clear_layout_viewport

    cdp = _ViewportMockCDP(width=1280.0, height=800.0)
    cdp.ws_url = "ws://127.0.0.1:9222/devtools/page/TGT_A"
    cdp.target_id = "TGT_A"

    # 1. Matching tabId / targetId -> accepted
    match_state = await clear_layout_viewport(
        cdp,
        electron_view={"tabId": "tab-A", "targetId": "TGT_A", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert match_state["physical"]["provenance"] == "electron_verified"
    assert match_state["physical"]["physically_usable"] is True
    assert match_state["input_permitted"] is True

    # 2. Mismatched targetId -> must reject physical usability even with positive bounds
    bad_target = await clear_layout_viewport(
        cdp,
        electron_view={"tabId": "tab-A", "targetId": "TGT_OTHER", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert bad_target["physical"]["provenance"] == "electron_identity_mismatch"
    assert bad_target["physical"]["physically_usable"] is False
    assert bad_target["input_permitted"] is False

    # 3. Mismatched tabId -> must reject physical usability even if targetId matches or ws_url inferred
    bad_tab = await assess_viewport_state(
        cdp,
        electron_view={"tabId": "tab-OTHER", "targetId": "TGT_A", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_tab_id="tab-A",
    )
    assert bad_tab["physical"]["provenance"] == "electron_identity_mismatch"
    assert bad_tab["physical"]["physically_usable"] is False
    assert bad_tab["input_permitted"] is False

    # 4. Missing identity (bounds present without targetId/tabId when expected identity is known) -> rejected
    missing_tid = await assess_viewport_state(
        cdp,
        electron_view={"bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert missing_tid["physical"]["provenance"] == "electron_identity_mismatch"
    assert missing_tid["physical"]["physically_usable"] is False
    assert missing_tid["input_permitted"] is False

    missing_tab_only = await assess_viewport_state(
        cdp,
        electron_view={"targetId": "TGT_A", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert missing_tab_only["physical"]["provenance"] == "electron_identity_mismatch"
    assert missing_tab_only["input_permitted"] is False

    # 5. Stale identity (explicit stale marker or old targetId from replaced view) -> rejected
    stale_flagged = await clear_layout_viewport(
        cdp,
        electron_view={"tabId": "tab-A", "targetId": "TGT_A", "stale": True, "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert stale_flagged["physical"]["provenance"] == "electron_identity_mismatch"
    assert stale_flagged["physical"]["physically_usable"] is False
    assert stale_flagged["input_permitted"] is False

    stale_replaced_target = await assess_viewport_state(
        cdp,
        electron_view={"tabId": "tab-A", "targetId": "TGT_OLD", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True},
        expected_target_id="TGT_A",
        expected_tab_id="tab-A",
    )
    assert stale_replaced_target["physical"]["provenance"] == "electron_identity_mismatch"
    assert stale_replaced_target["input_permitted"] is False


async def test_b7_different_tabs_positive_bounds_never_authorize_pointer_input(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from nervous.action_policy import ServerTabLeaseRegistry, ServerTabTargetRegistry
    from services import tool_service as ts

    mouse_dispatches = []

    class _MockCDP(_ViewportMockCDP):
        async def send(self, method, params=None, *, session_id=None):
            if method == "Input.dispatchMouseEvent":
                mouse_dispatches.append(params)
                return {}
            if method == "Runtime.evaluate":
                return {"result": {"value": 1.0}}
            return await super().send(method, params, session_id=session_id)

    scdp = _MockCDP(width=1280.0, height=800.0)
    scdp.target_id = "TGT_A"

    class _Session:
        def __init__(self):
            self.tab_id = "tab-A"
            self.target_id = "TGT_A"
            self.cdp = scdp
            self.action_lock = asyncio.Lock()
            self.executor = SimpleNamespace(_visual_cursor_hook=None)
            self.tracker = SimpleNamespace(state=SimpleNamespace(document_generation=0, is_target_subtree_quiet=True))

    async def _fake_fetch(_session):
        # Another tab B's visible 1280x800 WebContentsView metadata leaked/returned for tab-A
        return {"tabId": "tab-B", "targetId": "TGT_B", "bounds": {"width": 1280, "height": 800}, "visible": True, "attached": True}

    monkeypatch.setattr(ts, "_fetch_electron_view_info", _fake_fetch)

    authority = ts.ServerContextAuthorityRegistry()
    registry = ServerTabLeaseRegistry()
    target_registry = ServerTabTargetRegistry()
    target_registry.register_tab_target("tab-A", "TGT_A", "ws://127.0.0.1:9222/devtools/page/TGT_A")
    ctx = ts.create_tool_execution_context(
        task_id="task-b7",
        target_tab="tab-A",
        trusted_server_context=True,
        permitted_operations=("pointer",),
        lease_registry=registry,
        context_authority=authority,
    )
    svc = ts.ComexToolService(
        target_resolver=lambda lease, tab, trusted=False: ("TGT_A", "ws://127.0.0.1:9222/devtools/page/TGT_A", None),
        session_resolver=lambda tab, ws, worker_id=None: _Session(),
        lease_registry=registry,
        target_registry=target_registry,
        context_authority=authority,
    )
    res = await svc.pointer(ctx, "click", 100.0, 200.0)
    assert res.success is False
    assert res.error_code == ts.ToolErrorCode.ACTION_BLOCKED.value
    assert mouse_dispatches == []




