"""Phase D speed-first helpers for ``run_browser_harness`` scripts.

Designed for minimum wall-clock latency (D1: ``fast_fetch`` & ``run_parallel_tabs``),
with zero artificial sleeps, origin blocks, or header redaction.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlparse

import httpx
import websockets

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
DEFAULT_FAST_FETCH_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/markdown, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _emit_harness_progress(msg: str, progress_cb: Optional[Callable[..., Any]] = None, **extra: Any) -> None:
    """Emit a watchdog-resetting milestone line when inside a harness run."""
    if progress_cb is not None:
        try:
            progress_cb(msg, **extra)
            return
        except Exception:
            pass
    payload = {"kind": "milestone", "msg": str(msg), "watchdog_reset": True, "op": "progress"}
    payload.update(extra)
    sys.stdout.write("__COMEX_PROGRESS__:" + json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _run_coro_sync(coro_fn: Callable[[], Any]) -> Any:
    """Run an async coroutine cleanly whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())

    holder: dict[str, Any] = {}

    def _runner() -> None:
        try:
            holder["result"] = asyncio.run(coro_fn())
        except BaseException as exc:
            holder["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in holder:
        raise holder["error"]
    return holder.get("result")


def _append_ephemeral_log(
    log_path: Optional[str],
    op: str,
    target_id: str,
    tab_id: Optional[str] = None,
) -> None:
    """Append an atomic newline-delimited target record and flush immediately."""
    if not log_path or not target_id:
        return
    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        suffix = f" {tab_id}" if tab_id else ""
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"{op} {target_id}{suffix}\n")
            fh.flush()
    except OSError:
        pass


