"""Phase D latency-focused tests for ``services/harness_helpers.py`` and ``harness_runtime.py``."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest
import websockets

from services import harness_helpers as hh
from services import harness_runtime as hr


def _start_test_http_server(handler_cls):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


async def test_d1_process_group_teardown_kills_grandchild(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    pid_out = tmp_path / "grandchild.pid"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))

    bh = tmp_path / "fake-bh"
    bh.write_text(
        (
            "#!/bin/sh\n"
            "while IFS= read -r _; do :; done\n"
            f"sleep 30 &\necho $! > \"{pid_out}\"\n"
            "printf '__COMEX_PROGRESS__:{\"kind\":\"milestone\",\"msg\":\"spawned\",\"op\":\"progress\",\"watchdog_reset\":true}\\n'\n"
            "wait\n"
        ),
        encoding="utf-8",
    )
    bh.chmod(0o755)

    res = await hr.execute_harness(
        bh_bin=str(bh),
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        deadline_mono=time.monotonic() + 3.0,
        inactivity_timeout_s=1.0,
        scratch_dir=str(tmp_path / "runs"),
    )
    assert res.executed is True and res.ok is False
    assert pid_out.exists(), "grandchild pid should have been written before timeout"
    gc_pid = int(pid_out.read_text().strip())
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(gc_pid, 0)


def test_d1_fast_fetch_parallel_5_urls_sub_500ms():
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            time.sleep(0.05)
            ua = self.headers.get("User-Agent", "")
            if self.path == "/fail":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"err")
                return
            payload = {"path": self.path, "ua": ua}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _start_test_http_server(_Handler)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        urls = [f"{base}/p{i}" for i in range(4)] + [f"{base}/fail"]
        progress_msgs = []
        t0 = time.monotonic()
        rows = hh.fast_fetch(
            urls,
            timeout_s=3.0,
            progress_cb=lambda m, **kw: progress_msgs.append((m, kw)),
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"5 concurrent fetches took {elapsed:.3f}s"
        assert [r["url"] for r in rows] == urls
        assert all(rows[i]["ok"] and rows[i]["json"]["path"] == f"/p{i}" for i in range(4))
        assert "Chrome/" in rows[0]["json"]["ua"]
        assert rows[4]["ok"] is False and rows[4]["status"] == 500
        assert len(progress_msgs) == 5
    finally:
        srv.shutdown()
        srv.server_close()


async def test_d1_run_parallel_tabs_straggler_isolation_and_zero_leaked_targets(tmp_path):
    """4 fast tabs finish & emit progress <1s while 1 hung straggler caps at timeout_per_tab with 0 leaks."""
    opened_targets: set[str] = set()
    active_targets: set[str] = set()
    closed_targets: list[str] = []
    session_target: dict[str, str] = {}
    session_url: dict[str, str] = {}
    counter = {"n": 0}
    electron_mode = False

    async def _cdp_ws_handler(ws):
        send_lock = asyncio.Lock()

        async def _send(payload):
            async with send_lock:
                try:
                    await ws.send(json.dumps(payload))
                except Exception:
                    pass

        async def _handle_req(req):
            cid = req.get("id")
            method = req.get("method")
            params = req.get("params") or {}
            sid = req.get("sessionId")

            if method == "Target.createTarget":
                if electron_mode:
                    await _send({"id": cid, "error": {"code": -32000, "message": "Not supported"}})
                    return
                counter["n"] += 1
                tid = f"TGT_{counter['n']}"
                opened_targets.add(tid)
                active_targets.add(tid)
                await _send({"id": cid, "result": {"targetId": tid}})
            elif method == "Target.attachToTarget":
                tid = params["targetId"]
                new_sid = f"SID_{tid}"
                session_target[new_sid] = tid
                session_url[new_sid] = "about:blank"
                await _send({"id": cid, "result": {"sessionId": new_sid}})
            elif method == "Target.closeTarget":
                tid = params["targetId"]
                active_targets.discard(tid)
                closed_targets.append(tid)
                await _send({"id": cid, "result": {"success": True}})
            elif method == "Page.enable":
                await _send({"id": cid, "result": {}})
            elif method == "Page.navigate":
                u = params["url"]
                session_url[sid] = u
                if "slow" in u:
                    await asyncio.sleep(5.0)
                await _send({"id": cid, "result": {"frameId": "F1"}})
            elif method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "openAgentTab" in expr:
                    counter["n"] += 1
                    tid = f"ELEC_TGT_{counter['n']}"
                    opened_targets.add(tid)
                    active_targets.add(tid)
                    await _send({"id": cid, "result": {"result": {"value": tid}}})
                elif "close-tab" in expr:
                    await _send({"id": cid, "result": {"result": {"value": True}}})
                elif "document.readyState" in expr:
                    u = session_url.get(sid, "about:blank")
                    await _send({"id": cid, "result": {"result": {"value": ["complete", u, 200]}}})
                else:
                    u = session_url.get(sid, "")
                    await _send({"id": cid, "result": {"result": {"value": {"seen_url": u}}}})

        tasks = []
        try:
            async for raw in ws:
                tasks.append(asyncio.create_task(_handle_req(json.loads(raw))))
        finally:
            for t in tasks:
                t.cancel()

    ws_server = await websockets.serve(_cdp_ws_handler, "127.0.0.1", 0)
    ws_port = ws_server.sockets[0].getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}/devtools/browser/test"

    class _MockCDPDiscovery(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path == "/json/version":
                body = json.dumps({"webSocketDebuggerUrl": ws_url}).encode()
            else:
                body = json.dumps([
                    {"type": "page", "id": "UI_1", "url": "http://localhost:5173/", "webSocketDebuggerUrl": ws_url}
                ]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    http_srv = _start_test_http_server(_MockCDPDiscovery)
    try:
        cdp_http = f"http://127.0.0.1:{http_srv.server_port}"
        log_path = str(tmp_path / "ephemeral_targets.log")
        urls = [f"https://fast.local/{i}" for i in range(4)] + ["https://slow.local/hung"]

        # 1. Chrome CDP Target.createTarget mode: 4 fast finish <1s, 1 straggler caps at 0.6s, 0 leaks
        events = []
        t0 = time.monotonic()

        def _on_prog(msg, **kw):
            events.append((time.monotonic() - t0, msg, kw))

        rows = await asyncio.to_thread(
            hh.run_parallel_tabs,
            urls,
            "({seen_url: location.href})",
            5,
            0.6,
            cdp_url=cdp_http,
            ephemeral_log_path=log_path,
            progress_cb=_on_prog,
        )
        total_elapsed = time.monotonic() - t0
        assert len(rows) == 5
        assert all(rows[i]["ok"] and rows[i]["data"]["seen_url"] == urls[i] for i in range(4))
        assert rows[4]["ok"] is False and "timed out" in rows[4]["error"]
        assert total_elapsed < 1.3
        # First 4 progress events arrived well under 1.0s without waiting for the straggler
        assert len(events) == 5
        assert events[3][0] < 1.0, f"4th fast tab should emit progress <1s, took {events[3][0]:.3f}s"
        assert active_targets == set(), f"leaked targets: {active_targets}"
        assert hr._parse_unclosed_ephemeral_targets(log_path) == []

        # 2. Electron fallback mode (Target.createTarget returns -32000 Not supported)
        electron_mode = True
        opened_targets.clear()
        closed_targets.clear()
        log_path2 = str(tmp_path / "ephemeral_elec.log")
        rows_elec = await asyncio.to_thread(
            hh.run_parallel_tabs,
            urls[:3],
            "(u) => ({seen_url: u})",
            3,
            1.5,
            cdp_url=cdp_http,
            ephemeral_log_path=log_path2,
        )
        assert len(rows_elec) == 3
        assert all(r["ok"] for r in rows_elec)
        assert any(t.startswith("ELEC_TGT_") for t in opened_targets)
        assert active_targets == set(), f"leaked Electron targets: {active_targets}"
        assert hr._parse_unclosed_ephemeral_targets(log_path2) == []

        # 3. Parent-side reaper cleans unclosed targets after simulated SIGKILL crash
        leaked_tid = "ELEC_TGT_STRAY"
        active_targets.add(leaked_tid)
        crash_log = tmp_path / "crash_targets.log"
        crash_log.write_text(f"OPEN TGT_DONE\nOPEN {leaked_tid}\nCLOSE TGT_DONE\n", encoding="utf-8")
        reaped = await hr.cleanup_ephemeral_targets(str(crash_log), cdp_http)
        assert reaped == [leaked_tid]
        assert active_targets == set()
        assert not crash_log.exists()
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        ws_server.close()
        await ws_server.wait_closed()


def test_d1_compile_tab_js_handles_object_literals_and_arrow_functions():
    obj_expr = "({url: location.href, title: document.title})"
    assert hh._compile_tab_js(obj_expr, "https://example.com") == obj_expr

    arrow_expr = "(u) => ({seen: u})"
    assert hh._compile_tab_js(arrow_expr, "https://example.com") == '((u) => ({seen: u}))("https://example.com")'

    async_fn = "async function(u) { return u; }"
    assert hh._compile_tab_js(async_fn, "https://example.com") == '(async function(u) { return u; })("https://example.com")'


async def test_d2_cleanup_ephemeral_targets_closes_both_cdp_and_electron_tab_id(tmp_path):
    closed_cdp = []
    closed_ui_tabs = []

    async def _ws_handler(ws):
        async for raw in ws:
            req = json.loads(raw)
            cid = req.get("id")
            method = req.get("method")
            params = req.get("params") or {}
            if method == "Target.closeTarget":
                closed_cdp.append(params["targetId"])
                await ws.send(json.dumps({"id": cid, "result": {"success": True}}))
            elif method == "Runtime.evaluate":
                closed_ui_tabs.append(params.get("expression", ""))
                await ws.send(json.dumps({"id": cid, "result": {"result": {"value": True}}}))

    ws_server = await websockets.serve(_ws_handler, "127.0.0.1", 0)
    ws_port = ws_server.sockets[0].getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}/devtools/browser/test"

    class _Disc(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path == "/json/version":
                body = json.dumps({"webSocketDebuggerUrl": ws_url}).encode()
            else:
                body = json.dumps([
                    {"type": "page", "id": "UI_1", "url": "http://localhost:5173/", "webSocketDebuggerUrl": ws_url}
                ]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    http_srv = _start_test_http_server(_Disc)
    try:
        log = tmp_path / "ephemeral.log"
        hh._append_ephemeral_log(str(log), "OPEN", "TGT_STRAY", tab_id="par-1234abcd")
        assert hr._parse_unclosed_ephemeral_entries(str(log)) == [("TGT_STRAY", "par-1234abcd")]
        reaped = await hr.cleanup_ephemeral_targets(str(log), f"http://127.0.0.1:{http_srv.server_port}")
        assert reaped == ["TGT_STRAY"]
        assert closed_cdp == ["TGT_STRAY"]
        assert any("close-tab" in expr and "par-1234abcd" in expr for expr in closed_ui_tabs)
        assert not log.exists()
    finally:
        http_srv.shutdown()
        http_srv.server_close()
        ws_server.close()
        await ws_server.wait_closed()


def test_d2_wait_for_js_contract_and_fast_type_modes():
    eval_exprs = []
    cdp_calls = []

    def fake_cdp(method, **params):
        cdp_calls.append((method, params))
        if method == "Runtime.evaluate":
            expr = params.get("expression", "")
            eval_exprs.append(expr)
            if "document.querySelector('#ready')" in json.dumps("#ready") or "sel = \"#ready\"" in expr:
                return {"result": {"value": {"ok": True, "reason": "selector", "immediate": True}}}
            if "el.isContentEditable" in expr:
                return {"result": {"value": {"found": True, "tag": "INPUT", "contentEditable": False}}}
        return {}

    res = hh.wait_for(selector="#ready", dom_quiet_ms=250, cdp_fn=fake_cdp)
    assert res["ok"] is True and res["immediate"] is True and res["reason"] == "selector"
    assert "attributes: false" in eval_exprs[0]
    assert "obs.disconnect()" in eval_exprs[0]
    # Fast-path check appears strictly BEFORE MutationObserver construction
    assert eval_exprs[0].index("check())") < eval_exprs[0].index("new MutationObserver")

    # Instant mode: single Input.insertText, React-safe prototype setter clear, zero sleeps
    cdp_calls.clear()
    ft_inst = hh.fast_type("#email", "a@b.com", clear_first=True, mode="instant", cdp_fn=fake_cdp)
    assert ft_inst["ok"] is True and ft_inst["mode"] == "instant" and ft_inst["chars"] == 7
    assert "HTMLInputElement.prototype" in cdp_calls[0][1]["expression"]
    assert cdp_calls[1] == ("Input.insertText", {"text": "a@b.com"})

    # Keys mode: rapid keyDown/char/keyUp including newline -> Enter
    cdp_calls.clear()
    ft_keys = hh.fast_type("#msg", "ab\n", clear_first=False, mode="keys", cdp_fn=fake_cdp)
    assert ft_keys["ok"] is True and ft_keys["mode"] == "keys" and ft_keys["chars"] == 3
    key_events = [c for c in cdp_calls if c[0] == "Input.dispatchKeyEvent"]
    assert len(key_events) == 9  # 3 chars * (keyDown, char, keyUp)
    assert key_events[-1][1]["key"] == "Enter"


async def test_d2_wait_for_network_quiet_ignores_noisy_ws_and_assets_and_closes_sidecar():
    ws_closed = asyncio.Event()
    net_disabled = {"flag": False}

    async def _target_ws_handler(ws):
        async def _emit_events():
            # Noise types (WebSocket, Image, Font, EventSource, Ping) tick every 20ms nonstop
            # while one Fetch runs from t=20ms to t=140ms.
            await asyncio.sleep(0.02)
            await ws.send(json.dumps({
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "fetch_1", "type": "Fetch"},
            }))
            for k in range(25):
                try:
                    await ws.send(json.dumps({
                        "method": "Network.requestWillBeSent",
                        "params": {"requestId": f"ws_{k}", "type": ("WebSocket" if k % 2 == 0 else "Image")},
                    }))
                    if k == 6:  # ~140ms
                        await ws.send(json.dumps({
                            "method": "Network.loadingFinished",
                            "params": {"requestId": "fetch_1"},
                        }))
                    await asyncio.sleep(0.02)
                except Exception:
                    break

        emitter = None
        try:
            async for raw in ws:
                req = json.loads(raw)
                cid = req.get("id")
                method = req.get("method")
                if method == "Network.enable":
                    await ws.send(json.dumps({"id": cid, "result": {}}))
                    emitter = asyncio.create_task(_emit_events())
                elif method == "Network.disable":
                    net_disabled["flag"] = True
        finally:
            if emitter is not None:
                emitter.cancel()
            ws_closed.set()

    ws_server = await websockets.serve(_target_ws_handler, "127.0.0.1", 0)
    ws_port = ws_server.sockets[0].getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}/devtools/page/TGT_D2"

    try:
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            hh.wait_for_network_quiet,
            100,
            2.0,
            ws_url=ws_url,
            cdp_fn=lambda *a, **k: {"result": {"value": {"ok": True}}},
        )
        elapsed = time.monotonic() - t0
        assert res["ok"] is True
        assert "net_quiet" in res["reason"]
        # fetch_1 ended at ~140ms + 100ms quiet -> finishes ~240ms despite endless WebSocket/Image events!
        assert 0.20 <= elapsed < 0.85, f"expected ~240ms settle, got {elapsed:.3f}s"
        await asyncio.wait_for(ws_closed.wait(), timeout=1.0)
        assert net_disabled["flag"] is True
    finally:
        ws_server.close()
        await ws_server.wait_closed()


async def test_d3_sniff_json_loading_finished_base64_ring_buffer_and_exit_drain():
    import base64

    get_body_calls = []
    ws_closed = asyncio.Event()
    net_disabled = {"flag": False}

    bodies = {
        "r_plain": {"body": json.dumps({"page": 1, "items": ["a"]}), "base64Encoded": False},
        "r_b64": {"body": base64.b64encode(json.dumps({"page": 2, "utf": "✓"}).encode("utf-8")).decode("ascii"), "base64Encoded": True},
        "r_text": {"body": "plain-not-json", "base64Encoded": False},
        "r_big": {"body": "Z" * 1000, "base64Encoded": False},
        "r_late": {"body": json.dumps({"page": 99, "late": True}), "base64Encoded": False},
    }

    async def _target_ws_handler(ws):
        async def _send_events():
            # 1. Static asset (Image) & non-matching XHR URL -> must be ignored
            await ws.send(json.dumps({"method": "Network.responseReceived", "params": {"requestId": "img1", "type": "Image", "response": {"url": "https://spa.local/api/logo.png", "status": 200}}}))
            await ws.send(json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "img1"}}))
            await ws.send(json.dumps({"method": "Network.responseReceived", "params": {"requestId": "other1", "type": "XHR", "response": {"url": "https://spa.local/telemetry", "status": 200}}}))
            await ws.send(json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "other1"}}))
            # 2. Matching request that fails -> loadingFailed must NOT trigger getResponseBody
            await ws.send(json.dumps({"method": "Network.responseReceived", "params": {"requestId": "r_fail", "type": "Fetch", "response": {"url": "https://spa.local/api/fail", "status": 500}}}))
            await ws.send(json.dumps({"method": "Network.loadingFailed", "params": {"requestId": "r_fail"}}))
            # 3. Matching responses delivered out-of-order: responseReceived before loadingFinished
            for rid, ep in [("r_plain", "items?p=1"), ("r_b64", "items?p=2"), ("r_text", "items?p=txt"), ("r_big", "items?p=big")]:
                await ws.send(json.dumps({
                    "method": "Network.responseReceived",
                    "params": {"requestId": rid, "type": "Fetch", "response": {"url": f"https://spa.local/api/{ep}", "status": 200, "mimeType": "application/json"}},
                }))
            for rid in ("r_plain", "r_b64", "r_text", "r_big"):
                await ws.send(json.dumps({"method": "Network.loadingFinished", "params": {"requestId": rid}}))
            # 4. Pending response that finishes ~40ms after block enters __exit__ drain
            await ws.send(json.dumps({
                "method": "Network.responseReceived",
                "params": {"requestId": "r_late", "type": "XHR", "response": {"url": "https://spa.local/api/late", "status": 200}},
            }))
            await asyncio.sleep(0.05)
            try:
                await ws.send(json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "r_late"}}))
            except Exception:
                pass

        emitter = None
        try:
            async for raw in ws:
                req = json.loads(raw)
                cid = req.get("id")
                method = req.get("method")
                params = req.get("params") or {}
                if method == "Network.enable":
                    await ws.send(json.dumps({"id": cid, "result": {}}))
                    emitter = asyncio.create_task(_send_events())
                elif method == "Network.getResponseBody":
                    rid = params["requestId"]
                    get_body_calls.append(rid)
                    await ws.send(json.dumps({"id": cid, "result": bodies.get(rid, {"body": "", "base64Encoded": False})}))
                elif method == "Network.disable":
                    net_disabled["flag"] = True
        finally:
            if emitter is not None:
                emitter.cancel()
            ws_closed.set()

    ws_server = await websockets.serve(_target_ws_handler, "127.0.0.1", 0)
    ws_url = f"ws://127.0.0.1:{ws_server.sockets[0].getsockname()[1]}/devtools/page/TGT_D3"
    try:
        def _run_with():
            with hh.sniff_json(r"/api/", max_items=3, max_body_bytes=300, ws_url=ws_url, exit_drain_s=0.25) as cap:
                time.sleep(0.03)
            return list(cap)

        items = await asyncio.to_thread(_run_with)
        assert "r_fail" not in get_body_calls
        assert "img1" not in get_body_calls
        assert "other1" not in get_body_calls
        # max_items=3 ring evicted r_plain & r_b64 or kept latest 3 (r_text, r_big, r_late)
        assert len(items) == 3
        urls = [it["url"] for it in items]
        assert urls == [
            "https://spa.local/api/items?p=txt",
            "https://spa.local/api/items?p=big",
            "https://spa.local/api/late",
        ]
        assert items[0]["json"] is None and items[0]["text"] == "plain-not-json"
        assert items[1]["truncated"] is True and items[1]["json"] is None and len(items[1]["text"]) == 300
        assert items[2]["json"] == {"page": 99, "late": True}
        await asyncio.wait_for(ws_closed.wait(), timeout=1.0)
        assert net_disabled["flag"] is True
    finally:
        ws_server.close()
        await ws_server.wait_closed()


def test_d3_replay_fetch_contract_no_retry_and_headers():
    seen_exprs = []

    def fake_cdp(method, **params):
        assert method == "Runtime.evaluate"
        seen_exprs.append(params["expression"])
        return {
            "result": {
                "value": {
                    "ok": True,
                    "status": 200,
                    "url": "https://spa.local/api/items",
                    "headers": {"content-type": "application/json"},
                    "json": {"items": [1, 2]},
                    "text": '{"items":[1,2]}',
                    "elapsed_ms": 12.4,
                    "error": None,
                }
            }
        }

    res = hh.replay_fetch(
        "https://spa.local/api/items",
        method="post",
        headers={"X-Custom": "raw-secret-header"},
        body={"cursor": 2},
        cdp_fn=fake_cdp,
    )
    assert res["ok"] is True and res["json"] == {"items": [1, 2]}
    expr = seen_exprs[0]
    assert "credentials: 'include'" in expr
    assert '"X-Custom": "raw-secret-header"' in expr
    assert '"Content-Type": "application/json"' in expr
    assert '"{\\"cursor\\": 2}"' in expr

    # Verify replay_fetch NEVER retries on IPC failure
    fail_calls = []

    def fail_cdp(method, **params):
        fail_calls.append(method)
        raise BrokenPipeError("no duplicate replay")

    with pytest.raises(BrokenPipeError):
        hh.replay_fetch("https://spa.local/api/items", method="POST", body={"a": 1}, cdp_fn=fail_cdp)
    assert len(fail_calls) == 1


async def test_d4_warm_worker_latency_vs_cold_and_tab_state_isolation(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    env = {"COMEX_WARM_SKIP_DAEMON_INIT": "1"}

    cold_bh = tmp_path / "cold-bh"
    cold_bh.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -c "import sys; lines = sys.stdin.read().splitlines(); exec(chr(10).join(lines[1:]))"\n',
        encoding="utf-8",
    )
    cold_bh.chmod(0o755)

    # Measure cold baseline (2 calls)
    cold_times = []
    for _ in range(2):
        t0 = time.monotonic()
        r_cold = await hr.execute_harness(
            bh_bin=str(cold_bh),
            target_id="TAB_A",
            code="print('cold_ok')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=False,
        )
        cold_times.append(time.monotonic() - t0)
        assert r_cold.ok and r_cold.output == "cold_ok"

    # Turn 1 spawns warm worker; Turns 2-4 reuse it with per-turn globals isolation & _tab_state
    try:
        r1 = await hr.execute_harness(
            bh_bin=str(cold_bh),
            target_id="TAB_A",
            code="_tab_state['items'] = [1, 2]\nephemeral_var = 'secret'\nprint('turn1')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r1.ok and r1.output == "turn1"

        warm_times = []
        t0 = time.monotonic()
        r2 = await hr.execute_harness(
            bh_bin=str(cold_bh),
            target_id="TAB_A",
            code=(
                "assert 'ephemeral_var' not in globals()\n"
                "_tab_state['items'].append(3)\n"
                "import os; print(os.environ['HARNESS_TARGET_ID'], _tab_state['items'])"
            ),
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        warm_times.append(time.monotonic() - t0)
        assert r2.ok and r2.output == "TAB_A [1, 2, 3]"

        # Switch to TAB_B on the same slot: fresh _tab_state + updated HARNESS_TARGET_ID
        t0 = time.monotonic()
        r3 = await hr.execute_harness(
            bh_bin=str(cold_bh),
            target_id="TAB_B",
            code=(
                "import os\n"
                "assert _tab_state == {}\n"
                "_tab_state['tag'] = 'b_only'\n"
                "print(os.environ['HARNESS_TARGET_ID'], _tab_state['tag'])"
            ),
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        warm_times.append(time.monotonic() - t0)
        assert r3.ok and r3.output == "TAB_B b_only"

        # Switch back to TAB_A: _tab_state retained
        t0 = time.monotonic()
        r4 = await hr.execute_harness(
            bh_bin=str(cold_bh),
            target_id="TAB_A",
            code="print(_tab_state['items'])",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        warm_times.append(time.monotonic() - t0)
        assert r4.ok and r4.output == "[1, 2, 3]"

        avg_cold = sum(cold_times) / len(cold_times)
        avg_warm = sum(warm_times) / len(warm_times)
        assert avg_warm < 0.15, f"warm turns should be <150ms, got {avg_warm*1000:.1f}ms"
        assert avg_warm < avg_cold, f"warm ({avg_warm:.3f}s) should beat cold ({avg_cold:.3f}s)"
    finally:
        await hr._discard_warm_worker(str(slot_dir), kill_daemon=False)


async def test_d4_warm_worker_dual_pipe_no_trailing_nl_and_system_exit(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    env = {"COMEX_WARM_SKIP_DAEMON_INIT": "1"}
    dummy_bh = str(tmp_path / "dummy-bh")
    Path(dummy_bh).write_text("#!/bin/sh\n", encoding="utf-8")

    try:
        # Turn 1: no-trailing-newline stdout & stderr + sys.exit(0)
        r1 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_1",
            code="import sys; print('alpha', end=''); sys.stderr.write('err_alpha'); sys.exit(0)",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r1.ok is True
        assert "alpha" in r1.output and "err_alpha" in r1.stderr
        assert "__COMEX_RUN_END__" not in r1.output and "__COMEX_RUN_END__" not in r1.stderr

        # Turn 2: sys.exit(3) maps cleanly to error without killing worker or bleeding Turn 1 output
        r2 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_1",
            code="import sys; print('partial_t2', end=''); sys.exit(3)",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r2.ok is False
        assert "exit code 3" in r2.output
        assert "partial_t2" in r2.output
        assert "alpha" not in r2.output and "err_alpha" not in r2.stderr

        # Turn 3: same warm worker still alive and responsive
        r3 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_1",
            code="print('still_alive')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r3.ok is True and r3.output == "still_alive"
    finally:
        await hr._discard_warm_worker(str(slot_dir), kill_daemon=False)


async def test_d4_warm_worker_watchdog_killpg_and_clean_respawn(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    env = {"COMEX_WARM_SKIP_DAEMON_INIT": "1"}
    dummy_bh = str(tmp_path / "dummy-bh")
    Path(dummy_bh).write_text("#!/bin/sh\n", encoding="utf-8")

    try:
        # Turn 1 hangs without progress -> stopped by inactivity watchdog and worker evicted
        r1 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_HANG",
            code="import time; _tab_state['x'] = 1; time.sleep(10)",
            env=env,
            slots=slots,
            timeout_s=10,
            deadline_mono=time.monotonic() + 3.0,
            inactivity_timeout_s=0.45,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r1.ok is False and "no meaningful progress" in r1.output
        assert str(slot_dir) not in hr._WARM_WORKERS

        # Turn 2 transparently respawns a fresh warm worker (no stale _tab_state)
        r2 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_HANG",
            code="assert _tab_state == {}; print('respawned_ok')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r2.ok is True and r2.output == "respawned_ok"
    finally:
        await hr._discard_warm_worker(str(slot_dir), kill_daemon=False)


def test_d4_gdocs_read_text_export_and_dom_fallback():
    seen_exprs = []

    def fake_cdp(method, **params):
        expr = params["expression"]
        seen_exprs.append(expr)
        if "export?format=txt" in expr:
            return {
                "result": {
                    "value": {
                        "ok": True,
                        "status": 200,
                        "url": "https://docs.google.com/document/d/1AbC_123/export?format=txt",
                        "headers": {},
                        "json": None,
                        "text": "\ufeffHello Google Doc\nLine 2",
                        "elapsed_ms": 14.0,
                        "error": None,
                    }
                }
            }
        return {"result": {"value": "Fallback DOM Doc Text"}}

    text = hh.gdocs_read_text(
        page_info_fn=lambda: {"url": "https://docs.google.com/document/d/1AbC_123/edit#gid=0"},
        cdp_fn=fake_cdp,
    )
    assert text == "Hello Google Doc\nLine 2"

    # Non-Docs URL falls back to DOM extraction cleanly
    fb = hh.gdocs_read_text(
        page_info_fn=lambda: {"url": "https://example.com/note"},
        cdp_fn=fake_cdp,
    )
    assert fb == "Fallback DOM Doc Text"
    assert ".kix-lineview-text-block" in seen_exprs[-1]


def test_d4_compact_tool_docstring_prompt_budget():
    from unittest.mock import MagicMock
    import agent_service as A

    tools = {
        t.name: t
        for t in A._build_browser_tools(
            _svc=MagicMock(),
            _svc_ctx=MagicMock(),
            tab_id="active_tab",
            step_ref={"value": 0},
        )
    }
    desc = tools["run_browser_harness"].description
    lines = [ln for ln in desc.strip().splitlines() if ln.strip()]
    assert len(lines) <= 12, f"tool description should be <=12 lines, got {len(lines)}"
    for kw in (
        "fast_fetch",
        "run_parallel_tabs",
        "wait_for",
        "fast_type",
        "sniff_json",
        "replay_fetch",
        "gdocs_read_text",
        "_tab_state",
    ):
        assert kw in desc, f"missing helper {kw} in compact tool prompt"


async def test_d4_warm_worker_pre_exec_transport_reconnect_recovery(tmp_path, monkeypatch):
    """Dropped daemon WebSocket inside _rebind_target() recycles slot+daemon and transparently retries once."""
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    fake_pkg_root = tmp_path / "fake_pkgs"
    bh_pkg = fake_pkg_root / "browser_harness"
    bh_pkg.mkdir(parents=True)
    state_dir = tmp_path / "bh_state"
    state_dir.mkdir()
    mode_file = state_dir / "mode.txt"
    gen_file = state_dir / "gen.txt"
    exec_count_file = state_dir / "exec_count.txt"
    mode_file.write_text("ok", encoding="utf-8")
    gen_file.write_text("0", encoding="utf-8")
    exec_count_file.write_text("0", encoding="utf-8")

    (bh_pkg / "__init__.py").write_text("", encoding="utf-8")
    (bh_pkg / "admin.py").write_text(
        f"""
