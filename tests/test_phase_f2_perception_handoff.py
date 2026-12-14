"""Phase F2: Compositor-True VSPC, Auto-Healing Refs, Semantic Deltas, and Download/XHR Handoff."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import agent_service as _as
import vspc.compiler as vspc_compiler
from nervous.cdp_session import TabSessionContext, ref_selector
from nervous.page_io import PageIOError, format_failure_diagnostic, select_option
from services.harness_helpers import (
    clipboard_read,
    clipboard_write,
    paste_clipboard,
    read_document,
    recent_downloads,
)
from services.harness_runtime import HARNESS_HELPERS, execute_harness
from services.tool_service import (
    ComexToolService,
    ToolErrorCode,
    ToolExecutionContext,
    ToolResult,
)


def _make_fake_vspc_cdp(*, ax_nodes, snapshot, pierced_dom, vw=1280, vh=800):
    async def _cdp(method, params=None, session_id=None):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": ax_nodes}
        if method == "DOMSnapshot.captureSnapshot":
            return snapshot
        if method == "Page.getLayoutMetrics":
            return {
                "cssLayoutViewport": {"clientWidth": vw, "clientHeight": vh},
                "cssVisualViewport": {"pageX": 0, "pageY": 0},
            }
        if method == "DOM.getDocument":
            return {"root": pierced_dom}
        return {}

    return _cdp


def test_f2_1_closed_shadow_dom_and_same_process_iframe_offsets():
    # Closed shadow host encloses a native button inside a scrolled same-process iframe.
    strings = ["", "BUTTON", "DIV", "none", "block", "visible", "1", "auto", "rgba(0, 0, 0, 0)", "1", "child-frame"]
    pierced_dom = {
        "nodeType": 1,
        "nodeName": "HTML",
        "backendNodeId": 1,
        "children": [
            {
                "nodeType": 1,
                "nodeName": "IFRAME",
                "backendNodeId": 2,
                "frameId": "child-frame",
                "contentDocument": {
                    "nodeType": 9,
                    "nodeName": "#document",
                    "backendNodeId": 3,
                    "frameId": "child-frame",
                    "children": [
                        {
                            "nodeType": 1,
                            "nodeName": "MY-HOST",
                            "backendNodeId": 4,
                            "shadowRoots": [
                                {
                                    "nodeType": 11,
                                    "nodeName": "#document-fragment",
                                    "shadowRootType": "closed",
                                    "backendNodeId": 5,
                                    "children": [
                                        {
                                            "nodeType": 1,
                                            "nodeName": "BUTTON",
                                            "backendNodeId": 101,
                                            "attributes": ["id", "shadow-submit", "aria-label", "Submit Secret"],
                                            "children": [],
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            }
        ],
    }

    snapshot = {
        "strings": strings,
        "documents": [
            {
                "frameId": 0,
                "nodes": {
                    "backendNodeId": [1, 2],
                    "nodeName": [2, 2],
                    "attributes": [[], []],
                    "isClickable": {"index": []},
                    "contentDocumentIndex": {"index": [1], "value": [1]},
                },
                "layout": {
                    "nodeIndex": [0, 1],
                    "bounds": [[0, 0, 1280, 800], [100, 100, 600, 400]],
                    "paintOrders": [1, 2],
                    "styles": [[4, 5, 6, 7, 8], [4, 5, 6, 7, 8]],
                },
            },
            {
                "frameId": 10,  # child-frame -> strings[10]
                "scrollOffsetX": 10,
                "scrollOffsetY": 20,
                "nodes": {
                    "backendNodeId": [101],
                    "nodeName": [1],
                    "attributes": [["id", "shadow-submit"]],
                    "isClickable": {"index": [0]},
                },
                "layout": {
                    "nodeIndex": [0],
                    "bounds": [[50, 80, 120, 40]],
                    "paintOrders": [10],
                    "styles": [[4, 5, 6, 7, 8]],
                },
            },
        ],
    }
    ax_nodes = [
        {"nodeId": "ax-101", "role": {"value": "button"}, "name": {"value": "Submit Secret"}, "backendDOMNodeId": 101}
    ]
    compiled = asyncio.run(
        vspc_compiler.compile_vspc(
            _make_fake_vspc_cdp(ax_nodes=ax_nodes, snapshot=snapshot, pierced_dom=pierced_dom)
        )
    )
    assert len(compiled.elements) == 1
    el = compiled.elements[0]
    assert el.backend_node_id == 101
    assert el.shadow_mode == "closed"
    assert el.stable_attrs.get("id") == "shadow-submit"
    # iframe at (100,100), scroll (10,20), element at (50,80,120,40) => x=140, y=160 => center=(200,180)
    assert el.bounds == (140, 160, 120, 40)
    assert el.center == (200, 180)


def test_f2_1_paint_order_culling_opaque_modal_vs_transparent_wrapper():
    strings = [
        "",
        "BUTTON",
        "DIV",
        "none",
        "block",
        "visible",
        "1",
        "auto",
        "rgba(0, 0, 0, 0)",
        "rgba(0, 0, 0, 0.9)",
        "0.5",
        "none",
    ]
    # 0:display, 1:visibility, 2:opacity, 3:pointer-events, 4:background-color
    def _cdp_for(overlay_style, *, with_paint_orders=True):
        backend_ids = [10, 20, 40]
        node_names = [1, 2, 1]
        layout_idx = [0, 1, 2]
        bounds = [[100, 100, 100, 40], [80, 80, 200, 200], [120, 120, 100, 40]]
        styles = [[4, 5, 6, 7, 8], overlay_style, [4, 5, 6, 7, 8]]
        layout = {
            "nodeIndex": layout_idx,
            "bounds": bounds,
            "styles": styles,
        }
        if with_paint_orders:
            layout["paintOrders"] = [5, 20, 35]
        snapshot = {
            "strings": strings,
            "documents": [
                {
                    "frameId": 0,
                    "nodes": {
                        "backendNodeId": backend_ids,
                        "nodeName": node_names,
                        "attributes": [[] for _ in backend_ids],
                        "isClickable": {"index": []},
                    },
                    "layout": layout,
                }
            ],
        }
        ax_nodes = [
            {"nodeId": "a1", "role": {"value": "button"}, "name": {"value": "Behind Button"}, "backendDOMNodeId": 10},
            {"nodeId": "a2", "role": {"value": "button"}, "name": {"value": "Modal Confirm"}, "backendDOMNodeId": 40},
        ]
        pierced = {"nodeName": "HTML", "backendNodeId": 1, "children": []}
        return _make_fake_vspc_cdp(ax_nodes=ax_nodes, snapshot=snapshot, pierced_dom=pierced)

    # Case 1: Transparent overlay does NOT cull Behind Button
    out_transparent = asyncio.run(vspc_compiler.compile_vspc(_cdp_for([4, 5, 6, 7, 8])))
    labels_t = [e.label for e in out_transparent.elements]
    assert "Behind Button" in labels_t
    assert "Modal Confirm" in labels_t
    assert out_transparent.stats.get("occluded_count", 0) == 0

    # Case 2: pointer-events: none overlay does NOT cull Behind Button
    out_pe_none = asyncio.run(vspc_compiler.compile_vspc(_cdp_for([4, 5, 6, 11, 9])))
    assert "Behind Button" in [e.label for e in out_pe_none.elements]

    # Case 3: opacity < 0.9 overlay does NOT cull Behind Button
    out_translucent = asyncio.run(vspc_compiler.compile_vspc(_cdp_for([4, 5, 10, 7, 9])))
    assert "Behind Button" in [e.label for e in out_translucent.elements]

    # Case 4: Opaque pointer-blocking backdrop DOES cull Behind Button
    out_opaque = asyncio.run(vspc_compiler.compile_vspc(_cdp_for([4, 5, 6, 7, 9])))
    labels_o = [e.label for e in out_opaque.elements]
    assert "Behind Button" not in labels_o
    assert "Modal Confirm" in labels_o
    assert out_opaque.stats["occluded_count"] >= 1

    # Case 5: Missing paintOrders disables occluder culling (fidelity fallback)
    out_no_po = asyncio.run(vspc_compiler.compile_vspc(_cdp_for([4, 5, 6, 7, 9], with_paint_orders=False)))
    assert "Behind Button" in [e.label for e in out_no_po.elements]


def test_f2_1_oopif_auto_attach_depth_cap_detach_and_routing():
    class _FakeCDP:
        def __init__(self):
            self.sent = []

        async def send(self, method, params=None, session_id=None, timeout=None):
            self.sent.append((method, params or {}, session_id))
            if method == "Target.setAutoAttach" and (params or {}).get("filter") is not None and not session_id:
                raise RuntimeError("Invalid params -32602")
            return {}

    async def _run():
        cdp = _FakeCDP()
        tab_ctx = TabSessionContext(tab_id="t-1", target_id="target-main", cdp_client=cdp)

        await tab_ctx.ensure_effect_plumbing()
        auto_calls = [c for c in cdp.sent if c[0] == "Target.setAutoAttach"]
        assert len(auto_calls) == 2
        assert "filter" not in auto_calls[1][1]

        # Non-iframe / chrome-extension targets must be ignored
        tab_ctx.on_cdp_notification(
            "Target.attachedToTarget",
            {"sessionId": "ext-sess", "targetInfo": {"targetId": "ext-1", "type": "page", "url": "chrome-extension://abc"}},
        )
        assert "ext-sess" not in tab_ctx._child_sessions

        # Depth 1 iframe attaches and requests depth-2 autoAttach
        tab_ctx.on_cdp_notification(
            "Target.attachedToTarget",
            {"sessionId": "sess-1", "targetInfo": {"targetId": "o1", "type": "iframe", "url": "https://a.example/embed"}},
        )
        await asyncio.sleep(0.03)
        assert tab_ctx._session_depth["sess-1"] == 1
        assert any(m == "Target.setAutoAttach" and sid == "sess-1" for m, _, sid in cdp.sent)

        # Depth 2 iframe attaches from sess-1 and caps recursion (no depth-3 setAutoAttach)
        tab_ctx.on_cdp_notification(
            "Target.attachedToTarget",
            {"sessionId": "sess-2", "targetInfo": {"targetId": "o2", "type": "iframe", "url": "https://b.example/inner"}},
            session_id="sess-1",
        )
        await asyncio.sleep(0.03)
        assert tab_ctx._session_depth["sess-2"] == 2
        assert not any(m == "Target.setAutoAttach" and sid == "sess-2" for m, _, sid in cdp.sent)

        # Max 5 OOPIFs enforced
        for k in range(3, 8):
            tab_ctx.on_cdp_notification(
                "Target.attachedToTarget",
                {"sessionId": f"sess-{k}", "targetInfo": {"targetId": f"o{k}", "type": "iframe", "url": f"https://c{k}.example"}},
            )
        assert len(tab_ctx._child_sessions) == 5

        # Target.detachedFromTarget cleans up session mappings and bound ref entries
        tab_ctx._frame_to_session["frame-2"] = "sess-2"
        tab_ctx._session_to_frame["sess-2"] = "frame-2"
        tab_ctx._vspc_ref_map[99] = {"ref": 99, "backend_node_id": 500, "session_id": "sess-2", "label": "Iframe Btn"}
        tab_ctx.on_cdp_notification("Target.detachedFromTarget", {"sessionId": "sess-2"})
        assert "sess-2" not in tab_ctx._child_sessions
        assert "frame-2" not in tab_ctx._frame_to_session
        assert 99 not in tab_ctx._vspc_ref_map

    asyncio.run(_run())


def test_f2_1_select_option_routes_to_oopif_backend_node_and_session():
    calls = []

    class _SelectCDP:
        async def send(self, method, params=None, session_id=None, timeout=None):
            calls.append((method, params or {}, session_id))
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-42"}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"selected": "usd", "text": "USD", "method": "vspc_select"}}}
            raise AssertionError(f"Unexpected CDP call: {method}")

    res = asyncio.run(select_option(_SelectCDP(), '[data-comex-ref="7"]', "usd", backend_node_id=777, session_id="oopif-sess-1"))
    assert res["selected"] == "usd"
    assert calls[0] == ("DOM.resolveNode", {"backendNodeId": 777}, "oopif-sess-1")
    assert calls[1][0] == "Runtime.callFunctionOn"
    assert calls[1][2] == "oopif-sess-1"


def test_f2_1_type_and_sequence_route_to_oopif_session():
    calls = []

    class _TypeCDP:
        ws_url = "ws://127.0.0.1:9222/devtools/page/oopif-type"

        async def send(self, method, params=None, session_id=None, timeout=None):
            calls.append((method, params or {}, session_id))
            if method == "DOM.describeNode":
                return {"node": {"nodeId": 77, "backendNodeId": 777, "frameId": "oopif-frame-7"}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-oopif-7"}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"actionable": True, "box": {"x": 20, "y": 30, "width": 120, "height": 32}}}}
            if method == "DOM.getBoxModel":
                return {"model": {"border": [20, 30, 140, 30, 140, 62, 20, 62]}}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"clientWidth": 1280, "clientHeight": 800}}
            return {}

    tab_ctx = TabSessionContext(tab_id="tab-oopif", target_id="target-oopif", cdp_client=_TypeCDP())
    tab_ctx.flush_and_sync = AsyncMock(return_value=1)
    tab_ctx.evaluate_overlay_state = AsyncMock()
    # Intentionally store session_id in _ref_table (with dict entry in _vspc_ref_map lacking session_id)
    # to verify both _vspc_ref_map and _ref_table fallback route session_id into type().
    tab_ctx._vspc_ref_map[7] = {"ref": 7, "backend_node_id": 777, "bounds": (150, 220, 160, 32)}
    tab_ctx._ref_table[7] = {
        "backend_node_id": 777,
        "session_id": "oopif-sess-7",
        "rect": (150, 220, 160, 32),
    }

    svc = ComexToolService(default_cdp_url="http://127.0.0.1:9222")
    svc._authorize_and_resolve_session = AsyncMock(return_value=(tab_ctx, None))
    svc._revalidate_locked_authority = MagicMock(return_value=None)
    svc._revalidate_active_lease = MagicMock(return_value=None)
    svc._context_authority.validate_context_claims = MagicMock(return_value=None)
    svc._context_authority.get_authority_record = MagicMock(return_value=None)

    ctx = ToolExecutionContext(
        run_id="run-oopif-type",
        task_id="task-oopif-type",
        worker_id="w-1",
        target_tab_id="tab-oopif",
        lease=None,
        permitted_operations=frozenset({"type", "perform_sequence"}),
        deadline_mono=None,
        is_single_agent=True,
        agent_id="a-1",
    )

    with patch("services.tool_service._enforce_pointer_viewport", AsyncMock()):
        res_type = asyncio.run(svc.type(ctx, ref_selector(7), "hello-oopif", clear_first=False))
        assert res_type.success is True, res_type.error_message
        oopif_methods = [m for m, _, sid in calls if sid == "oopif-sess-7"]
        assert "DOM.describeNode" in oopif_methods
        assert "DOM.resolveNode" in oopif_methods
        assert "Runtime.callFunctionOn" in oopif_methods
        assert "DOM.scrollIntoViewIfNeeded" in oopif_methods
        assert "DOM.getBoxModel" in oopif_methods
        assert "DOM.focus" in oopif_methods
        assert any(m == "Input.insertText" and p.get("text") == "hello-oopif" and sid is None for m, p, sid in calls)

        calls.clear()
        res_seq = asyncio.run(
            svc.perform_sequence(ctx, [{"action": "type", "selector": ref_selector(7), "text": "seq-oopif", "clear_first": False}])
        )
        assert res_seq.success is True, res_seq.error_message
        seq_oopif_methods = [m for m, _, sid in calls if sid == "oopif-sess-7"]
        assert "DOM.focus" in seq_oopif_methods
        assert "DOM.scrollIntoViewIfNeeded" in seq_oopif_methods
        assert any(m == "Input.insertText" and p.get("text") == "seq-oopif" and sid is None for m, p, sid in calls)


def test_f2_2_structural_fingerprint_auto_heals_unique_and_rejects_ambiguous_or_missing():
    cdp = MagicMock()
    tab_ctx = TabSessionContext(tab_id="t-heal", target_id="target-heal", cdp_client=cdp)
    old_el = vspc_compiler.VspcElement(
        ref=1,
        backend_node_id=111,
        role="button",
        kind="button",
        label="Save Changes",
        region="main",
        ancestor_tags=("div", "form", "main"),
        stable_attrs={"data-testid": "save-profile-btn"},
        sibling_slot=1,
        bounds=(20, 20, 120, 36),
        center=(80, 38),
        frame_id="main-frame",
    )
    tab_ctx._vspc_ref_map[1] = old_el
    tab_ctx._ref_table[1] = {
        "backend_node_id": 111,
        "session_id": None,
        "structural_fingerprint": old_el.structural_fingerprint(),
        "rect": old_el.bounds,
    }

    strings = ["", "BUTTON", "block", "visible", "1", "auto", "rgba(0, 0, 0, 0)"]

    async def _run():
        healed_snapshot = {
            "strings": strings,
            "documents": [
                {
                    "frameId": 0,
                    "nodes": {
                        "backendNodeId": [222],
                        "nodeName": [1],
                        "attributes": [["data-testid", "save-profile-btn"]],
                        "isClickable": {"index": [0]},
                    },
                    "layout": {"nodeIndex": [0], "bounds": [[24, 24, 120, 36]], "paintOrders": [1], "styles": [[2, 3, 4, 5, 6]]},
                }
            ],
        }
        cdp.send = AsyncMock(
            side_effect=lambda m, p=None, session_id=None: (
                {"nodes": [{"nodeId": "a1", "role": {"value": "button"}, "name": {"value": "Save Changes"}, "backendDOMNodeId": 222}]}
                if m == "Accessibility.getFullAXTree"
                else (
                    healed_snapshot
                    if m == "DOMSnapshot.captureSnapshot"
                    else (
                        {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800}, "cssVisualViewport": {"pageX": 0, "pageY": 0}}
                        if m == "Page.getLayoutMetrics"
                        else {
                            "root": {
                                "nodeType": 1,
                                "nodeName": "HTML",
                                "backendNodeId": 1,
                                "children": [
                                    {
                                        "nodeType": 1,
                                        "nodeName": "MAIN",
                                        "backendNodeId": 2,
                                        "children": [
                                            {
                                                "nodeType": 1,
                                                "nodeName": "FORM",
                                                "backendNodeId": 3,
                                                "children": [
                                                    {
                                                        "nodeType": 1,
                                                        "nodeName": "DIV",
                                                        "backendNodeId": 4,
                                                        "children": [
                                                            {
                                                                "nodeType": 1,
                                                                "nodeName": "BUTTON",
                                                                "backendNodeId": 222,
                                                                "attributes": ["data-testid", "save-profile-btn"],
                                                                "children": [],
                                                            }
                                                        ],
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        }
                    )
                )
            )
        )

        t0 = time.monotonic()
        healed = await tab_ctx.heal_vspc_ref(1, old_el)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert healed is not None
        assert healed.backend_node_id == 222
        assert healed.rebound is True
        assert elapsed_ms < 50.0

        # Ambiguous match (2 identical buttons without unique testid or slot match) must return None cleanly
        ambiguous_old = vspc_compiler.VspcElement(
            ref=2,
            backend_node_id=333,
            role="button",
            kind="button",
            label="Delete",
            region="main",
            ancestor_tags=("div",),
            stable_attrs={},
            sibling_slot=99,
            bounds=(10, 10, 80, 30),
            center=(50, 25),
        )
        tab_ctx._vspc_ref_map[2] = ambiguous_old
        tab_ctx._ref_table[2] = {
            "backend_node_id": 333,
            "session_id": None,
            "structural_fingerprint": ambiguous_old.structural_fingerprint(),
            "rect": ambiguous_old.bounds,
        }
        ambig_snapshot = {
            "strings": strings,
            "documents": [
                {
                    "frameId": 0,
                    "nodes": {"backendNodeId": [444, 445], "nodeName": [1, 1], "attributes": [[], []], "isClickable": {"index": [0, 1]}},
                    "layout": {
                        "nodeIndex": [0, 1],
                        "bounds": [[10, 10, 80, 30], [10, 50, 80, 30]],
                        "paintOrders": [1, 2],
                        "styles": [[2, 3, 4, 5, 6], [2, 3, 4, 5, 6]],
                    },
                }
            ],
        }
        cdp.send = AsyncMock(
            side_effect=lambda m, p=None, session_id=None: (
                {
                    "nodes": [
                        {"nodeId": "b1", "role": {"value": "button"}, "name": {"value": "Delete"}, "backendDOMNodeId": 444},
                        {"nodeId": "b2", "role": {"value": "button"}, "name": {"value": "Delete"}, "backendDOMNodeId": 445},
                    ]
                }
                if m == "Accessibility.getFullAXTree"
                else (
                    ambig_snapshot
                    if m == "DOMSnapshot.captureSnapshot"
                    else (
                        {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800}, "cssVisualViewport": {"pageX": 0, "pageY": 0}}
                        if m == "Page.getLayoutMetrics"
                        else {"root": {"nodeType": 1, "nodeName": "HTML", "backendNodeId": 1, "children": []}}
                    )
                )
            )
        )
        assert await tab_ctx.heal_vspc_ref(2, ambiguous_old) is None

        # 0 matches also returns None cleanly
        cdp.send = AsyncMock(
            side_effect=lambda m, p=None, session_id=None: (
                {"nodes": []}
                if m == "Accessibility.getFullAXTree"
                else (
                    {"strings": [], "documents": []}
                    if m == "DOMSnapshot.captureSnapshot"
                    else {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800}, "cssVisualViewport": {"pageX": 0, "pageY": 0}}
                )
            )
        )
        assert await tab_ctx.heal_vspc_ref(2, ambiguous_old) is None

    asyncio.run(_run())


def test_f2_2_tool_service_click_retries_once_on_stale_ref_and_marks_healed():
    from unittest.mock import patch as _patch

    session = MagicMock()
    session.tab_id = "tab-1"
    session.target_id = "target-1"
    session.action_lock = asyncio.Lock()
    session.cdp = MagicMock()
    session.tracker = SimpleNamespace(state=SimpleNamespace(is_target_subtree_quiet=True))
    session.ensure_effect_plumbing = AsyncMock()
    session.get_recent_failed_xhr = MagicMock(return_value=[])
    session._last_healed_ref_id = None
    session._last_action_ref_healed = False
    session.resolve_and_bind = AsyncMock(return_value=SimpleNamespace(backend_node_id=111, session_id=None, bounding_box=None))
    session.heal_vspc_ref = AsyncMock(
        return_value={"ref": 1, "backend_node_id": 222, "label": "Submit", "center": [50, 50], "rebound": True}
    )

    attempts = {"n": 0}

    async def _gate_attempt(op, binding=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PageIOError("not_found", "Could not resolve VSPC backendNodeId=111")
        return SimpleNamespace(
            executed=True,
            handler_invoked=True,
            execution_result={"clicked": True},
            decision=SimpleNamespace(rule_name="ALLOW", reason="ok"),
        )

    session.gate = SimpleNamespace(async_attempt=AsyncMock(side_effect=_gate_attempt))

    with _patch("services.tool_service._enforce_pointer_viewport", AsyncMock()):
        with _patch("services.tool_service._recent_completed_downloads_since", AsyncMock(return_value=[])):
            svc = ComexToolService(default_cdp_url="http://127.0.0.1:9222")
            svc._authorize_and_resolve_session = AsyncMock(return_value=(session, None))
            svc._revalidate_locked_authority = MagicMock(return_value=None)
            svc._page_fingerprint = AsyncMock(return_value="fp-1")
            svc._report_page_change = AsyncMock()

            ctx = ToolExecutionContext(
                run_id="run-heal",
                task_id="task-heal",
                worker_id="w-1",
                target_tab_id="tab-1",
                lease=None,
                permitted_operations=frozenset({"click"}),
                deadline_mono=None,
                is_single_agent=True,
                agent_id="a-1",
            )

            res = asyncio.run(svc.click(ctx, ref_selector(1)))

            assert res.success is True
            assert attempts["n"] == 2
            assert session.heal_vspc_ref.await_count == 1
            assert res.evidence.get("ref_healed") is True


def test_f2_3_semantic_delta_churn_url_fallback_and_agent_page_view_after():
    def _vspc_out(url, title, elements):
        return vspc_compiler.VspcOutput(
            url=url,
            title=title,
            elements=elements,
            bounds_by_backend={},
            meta_by_backend={},
            regions={},
            stats={},
            state=vspc_compiler.VspcSnapshotState(),
        )

    prev_out = _vspc_out(
        "https://mail.example/inbox",
        "Inbox",
        [
            vspc_compiler.VspcElement(ref=1, backend_node_id=1, role="button", kind="button", label="Compose", bounds=(10, 10, 80, 30), center=(50, 25), fp="fp-1", stable_attrs={"id": "compose"}),
            vspc_compiler.VspcElement(ref=2, backend_node_id=2, role="link", kind="link", label="Starred", bounds=(10, 50, 80, 30), center=(50, 65), fp="fp-2", stable_attrs={"id": "starred"}),
            vspc_compiler.VspcElement(ref=3, backend_node_id=3, role="textbox", kind="input", label="Search", value="", bounds=(100, 10, 200, 30), center=(200, 25), fp="fp-3", stable_attrs={"id": "q"}),
            vspc_compiler.VspcElement(ref=4, backend_node_id=4, role="button", kind="button", label="Settings", bounds=(310, 10, 80, 30), center=(350, 25), fp="fp-4", stable_attrs={"id": "cfg"}),
        ],
    )
    curr_low_churn = _vspc_out(
        "https://mail.example/inbox",
        "Inbox",
        [
            vspc_compiler.VspcElement(ref=1, backend_node_id=1, role="button", kind="button", label="Compose", bounds=(10, 10, 80, 30), center=(50, 25), fp="fp-1", stable_attrs={"id": "compose"}),
            vspc_compiler.VspcElement(ref=2, backend_node_id=2, role="link", kind="link", label="Starred", bounds=(10, 50, 80, 30), center=(50, 65), fp="fp-2", stable_attrs={"id": "starred"}),
            vspc_compiler.VspcElement(ref=3, backend_node_id=3, role="textbox", kind="input", label="Search", value="invoices", bounds=(100, 10, 200, 30), center=(200, 25), fp="fp-3", stable_attrs={"id": "q"}),
            vspc_compiler.VspcElement(ref=4, backend_node_id=4, role="button", kind="button", label="Settings", bounds=(310, 10, 80, 30), center=(350, 25), fp="fp-4", stable_attrs={"id": "cfg"}),
            vspc_compiler.VspcElement(ref=5, backend_node_id=5, role="button", kind="button", label="Apply Filter", bounds=(310, 50, 100, 30), center=(360, 65), fp="fp-5", stable_attrs={"id": "apply"}),
        ],
    )
    delta = vspc_compiler.compute_semantic_delta(prev_out, curr_low_churn)
    assert isinstance(delta, dict)
    assert '+ [5] button "Apply Filter"' in delta["text"]
    assert "~ [3] input" in delta["text"]

    # URL change forces full fallback (None)
    curr_nav = _vspc_out("https://mail.example/sent", "Sent", curr_low_churn.elements)
    assert vspc_compiler.compute_semantic_delta(prev_out, curr_nav) is None

    # >50% churn forces full fallback (None)
    curr_high_churn = _vspc_out(
        "https://mail.example/inbox",
        "Inbox",
        [
            vspc_compiler.VspcElement(ref=10, backend_node_id=10, role="button", kind="button", label="New A", bounds=(0, 0, 50, 20), center=(25, 10), fp="fp-10", stable_attrs={"id": "na"}),
            vspc_compiler.VspcElement(ref=11, backend_node_id=11, role="button", kind="button", label="New B", bounds=(0, 30, 50, 20), center=(25, 40), fp="fp-11", stable_attrs={"id": "nb"}),
            vspc_compiler.VspcElement(ref=12, backend_node_id=12, role="button", kind="button", label="New C", bounds=(0, 60, 50, 20), center=(25, 70), fp="fp-12", stable_attrs={"id": "nc"}),
        ],
    )
    assert vspc_compiler.compute_semantic_delta(prev_out, curr_high_churn) is None

    # Verify _page_view_after uses semantic_delta when inspect(..., delta=True) returns mode="delta"
    svc = MagicMock()
    svc.inspect = AsyncMock(
        return_value=ToolResult.ok(
            data={
                "url": "https://mail.example/inbox",
                "title": "Inbox",
                "elements": [],
                "semantic_delta": delta,
            }
        )
    )
    page_refs = {}
    tools = {
        t.name: t
        for t in _as._build_browser_tools(_svc=svc, _svc_ctx=MagicMock(), tab_id="t1", page_refs=page_refs, step_ref={"value": 0})
    }
    svc.type = AsyncMock(return_value=ToolResult.ok(data={"page_changed": True, "page": {"url": "https://mail.example/inbox", "title": "Inbox"}}))
    out_str = asyncio.run(tools["browser_type"].ainvoke({"selector": "#q", "text": "invoices", "submit": True}))
    assert "Page delta" in out_str
    assert "+ [5] button \"Apply Filter\"" in out_str
    assert page_refs.get(5) == "Apply Filter"

    # Explicit delta=False (browser_inspect) falls back to full prioritized page_block without semantic_delta
    svc.inspect = AsyncMock(
        return_value=ToolResult.ok(
            data={
                "url": "https://mail.example/inbox",
                "title": "Inbox",
                "elements": [{"ref": 1, "kind": "button", "label": "Compose", "center": [50, 25], "region": "page"}],
            }
        )
    )
    inspect_out = asyncio.run(tools["browser_inspect"].ainvoke({"limit": 10}))
    assert "interactive elements returned" in inspect_out
    assert "Compose" in inspect_out

    # E3 append-only prefix check: messages[:prev_len] remains byte-identical on turns 2-3 with Page delta
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    msgs = [
        HumanMessage(content="Update inbox filter"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "browser_type", "args": {}}]),
        ToolMessage(content=out_str, tool_call_id="c1", name="browser_type"),
    ]
    snap_before = [m.content for m in msgs]
    msgs_work = list(msgs)
    wm = {"compacted_upto": 0}
    stubbed = _as._compact_tool_history(msgs_work, compacted_upto=0, watermark_out=wm)
    assert stubbed == 0
    assert [m.content for m in msgs_work] == snap_before
    assert wm.get("compacted_upto", 0) == 0


def test_f2_4_recent_downloads_and_read_document_non_agpl():
    payload = {
        "ok": True,
        "downloads": [
            {
                "id": "dl_1",
                "filename": "invoice.csv",
                "url": "https://example.com/invoice.csv",
                "save_path": "/tmp/invoice.csv",
                "total_bytes": 42,
                "received_bytes": 42,
                "state": "completed",
            }
        ],
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        items = recent_downloads(limit=5, downloads_url=f"http://127.0.0.1:{srv.server_port}/downloads/recent")
        assert len(items) == 1
        assert items[0]["filename"] == "invoice.csv"
    finally:
        srv.shutdown()
        srv.server_close()

    # Verify conditional wait_s settles progressing -> completed, while instant when idle or wait_s=0
    seq_state = {"calls": 0}

    class _SeqHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seq_state["calls"] += 1
            c = seq_state["calls"]
            done = c >= 3
            body = {
                "ok": True,
                "downloads": [
                    {
                        "id": "dl_seq",
                        "filename": "archive.zip",
                        "save_path": "/tmp/archive.zip" if done else "",
                        "total_bytes": 351,
                        "received_bytes": 351,
                        "state": "completed" if done else "progressing",
                    }
                ],
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode("utf-8"))

        def log_message(self, *args):
            pass

    srv2 = HTTPServer(("127.0.0.1", 0), _SeqHandler)
    th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    th2.start()
    try:
        dl_url = f"http://127.0.0.1:{srv2.server_port}/downloads/recent"
        # wait_s=0 returns immediately on progressing without polling
        fast_res = recent_downloads(limit=3, wait_s=0.0, downloads_url=dl_url)
        assert seq_state["calls"] == 1
        assert fast_res[0]["state"] == "progressing"

        # wait_s=2.0 polls every 0.1s until completed at call 3
        settled = recent_downloads(limit=3, wait_s=2.0, downloads_url=dl_url)
        assert seq_state["calls"] == 3
        assert settled[0]["state"] == "completed"
        assert settled[0]["save_path"] == "/tmp/archive.zip"

        # Once completed, next call returns immediately on 1 fetch
        recent_downloads(limit=3, wait_s=2.0, downloads_url=dl_url)
        assert seq_state["calls"] == 4
    finally:
        srv2.shutdown()
        srv2.server_close()

    with tempfile.TemporaryDirectory() as tmp:
        txt_p = Path(tmp) / "notes.md"
        txt_p.write_text("# Title\n" + ("word " * 100), encoding="utf-8")
        r_txt = read_document(str(txt_p), max_chars=40)
        assert r_txt["ok"] is True
        assert r_txt["truncated"] is True
        assert len(r_txt["text"]) == 40

        csv_p = Path(tmp) / "data.csv"
        csv_p.write_text("col1,col2\na,1\nb,2\n", encoding="utf-8")
        r_csv = read_document(str(csv_p))
        assert r_csv["ok"] is True
        assert r_csv["format"] == "csv"
        assert "a\t1" in r_csv["text"]

        json_p = Path(tmp) / "obj.json"
        json_p.write_text('{"k": [1, 2]}', encoding="utf-8")
        r_json = read_document(str(json_p))
        assert r_json["ok"] is True
        assert '"k": [' in r_json["text"]

        pdf_p = Path(tmp) / "doc.pdf"
        pdf_p.write_bytes(b"%PDF-1.4\n%%EOF\n")
        with patch.dict(sys.modules, {"pypdfium2": None, "pdfplumber": None}):
            r_pdf_missing = read_document(str(pdf_p))
        assert r_pdf_missing["ok"] is False
        assert "pypdfium2" in r_pdf_missing["error"]
        assert "AGPL" in r_pdf_missing["error"]

        fake_textpage = MagicMock()
        fake_textpage.get_text_range.return_value = "Quarterly Revenue: $10M"
        fake_page = MagicMock()
        fake_page.get_textpage.return_value = fake_textpage
        fake_doc = MagicMock()
        fake_doc.__len__.return_value = 1
        fake_doc.__getitem__.return_value = fake_page
        fake_pdfium = SimpleNamespace(PdfDocument=MagicMock(return_value=fake_doc))
        with patch.dict(sys.modules, {"pypdfium2": fake_pdfium}):
            r_pdf_ok = read_document(str(pdf_p))
        assert r_pdf_ok["ok"] is True
        assert r_pdf_ok["format"] == "pdf"
        assert r_pdf_ok["pages"] == 1
        assert "Quarterly Revenue" in r_pdf_ok["text"]


def test_f2_4_warm_worker_inherits_recent_downloads_and_read_document(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    fake_pkg_root = tmp_path / "fake_pkgs"
    bh_pkg = fake_pkg_root / "browser_harness"
    bh_pkg.mkdir(parents=True)
    (bh_pkg / "__init__.py").write_text("", encoding="utf-8")
    (bh_pkg / "admin.py").write_text(
        "def daemon_alive(): return True\n"
        "def require_existing_daemon(): return None\n"
        "def ensure_daemon(): return None\n",
        encoding="utf-8",
    )
    (bh_pkg / "helpers.py").write_text(
        "def _send(payload, response_timeout=5.0): return {'ok': True}\n"
        "def cdp(method, **kwargs): return {'sessionId': 'S_1'}\n",
        encoding="utf-8",
    )

    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    dummy_bh = tmp_path / "dummy-bh"
    dummy_bh.write_text("#!/bin/sh\n", encoding="utf-8")
    txt_p = tmp_path / "sample.txt"
    txt_p.write_text("hello warm phase f2", encoding="utf-8")
    env = {
        "PYTHONPATH": str(fake_pkg_root),
        "HARNESS_REPO_ROOT": REPO_ROOT,
        "COMEX_DOWNLOADS_URL": "http://127.0.0.1:9/unused",
        "COMEX_WARM_SKIP_DAEMON_INIT": "1",
    }
    code = f"""
