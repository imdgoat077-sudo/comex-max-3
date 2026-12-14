"""Tests for the VSPC Visual-Symbolic Perception Compiler integration."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_service as _as
from comex_mcp.adapters import McpAdapters, RequestContext, _compact_ref_line
from comex_mcp.auth import ClientTokenRegistry, KNOWN_SCOPES
from comex_mcp.refs import RefEntry, RefRegistry
from comex_mcp.server import McpServer
from comex_mcp.targets import TargetRegistry
from nervous.cdp_session import TabSessionContext
from nervous.method_e import METHOD_E_CHECK_FUNC
from nervous.page_io import CDP_ALLOWED
from services.conversation import page_block
from vspc.compiler import (
    compile_vspc,
    correlate_dom_snapshot,
    cull_occluded_elements,
    parse_rgba_alpha,
)


def _ax_node(nid, role, name, backend_id=None, children=None, props=None):
    return {
        "nodeId": str(nid),
        "role": {"value": role},
        "name": {"value": name},
        "childIds": [str(c) for c in (children or [])],
        **({"backendDOMNodeId": backend_id} if backend_id is not None else {}),
        "properties": props or [],
    }


def test_parse_rgba_alpha():
    assert parse_rgba_alpha("rgba(0, 0, 0, 0.9)") == pytest.approx(0.9)
    assert parse_rgba_alpha("rgba(0,0,0,0)") == 0.0
    assert parse_rgba_alpha("rgb(255, 255, 255)") == 1.0
    assert parse_rgba_alpha("transparent") == 0.0


def test_correlate_dom_snapshot_accumulates_oopif_offsets():
    snap = {
        "strings": [
            "main_frame", "DIV", "IFRAME",
            "child_frame", "BUTTON",
            "rgba(255, 255, 255, 1)", "rgba(0, 0, 0, 0)",
        ],
        "documents": [
            {
                "frameId": 0,
                "nodes": {
                    "backendNodeId": [1, 2],
                    "parentIndex": [-1, 0],
                    "nodeName": [1, 2],
                    "contentDocumentIndex": {"index": [1], "value": [1]},
                },
                "layout": {
                    "nodeIndex": [0, 1],
                    "bounds": [[0, 0, 1280, 800], [100, 200, 400, 300]],
                    "paintOrders": [1, 2],
                    "blendedBackgroundColors": [5, 6],
                    "textColorOpacities": [1.0, 1.0],
                },
            },
            {
                "frameId": 3,
                "nodes": {
                    "backendNodeId": [99],
                    "parentIndex": [-1],
                    "nodeName": [4],
                },
                "layout": {
                    "nodeIndex": [0],
                    "bounds": [[10, 20, 80, 30]],
                    "paintOrders": [3],
                    "blendedBackgroundColors": [5],
                    "textColorOpacities": [1.0],
                },
            },
        ],
    }
    meta, occluders, _ = correlate_dom_snapshot(snap)
    assert meta[99].bounds == (110, 220, 80, 30)
    assert meta[99].frame_id == "child_frame"
    assert len(occluders) == 2


def test_cull_occluded_and_fidelity_guard():
    # Node 10 (button) covered by opaque backdrop node 50 (higher paintOrder); node 11 visible
    snap = {
        "strings": ["main", "BUTTON", "DIV", "rgba(0,0,0,0.95)", "rgba(0,0,0,0)"],
        "documents": [{
            "frameId": 0,
            "nodes": {"backendNodeId": [1, 10, 11, 50], "parentIndex": [-1, 0, 0, 0], "nodeName": [2, 1, 1, 2]},
            "layout": {
                "nodeIndex": [1, 2, 3],
                "bounds": [[20, 20, 100, 40], [300, 20, 100, 40], [0, 0, 200, 200]],
                "paintOrders": [5, 6, 99],
                "blendedBackgroundColors": [4, 4, 3],
                "textColorOpacities": [1.0, 1.0, 1.0],
            },
        }],
    }
    meta, occluders, pmaps = correlate_dom_snapshot(snap)
    n_occ = _ax_node(2, "button", "HiddenBehindModal", backend_id=10)
    n_vis = _ax_node(3, "button", "VisibleBtn", backend_id=11)
    kept, culled = cull_occluded_elements([(n_occ, meta[10]), (n_vis, meta[11])], occluders, pmaps)
    assert culled == 1
    assert [n["nodeId"] for n in kept] == ["3"]

    # Fidelity guard restores when >60% of >=6 interactive elements would be dropped without a dialog
    many = [(_ax_node(100 + i, "button", f"B{i}", backend_id=10), meta[10]) for i in range(6)]
    kept_safe, culled_safe = cull_occluded_elements(many, occluders, pmaps)
    assert len(kept_safe) == 6
    assert culled_safe == 0


async def test_compile_vspc_xy_cut_and_fingerprint_continuity():
    ax = [
        _ax_node(1, "RootWebArea", "Shop", backend_id=1, children=[2, 3, 4]),
        _ax_node(2, "navigation", "", children=[5]),
        _ax_node(3, "main", "", children=[6]),
        _ax_node(5, "link", "Home", backend_id=101),
        _ax_node(6, "button", "Buy Now", backend_id=102),
        _ax_node(4, "button", "FooterBtn", backend_id=103),
    ]
    snap = {
        "strings": ["f0", "BUTTON", "A", "rgba(0,0,0,0)"],
        "documents": [{
            "frameId": 0,
            "nodes": {"backendNodeId": [101, 102, 103], "parentIndex": [-1, -1, -1], "nodeName": [2, 1, 1]},
            "layout": {
                "nodeIndex": [0, 1, 2],
                "bounds": [[20, 20, 80, 30], [400, 300, 120, 40], [400, 740, 120, 36]],
                "paintOrders": [2, 3, 4],
                "blendedBackgroundColors": [3, 3, 3],
                "textColorOpacities": [1.0, 1.0, 1.0],
            },
        }],
    }

    async def cdp_call(method, params=None, *, session_id=None):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": ax}
        if method == "DOMSnapshot.captureSnapshot":
            return snap
        return {}

    out1 = await compile_vspc(cdp_call, url="https://shop.test/")
    assert out1.elements[0].region == "nav"
    assert out1.elements[1].region == "main"
    assert out1.elements[2].region == "footer"  # XY-Cut++ geometric band fallback
    assert out1.elements[1].center == (460, 320)
    assert not any(e.rebound for e in out1.elements)

    # Re-compile with changed backendDOMNodeId -> matched by structural fingerprint!
    ax2 = [dict(n) for n in ax]
    ax2[4] = _ax_node(6, "button", "Buy Now", backend_id=999)
    snap2 = dict(snap)

    async def cdp_call2(method, params=None, *, session_id=None):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": ax2}
        if method == "DOMSnapshot.captureSnapshot":
            return snap2
        return {}

    out2 = await compile_vspc(cdp_call2, previous_state=out1.state, url="https://shop.test/")
    buy_el = next(e for e in out2.elements if e.label == "Buy Now")
    assert buy_el.rebound is True
    assert out2.stats["rebound"] >= 2


class _VspcMockCDP:
    def __init__(self):
        self.calls = []
        self.ws_url = "ws://127.0.0.1:9222/devtools/page/VSPC"

    async def send(self, method, params=None, *, session_id=None):
        self.calls.append((method, session_id))
        if method == "Runtime.evaluate":
            expr = (params or {}).get("expression", "")
            if "vw: window.innerWidth" in expr:
                return {"result": {"value": {"title": "VSPC Page", "url": "https://vspc.test/", "vw": 1280, "vh": 800}}}
            return {"result": {"value": {}}}
        if method == "Accessibility.getFullAXTree":
            if session_id == "oopif-1":
                return {"nodes": [
                    _ax_node(10, "RootWebArea", "ChildFrame", backend_id=500, children=[11]),
                    _ax_node(11, "button", "Pay in Frame", backend_id=501),
                ]}
            return {"nodes": [
                _ax_node(1, "RootWebArea", "Main", backend_id=1, children=[2, 3, 4, 5, 6]),
                _ax_node(2, "button", "One", backend_id=201),
                _ax_node(3, "button", "Two", backend_id=202),
                _ax_node(4, "button", "Three", backend_id=203),
                _ax_node(5, "button", "Four", backend_id=204),
                _ax_node(6, "button", "Five", backend_id=205),
            ]}
        if method == "DOMSnapshot.captureSnapshot":
            if session_id == "oopif-1":
                return {
                    "strings": ["child_f", "BUTTON", "rgba(0,0,0,0)"],
                    "documents": [{
                        "frameId": 0,
                        "nodes": {"backendNodeId": [501], "parentIndex": [-1], "nodeName": [1]},
                        "layout": {
                            "nodeIndex": [0],
                            "bounds": [[300, 400, 120, 40]],
                            "paintOrders": [5],
                            "blendedBackgroundColors": [2],
                            "textColorOpacities": [1.0],
                        },
                    }],
                }
            return {
                "strings": ["main_f", "BUTTON", "rgba(0,0,0,0)"],
                "documents": [{
                    "frameId": 0,
                    "nodes": {"backendNodeId": [201, 202, 203, 204, 205], "parentIndex": [-1] * 5, "nodeName": [1] * 5},
                    "layout": {
                        "nodeIndex": [0, 1, 2, 3, 4],
                        "bounds": [[10, 10, 80, 30], [100, 10, 80, 30], [200, 10, 80, 30], [300, 10, 80, 30], [400, 10, 80, 30]],
                        "paintOrders": [1, 2, 3, 4, 5],
                        "blendedBackgroundColors": [2] * 5,
                        "textColorOpacities": [1.0] * 5,
                    },
                }],
            }
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1, "childIds": []}}
        if method == "DOM.describeNode":
            bid = (params or {}).get("backendNodeId")
            return {"node": {"nodeId": 77, "backendNodeId": bid, "frameId": "child_f" if session_id else "main_f"}}
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "obj-vspc"}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"value": {"actionable": True, "box": {"x": 10.0, "y": 10.0, "width": 80.0, "height": 30.0}}}}
        return {}


async def test_session_inspect_uses_vspc_and_direct_backend_binding():
    cdp = _VspcMockCDP()
    session = TabSessionContext("tab-1", "tgt-1", cdp, main_frame_id="main_f")
    session._child_sessions.add("oopif-1")

    data = await session.inspect_elements(max_elements=20)
    assert data["returned"] == 6
    assert data["vspc"]["oopif_sessions"] == 1
    frame_btn = next(e for e in data["elements"] if e["label"] == "Pay in Frame")
    assert frame_btn["session_id"] == "oopif-1"
    assert frame_btn["center"] == [360, 420]

    # Bind the OOPIF ref directly via backendDOMNodeId without DOM.querySelector
    cdp.calls.clear()
    binding = await session.resolve_and_bind(frame_btn["selector"])
    assert binding.backend_node_id == 501
    assert binding.session_id == "oopif-1"
    assert ("DOM.querySelector", None) not in cdp.calls
    assert ("DOM.resolveNode", "oopif-1") in cdp.calls


def test_vspc_formatting_and_turn0_page_block():
    page_refs = {}
    formatted = _as._format_elements(
        {
            "title": "Store",
            "url": "https://store.test",
            "elements": [
                {"ref": 1, "kind": "button", "label": "Buy", "center": [120, 45], "region": "main", "rebound": True}
            ],
        },
        page_refs,
        "VSPC elements:",
    )
    assert '[1] button "Buy" @(120,45) [main] ↺' in formatted
    assert page_refs[1] == "Buy"

    blk = page_block({"url": "https://store.test", "title": "Store", "text": "Hello", "vspc_view": formatted})
    assert '@(120,45) [main] ↺' in blk

    line = _compact_ref_line({"ref": "e1", "role": "button", "name": "Buy", "center": [120, 45], "rebound": True})
    assert line == 'e1 button "Buy" @(120,45) ↺'


async def test_mcp_snapshot_vspc_include_text_false_and_cdp_allowlist(tmp_path):
    class FakeRes:
        def __init__(self, data=None, success=True):
            self.data = data if data is not None else {}
            self.success = success

    class FakeSvc:
        def __init__(self):
            self.calls = []

        async def cdp(self, context, method, params=None):
            self.calls.append(method)
            if method == "Runtime.evaluate":
                expr = (params or {}).get("expression", "")
                if "MutationObserver" in expr:
                    return FakeRes({"result": {"value": {"settled": True, "reason": "quiet", "waited_ms": 2, "url": "https://vspc.test/"}}})
                raise AssertionError(f"Unexpected Runtime.evaluate when include_text=False: {expr}")
            if method == "Accessibility.getFullAXTree":
                return FakeRes({"nodes": [
                    _ax_node(1, "RootWebArea", "Home", backend_id=1, children=[2, 3]),
                    _ax_node(2, "button", "Covered", backend_id=10),
                    _ax_node(3, "button", "Visible", backend_id=11),
                ]})
            if method == "DOMSnapshot.captureSnapshot":
                return FakeRes({
                    "strings": ["f", "BUTTON", "DIV", "rgba(0,0,0,0.95)", "rgba(0,0,0,0)"],
                    "documents": [{
                        "frameId": 0,
                        "nodes": {"backendNodeId": [1, 10, 11, 99], "parentIndex": [-1, 0, 0, 0], "nodeName": [2, 1, 1, 2]},
                        "layout": {
                            "nodeIndex": [1, 2, 3],
                            "bounds": [[10, 10, 80, 30], [300, 10, 80, 30], [0, 0, 200, 200]],
                            "paintOrders": [2, 3, 90],
                            "blendedBackgroundColors": [4, 4, 3],
                            "textColorOpacities": [1.0, 1.0, 1.0],
                        },
                    }],
                })
            return FakeRes({})

    svc = FakeSvc()
    from test_comex_mcp import FakeLeaseRegistry, FakeProvisioner, fake_context_factory
    targets = TargetRegistry()
    refs = RefRegistry(spill_dir=str(tmp_path / "spill"))
    auth = ClientTokenRegistry()
    leases = FakeLeaseRegistry()
    adapters = McpAdapters(
        service_provider=lambda: svc,
        targets=targets,
        refs=refs,
        auth=auth,
        lease_registry=leases,
        context_factory=fake_context_factory,
        provisioner=FakeProvisioner(),
    )
    server = McpServer(adapters=adapters)
    cred = auth.mint("vspc-client")
    ctx = RequestContext(client_id=cred.client_id, client_name=cred.client_name, scopes=set(KNOWN_SCOPES))

    tab_resp = (await server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tab", "arguments": {"target": "", "action": "new", "url": "https://vspc.test/"}},
    }, ctx)).response
    handle = tab_resp["result"]["structuredContent"]["handle"]

    snap_resp = (await server.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "snapshot", "arguments": {"target": handle, "include_text": False, "settle": False}},
    }, ctx)).response
    sc = snap_resp["result"]["structuredContent"]
    assert sc["vspc"]["occluded_culled"] == 1
    assert [r["name"] for r in sc["refs"]] == ["Visible"]
    assert sc["refs"][0]["center"] == [340, 25]
    assert sc["page_text"] == ""
    assert all(m in CDP_ALLOWED for m in svc.calls)


async def test_real_chrome_vspc_inspect_bind_click_and_fingerprint_continuity():
    """End-to-end VSPC against real headless Chrome (BrowserLab)."""
    from nervous.cdp_session import _GLOBAL_SESSIONS
    from services.tool_service import ComexToolService, create_tool_execution_context
    from tests.browser_lab import BrowserLab, find_chrome

    chrome = find_chrome()
    if chrome is None:
        pytest.skip("no Chrome/Chromium installed")

    _GLOBAL_SESSIONS.clear()
    lab = BrowserLab(chrome)
    try:
        page = lab.open("shop.html")
        # Trigger search hash with >=6 interactive AX nodes so pure VSPC runs end-to-end
        page_url = page.url.split("#")[0] + "#/search/headphones"

        def _resolve(lease, target_tab, trusted):
            return page.target_id, page.ws_url, None

        svc = ComexToolService(
            target_resolver=_resolve,
            allowed_cdp_hosts=["127.0.0.1", "localhost"],
        )
        ctx = create_tool_execution_context(
            task_id="vspc-e2e", trusted_server_context=True, target_tab="active_tab", timeout_seconds=30,
        )
        nav = await svc.navigate(ctx, page_url)
        assert nav.success, nav.error_message
        await asyncio.sleep(0.3)

        insp = await svc.inspect(ctx, max_elements=25)
        assert insp.success, insp.error_message
        d = insp.data
        assert d["vspc"]["snapshot_present"] is True
        assert d["vspc"]["ax_nodes"] > 0
        assert d["returned"] >= 6
        assert "search" in d["regions"]

        sony = next(e for e in d["elements"] if "Sony WH-1000XM5" in (e.get("label") or ""))
        assert sony["source"] == "vspc"
        assert sony["center"] and sony["bounds"] and sony["fp"]

        click_res = await svc.click(ctx, sony["selector"])
        assert click_res.success, click_res.error_message
        await asyncio.sleep(0.2)

        insp2 = await svc.inspect(ctx, max_elements=25)
        assert insp2.success, insp2.error_message
        d2 = insp2.data
        assert "#/p/xm5" in d2["url"]
        assert d2["vspc"]["rebound"] >= 2
        assert any("Search" in (e.get("label") or "") and e.get("rebound") for e in d2["elements"])
    finally:
        for s in list(_GLOBAL_SESSIONS.values()):
            try:
                await s.stop()
                await s.cdp.close()
            except Exception:
                pass
        _GLOBAL_SESSIONS.clear()
        lab.stop()