import pathlib
_STATE = pathlib.Path({str(state_dir)!r})
def daemon_alive():
    return True
def require_existing_daemon():
    return None
def ensure_daemon():
    g = int((_STATE / "gen.txt").read_text()) + 1
    (_STATE / "gen.txt").write_text(str(g))
""",
        encoding="utf-8",
    )
    (bh_pkg / "helpers.py").write_text(
        f"""
import pathlib
_STATE = pathlib.Path({str(state_dir)!r})
def _send(payload):
    return {{"ok": True, "payload": payload}}
def cdp(method, **kwargs):
    mode = (_STATE / "mode.txt").read_text().strip()
    if mode == "dropped":
        raise RuntimeError("no close frame received or sent")
    if mode == "non_transport":
        raise RuntimeError("No target with given id found")
    return {{"sessionId": "SESS_OK"}}
""",
        encoding="utf-8",
    )

    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    dummy_bh = str(tmp_path / "dummy-bh")
    Path(dummy_bh).write_text("#!/bin/sh\n", encoding="utf-8")
    env = {
        "PYTHONPATH": str(fake_pkg_root),
        "COMEX_WARM_SKIP_DAEMON_INIT": "0",
    }

    kill_calls: list[str] = []
    orig_kill = hr.kill_harness_daemon

    def _spy_kill(slot_arg: str) -> None:
        kill_calls.append(slot_arg)
        # Simulates stale daemon teardown so the respawned daemon reconnects cleanly.
        if mode_file.read_text().strip() == "dropped":
            mode_file.write_text("ok", encoding="utf-8")
        orig_kill(slot_arg)

    monkeypatch.setattr(hr, "kill_harness_daemon", _spy_kill)

    ephemeral_seen: list[str] = []
    orig_cleanup = hr.cleanup_ephemeral_targets

    async def _spy_cleanup(log_path: str, cdp_url: str):
        res = await orig_cleanup(log_path, cdp_url)
        ephemeral_seen.append(str(res))
        return res

    monkeypatch.setattr(hr, "cleanup_ephemeral_targets", _spy_cleanup)

    try:
        # Turn 1 establishes warm slot (gen=1)
        r1 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_A",
            code="print('turn1_ok')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r1.ok is True and r1.output == "turn1_ok"
        pid_before = hr._WARM_WORKERS[str(slot_dir)].proc.pid
        assert int(gen_file.read_text()) == 1

        # Simulate daemon WebSocket drop between Turn 1 and Turn 2
        mode_file.write_text("dropped", encoding="utf-8")
        turn2_code = (
            f"import pathlib; p = pathlib.Path({str(exec_count_file)!r}); "
            "p.write_text(str(int(p.read_text()) + 1)); "
            "print('recovered_ok')"
        )
        r2 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_A",
            code=turn2_code,
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r2.ok is True
        assert r2.output == "recovered_ok"
        assert r2.stderr == ""
        assert "Pre-exec" not in r2.output
        assert len(kill_calls) == 1 and kill_calls[0] == str(slot_dir)
        assert int(gen_file.read_text()) == 2
        assert int(exec_count_file.read_text()) == 1  # Zero user code ran on dropped attempt
        assert hr._WARM_WORKERS[str(slot_dir)].proc.pid != pid_before
        assert ephemeral_seen[-1] == "[]"

        # Non-transport target error must NOT trigger daemon kill or retry
        mode_file.write_text("non_transport", encoding="utf-8")
        r3 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_MISSING",
            code="print('should_not_run')",
            env=env,
            slots=slots,
            helpers_preamble="",
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r3.ok is False
        assert "No target with given id found" in r3.output
        assert len(kill_calls) == 1
    finally:
        await hr._discard_warm_worker(str(slot_dir), kill_daemon=False)


def test_f1_fast_fetch_ipv4_transport_and_markdown_accept(monkeypatch):
    import httpx

    captured_kwargs = []
    orig_transport_cls = httpx.AsyncHTTPTransport
    orig_client_cls = httpx.AsyncClient

    class _SpyClient(orig_client_cls):
        def __init__(self, *args, **kwargs):
            captured_kwargs.append({
                "timeout": kwargs.get("timeout"),
                "transport": kwargs.get("transport"),
                "headers": kwargs.get("headers"),
            })
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _SpyClient)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = (self.headers.get("Accept") or "").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _start_test_http_server(_Handler)
    try:
        url = f"http://127.0.0.1:{srv.server_port}/doc"
        rows = hh.fast_fetch(url, timeout_s=8.0)
        assert rows[0]["ok"] is True
        assert rows[0]["text"] == "text/markdown, text/html;q=0.9, */*;q=0.8"

        ck = captured_kwargs[0]
        assert isinstance(ck["transport"], orig_transport_cls)
        assert getattr(ck["transport"]._pool, "_local_address", None) == "0.0.0.0"
        assert ck["timeout"].connect == pytest.approx(3.0)
        assert ck["timeout"].read == pytest.approx(8.0)
        assert ck["timeout"].write == pytest.approx(3.0)
        assert ck["timeout"].pool == pytest.approx(3.0)

        # Opt-out of IPv4-only transport works when requested
        rows2 = hh.fast_fetch(url, timeout_s=2.0, ipv4_only=False)
        assert rows2[0]["ok"] is True
        assert captured_kwargs[1]["transport"] is None
        assert captured_kwargs[1]["timeout"].connect == pytest.approx(2.0)
    finally:
        srv.shutdown()
        srv.server_close()


def test_f1_fast_fetch_outer_wall_clock_cap_on_slow_server():
    class _SlowBodyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            # Sends headers immediately then stalls body chunks > timeout_s
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            try:
                self.wfile.write(b"part1")
                self.wfile.flush()
                time.sleep(1.5)
                self.wfile.write(b"part2")
                self.wfile.flush()
            except OSError:
                pass

    srv = _start_test_http_server(_SlowBodyHandler)
    try:
        url = f"http://127.0.0.1:{srv.server_port}/trickle"
        t0 = time.monotonic()
        rows = hh.fast_fetch(url, timeout_s=0.35)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.9, f"outer wait_for cap failed: took {elapsed:.3f}s"
        assert rows[0]["ok"] is False
        assert "Timeout" in (rows[0]["error"] or "")
    finally:
        srv.shutdown()
        srv.server_close()


def test_f1_fast_fetch_cookies_cdp_injection_and_isolation():
    class _CookieHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            payload = {"path": self.path, "cookie": self.headers.get("Cookie", "")}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _start_test_http_server(_CookieHandler)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        cdp_calls = []

        def fake_cdp(method, **params):
            cdp_calls.append((method, params))
            assert method == "Network.getCookies"
            return {
                "cookies": [
                    {"name": "sid", "value": "abc123", "domain": "127.0.0.1", "path": "/", "secure": False},
                    {"name": "priv", "value": "secret", "domain": "127.0.0.1", "path": "/private", "secure": False},
                    {"name": "https_only", "value": "nope", "domain": "127.0.0.1", "path": "/", "secure": True},
                    {"name": "expired", "value": "old", "domain": "127.0.0.1", "path": "/", "expires": 1.0},
                    {"name": "other", "value": "leak", "domain": "other.example", "path": "/"},
                ]
            }

        # Default cookies=False makes 0 CDP calls and sends no Cookie header
        r_off = hh.fast_fetch([f"{base}/public"], timeout_s=2.0, cdp_fn=fake_cdp)
        assert r_off[0]["ok"] is True and r_off[0]["json"]["cookie"] == ""
        assert cdp_calls == []

        # Opt-in cookies=True pulls CDP cookies and applies host/path/secure/expiry matching
        r_on = hh.fast_fetch(
            [f"{base}/public", f"{base}/private/data"],
            timeout_s=2.0,
            cookies=True,
            cdp_fn=fake_cdp,
        )
        assert len(cdp_calls) == 1
        assert r_on[0]["json"]["cookie"] == "sid=abc123"
        assert r_on[1]["json"]["cookie"] == "sid=abc123; priv=secret"
    finally:
        srv.shutdown()
        srv.server_close()


async def test_f1_warm_worker_fast_fetch_cookies_auto_injects_cdp(tmp_path):
    """Warm worker exposes HARNESS_HELPERS fast_fetch wrapper with auto cdp_fn/target_id on cookies=True."""
    class _CookieEcho(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = json.dumps({"cookie": self.headers.get("Cookie", "")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _start_test_http_server(_CookieEcho)
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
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
        "_CUR_TARGET = None\n"
        "def _send(payload, response_timeout=5.0):\n"
        "    global _CUR_TARGET\n"
        "    if isinstance(payload, dict) and 'target_id' in payload:\n"
        "        _CUR_TARGET = payload['target_id']\n"
        "    return {'ok': True}\n"
        "def cdp(method, **kwargs):\n"
        "    if method == 'Target.attachToTarget':\n"
        "        return {'sessionId': 'S_' + str(kwargs.get('targetId'))}\n"
        "    if method == 'Network.getCookies':\n"
        "        return {'cookies': [{'name': 'tab', 'value': str(_CUR_TARGET), 'domain': '127.0.0.1', 'path': '/'}]}\n"
        "    return {}\n",
        encoding="utf-8",
    )

    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    dummy_bh = str(tmp_path / "dummy-bh")
    Path(dummy_bh).write_text("#!/bin/sh\n", encoding="utf-8")
    env = {"PYTHONPATH": str(fake_pkg_root), "COMEX_WARM_SKIP_DAEMON_INIT": "0"}
    url = f"http://127.0.0.1:{srv.server_port}/check"

    try:
        r1 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_ONE",
            code=f"res = fast_fetch({url!r}, timeout_s=2.0, cookies=True); print(res[0]['json']['cookie'])",
            env=env,
            slots=slots,
            helpers_preamble=hr.HARNESS_HELPERS,
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r1.ok is True and r1.output.strip() == "tab=TAB_ONE"

        # Switching targets on the same warm slot updates bound cdp session cleanly
        r2 = await hr.execute_harness(
            bh_bin=dummy_bh,
            target_id="TAB_TWO",
            code=f"res = fast_fetch({url!r}, timeout_s=2.0, cookies=True); print(res[0]['json']['cookie'])",
            env=env,
            slots=slots,
            helpers_preamble=hr.HARNESS_HELPERS,
            scratch_dir=str(runs_dir),
            warm=True,
            warm_python_bin=sys.executable,
        )
        assert r2.ok is True and r2.output.strip() == "tab=TAB_TWO"
    finally:
        srv.shutdown()
        srv.server_close()
        await hr._discard_warm_worker(str(slot_dir), kill_daemon=False)