import json
dl = recent_downloads(limit=2, timeout_s=0.1)
doc = read_document({json.dumps(str(txt_p))})
print(json.dumps({{"has_dl": isinstance(dl, list), "doc_text": doc["text"]}}))
"""
    res = asyncio.run(
        execute_harness(
            bh_bin=str(dummy_bh),
            target_id="warm-f2-test",
            code=code,
            env=env,
            slots=slots,
            timeout_s=10,
            helpers_preamble=HARNESS_HELPERS,
            warm_python_bin=sys.executable,
        )
    )
    assert res.ok is True, res.output
    parsed = json.loads(res.output.strip().splitlines()[-1])
    assert parsed["has_dl"] is True
    assert parsed["doc_text"] == "hello warm phase f2"


def test_f2_4_passive_failed_xhr_buffer_failures_only_and_download_formatting():
    tab_ctx = TabSessionContext(tab_id="t-xhr", target_id="target-xhr", cdp_client=MagicMock())
    tab_ctx.on_cdp_notification(
        "Network.responseReceived",
        {"requestId": "r-ok", "type": "Fetch", "response": {"url": "https://api.example/ok?token=secret", "status": 200}},
    )
    tab_ctx.on_cdp_notification(
        "Network.responseReceived",
        {"requestId": "r-img", "type": "Image", "response": {"url": "https://cdn.example/missing.png", "status": 404}},
    )
    for idx in range(7):
        tab_ctx.on_cdp_notification(
            "Network.responseReceived",
            {
                "requestId": f"r-err-{idx}",
                "type": "XHR" if idx % 2 == 0 else "Fetch",
                "response": {"url": f"https://api.example/v1/submit/{idx}?secret=abc", "status": 400 + idx},
            },
        )
    recent = tab_ctx.get_recent_failed_xhr(max_age_s=15.0)
    assert len(recent) == 5
    assert recent[0]["status"] == 402
    assert recent[-1]["status"] == 406
    assert "abc" not in recent[-1]["url"]
    assert recent[-1]["url"].startswith("https://api.example/v1/submit/6")

    diag_str = format_failure_diagnostic({"viewport": {"w": 1280, "h": 800}, "recent_failed_xhr": recent})
    assert "recent_xhr=" in diag_str

    ok_res = ToolResult.ok(
        data={
            "page_changed": False,
            "completed_downloads": [
                {"filename": "export.pdf", "save_path": "/Users/test/Downloads/export.pdf", "total_bytes": 12345}
            ],
        }
    )
    desc_ok = _as._describe_action_result(ok_res, "Clicked Export", "click")
    assert "[DOWNLOAD COMPLETED] export.pdf -> /Users/test/Downloads/export.pdf (12345 B)" in desc_ok
    assert "recent_xhr=" not in desc_ok

    fail_res = ToolResult.fail(
        ToolErrorCode.OPERATION_FAILED,
        "Click failed",
        evidence={"recent_failed_xhr": recent},
    )
    desc_fail = _as._describe_action_result(fail_res, "Clicked Save", "click")
    assert "recent_xhr=" in desc_fail


def test_f2_turn0_static_prefix_and_harness_docstring_bounds():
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
    schemas = [convert_to_openai_tool(t) for t in tools]
    total_chars = len(_as.SYSTEM_PROMPT) + len(json.dumps(schemas))
    assert 17000 <= total_chars <= 20500, f"Unexpected Turn-0 prefix size: {total_chars}"

    harness_tool = next(t for t in tools if t.name == "run_browser_harness")
    lines = [ln for ln in (harness_tool.description or "").splitlines() if ln.strip()]
    assert len(lines) <= 12
    assert "recent_downloads" in harness_tool.description
    assert "read_document" in harness_tool.description
    assert "clipboard_read" in harness_tool.description
    assert "clipboard_write" in harness_tool.description
    assert "paste_clipboard" in harness_tool.description


def _start_mock_clipboard_server():
    store = {"text": "", "html": ""}

    class _CbHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/clipboard":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "text": store["text"], "html": store["html"]}).encode("utf-8"))

        def do_POST(self):
            if self.path != "/clipboard":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw or "{}")
            store["text"] = str(body.get("text") or "")
            store["html"] = str(body.get("html") or "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"ok": True, "text_len": len(store["text"]), "html_len": len(store["html"])}).encode("utf-8")
            )

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _CbHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, store


def test_f2_clipboard_read_write_and_paste_cdp():
    srv, store = _start_mock_clipboard_server()
    cb_url = f"http://127.0.0.1:{srv.server_port}/clipboard"
    try:
        tsv = "Name\tScore\nAlice\t98"
        html = "<table><tr><th>Name</th><th>Score</th></tr><tr><td>Alice</td><td>98</td></tr></table>"
        wr = clipboard_write(tsv, html=html, clipboard_url=cb_url)
        assert wr == {"ok": True, "text_len": len(tsv), "html_len": len(html), "error": None}

        rd = clipboard_read(clipboard_url=cb_url)
        assert rd == {"ok": True, "text": tsv, "html": html, "error": None}

        cdp_calls = []

        def _fake_cdp(method, **params):
            cdp_calls.append((method, params))
            return {}

        pasted = paste_clipboard("Row1\tVal1", html="<b>Row1</b>", cdp_fn=_fake_cdp, clipboard_url=cb_url)
        assert pasted == {"ok": True, "pasted": True, "text_len": 9, "html_len": 11, "error": None}
        assert store["text"] == "Row1\tVal1"
        assert store["html"] == "<b>Row1</b>"
        assert len(cdp_calls) == 2
        assert cdp_calls[0][0] == "Input.dispatchKeyEvent"
        assert cdp_calls[0][1]["type"] == "rawKeyDown"
        assert cdp_calls[0][1]["key"] == "v"
        assert cdp_calls[0][1]["code"] == "KeyV"
        assert cdp_calls[0][1]["windowsVirtualKeyCode"] == 86
        assert cdp_calls[0][1]["commands"] == ["paste"]
        assert cdp_calls[0][1]["modifiers"] == (4 if sys.platform == "darwin" else 2)
        assert cdp_calls[1][1]["type"] == "keyUp"

        # Preload isolation check: untrusted web pages must never have clipboard exposed via preload.js
        preload_text = (Path(REPO_ROOT) / "electron" / "preload.js").read_text(encoding="utf-8")
        assert "clipboard" not in preload_text.lower()
    finally:
        srv.shutdown()
        srv.server_close()


def test_f2_warm_worker_inherits_clipboard_helpers(tmp_path):
    srv, store = _start_mock_clipboard_server()
    cb_url = f"http://127.0.0.1:{srv.server_port}/clipboard"
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    fake_pkg_root = tmp_path / "fake_pkgs"
    bh_pkg = fake_pkg_root / "browser_harness"
    bh_pkg.mkdir(parents=True)
    (bh_pkg / "__init__.py").write_text("", encoding="utf-8")
    (bh_pkg / "admin.py").write_text(
        "def daemon_alive(): return True\n"
        "def require_existing_daemon(): return None\n"
        "def ensure_daemon(): return None\n",
        encoding="utf-8",
    )
    (bh_pkg / "helpers.py").write_text(
        "CDP_EVENTS = []\n"
        "def _send(payload, response_timeout=5.0): return {'ok': True}\n"
        "def cdp(method, **kwargs):\n"
        "    CDP_EVENTS.append((method, kwargs))\n"
        "    return {'sessionId': 'S_1'}\n",
        encoding="utf-8",
    )

    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    dummy_bh = tmp_path / "dummy-bh"
    dummy_bh.write_text("#!/bin/sh\n", encoding="utf-8")
    env = {
        "PYTHONPATH": str(fake_pkg_root),
        "HARNESS_REPO_ROOT": REPO_ROOT,
        "COMEX_CLIPBOARD_URL": cb_url,
        "COMEX_WARM_SKIP_DAEMON_INIT": "0",
    }
    code = """
