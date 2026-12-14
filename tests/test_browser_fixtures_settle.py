"""
End-to-end headless Chrome tests for the 8 new browser fixtures in tests/fixtures/browser/
driving real Comex MCP (`LiveServer` + `TabSessionContext` + `EffectTracker` + `Runtime.addBinding`).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from nervous.action_policy import get_target_registry
from tests.browser_lab import BrowserLab, find_chrome

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from mcp_live_driver import LiveServer  # noqa: E402

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="no Chrome/Chromium installed")


class _ChromeProvisioner:
    def __init__(self, cdp_http: str) -> None:
        self._cdp_http = cdp_http.rstrip("/")
        self._targets: dict[str, str] = {}

    async def open(self, *, tab_id: str, url: str, label: str) -> dict:
        # Chrome's /json/new? handler splits query params on unescaped '&', so encode '&' -> '%26'.
        encoded = urllib.parse.quote(url, safe=":/?=#%+~")
        req = urllib.request.Request(f"{self._cdp_http}/json/new?{encoded}", method="PUT")
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        tid = info["id"]
        ws_url = info["webSocketDebuggerUrl"]
        self._targets[tab_id] = tid
        get_target_registry().register_tab_target(tab_id, tid, ws_url)
        return {"tab_id": tab_id, "target_id": tid, "ws_url": ws_url, "url": url}

    async def describe(self, tab_id: str):
        return None

    async def close(self, tab_id: str) -> None:
        get_target_registry().unregister_tab_target(tab_id)
        tid = self._targets.pop(tab_id, None)
        if tid:
            try:
                urllib.request.urlopen(f"{self._cdp_http}/json/close/{tid}", timeout=5).read()
            except Exception:
                pass

    async def list_tabs(self) -> list:
        return []


@pytest.fixture(scope="module")
def chrome_live():
    lab = BrowserLab.start()
    if lab is None:
        pytest.skip("no Chrome installed")
    with LiveServer(cdp_url=lab.cdp_http) as live:
        live.runtime.adapters._provisioner = _ChromeProvisioner(lab.cdp_http)
        yield lab, live
    lab.stop()


def _open_and_prime(live: LiveServer, base: str, rel: str, wait_s: float = 0.25):
    async def _fn(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{base}/{rel}"})
        assert not tab.is_error, tab.text
        h = tab.structured["handle"]
        await asyncio.sleep(wait_s)
        snap = await tools.call("snapshot", {"target": h})
        assert not snap.is_error, snap.text
        return h, snap

    return live.run(_fn)


def test_fixture_plain_input_and_noop(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/plain_input.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h})

        typed = await tools.call("act", {
            "target": h,
            "actions": [{"op": "type", "selector": "#name", "text": "Ada Lovelace"}],
        })
        assert not typed.is_error, typed.text
        assert typed.structured["status"] == "ok"
        assert typed.structured["settle"]["reason"] != "no_effect"

        noop = await tools.call("act", {
            "target": h,
            "actions": [{"op": "click", "selector": "#noop"}],
        })
        assert not noop.is_error, noop.text
        assert noop.structured["status"] == "no_effect"
        assert noop.structured["verification"] == "no-op"
        assert 400.0 <= noop.structured["settle"]["waited_ms"] <= 950.0
        ht = (noop.structured.get("delta") or {}).get("hit_test") or {}
        assert ht.get("hit_id") == "noop"
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_checkbox_select_and_noop(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/checkbox_select.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h})

        chk = await tools.call("act", {"target": h, "actions": [{"op": "click", "selector": "#sub"}]})
        assert not chk.is_error
        assert chk.structured["status"] == "ok"
        assert chk.structured["settle"]["reason"] != "no_effect"

        sel = await tools.call("act", {"target": h, "actions": [{"op": "select", "selector": "#size", "value": "L"}]})
        assert not sel.is_error
        assert sel.structured["status"] == "ok"

        noop = await tools.call("act", {"target": h, "actions": [{"op": "click", "selector": "#noop"}]})
        assert noop.structured["status"] == "no_effect"
        assert noop.structured["verification"] == "no-op"
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_scroll_window_and_box(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/scroll.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h})

        win_scroll = await tools.call("act", {"target": h, "actions": [{"op": "scroll", "delta_y": 500}]})
        assert not win_scroll.is_error, win_scroll.text
        assert win_scroll.structured["status"] == "ok"
        assert win_scroll.structured["steps"][0]["result"]["scroll_y"] > 0

        box_scroll = await tools.call("act", {
            "target": h,
            "actions": [{"op": "scroll", "selector": "#box", "delta_y": 400}],
        })
        assert not box_scroll.is_error, box_scroll.text
        assert box_scroll.structured["status"] == "ok"
        assert box_scroll.structured["steps"][0]["result"].get("element_scroll_top", 0) > 0
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_batch_form_10_fields_with_250ms_late_bind(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/batch_form.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h})

        actions = [{"op": "type", "selector": f"#f{i}", "text": f"v{i}"} for i in range(1, 11)]
        actions.append({
            "op": "click",
            "selector": "#submit",
            "expect": {"text_contains": "f5=v5"},
        })
        t0 = time.monotonic()
        res = await tools.call("act", {"target": h, "actions": actions})
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert not res.is_error, res.text
        assert res.structured["status"] == "ok"
        assert res.structured["verification"] == "confirmed"
        # Should settle once at batch end (~250ms late_bind + ~150ms Q + actions), not 10x T_first (>5s)
        assert elapsed_ms < 4500.0
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_ticker_noise_learns_and_settles_fast(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/ticker_noise.html"})
        h = tab.structured["handle"]
        # Wait >= 2.2s so #clock (500ms) and #carousel (1000ms) each mutate >= 2 times before t0
        await asyncio.sleep(2.2)
        await tools.call("snapshot", {"target": h})

        res = await tools.call("act", {
            "target": h,
            "actions": [{"op": "click", "selector": "#add", "expect": {"text_contains": "Item 1"}}],
        })
        assert not res.is_error, res.text
        assert res.structured["status"] == "ok"
        assert res.structured["verification"] == "confirmed"
        # Must NOT hit the 1500ms settle cap even though #clock & #carousel mutate forever
        assert res.structured["settle"]["reason"] == "quiet"
        assert res.structured["settle"]["unsettled"] is False
        assert res.structured["settle"]["waited_ms"] < 800.0
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_confirm_dialog_auto_accept_and_alert(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/confirm_dialog.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h})

        res_auto = await tools.call("act", {
            "target": h,
            "actions": [{"op": "click", "selector": "#del", "expect": {"text_contains": "cancelled"}}],
        })
        assert not res_auto.is_error, res_auto.text
        assert res_auto.structured["verification"] == "confirmed"
        dlg1 = (res_auto.structured.get("nav") or {}).get("dialog")
        assert dlg1 and dlg1["type"] == "confirm" and dlg1["handled"] == "dismissed"

        res_accept = await tools.call("act", {
            "target": h,
            "on_dialog": "accept",
            "actions": [{"op": "click", "selector": "#del", "expect": {"text_contains": "deleted"}}],
        })
        assert not res_accept.is_error, res_accept.text
        assert res_accept.structured["verification"] == "confirmed"
        dlg2 = (res_accept.structured.get("nav") or {}).get("dialog")
        assert dlg2 and dlg2["type"] == "confirm" and dlg2["handled"] == "accepted"

        res_alert = await tools.call("act", {
            "target": h,
            "actions": [{"op": "click", "selector": "#alertb", "expect": {"text_contains": "alerted"}}],
        })
        assert not res_alert.is_error, res_alert.text
        dlg3 = (res_alert.structured.get("nav") or {}).get("dialog")
        assert dlg3 and dlg3["type"] == "alert" and dlg3["handled"] == "accepted"
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)


def test_fixture_async_opponent_fast_slow_and_side_counter(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        # 1. Fast bot (delay=30ms): lands inside Stage 2 -> matches at once against base_pre minus acted
        tab1 = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/async_opponent.html?delay=30"})
        h1 = tab1.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h1})
        res_fast = await tools.call("act", {
            "target": h1,
            "actions": [{"op": "click", "selector": "#r1c1"}],
            "until": {"any_of": [{"label": "opp", "change": "#board"}], "timeout_ms": 3000, "stable": False},
        })
        assert not res_fast.is_error, res_fast.text
        u_fast = res_fast.structured["until"]
        assert u_fast["matched"] == "opp"
        assert u_fast["waited_ms"] < 200.0
        assert u_fast["heuristic"] is True
        await tools.call("tab", {"target": h1, "action": "close"})

        # 2. Slow bot (delay=1500ms): waits inside single act call for opponent reply
        tab2 = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/async_opponent.html?delay=1500"})
        h2 = tab2.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h2})
        res_slow = await tools.call("act", {
            "target": h2,
            "actions": [{"op": "click", "selector": "#r1c1"}],
            "until": {
                "any_of": [
                    {"label": "opp", "change": "#board"},
                    {"label": "over", "text": "/Game over/i"},
                ],
                "timeout_ms": 4000,
                "stable": False,
            },
        })
        assert not res_slow.is_error, res_slow.text
        u_slow = res_slow.structured["until"]
        assert u_slow["matched"] == "opp"
        assert u_slow["waited_ms"] >= 900.0
        await tools.call("tab", {"target": h2, "action": "close"})

        # 3. Side counter (?side=1): change matches #clicks with heuristic=True; semantic predicate ignores #clicks & waits
        tab3 = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/async_opponent.html?delay=800&side=1"})
        h3 = tab3.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h3})
        res_side = await tools.call("act", {
            "target": h3,
            "actions": [{"op": "click", "selector": "#r1c1"}],
            "until": {"any_of": [{"label": "opp", "change": "#board"}], "timeout_ms": 3000, "stable": False},
        })
        assert res_side.structured["until"]["matched"] == "opp"
        assert res_side.structured["until"]["heuristic"] is True
        assert res_side.structured["until"]["waited_ms"] < 250.0

        await tools.call("tab", {"target": h3, "action": "close"})

        # 4. Semantic predicate on ?side=1 ignores #clicks & waits for "Bot played" on #status
        tab4 = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/async_opponent.html?delay=800&side=1"})
        h4 = tab4.structured["handle"]
        await asyncio.sleep(0.25)
        await tools.call("snapshot", {"target": h4})
        res_sem = await tools.call("act", {
            "target": h4,
            "actions": [{"op": "click", "selector": "#r2c2"}],
            "until": {
                "any_of": [{"label": "opp", "text": "/Bot played/i", "scope": "#status"}],
                "timeout_ms": 3000,
                "stable": False,
            },
        })
        assert res_sem.structured["until"]["matched"] == "opp"
        assert res_sem.structured["until"]["heuristic"] is False
        assert res_sem.structured["until"]["waited_ms"] >= 450.0
        await tools.call("tab", {"target": h4, "action": "close"})

    live.run(_run)


def test_ref_entry_bounds_value_state_in_real_chrome_delta(chrome_live):
    lab, live = chrome_live

    async def _run(tools):
        tab = await tools.call("tab", {"target": "", "action": "new", "url": f"{lab.base}/checkbox_select.html"})
        h = tab.structured["handle"]
        await asyncio.sleep(0.25)
        snap = await tools.call("snapshot", {"target": h})
        refs = snap.structured["refs"]
        # DOMSnapshot bounds should be populated on real Chrome elements
        assert any(isinstance(r.get("bounds"), list) and len(r["bounds"]) == 4 for r in refs)

        # Checking #sub should appear in changed_nodes with state.checked transition
        res = await tools.call("act", {"target": h, "actions": [{"op": "click", "selector": "#sub"}]})
        assert not res.is_error
        changed = (res.structured.get("delta") or {}).get("changed_nodes") or []
        assert any("state" in (c.get("was") or {}) or (c.get("state") or {}).get("checked") for c in changed), changed
        await tools.call("tab", {"target": h, "action": "close"})

    live.run(_run)