def _pull_cdp_cookies(
    urls: Sequence[str],
    *,
    cdp_fn: Optional[Callable[..., Any]] = None,
    cdp_url: Optional[str] = None,
    target_id: Optional[str] = None,
    ws_url: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Best-effort cookie retrieval for matching URLs via CDP Network.getCookies."""
    if not urls:
        return []
    try:
        if cdp_fn is not None:
            try:
                res = cdp_fn("Network.getCookies", _response_timeout=2.5, urls=list(urls))
            except TypeError:
                res = cdp_fn("Network.getCookies", urls=list(urls))
            cookies = (res or {}).get("cookies") if isinstance(res, dict) else []
            return list(cookies) if isinstance(cookies, list) else []

        with _SidecarTargetCDP(
            target_id=target_id,
            cdp_url=cdp_url,
            ws_url=ws_url,
            enable_network=False,
        ) as sidecar:
            try:
                res = sidecar.call("Network.getCookies", {"urls": list(urls)}, timeout=2.5)
            except Exception:
                res = sidecar.call("Storage.getCookies", {}, timeout=2.5)
            cookies = (res or {}).get("cookies") if isinstance(res, dict) else []
            return list(cookies) if isinstance(cookies, list) else []
    except Exception:
        return []


def _build_cookie_header_for_url(url: str, cookies: Sequence[dict[str, Any]]) -> str:
    """Build a per-origin RFC-style Cookie header from CDP cookie records."""
    if not cookies:
        return ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    req_path = parsed.path or "/"
    is_https = parsed.scheme.lower() == "https"
    now = time.time()
    pairs: list[str] = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        if not name:
            continue
        dom = str(c.get("domain") or "").lstrip(".").lower()
        if dom and host != dom and not host.endswith("." + dom):
            continue
        cpath = str(c.get("path") or "/")
        if cpath and not req_path.startswith(cpath):
            continue
        if c.get("secure") and not is_https:
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0 and exp < now:
            continue
        pairs.append(f"{name}={c.get('value', '')}")
    return "; ".join(pairs)


def fast_fetch(
    urls: Sequence[str] | str,
    timeout_s: float = 8.0,
    headers: Optional[dict[str, str]] = None,
    cookies: bool = False,
    *,
    ipv4_only: bool = True,
    cdp_fn: Optional[Callable[..., Any]] = None,
    cdp_url: Optional[str] = None,
    target_id: Optional[str] = None,
    ws_url: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    progress_cb: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """Concurrent plain-HTTP fetch in Python with IPv4-first transport and hard per-URL wall-clock cap."""
    url_list = [urls] if isinstance(urls, str) else [str(u) for u in urls]
    if not url_list:
        return []
    req_headers = dict(DEFAULT_FAST_FETCH_HEADERS)
    if headers:
        req_headers.update(headers)
    caller_has_cookie = any(k.lower() == "cookie" for k in req_headers)
    cdp_cookies = (
        _pull_cdp_cookies(
            url_list,
            cdp_fn=cdp_fn,
            cdp_url=cdp_url,
            target_id=target_id,
            ws_url=ws_url,
        )
        if cookies and not caller_has_cookie
        else []
    )
    t_eff = max(0.05, float(timeout_s))

    async def _fetch_all() -> list[dict[str, Any]]:
        results: list[Optional[dict[str, Any]]] = [None] * len(url_list)
        done_count = 0
        lock = asyncio.Lock()
        timeout = httpx.Timeout(
            connect=min(3.0, t_eff),
            read=t_eff,
            write=3.0,
            pool=3.0,
        )
        eff_transport = transport
        if eff_transport is None and ipv4_only:
            eff_transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        client_kwargs: dict[str, Any] = {
            "headers": req_headers,
            "timeout": timeout,
            "follow_redirects": True,
        }
        if eff_transport is not None:
            client_kwargs["transport"] = eff_transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            async def _one(idx: int, u: str) -> None:
                nonlocal done_count
                t0 = time.monotonic()
                try:
                    per_headers = None
                    if cdp_cookies and not caller_has_cookie:
                        cookie_hdr = _build_cookie_header_for_url(u, cdp_cookies)
                        if cookie_hdr:
                            per_headers = {"Cookie": cookie_hdr}
                    resp = await asyncio.wait_for(
                        client.get(u, headers=per_headers) if per_headers else client.get(u),
                        timeout=t_eff,
                    )
                    text = resp.text
                    parsed_json = None
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "json" in ctype or text.lstrip().startswith(("{", "[")):
                        try:
                            parsed_json = resp.json()
                        except Exception:
                            parsed_json = None
                    results[idx] = {
                        "url": u,
                        "final_url": str(resp.url),
                        "ok": resp.is_success,
                        "status": resp.status_code,
                        "text": text,
                        "json": parsed_json,
                        "headers": dict(resp.headers),
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "error": None if resp.is_success else f"HTTP {resp.status_code}",
                    }
                except Exception as exc:
                    results[idx] = {
                        "url": u,
                        "final_url": u,
                        "ok": False,
                        "status": None,
                        "text": "",
                        "json": None,
                        "headers": {},
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                async with lock:
                    done_count += 1
                    _emit_harness_progress(
                        f"fast_fetch: {done_count}/{len(url_list)} done",
                        progress_cb=progress_cb,
                        completed=done_count,
                        total=len(url_list),
                    )

            await asyncio.gather(*(_one(i, u) for i, u in enumerate(url_list)))
        return [r for r in results if r is not None]

    return _run_coro_sync(_fetch_all)


class _MultiplexedCDP:
    """Single WebSocket CDP client multiplexing multiple Target sessions concurrently."""

    def __init__(self, ws_url: str) -> None:
        self._ws_url = ws_url
        self._ws = None
        self._reader_task: Optional[asyncio.Task] = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._send_lock = asyncio.Lock()

    async def __aenter__(self) -> "_MultiplexedCDP":
        self._ws = await websockets.connect(self._ws_url, max_size=32 * 1024 * 1024, open_timeout=3.0)
        self._reader_task = asyncio.create_task(self._read_loop())
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                msg_id = msg.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        if "error" in msg:
                            err = msg["error"]
                            fut.set_exception(RuntimeError(f"CDP {err.get('code')}: {err.get('message')}"))
                        else:
                            fut.set_result(msg.get("result", {}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            self._pending.clear()

    async def call(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        assert self._ws is not None
        self._next_id += 1
        cid = self._next_id
        req: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            req["sessionId"] = session_id
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[cid] = fut
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(req))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(cid, None)


class _ParallelTabHandle:
    """Per-tab async/sync CDP handle passed when ``fn_or_js`` is a Python callable."""

    def __init__(self, url: str, target_id: str, session_id: str, client: _MultiplexedCDP) -> None:
        self.url = url
        self.target_id = target_id
        self.session_id = session_id
        self._client = client

    async def cdp(self, method: str, timeout: float = 10.0, **params: Any) -> dict[str, Any]:
        return await self._client.call(method, params, session_id=self.session_id, timeout=timeout)

    async def js(self, expr: str, timeout: float = 10.0) -> Any:
        res = await self.cdp(
            "Runtime.evaluate",
            timeout=timeout,
            expression=expr,
            awaitPromise=True,
            returnByValue=True,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            desc = (details.get("exception") or {}).get("description") or details.get("text") or "JS error"
            raise RuntimeError(desc)
        return (res.get("result") or {}).get("value")

    async def page_info(self) -> dict[str, Any]:
        val = await self.js("({url: location.href, title: document.title})")
        return val if isinstance(val, dict) else {"url": self.url, "title": ""}


def _discover_cdp_endpoints(cdp_base_url: str) -> tuple[str, Optional[str]]:
    base = cdp_base_url.rstrip("/")
    with urllib.request.urlopen(f"{base}/json/version", timeout=2.0) as resp:
        ver = json.loads(resp.read().decode("utf-8", errors="replace"))
    browser_ws = ver["webSocketDebuggerUrl"]

    ui_ws = None
    with urllib.request.urlopen(f"{base}/json/list", timeout=2.0) as resp:
        targets = json.loads(resp.read().decode("utf-8", errors="replace"))
    for tgt in targets:
        if tgt.get("type") != "page":
            continue
        u = str(tgt.get("url") or "")
        parsed = urlparse(u)
        if (
            (parsed.scheme in ("http", "https") and parsed.netloc in ("localhost:5173", "127.0.0.1:5173") and parsed.path in ("", "/", "/index.html"))
            or (parsed.scheme == "file" and os.path.normpath(parsed.path).endswith(os.path.join("dist", "index.html")))
        ):
            ui_ws = tgt.get("webSocketDebuggerUrl")
            break
    return browser_ws, ui_ws


_ARROW_FN_RE = re.compile(r"^(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")


def _compile_tab_js(expr_or_fn: str, url: str) -> str:
    stripped = expr_or_fn.strip()
    if stripped.startswith(("function", "async function")) or _ARROW_FN_RE.match(stripped):
        return f"({stripped})({json.dumps(url)})"
    return expr_or_fn


def run_parallel_tabs(
    urls: Sequence[str] | str,
    fn_or_js: str | Callable[["_ParallelTabHandle"], Any],
    max_concurrency: int = 5,
    timeout_per_tab: float = 12.0,
    *,
    cdp_url: Optional[str] = None,
    ephemeral_log_path: Optional[str] = None,
    progress_cb: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """Open background CDP/Electron tabs concurrently, run ``fn_or_js`` per tab, and clean up immediately."""
    url_list = [urls] if isinstance(urls, str) else [str(u) for u in urls]
    if not url_list:
        return []

    base_url = (cdp_url or os.environ.get("BU_CDP_URL") or "http://127.0.0.1:9222").strip()
    if not base_url.startswith("http"):
        base_url = "http://127.0.0.1:9222"
    log_path = ephemeral_log_path if ephemeral_log_path is not None else os.environ.get("HARNESS_EPHEMERAL_TARGETS_LOG")
    deadline_env = os.environ.get("HARNESS_DEADLINE_EPOCH")
    hard_deadline_epoch = float(deadline_env) if deadline_env else None

    async def _run_all() -> list[dict[str, Any]]:
        browser_ws, ui_ws = await asyncio.to_thread(_discover_cdp_endpoints, base_url)
        sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        results: list[Optional[dict[str, Any]]] = [None] * len(url_list)
        done_count = 0
        progress_lock = asyncio.Lock()
        mode_lock = asyncio.Lock()
        use_electron_ui: Optional[bool] = None

        async with _MultiplexedCDP(browser_ws) as bcdp:
            ui_client_ctx = _MultiplexedCDP(ui_ws) if ui_ws else None
            ui_cdp = await ui_client_ctx.__aenter__() if ui_client_ctx else None
            try:
                async def _open_bg_target() -> tuple[str, Optional[str]]:
                    nonlocal use_electron_ui
                    if use_electron_ui is None:
                        async with mode_lock:
                            if use_electron_ui is None:
                                try:
                                    created = await bcdp.call(
                                        "Target.createTarget",
                                        {"url": "about:blank", "background": True},
                                        timeout=3.0,
                                    )
                                    tid = created["targetId"]
                                    _append_ephemeral_log(log_path, "OPEN", tid)
                                    use_electron_ui = False
                                    return tid, None
                                except Exception as exc:
                                    if ui_cdp is None:
                                        raise RuntimeError(
                                            f"Target.createTarget unsupported and no Electron UI endpoint: {exc}"
                                        ) from exc
                                    use_electron_ui = True

                    if use_electron_ui is False:
                        created = await bcdp.call(
                            "Target.createTarget",
                            {"url": "about:blank", "background": True},
                            timeout=3.0,
                        )
                        tid = created["targetId"]
                        _append_ephemeral_log(log_path, "OPEN", tid)
                        return tid, None

                    assert ui_cdp is not None
                    tab_id = f"par-{uuid.uuid4().hex[:10]}"
                    expr = f"window.nexusNative.tabs.openAgentTab({json.dumps(tab_id)}, 'about:blank', 'parallel', null)"
                    eval_res = await ui_cdp.call(
                        "Runtime.evaluate",
                        {"expression": expr, "awaitPromise": True, "returnByValue": True},
                        timeout=3.0,
                    )
                    tid = (eval_res.get("result") or {}).get("value")
                    if not tid or not isinstance(tid, str):
                        raise RuntimeError(f"Electron openAgentTab did not return targetId for {tab_id}")
                    _append_ephemeral_log(log_path, "OPEN", tid, tab_id=tab_id)
                    return tid, tab_id

                async def _close_bg_target(tid: str, tab_id: Optional[str]) -> None:
                    if tab_id and ui_cdp is not None:
                        try:
                            cmd_expr = f"window.nexusNative.browser.command({json.dumps({'type': 'close-tab', 'tabId': tab_id})})"
                            await ui_cdp.call(
                                "Runtime.evaluate",
                                {"expression": cmd_expr, "awaitPromise": True, "returnByValue": True},
                                timeout=1.5,
                            )
                        except Exception:
                            pass
                    try:
                        await bcdp.call("Target.closeTarget", {"targetId": tid}, timeout=2.0)
                    except Exception:
                        pass
                    _append_ephemeral_log(log_path, "CLOSE", tid)

                async def _process_one(idx: int, target_url: str) -> None:
                    nonlocal done_count
                    async with sem:
                        t0 = time.monotonic()
                        eff_timeout = max(0.1, float(timeout_per_tab))
                        if hard_deadline_epoch is not None:
                            rem = hard_deadline_epoch - time.time()
                            if rem <= 0.05:
                                results[idx] = {
                                    "url": target_url,
                                    "ok": False,
                                    "data": None,
                                    "error": "Task deadline reached before tab started",
                                    "elapsed_ms": 0.0,
                                }
                                return
                            eff_timeout = min(eff_timeout, max(0.1, rem - 0.15))

                        tid: Optional[str] = None
                        tab_id: Optional[str] = None
                        try:
                            async def _tab_work() -> Any:
                                nonlocal tid, tab_id
                                tid, tab_id = await _open_bg_target()
                                attached = await bcdp.call(
                                    "Target.attachToTarget",
                                    {"targetId": tid, "flatten": True},
                                    timeout=3.0,
                                )
                                sid = attached["sessionId"]
                                await bcdp.call("Page.enable", {}, session_id=sid, timeout=3.0)
                                nav = await bcdp.call("Page.navigate", {"url": target_url}, session_id=sid, timeout=eff_timeout)
                                if nav.get("errorText"):
                                    raise RuntimeError(f"Navigation failed: {nav['errorText']}")

                                # Fast settle: resolve as soon as document is interactive/complete
                                settle_deadline = time.monotonic() + eff_timeout
                                while time.monotonic() < settle_deadline:
                                    st = await bcdp.call(
                                        "Runtime.evaluate",
                                        {
                                            "expression": "[document.readyState, location.href, document.body ? document.body.innerText.length : 0]",
                                            "returnByValue": True,
                                        },
                                        session_id=sid,
                                        timeout=2.0,
                                    )
                                    val = (st.get("result") or {}).get("value") or []
                                    if (
                                        len(val) >= 2
                                        and val[0] in ("interactive", "complete")
                                        and (target_url.startswith("about:") or val[1] != "about:blank")
                                    ):
                                        break
                                    await asyncio.sleep(0.05)

                                if callable(fn_or_js):
                                    handle = _ParallelTabHandle(target_url, tid, sid, bcdp)
                                    out = fn_or_js(handle)
                                    if inspect.isawaitable(out):
                                        out = await out
                                    return out

                                js_expr = _compile_tab_js(str(fn_or_js), target_url)
                                eval_res = await bcdp.call(
                                    "Runtime.evaluate",
                                    {"expression": js_expr, "awaitPromise": True, "returnByValue": True},
                                    session_id=sid,
                                    timeout=eff_timeout,
                                )
                                if "exceptionDetails" in eval_res:
                                    details = eval_res["exceptionDetails"]
                                    desc = (details.get("exception") or {}).get("description") or details.get("text") or "JS error"
                                    raise RuntimeError(desc)
                                return (eval_res.get("result") or {}).get("value")

                            data = await asyncio.wait_for(_tab_work(), timeout=eff_timeout)
                            results[idx] = {
                                "url": target_url,
                                "ok": True,
                                "data": data,
                                "error": None,
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            }
                        except asyncio.TimeoutError:
                            results[idx] = {
                                "url": target_url,
                                "ok": False,
                                "data": None,
                                "error": f"Tab timed out after {eff_timeout:.2f}s",
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            }
                        except Exception as exc:
                            results[idx] = {
                                "url": target_url,
                                "ok": False,
                                "data": None,
                                "error": f"{type(exc).__name__}: {exc}",
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            }
                        finally:
                            if tid:
                                await _close_bg_target(tid, tab_id)
                            async with progress_lock:
                                done_count += 1
                                _emit_harness_progress(
                                    f"Parallel tabs: {done_count}/{len(url_list)} done",
                                    progress_cb=progress_cb,
                                    completed=done_count,
                                    total=len(url_list),
                                )

                await asyncio.gather(*(_process_one(i, u) for i, u in enumerate(url_list)))
            finally:
                if ui_client_ctx is not None:
                    await ui_client_ctx.__aexit__(None, None, None)

        return [r for r in results if r is not None]

    return _run_coro_sync(_run_all)


# ---------------------------------------------------------------------------
# D2: Sidecar target WebSocket + zero-dead-time wait_for + fast_type
# ---------------------------------------------------------------------------

_NET_TRACKED_TYPES = frozenset({"Document", "XHR", "Fetch"})


def _resolve_target_ws_url(target_id: Optional[str], cdp_base_url: str) -> tuple[Optional[str], bool]:
    """Return ``(ws_url, needs_attach)`` for a CDP targetId."""
    base = cdp_base_url.strip().rstrip("/")
    if not base.startswith("http"):
        return None, False
    if target_id:
        with urllib.request.urlopen(f"{base}/json/list", timeout=2.0) as resp:
            targets = json.loads(resp.read().decode("utf-8", errors="replace"))
        for tgt in targets:
            if tgt.get("id") == target_id and tgt.get("webSocketDebuggerUrl"):
                return str(tgt["webSocketDebuggerUrl"]), False
    with urllib.request.urlopen(f"{base}/json/version", timeout=2.0) as resp:
        ver = json.loads(resp.read().decode("utf-8", errors="replace"))
    bws = ver.get("webSocketDebuggerUrl")
    return (str(bws), bool(target_id)) if bws else (None, False)


class _SidecarTargetCDP:
    """Short-lived background-thread CDP WebSocket attached to one target for event streaming."""

    def __init__(
        self,
        *,
        target_id: Optional[str] = None,
        cdp_url: Optional[str] = None,
        ws_url: Optional[str] = None,
        on_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
        enable_network: bool = True,
    ) -> None:
        base = (cdp_url or os.environ.get("BU_CDP_URL") or "http://127.0.0.1:9222").strip()
        if not base.startswith("http"):
            base = "http://127.0.0.1:9222"
        self._cdp_url = base
        self._target_id = target_id
        self._explicit_ws = ws_url
        self._on_event = on_event
        self._enable_network = enable_network

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_fut: Optional[asyncio.Future] = None
        self._ws = None
        self._session_id: Optional[str] = None
        self._send_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self.error: Optional[BaseException] = None

    def __enter__(self) -> "_SidecarTargetCDP":
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=3.5):
            raise TimeoutError("Sidecar CDP WebSocket did not initialize within 3.5s")
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        loop = self._loop
        if loop is not None and self._stop_fut is not None and not self._stop_fut.done():
            try:
                loop.call_soon_threadsafe(self._stop_fut.set_result, None)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    async def a_call(self, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 3.0) -> dict[str, Any]:
        """Non-blocking async CDP RPC executed directly on the sidecar event loop."""
        loop = self._loop
        assert loop is not None and self._ws is not None
        with self._rpc_lock:
            self._next_id += 1
            cid = self._next_id
        req: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if self._session_id:
            req["sessionId"] = self._session_id
        fut = loop.create_future()
        self._pending[cid] = fut
        try:
            await self._ws.send(json.dumps(req))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(cid, None)

    def spawn_on_loop(self, coro: Any) -> None:
        """Schedule an async coroutine on the sidecar loop and track it for exit draining."""
        loop = self._loop
        if loop is None or loop.is_closed():
            try:
                coro.close()
            except Exception:
                pass
            return
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def drain(self, timeout: float = 0.22) -> None:
        """Wait briefly for in-flight sidecar background tasks before shutdown."""
        loop = self._loop
        if loop is None or loop.is_closed() or not self._bg_tasks:
            return

        async def _wait_tasks() -> None:
            tasks = [t for t in list(self._bg_tasks) if not t.done()]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            cfut = asyncio.run_coroutine_threadsafe(_wait_tasks(), loop)
            cfut.result(timeout=max(0.02, float(timeout)))
        except Exception:
            pass

    def has_pending_tasks(self) -> bool:
        return bool(self._bg_tasks)

    def call(self, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 5.0) -> dict[str, Any]:
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("Sidecar CDP loop is closed")

        async def _send_rpc() -> dict[str, Any]:
            assert self._ws is not None
            with self._rpc_lock:
                self._next_id += 1
                cid = self._next_id
            req: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
            if self._session_id:
                req["sessionId"] = self._session_id
            fut = loop.create_future()
            self._pending[cid] = fut
            try:
                await self._ws.send(json.dumps(req))
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self._pending.pop(cid, None)

        cfut = asyncio.run_coroutine_threadsafe(_send_rpc(), loop)
        return cfut.result(timeout=timeout + 0.5)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_main(loop))
        except BaseException as exc:
            self.error = exc
        finally:
            self._ready.set()
            try:
                loop.close()
            except Exception:
                pass

    async def _async_main(self, loop: asyncio.AbstractEventLoop) -> None:
        self._stop_fut = loop.create_future()
        ws_url = self._explicit_ws
        needs_attach = False
        if not ws_url:
            ws_url, needs_attach = _resolve_target_ws_url(self._target_id, self._cdp_url)
        if not ws_url:
            raise RuntimeError(f"Could not locate CDP WebSocket for target {self._target_id!r}")

        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024, open_timeout=3.0, close_timeout=1.0) as ws:
            self._ws = ws

            async def _reader() -> None:
                async for raw in ws:
                    msg = json.loads(raw)
                    cid = msg.get("id")
                    if cid is not None and cid in self._pending:
                        fut = self._pending.pop(cid)
                        if not fut.done():
                            if "error" in msg:
                                err = msg["error"]
                                fut.set_exception(RuntimeError(f"CDP {err.get('code')}: {err.get('message')}"))
                            else:
                                fut.set_result(msg.get("result", {}))
                    elif "method" in msg and self._on_event is not None:
                        if self._session_id and msg.get("sessionId") not in (None, self._session_id):
                            continue
                        try:
                            self._on_event(str(msg["method"]), msg.get("params") or {})
                        except Exception:
                            pass

            reader_task = asyncio.create_task(_reader())
            try:
                if needs_attach and self._target_id:
                    self._next_id += 1
                    aid = self._next_id
                    afut = loop.create_future()
                    self._pending[aid] = afut
                    await ws.send(json.dumps({
                        "id": aid,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": self._target_id, "flatten": True},
                    }))
                    ares = await asyncio.wait_for(afut, timeout=3.0)
                    self._session_id = ares.get("sessionId")

                if self._enable_network:
                    self._next_id += 1
                    nid = self._next_id
                    nfut = loop.create_future()
                    self._pending[nid] = nfut
                    nreq: dict[str, Any] = {"id": nid, "method": "Network.enable", "params": {}}
                    if self._session_id:
                        nreq["sessionId"] = self._session_id
                    await ws.send(json.dumps(nreq))
                    await asyncio.wait_for(nfut, timeout=3.0)

                self._ready.set()
                await asyncio.wait(
                    {reader_task, self._stop_fut},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if self._enable_network:
                    try:
                        self._next_id += 1
                        dreq: dict[str, Any] = {"id": self._next_id, "method": "Network.disable", "params": {}}
                        if self._session_id:
                            dreq["sessionId"] = self._session_id
                        await asyncio.wait_for(ws.send(json.dumps(dreq)), timeout=0.4)
                    except Exception:
                        pass
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)
                for fut in self._pending.values():
                    if not fut.done():
                        fut.cancel()
                self._pending.clear()
                self._ws = None


def _eval_page_js(
    expr: str,
    *,
    cdp_fn: Optional[Callable[..., Any]] = None,
    js_fn: Optional[Callable[..., Any]] = None,
    sidecar: Optional[_SidecarTargetCDP] = None,
    await_promise: bool = True,
    timeout_s: float = 10.0,
) -> Any:
    """Evaluate JS on the current tab via CDP or sidecar WebSocket."""
    if cdp_fn is not None:
        try:
            res = cdp_fn(
                "Runtime.evaluate",
                _response_timeout=max(5.0, float(timeout_s) + 2.0),
                expression=expr,
                awaitPromise=await_promise,
                returnByValue=True,
            )
        except TypeError:
            res = cdp_fn(
                "Runtime.evaluate",
                expression=expr,
                awaitPromise=await_promise,
                returnByValue=True,
            )
        if isinstance(res, dict) and "exceptionDetails" in res:
            details = res["exceptionDetails"]
            desc = (details.get("exception") or {}).get("description") or details.get("text") or "JS error"
            raise RuntimeError(desc)
        return (res.get("result") or {}).get("value") if isinstance(res, dict) else res
    if sidecar is not None:
        res = sidecar.call(
            "Runtime.evaluate",
            {"expression": expr, "awaitPromise": await_promise, "returnByValue": True},
            timeout=max(2.0, float(timeout_s) + 1.0),
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            desc = (details.get("exception") or {}).get("description") or details.get("text") or "JS error"
            raise RuntimeError(desc)
        return (res.get("result") or {}).get("value")
    if js_fn is not None:
        return js_fn(expr)
    raise RuntimeError("No CDP/JS transport available for harness helper")


def wait_for(
    selector: Optional[str] = None,
    until_js: Optional[str] = None,
    dom_quiet_ms: int = 150,
    net_quiet_ms: int = 0,
    timeout_s: float = 5.0,
    *,
    cdp_fn: Optional[Callable[..., Any]] = None,
    js_fn: Optional[Callable[..., Any]] = None,
    cdp_url: Optional[str] = None,
    target_id: Optional[str] = None,
    ws_url: Optional[str] = None,
) -> dict[str, Any]:
    """Zero-dead-time wait for selector, JS predicate, DOM quiet, and/or XHR/Fetch network quiet."""
    t0 = time.monotonic()
    deadline = t0 + max(0.05, float(timeout_s))

    net_lock = threading.Lock()
    in_flight: dict[str, float] = {}
    last_net_mono = t0
    net_wake = threading.Event()

    def _on_net_event(method: str, params: dict[str, Any]) -> None:
        nonlocal last_net_mono
        if method == "Network.requestWillBeSent":
            rtype = str(params.get("type") or "")
            if rtype not in _NET_TRACKED_TYPES:
                return
            rid = params.get("requestId")
            if rid:
                with net_lock:
                    in_flight[str(rid)] = time.monotonic()
                    last_net_mono = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            rid = str(params.get("requestId") or "")
            with net_lock:
                if rid in in_flight:
                    in_flight.pop(rid, None)
                    last_net_mono = time.monotonic()
                    if not in_flight:
                        net_wake.set()

    need_sidecar = int(net_quiet_ms) > 0 or (cdp_fn is None and js_fn is None)
    sidecar_ctx = (
        _SidecarTargetCDP(
            target_id=target_id,
            cdp_url=cdp_url,
            ws_url=ws_url,
            on_event=_on_net_event if int(net_quiet_ms) > 0 else None,
            enable_network=int(net_quiet_ms) > 0,
        )
        if need_sidecar
        else None
    )

    with (sidecar_ctx if sidecar_ctx is not None else _NullContext()) as sidecar:
        dom_result: dict[str, Any] = {"ok": True, "reason": "skipped", "immediate": True}
        run_dom_phase = (selector is not None) or (until_js is not None) or (int(dom_quiet_ms) > 0)
        if run_dom_phase:
            rem_ms = max(10, int((deadline - time.monotonic()) * 1000))
            wait_expr = f"""
(async () => {{
  const sel = {json.dumps(selector)};
  const expr = {json.dumps(until_js)};
  const domQuietMs = {int(max(0, dom_quiet_ms))};
  const timeoutMs = {rem_ms};
  const check = () => {{
    if (sel && !document.querySelector(sel)) return false;
    if (expr) {{
      try {{ return Boolean(eval(expr)); }} catch (_) {{ return false; }}
    }}
    return true;
  }};
  if ((sel || expr) && check()) {{
    return {{ok: true, reason: sel ? 'selector' : 'until_js', immediate: true}};
  }}
  return await new Promise((resolve) => {{
    let done = false;
    let quietTimer = null;
    let pollTimer = null;
    let maxTimer = null;
    let obs = null;
    const finish = (ok, reason) => {{
      if (done) return;
      done = true;
      if (quietTimer) clearTimeout(quietTimer);
      if (pollTimer) clearInterval(pollTimer);
      if (maxTimer) clearTimeout(maxTimer);
      if (obs) {{ try {{ obs.disconnect(); }} catch (_) {{}} }}
      resolve({{ok, reason, immediate: false}});
    }};
    const armQuiet = () => {{
      if (quietTimer) clearTimeout(quietTimer);
      quietTimer = setTimeout(() => finish(true, 'dom_quiet'), domQuietMs);
    }};
    const onMutate = () => {{
      if (sel || expr) {{
        if (check()) finish(true, sel ? 'selector' : 'until_js');
      }} else {{
        armQuiet();
      }}
    }};
    const root = document.documentElement || document;
    if (root && typeof MutationObserver !== 'undefined') {{
      obs = new MutationObserver(onMutate);
      obs.observe(root, {{childList: true, subtree: true, attributes: false}});
    }}
    if (expr) {{
      pollTimer = setInterval(() => {{
        if (check()) finish(true, 'until_js');
      }}, 20);
    }}
    if (!sel && !expr) {{
      armQuiet();
    }}
    maxTimer = setTimeout(() => finish(false, 'timeout'), timeoutMs);
  }});
}})()
"""
            dom_out = _eval_page_js(
                wait_expr,
                cdp_fn=cdp_fn,
                js_fn=js_fn,
                sidecar=sidecar,
                await_promise=True,
                timeout_s=max(0.5, deadline - time.monotonic()),
            )
            if isinstance(dom_out, dict):
                dom_result = dom_out
            if not dom_result.get("ok"):
                return {
                    "ok": False,
                    "reason": "timeout",
                    "immediate": False,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                }

        if int(net_quiet_ms) > 0:
            quiet_s = max(0.01, int(net_quiet_ms) / 1000.0)
            while True:
                now = time.monotonic()
                with net_lock:
                    inflight_n = len(in_flight)
                    idle_for = now - last_net_mono
                if inflight_n == 0 and idle_for >= quiet_s:
                    return {
                        "ok": True,
                        "reason": "net_quiet" if not run_dom_phase else f"{dom_result.get('reason')}+net_quiet",
                        "immediate": bool(dom_result.get("immediate") and idle_for >= quiet_s),
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    }
                rem = deadline - now
                if rem <= 0:
                    return {
                        "ok": False,
                        "reason": "net_timeout",
                        "immediate": False,
                        "in_flight": inflight_n,
                        "elapsed_ms": round((now - t0) * 1000.0, 1),
                    }
                wait_step = min(rem, max(0.005, (quiet_s - idle_for) if inflight_n == 0 else quiet_s))
                net_wake.clear()
                net_wake.wait(timeout=wait_step)

        return {
            "ok": bool(dom_result.get("ok", True)),
            "reason": dom_result.get("reason", "ready"),
            "immediate": bool(dom_result.get("immediate", False)),
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }


class _NullContext:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *args: Any) -> None:
        return None


def wait_for_dom_quiet(ms: int = 150, timeout_s: float = 5.0, **kwargs: Any) -> dict[str, Any]:
    """Wait until DOM childList mutations pause for ``ms`` (ignoring attribute animation ticks)."""
    return wait_for(selector=None, until_js=None, dom_quiet_ms=ms, net_quiet_ms=0, timeout_s=timeout_s, **kwargs)


def wait_for_network_quiet(ms: int = 250, timeout_s: float = 5.0, **kwargs: Any) -> dict[str, Any]:
    """Wait until Document/XHR/Fetch network requests pause for ``ms``."""
    return wait_for(selector=None, until_js=None, dom_quiet_ms=0, net_quiet_ms=ms, timeout_s=timeout_s, **kwargs)


def fast_type(
    selector: str,
    text: str,
    clear_first: bool = False,
    mode: str = "instant",
    *,
    cdp_fn: Optional[Callable[..., Any]] = None,
    js_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Focus ``selector``, optionally clear React/Vue/contenteditable contents, and insert text rapidly."""
    if cdp_fn is None:
        raise RuntimeError("fast_type requires CDP dispatch (`cdp_fn` or harness `cdp`)")
    t0 = time.monotonic()
    prep_js = f"""
(() => {{
  const el = document.querySelector({json.dumps(selector)});
  if (!el) return {{found: false}};
  try {{ el.scrollIntoView({{block: 'center', inline: 'nearest'}}); }} catch (_) {{}}
  el.focus();
  const isCE = Boolean(el.isContentEditable);
  if ({json.dumps(bool(clear_first))}) {{
    if (isCE) {{
      try {{
        const sel = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
        range.deleteContents();
      }} catch (_) {{
        el.textContent = '';
      }}
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
    }} else {{
      const proto = el.tagName === 'TEXTAREA'
        ? (window.HTMLTextAreaElement && HTMLTextAreaElement.prototype)
        : (window.HTMLInputElement && HTMLInputElement.prototype);
      const setter = proto && Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(el, '');
      else el.value = '';
      el.dispatchEvent(new Event('input', {{bubbles: true}}));
      el.dispatchEvent(new Event('change', {{bubbles: true}}));
    }}
  }}
  return {{found: true, tag: el.tagName, contentEditable: isCE}};
}})()
"""
    prep = _eval_page_js(prep_js, cdp_fn=cdp_fn, js_fn=js_fn, await_promise=False)
    if not isinstance(prep, dict) or not prep.get("found"):
        raise RuntimeError(f"fast_type: element not found for selector {selector!r}")

    payload = str(text)
    if mode == "keys":
        for ch in payload:
            if ch == "\n":
                base = {
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                }
                cdp_fn("Input.dispatchKeyEvent", type="keyDown", **base, text="\r")
                cdp_fn("Input.dispatchKeyEvent", type="char", **base, text="\r")
                cdp_fn("Input.dispatchKeyEvent", type="keyUp", **base)
            else:
                vk = ord(ch) if len(ch) == 1 else 0
                base = {"key": ch, "code": ch, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
                cdp_fn("Input.dispatchKeyEvent", type="keyDown", **base)
                cdp_fn("Input.dispatchKeyEvent", type="char", text=ch, **base)
                cdp_fn("Input.dispatchKeyEvent", type="keyUp", **base)
    elif mode == "instant":
        if payload:
            cdp_fn("Input.insertText", text=payload)
    else:
        raise ValueError(f"fast_type: unknown mode {mode!r} (expected 'instant' or 'keys')")

    return {
        "ok": True,
        "selector": selector,
        "mode": mode,
        "chars": len(payload),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
    }


# ---------------------------------------------------------------------------
# D3: Unrestricted network sniffer (sniff_json) + API replay (replay_fetch)
# ---------------------------------------------------------------------------

_SNIFF_RESOURCE_TYPES = frozenset({"XHR", "Fetch"})


def _url_matches_pattern(url: str, pattern: str) -> bool:
    if not pattern:
        return True
    if pattern in url:
        return True
    try:
        return bool(re.search(pattern, url))
    except re.error:
        return False


class sniff_json:
    """Context manager capturing matching XHR/Fetch JSON responses via sidecar CDP WS."""

    def __init__(
        self,
        url_pattern: str = "",
        max_items: int = 30,
        max_body_bytes: int = 262144,
        *,
        cdp_url: Optional[str] = None,
        target_id: Optional[str] = None,
        ws_url: Optional[str] = None,
        exit_drain_s: float = 0.22,
    ) -> None:
        self.url_pattern = str(url_pattern or "")
        self.max_items = max(1, int(max_items))
        self.max_body_bytes = max(256, int(max_body_bytes))
        self._cdp_url = cdp_url
        self._target_id = target_id
        self._ws_url = ws_url
        self._exit_drain_s = max(0.0, float(exit_drain_s))

        self.captured: deque[dict[str, Any]] = deque(maxlen=self.max_items)
        self._pending_meta: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._sidecar: Optional[_SidecarTargetCDP] = None

    def _on_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Network.responseReceived":
            rtype = str(params.get("type") or "")
            if rtype not in _SNIFF_RESOURCE_TYPES:
                return
            resp = params.get("response") or {}
            url = str(resp.get("url") or "")
            if not _url_matches_pattern(url, self.url_pattern):
                return
            rid = str(params.get("requestId") or "")
            if not rid:
                return
            with self._lock:
                self._pending_meta[rid] = {
                    "url": url,
                    "status": resp.get("status"),
                    "type": rtype,
                    "mime": str(resp.get("mimeType") or ""),
                    "headers": dict(resp.get("headers") or {}),
                }
        elif method == "Network.loadingFailed":
            rid = str(params.get("requestId") or "")
            if rid:
                with self._lock:
                    self._pending_meta.pop(rid, None)
        elif method == "Network.loadingFinished":
            rid = str(params.get("requestId") or "")
            if not rid:
                return
            with self._lock:
                meta = self._pending_meta.pop(rid, None)
            if meta is None or self._sidecar is None:
                return
            sidecar = self._sidecar

            async def _fetch_and_store() -> None:
                try:
                    res = await sidecar.a_call(
                        "Network.getResponseBody",
                        {"requestId": rid},
                        timeout=2.0,
                    )
                except Exception:
                    return
                raw_body = res.get("body") or ""
                if res.get("base64Encoded"):
                    try:
                        raw_bytes = base64.b64decode(raw_body)
                    except Exception:
                        raw_bytes = str(raw_body).encode("utf-8", errors="replace")
                else:
                    raw_bytes = str(raw_body).encode("utf-8", errors="replace")

                truncated = len(raw_bytes) > self.max_body_bytes
                bounded_bytes = raw_bytes[:self.max_body_bytes] if truncated else raw_bytes
                text = bounded_bytes.decode("utf-8", errors="replace")
                parsed = None
                if not truncated and text.strip():
                    try:
                        parsed = json.loads(text)
                    except Exception:
                        parsed = None
                self.captured.append({
                    "url": meta["url"],
                    "status": meta["status"],
                    "type": meta["type"],
                    "mime": meta["mime"],
                    "headers": meta["headers"],
                    "json": parsed,
                    "text": text,
                    "truncated": truncated,
                })

            sidecar.spawn_on_loop(_fetch_and_store())

    def __enter__(self) -> deque[dict[str, Any]]:
        self._sidecar = _SidecarTargetCDP(
            target_id=self._target_id,
            cdp_url=self._cdp_url,
            ws_url=self._ws_url,
            on_event=self._on_cdp_event,
            enable_network=True,
        )
        self._sidecar.__enter__()
        return self.captured

    def __exit__(self, *args: Any) -> None:
        sidecar = self._sidecar
        if sidecar is None:
            return
        try:
            deadline = time.monotonic() + self._exit_drain_s
            while time.monotonic() < deadline:
                with self._lock:
                    has_meta = bool(self._pending_meta)
                if not has_meta and not sidecar.has_pending_tasks():
                    break
                time.sleep(0.01)
            rem = max(0.02, deadline - time.monotonic())
            sidecar.drain(timeout=rem)
        finally:
            sidecar.close()
            self._sidecar = None


intercept_network = sniff_json


def replay_fetch(
    url: str,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Any = None,
    timeout_s: float = 12.0,
    *,
    cdp_fn: Optional[Callable[..., Any]] = None,
    js_fn: Optional[Callable[..., Any]] = None,
    cdp_url: Optional[str] = None,
    target_id: Optional[str] = None,
    ws_url: Optional[str] = None,
) -> dict[str, Any]:
    """Execute ``fetch()`` inside the tab's authenticated context (no gating/redaction, no auto-retry)."""
    hdrs = {str(k): str(v) for k, v in (headers or {}).items()}
    if body is None:
        body_payload: Optional[str] = None
    elif isinstance(body, (dict, list)):
        body_payload = json.dumps(body, ensure_ascii=False)
        if not any(k.lower() == "content-type" for k in hdrs):
            hdrs["Content-Type"] = "application/json"
    else:
        body_payload = str(body)

    timeout_ms = max(50, int(float(timeout_s) * 1000))
    fetch_js = f"""
(async () => {{
  const t0 = performance.now();
  const targetUrl = {json.dumps(str(url))};
  const reqMethod = {json.dumps(str(method or "GET").upper())};
  const reqHeaders = {json.dumps(hdrs)};
  const reqBody = {json.dumps(body_payload)};
  const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const timer = ctrl ? setTimeout(() => ctrl.abort('timeout'), {timeout_ms}) : null;
  try {{
    const opts = {{
      method: reqMethod,
      credentials: 'include',
      headers: reqHeaders,
    }};
    if (reqBody !== null && reqMethod !== 'GET' && reqMethod !== 'HEAD') {{
      opts.body = reqBody;
    }}
    if (ctrl) opts.signal = ctrl.signal;
    const resp = await fetch(targetUrl, opts);
    const text = await resp.text();
    const respHdrs = {{}};
    try {{ resp.headers.forEach((v, k) => {{ respHdrs[k] = v; }}); }} catch (_) {{}}
    let parsed = null;
    if (text && resp.status !== 204) {{
      try {{ parsed = JSON.parse(text); }} catch (_) {{ parsed = null; }}
    }}
    return {{
      ok: Boolean(resp.ok),
      status: resp.status,
      url: resp.url || targetUrl,
      headers: respHdrs,
      json: parsed,
      text,
      elapsed_ms: Math.round((performance.now() - t0) * 100) / 100,
      error: resp.ok ? null : ('HTTP ' + resp.status),
    }};
  }} catch (err) {{
    return {{
      ok: false,
      status: null,
      url: targetUrl,
      headers: {{}},
      json: null,
      text: '',
      elapsed_ms: Math.round((performance.now() - t0) * 100) / 100,
      error: String(err && (err.message || err) || 'fetch failed'),
    }};
  }} finally {{
    if (timer) clearTimeout(timer);
  }}
}})()
"""
    sidecar_ctx = (
        _SidecarTargetCDP(target_id=target_id, cdp_url=cdp_url, ws_url=ws_url, enable_network=False)
        if (cdp_fn is None and js_fn is None)
        else None
    )
    with (sidecar_ctx if sidecar_ctx is not None else _NullContext()) as sidecar:
        out = _eval_page_js(
            fetch_js,
            cdp_fn=cdp_fn,
            js_fn=js_fn,
            sidecar=sidecar,
            await_promise=True,
            timeout_s=float(timeout_s) + 1.0,
        )
        return out if isinstance(out, dict) else {
            "ok": False,
            "status": None,
            "url": str(url),
            "headers": {},
            "json": None,
            "text": "",
            "elapsed_ms": 0.0,
            "error": "Unexpected replay_fetch result",
        }


_GDOCS_URL_RE = re.compile(r"https?://docs\.google\.com/document/d/([a-zA-Z0-9_-]+)")


def gdocs_read_text(
    *,
    url: Optional[str] = None,
    timeout_s: float = 10.0,
    cdp_fn: Optional[Callable[..., Any]] = None,
    js_fn: Optional[Callable[..., Any]] = None,
    page_info_fn: Optional[Callable[..., Any]] = None,
    cdp_url: Optional[str] = None,
    target_id: Optional[str] = None,
    ws_url: Optional[str] = None,
) -> str:
    """Fast reader for Google Docs via authenticated ``/export?format=txt`` with DOM fallback."""
    sidecar_ctx = (
        _SidecarTargetCDP(target_id=target_id, cdp_url=cdp_url, ws_url=ws_url, enable_network=False)
        if (cdp_fn is None and js_fn is None)
        else None
    )
    with (sidecar_ctx if sidecar_ctx is not None else _NullContext()) as sidecar:
        cur_url = str(url or "")
        if not cur_url:
            if page_info_fn is not None:
                try:
                    info = page_info_fn() or {}
                    cur_url = str(info.get("url") or "")
                except Exception:
                    cur_url = ""
            if not cur_url:
                try:
                    cur_url = str(
                        _eval_page_js(
                            "location.href",
                            cdp_fn=cdp_fn,
                            js_fn=js_fn,
                            sidecar=sidecar,
                            await_promise=False,
                        )
                        or ""
                    )
                except Exception:
                    cur_url = ""

        match = _GDOCS_URL_RE.search(cur_url)
        if match:
            doc_id = match.group(1)
            export_url = f"https://docs.google.com/document/d/{doc_id}/export?format=txt"
            res = replay_fetch(
                export_url,
                method="GET",
                timeout_s=timeout_s,
                cdp_fn=cdp_fn,
                js_fn=js_fn,
                cdp_url=cdp_url,
                target_id=target_id,
                ws_url=ws_url,
            )
            if res.get("ok") and res.get("text") is not None:
                return str(res["text"]).lstrip("\ufeff")

        fallback_js = """
(() => {
  const blocks = document.querySelectorAll('.kix-lineview-text-block, .kix-paragraphrenderer');
  if (blocks && blocks.length) {
    return Array.from(blocks).map(el => el.innerText).filter(Boolean).join('\\n');
  }
  const editor = document.querySelector('.kix-appview-editor, [role="textbox"]');
  if (editor && editor.innerText) return editor.innerText;
  return document.body ? (document.body.innerText || '') : '';
})()
"""
        val = _eval_page_js(
            fallback_js,
            cdp_fn=cdp_fn,
            js_fn=js_fn,
            sidecar=sidecar,
            await_promise=False,
            timeout_s=timeout_s,
        )
        return str(val or "")


_DEFAULT_ELECTRON_CONTROL_FILE = os.path.expanduser("~/.comex/electron_control.json")


def _read_electron_control(control_file: Optional[str] = None) -> dict[str, Any]:
    ctrl = (
        str(control_file).strip()
        if control_file
        else os.environ.get("COMEX_ELECTRON_CONTROL_FILE") or _DEFAULT_ELECTRON_CONTROL_FILE
    )
    try:
        with open(os.path.expanduser(ctrl), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _discover_downloads_url(
    downloads_url: Optional[str] = None,
    control_file: Optional[str] = None,
) -> Optional[str]:
    if downloads_url and str(downloads_url).strip():
        return str(downloads_url).strip()
    env_url = os.environ.get("COMEX_DOWNLOADS_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    val = _read_electron_control(control_file=control_file).get("downloads_url")
    return str(val).strip() if val else None


def _discover_clipboard_url(
    clipboard_url: Optional[str] = None,
    control_file: Optional[str] = None,
) -> Optional[str]:
    if clipboard_url and str(clipboard_url).strip():
        return str(clipboard_url).strip()
    env_url = os.environ.get("COMEX_CLIPBOARD_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    data = _read_electron_control(control_file=control_file)
    if data.get("clipboard_url"):
        return str(data["clipboard_url"]).strip()
    dl_url = data.get("downloads_url")
    if dl_url and "/downloads/" in str(dl_url):
        base = str(dl_url).split("/downloads/", 1)[0].rstrip("/")
        return f"{base}/clipboard"
    return None


def recent_downloads(
    limit: int = 5,
    wait_s: float = 3.0,
    *,
    downloads_url: Optional[str] = None,
    control_file: Optional[str] = None,
    cdp_url: Optional[str] = None,
    timeout_s: float = 1.5,
    since_ms: int = 0,
    state: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return recent Electron downloads captured via ``will-download`` (newest first).

    When ``wait_s > 0`` and an active download is currently ``"progressing"``,
    polls ``/downloads/recent`` every 100ms until it settles or ``wait_s`` elapses.
    """
    n = max(0, int(limit or 0))
    if n == 0:
        return []
    url = _discover_downloads_url(downloads_url=downloads_url, control_file=control_file)
    if url:
        params: dict[str, Any] = {"limit": n}
        if since_ms:
            params["since_ms"] = int(since_ms)
        if state:
            params["state"] = str(state)
        try:
            wait_budget = max(0.0, float(wait_s or 0.0))
            deadline = time.monotonic() + wait_budget
            with httpx.Client(timeout=float(timeout_s), trust_env=False) as client:
                while True:
                    resp = client.get(url, params=params)
                    if resp.status_code != 200:
                        break
                    payload = resp.json()
                    raw_items = payload.get("downloads") if isinstance(payload, dict) else None
                    if not isinstance(raw_items, list):
                        break
                    items = [d for d in raw_items if isinstance(d, dict)][:n]
                    has_progressing = any(d.get("state") == "progressing" for d in items)
                    if not has_progressing or wait_budget <= 0.0 or time.monotonic() >= deadline:
                        return items
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return items
                    time.sleep(min(0.1, remaining))
        except Exception:
            pass

    # Fallback: query window.nexusNative.downloads.recent(limit) over UI CDP target
    try:
        from services.tab_provisioning import _find_ui_target_ws, _evaluate_in_ui

        async def _ipc_query() -> list[dict[str, Any]]:
            ws_url = await _find_ui_target_ws(cdp_base_url=cdp_url or _resolve_cdp_url(None))
            if not ws_url:
                return []
            res = await _evaluate_in_ui(
                ws_url,
                f"window.nexusNative && window.nexusNative.downloads ? window.nexusNative.downloads.recent({n}) : []",
            )
            return [d for d in (res or []) if isinstance(d, dict)][:n]

        try:
            asyncio.get_running_loop()
            return []
        except RuntimeError:
            return asyncio.run(asyncio.wait_for(_ipc_query(), timeout=float(timeout_s)))
    except Exception:
        return []


def read_document(path: str, max_chars: int = 20000) -> dict[str, Any]:
    """Read local documents (PDF via permissive pypdfium2/pdfplumber, CSV, JSON, TXT, MD)."""
    raw_path = str(path or "").strip()
    if not raw_path:
        return {
            "ok": False,
            "path": "",
            "format": None,
            "text": "",
            "truncated": False,
            "pages": None,
            "error": "Path must be a non-empty file path.",
        }
    resolved = str(Path(os.path.expanduser(raw_path)).resolve())
    cap = max(1, int(max_chars or 20000))
    if not os.path.exists(resolved):
        return {
            "ok": False,
            "path": resolved,
            "format": None,
            "text": "",
            "truncated": False,
            "pages": None,
            "error": f"File not found: {resolved}",
        }
    if not os.path.isfile(resolved):
        return {
            "ok": False,
            "path": resolved,
            "format": None,
            "text": "",
            "truncated": False,
            "pages": None,
            "error": f"Path is not a file: {resolved}",
        }

    ext = Path(resolved).suffix.lower()
    if ext == ".pdf":
        # Permissive licenses only (Apache-2.0 pypdfium2 or MIT pdfplumber). Never AGPL fitz/PyMuPDF.
        try:
            import pypdfium2 as pdfium  # type: ignore

            doc = pdfium.PdfDocument(resolved)
            try:
                num_pages = len(doc)
                chunks: list[str] = []
                total_len = 0
                truncated = False
                for idx in range(num_pages):
                    page = doc[idx]
                    textpage = page.get_textpage()
                    page_text = textpage.get_text_range() or ""
                    if idx > 0 and page_text:
                        chunks.append("\n")
                        total_len += 1
                    remaining = cap - total_len
                    if len(page_text) >= remaining:
                        chunks.append(page_text[: max(0, remaining)])
                        truncated = len(page_text) > remaining or (idx + 1) < num_pages
                        total_len = cap
                        break
                    chunks.append(page_text)
                    total_len += len(page_text)
                return {
                    "ok": True,
                    "path": resolved,
                    "format": "pdf",
                    "text": "".join(chunks),
                    "truncated": truncated,
                    "pages": num_pages,
                    "error": None,
                }
            finally:
                try:
                    doc.close()
                except Exception:
                    pass
        except ImportError:
            pass
        except Exception as exc:
            return {
                "ok": False,
                "path": resolved,
                "format": "pdf",
                "text": "",
                "truncated": False,
                "pages": None,
                "error": f"PDF parse failed via pypdfium2: {exc}",
            }

        try:
            import pdfplumber  # type: ignore

            with pdfplumber.open(resolved) as pdf:
                num_pages = len(pdf.pages)
                chunks = []
                total_len = 0
                truncated = False
                for idx, page in enumerate(pdf.pages):
                    page_text = page.extract_text() or ""
                    if idx > 0 and page_text:
                        chunks.append("\n")
                        total_len += 1
                    remaining = cap - total_len
                    if len(page_text) >= remaining:
                        chunks.append(page_text[: max(0, remaining)])
                        truncated = len(page_text) > remaining or (idx + 1) < num_pages
                        total_len = cap
                        break
                    chunks.append(page_text)
                    total_len += len(page_text)
                return {
                    "ok": True,
                    "path": resolved,
                    "format": "pdf",
                    "text": "".join(chunks),
                    "truncated": truncated,
                    "pages": num_pages,
                    "error": None,
                }
        except ImportError:
            return {
                "ok": False,
                "path": resolved,
                "format": "pdf",
                "text": "",
                "truncated": False,
                "pages": None,
                "error": (
                    "No permissive PDF parser installed (install pypdfium2 or pdfplumber; "
                    "AGPL PyMuPDF/fitz is intentionally excluded)."
                ),
            }
        except Exception as exc:
            return {
                "ok": False,
                "path": resolved,
                "format": "pdf",
                "text": "",
                "truncated": False,
                "pages": None,
                "error": f"PDF parse failed via pdfplumber: {exc}",
            }

    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        try:
            with open(resolved, "r", encoding="utf-8", errors="replace", newline="") as fh:
                reader = csv.reader(fh, delimiter=delim)
                lines: list[str] = []
                total_len = 0
                truncated = False
                row_count = 0
                for row in reader:
                    row_count += 1
                    line = "\t".join(row)
                    if total_len + len(line) + 1 > cap:
                        remaining = max(0, cap - total_len)
                        if remaining > 0:
                            lines.append(line[:remaining])
                        truncated = True
                        break
                    lines.append(line)
                    total_len += len(line) + 1
            return {
                "ok": True,
                "path": resolved,
                "format": ext.lstrip("."),
                "text": "\n".join(lines),
                "truncated": truncated,
                "pages": None,
                "rows": row_count,
                "error": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "path": resolved,
                "format": ext.lstrip("."),
                "text": "",
                "truncated": False,
                "pages": None,
                "error": f"Failed to read {ext} document: {exc}",
            }

    if ext == ".json":
        try:
            with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
            try:
                formatted = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
            except Exception:
                formatted = raw
            truncated = len(formatted) > cap
            return {
                "ok": True,
                "path": resolved,
                "format": "json",
                "text": formatted[:cap],
                "truncated": truncated,
                "pages": None,
                "error": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "path": resolved,
                "format": "json",
                "text": "",
                "truncated": False,
                "pages": None,
                "error": f"Failed to read JSON document: {exc}",
            }

    try:
        with open(resolved, "rb") as fh:
            sample = fh.read(4096)
            if b"\x00" in sample:
                return {
                    "ok": False,
                    "path": resolved,
                    "format": ext.lstrip(".") or "binary",
                    "text": "",
                    "truncated": False,
                    "pages": None,
                    "error": f"Binary file format '{ext or 'unknown'}' is not supported as plain text.",
                }
        with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read(cap + 1)
        truncated = len(content) > cap
        return {
            "ok": True,
            "path": resolved,
            "format": ext.lstrip(".") or "text",
            "text": content[:cap],
            "truncated": truncated,
            "pages": None,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "path": resolved,
            "format": ext.lstrip(".") or "text",
            "text": "",
            "truncated": False,
            "pages": None,
            "error": f"Failed to read document: {exc}",
        }


def _html_to_plain_text(html: str) -> str:
    txt = re.sub(r"<style[\s\S]*?</style>", " ", html, flags=re.IGNORECASE)
    txt = re.sub(r"<script[\s\S]*?</script>", " ", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"</(?:tr|p|div|li|h[1-6]|blockquote)>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<t[dh][^>]*>", "\t", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = txt.replace("\r\n", "\n").replace("\n\t", "\n")
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def clipboard_read(
    timeout_s: float = 2.0,
    *,
    clipboard_url: Optional[str] = None,
    control_file: Optional[str] = None,
) -> dict[str, Any]:
    """Read system clipboard (``text`` + ``html``) via Electron loopback server, falling back to ``pbpaste``."""
    url = _discover_clipboard_url(clipboard_url=clipboard_url, control_file=control_file)
    last_err: Optional[str] = None
    if url:
        try:
            with httpx.Client(timeout=float(timeout_s), trust_env=False) as client:
                resp = client.get(url)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("ok"):
                    return {
                        "ok": True,
                        "text": str(payload.get("text") or ""),
                        "html": str(payload.get("html") or ""),
                        "error": None,
                    }
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                check=False,
            )
            if proc.returncode == 0:
                return {"ok": True, "text": proc.stdout or "", "html": "", "error": None}
            last_err = proc.stderr.strip() or f"pbpaste exited {proc.returncode}"
        except Exception as exc:
            last_err = str(exc)

    return {"ok": False, "text": "", "html": "", "error": last_err or "Clipboard endpoint unavailable"}


def clipboard_write(
    text: str = "",
    html: Optional[str] = None,
    timeout_s: float = 2.0,
    *,
    clipboard_url: Optional[str] = None,
    control_file: Optional[str] = None,
) -> dict[str, Any]:
    """Write ``text`` and optional ``html`` atomically via Electron loopback server, falling back to ``pbcopy``."""
    plain = "" if text is None else str(text)
    html_str = None if html is None else str(html)
    url = _discover_clipboard_url(clipboard_url=clipboard_url, control_file=control_file)
    last_err: Optional[str] = None
    if url:
        body: dict[str, Any] = {"text": plain}
        if html_str is not None:
            body["html"] = html_str
        try:
            with httpx.Client(timeout=float(timeout_s), trust_env=False) as client:
                resp = client.post(url, json=body)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("ok"):
                    return {
                        "ok": True,
                        "text_len": int(payload.get("text_len") or len(plain)),
                        "html_len": int(payload.get("html_len") or (len(html_str) if html_str else 0)),
                        "error": None,
                    }
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)

    if sys.platform == "darwin":
        fallback_plain = plain if plain else (_html_to_plain_text(html_str) if html_str else "")
        try:
            proc = subprocess.run(
                ["pbcopy"],
                input=fallback_plain,
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                check=False,
            )
            if proc.returncode == 0:
                return {"ok": True, "text_len": len(fallback_plain), "html_len": 0, "error": None}
            last_err = proc.stderr.strip() or f"pbcopy exited {proc.returncode}"
        except Exception as exc:
            last_err = str(exc)

    return {"ok": False, "text_len": 0, "html_len": 0, "error": last_err or "Clipboard endpoint unavailable"}


def paste_clipboard(
    text: Optional[str] = None,
    html: Optional[str] = None,
    cdp_fn: Optional[Callable[..., Any]] = None,
    timeout_s: float = 2.0,
    *,
    clipboard_url: Optional[str] = None,
    control_file: Optional[str] = None,
    target_id: Optional[str] = None,
    cdp_url: Optional[str] = None,
    ws_url: Optional[str] = None,
) -> dict[str, Any]:
    """Optionally populate system clipboard (``text``/``html``), then trigger native OS paste via CDP."""
    text_len = 0
    html_len = 0
    if text is not None or html is not None:
        wr = clipboard_write(
            text="" if text is None else str(text),
            html=html,
            timeout_s=timeout_s,
            clipboard_url=clipboard_url,
            control_file=control_file,
        )
        if not wr.get("ok"):
            return {
                "ok": False,
                "pasted": False,
                "text_len": 0,
                "html_len": 0,
                "error": wr.get("error") or "clipboard_write failed",
            }
        text_len = int(wr.get("text_len") or 0)
        html_len = int(wr.get("html_len") or 0)

    mods = 4 if sys.platform == "darwin" else 2
    down_params = {
        "type": "rawKeyDown",
        "key": "v",
        "code": "KeyV",
        "windowsVirtualKeyCode": 86,
        "nativeVirtualKeyCode": 86,
        "modifiers": mods,
        "commands": ["paste"],
    }
    up_params = {
        "type": "keyUp",
        "key": "v",
        "code": "KeyV",
        "windowsVirtualKeyCode": 86,
        "nativeVirtualKeyCode": 86,
        "modifiers": mods,
    }
    try:
        if cdp_fn is not None:
            cdp_fn("Input.dispatchKeyEvent", **down_params)
            cdp_fn("Input.dispatchKeyEvent", **up_params)
        else:
            with _SidecarTargetCDP(target_id=target_id, cdp_url=cdp_url, ws_url=ws_url, enable_network=False) as sidecar:
                sidecar.call("Input.dispatchKeyEvent", down_params, timeout_s=float(timeout_s))
                sidecar.call("Input.dispatchKeyEvent", up_params, timeout_s=float(timeout_s))
        return {"ok": True, "pasted": True, "text_len": text_len, "html_len": html_len, "error": None}
    except Exception as exc:
        return {"ok": False, "pasted": False, "text_len": text_len, "html_len": html_len, "error": str(exc)}
