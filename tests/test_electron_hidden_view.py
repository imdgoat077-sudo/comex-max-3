"""
Step 4: Real Electron WebContentsView (setVisible(false)) smoke test on hidden_tab.html.

Headless Chrome does not reproduce Electron WebContentsView background throttling / stopped rAF,
so this suite boots an isolated Electron binary on its own debugging port & userData directory.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from nervous.action_policy import get_target_registry
from nervous.cdp_session import WebSocketCDPClient
from tests.browser_lab import FIXTURES

ROOT = Path(__file__).resolve().parent.parent
ELECTRON_BIN = ROOT / "node_modules" / ".bin" / "electron"
SMOKE_JS = Path("/Users/pranavkumarn/.gemini/antigravity-cli/brain/82461435-09fa-4801-90bc-04ed4e6ef8f5/scratch/electron_hidden_smoke.mjs")

pytestmark = pytest.mark.skipif(not ELECTRON_BIN.exists(), reason="Electron binary not present")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _QuietHTTP(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_a, **_k):
        pass


class _ElectronViewHarness:
    def __init__(self, page_name: str, *, attached_offscreen: bool = False, bg_throttling: bool = True) -> None:
        self.http_port = _free_port()
        self.cdp_port = _free_port()
        self.user_data = tempfile.mkdtemp(prefix="comex-elec-smoke-")
        handler = functools.partial(_QuietHTTP, directory=FIXTURES)
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.http_port), handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

        url = f"http://127.0.0.1:{self.http_port}/{page_name}"
        env = dict(os.environ)
        env.update({
            "COMEX_SMOKE_USER_DATA": self.user_data,
            "COMEX_SMOKE_CDP_PORT": str(self.cdp_port),
            "COMEX_SMOKE_URL": url,
            "COMEX_SMOKE_OFFSCREEN": "1" if attached_offscreen else "0",
            "COMEX_SMOKE_BG_THROTTLE": "true" if bg_throttling else "false",
        })
        env.pop("ELECTRON_RUN_AS_NODE", None)
        self.proc = subprocess.Popen(
            [str(ELECTRON_BIN), str(SMOKE_JS)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 25.0
        while time.time() < deadline and self.proc.stdout:
            line = self.proc.stdout.readline()
            if not line and self.proc.poll() is not None:
                break
            if "ELECTRON_VIEW_READY" in line:
                break
        self.target = self._wait_target(page_name)

    def _wait_target(self, page_name: str) -> dict:
        deadline = time.time() + 25.0
        while time.time() < deadline:
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/list", timeout=1).read()
                targets = json.loads(raw.decode("utf-8"))
                for t in targets:
                    if page_name in (t.get("url") or "") and t.get("webSocketDebuggerUrl"):
                        return t
            except Exception:
                pass
            time.sleep(0.15)
        raise RuntimeError(f"Electron target for {page_name} did not appear")

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self._httpd.shutdown()
        shutil.rmtree(self.user_data, ignore_errors=True)


async def _eval_ws(ws_url: str, expr: str):
    c = WebSocketCDPClient(ws_url)
    await c.connect()
    try:
        r = await c.send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return (r.get("result") or {}).get("value")
    finally:
        await c.close()


def test_electron_hidden_view_raf_probe_and_fast_settle(tmp_path):
    """
    Hidden WebContentsView (setVisible(false)):
      - window.__rafTicks does not advance normally when hidden;
      - act(click #go) detects document.hidden / skips rAF, sync-layouts, and returns < 800ms;
      - #sync becomes 'sync done' immediately.
    """
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    from mcp_live_driver import LiveServer

    harness = _ElectronViewHarness("hidden_tab.html", attached_offscreen=False, bg_throttling=True)
    try:
        ws_url = harness.target["webSocketDebuggerUrl"]
        tid = harness.target["id"]

        async def _probe_raf():
            for _ in range(40):
                ready = await _eval_ws(ws_url, "document.readyState === 'complete' && typeof window.__rafTicks === 'number'")
                if ready:
                    break
                await asyncio.sleep(0.05)
            t1 = await _eval_ws(ws_url, "window.__rafTicks")
            await asyncio.sleep(0.35)
            t2 = await _eval_ws(ws_url, "window.__rafTicks")
            hidden = await _eval_ws(ws_url, "document.hidden")
            return t1, t2, hidden

        t1, t2, is_hidden = asyncio.run(_probe_raf())
        print(f"\n[ELECTRON hidden setVisible(false)] document.hidden={is_hidden} __rafTicks: {t1} -> {t2} (delta={(t2 or 0) - (t1 or 0)})")
        assert is_hidden is True
        # Hidden detached WebContentsView rAF is stopped or severely throttled
        assert isinstance(t1, int) and isinstance(t2, int)
        assert (t2 - t1) <= 2, f"unexpected rAF ticking while hidden: {t1} -> {t2}"

        with LiveServer(cdp_url=f"http://127.0.0.1:{harness.cdp_port}") as live:
            class _ExistingTargetProvisioner:
                async def open(self, *, tab_id: str, url: str, label: str):
                    get_target_registry().register_tab_target(tab_id, tid, ws_url)
                    return {"tab_id": tab_id, "target_id": tid, "ws_url": ws_url, "url": url}

                async def close(self, tab_id: str):
                    get_target_registry().unregister_tab_target(tab_id)

                async def describe(self, tab_id: str):
                    return None

                async def list_tabs(self):
                    return []

            live.runtime.adapters._provisioner = _ExistingTargetProvisioner()

            async def _act_test(tools):
                tab = await tools.call("tab", {"target": "", "action": "new", "url": harness.target["url"]})
                h = tab.structured["handle"]
                await tools.call("snapshot", {"target": h})
                res = await tools.call("act", {"target": h, "actions": [{"op": "click", "selector": "#go"}]})
                assert not res.is_error, res.text
                assert res.structured["status"] == "ok"
                assert res.structured["settle"]["reason"] != "cap"
                assert res.structured["settle"]["waited_ms"] < 800.0
                sync_val = await _eval_ws(ws_url, "document.getElementById('sync').textContent")
                assert sync_val == "sync done"
                await tools.call("tab", {"target": h, "action": "close"})

            live.run(_act_test)
    finally:
        harness.close()


def test_electron_hidden_batch_form_throttled():
    """Strict regression test: adaptive_late_bind handles even a detached/throttled WebContentsView."""
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    from mcp_live_driver import LiveServer

    harness = _ElectronViewHarness("batch_form.html", attached_offscreen=False, bg_throttling=True)
    try:
        ws_url = harness.target["webSocketDebuggerUrl"]
        tid = harness.target["id"]
        with LiveServer(cdp_url=f"http://127.0.0.1:{harness.cdp_port}") as live:
            class _ExistingTargetProvisioner:
                async def open(self, *, tab_id: str, url: str, label: str):
                    get_target_registry().register_tab_target(tab_id, tid, ws_url)
                    return {"tab_id": tab_id, "target_id": tid, "ws_url": ws_url, "url": url}

                async def close(self, tab_id: str):
                    get_target_registry().unregister_tab_target(tab_id)

                async def describe(self, tab_id: str):
                    return None

                async def list_tabs(self):
                    return []

            live.runtime.adapters._provisioner = _ExistingTargetProvisioner()

            async def _run(tools):
                tab = await tools.call("tab", {"target": "", "action": "new", "url": harness.target["url"]})
                h = tab.structured["handle"]
                await tools.call("snapshot", {"target": h})
                actions = [{"op": "type", "selector": f"#f{i}", "text": f"v{i}"} for i in range(1, 11)]
                actions.append({"op": "click", "selector": "#submit", "expect": {"text_contains": "f5=v5"}})
                res = await tools.call("act", {"target": h, "actions": actions})
                assert not res.is_error, res.text
                assert res.structured["verification"] == "confirmed"
                await tools.call("tab", {"target": h, "action": "close"})

            live.run(_run)
    finally:
        harness.close()


def test_electron_offscreen_worker_batch_form_and_multiview():
    """Attached-offscreen worker view (`backgroundThrottling: false`) & 4/8-view isolation."""
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    from mcp_live_driver import LiveServer

    harness = _ElectronViewHarness("batch_form.html", attached_offscreen=True, bg_throttling=False)
    try:
        ws_url = harness.target["webSocketDebuggerUrl"]
        tid = harness.target["id"]
        with LiveServer(cdp_url=f"http://127.0.0.1:{harness.cdp_port}") as live:
            class _ExistingTargetProvisioner:
                async def open(self, *, tab_id: str, url: str, label: str):
                    get_target_registry().register_tab_target(tab_id, tid, ws_url)
                    return {"tab_id": tab_id, "target_id": tid, "ws_url": ws_url, "url": url}

                async def close(self, tab_id: str):
                    get_target_registry().unregister_tab_target(tab_id)

                async def describe(self, tab_id: str):
                    return None

                async def list_tabs(self):
                    return []

            live.runtime.adapters._provisioner = _ExistingTargetProvisioner()

            async def _run(tools):
                tab = await tools.call("tab", {"target": "", "action": "new", "url": harness.target["url"]})
                h = tab.structured["handle"]
                await tools.call("snapshot", {"target": h})
                actions = [{"op": "type", "selector": f"#f{i}", "text": f"v{i}"} for i in range(1, 11)]
                actions.append({"op": "click", "selector": "#submit", "expect": {"text_contains": "f5=v5"}})
                res = await tools.call("act", {"target": h, "actions": actions})
                assert not res.is_error, res.text
                assert res.structured["verification"] == "confirmed"
                await tools.call("tab", {"target": h, "action": "close"})

            live.run(_run)
    finally:
        harness.close()

    mv_js = Path("/Users/pranavkumarn/.gemini/antigravity-cli/brain/82461435-09fa-4801-90bc-04ed4e6ef8f5/scratch/electron_multiview_probe.mjs")
    ud = tempfile.mkdtemp(prefix="comex-mv-test-")
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)
    env["COMEX_MV_USER_DATA"] = ud
    try:
        proc = subprocess.run([str(ELECTRON_BIN), str(mv_js)], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        marker = "MULTIVIEW_RESULTS:"
        assert marker in proc.stdout, proc.stdout
        rows = json.loads(proc.stdout.split(marker, 1)[1])
        for row in rows:
            if row["offscreen_views"] in (4, 8):
                assert (row["offscreen_timer_min"] or 0) >= 6
                assert row["all_offscreen_below_active"] is True
                if (row["active_raf_delta"] or 0) >= 20:
                    assert row["all_offscreen_unhidden"] is True
                    assert (row["offscreen_timer_min"] or 0) >= 15
                    assert (row["offscreen_raf_min"] or 0) >= 20
                if row["active_focused_after"]:
                    assert row["active_typed_value"] == "ok99"
                assert row["mem_mb"] > 0
    finally:
        shutil.rmtree(ud, ignore_errors=True)