import json
from browser_harness import helpers as _bh_h
w = clipboard_write("A\\tB", html="<b>A</b>")
r = clipboard_read()
p = paste_clipboard("Pasted\\tTSV", html="<i>Pasted</i>")
paste_evs = [e for e in _bh_h.CDP_EVENTS if e[0] == "Input.dispatchKeyEvent"]
print(json.dumps({"w": w, "r": r, "p": p, "paste_count": len(paste_evs), "paste_cmds": paste_evs[0][1].get("commands") if paste_evs else []}))
"""
    try:
        res = asyncio.run(
            execute_harness(
                bh_bin=str(dummy_bh),
                target_id="warm-cb-test",
                code=code,
                env=env,
                slots=slots,
                timeout_s=10,
                helpers_preamble=HARNESS_HELPERS,
                warm_python_bin=sys.executable,
            )
        )
        assert res.ok is True, res.output
        parsed = json.loads(res.output.strip().splitlines()[-1])
        assert parsed["w"]["ok"] is True
        assert parsed["r"] == {"ok": True, "text": "A\tB", "html": "<b>A</b>", "error": None}
        assert parsed["p"] == {"ok": True, "pasted": True, "text_len": 10, "html_len": 13, "error": None}
        assert parsed["paste_count"] == 2
        assert parsed["paste_cmds"] == ["paste"]
        assert store["text"] == "Pasted\tTSV"
    finally:
        srv.shutdown()
        srv.server_close()
