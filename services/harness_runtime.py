"""Phase C runtime engine for executing ``run_browser_harness`` subprocesses.

Increment C1 extracts the harness execution mechanics out of ``agent_service.py``
with identical behavior before introducing concurrent streaming, watchdog
hierarchies, scratchpad persistence, and idempotency-gated IPC retries.
"""

from __future__ import annotations

import asyncio
import codecs
import inspect
import json
import os
import signal
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

# Timeout hierarchy: CDP op (15s) < inactivity watchdog (35s) < task deadline_mono.
CDP_OP_TIMEOUT_S = 15.0
HARNESS_INACTIVITY_TIMEOUT_S = 35.0
PROGRESS_PREFIX = "__COMEX_PROGRESS__:"
HARNESS_RUNS_DIR = os.path.expanduser("~/.comex/harness/runs")
HARNESS_RUNS_MAX_FILES = 100
HARNESS_SCRATCHPAD_MAX_BYTES = 10 * 1024 * 1024
HARNESS_RUNS_MAX_TOTAL_BYTES = 100 * 1024 * 1024
HARNESS_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WARM_WORKER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "warm_worker.py")
WARM_READY_LINE = "__COMEX_WARM_READY__"
WARM_RUN_END_PREFIX = "__COMEX_RUN_END__:"
WARM_PRE_EXEC_TRANSPORT_TAG = "PRE_EXEC_TRANSPORT"
IDEMPOTENT_CDP_METHODS = frozenset({
    "Accessibility.getFullAXTree",
    "DOMSnapshot.captureSnapshot",
    "DOM.getDocument",
    "DOM.getBoxModel",
    "DOM.getOuterHTML",
    "Page.getLayoutMetrics",
    "Page.getFrameTree",
    "Target.getTargets",
    "Target.getTargetInfo",
    "Network.getCookies",
    "Network.getAllCookies",
})
WATCHDOG_OP_NAMES = frozenset({"js", "goto_fast", "progress"})

# Each harness daemon holds one "current tab", so a call needs a daemon to itself.
# A small pool lets agents run side by side; every call re-selects its own tab first.
HARNESS_SLOTS: asyncio.Queue = asyncio.Queue()
for _i in range(8):
    HARNESS_SLOTS.put_nowait(os.path.expanduser(f"~/.comex/harness/slot{_i}"))

HARNESS_HELPERS = """
import json as _comex_json, os as _comex_os, sys as _comex_sys, time as _comex_time

_COMEX_IDEMPOTENT_CDP_METHODS = frozenset({
    "Accessibility.getFullAXTree",
    "DOMSnapshot.captureSnapshot",
    "DOM.getDocument",
    "DOM.getBoxModel",
    "DOM.getOuterHTML",
    "Page.getLayoutMetrics",
    "Page.getFrameTree",
    "Target.getTargets",
    "Target.getTargetInfo",
    "Network.getCookies",
    "Network.getAllCookies",
})

try:
    from browser_harness import helpers as _comex_bh_h
    _comex_orig_send = getattr(_comex_bh_h, "_send", None)
    _comex_default_t = getattr(_comex_bh_h, "DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS", 5.0)
    if callable(_comex_orig_send) and not getattr(_comex_orig_send, "_comex_wrapped", False):
        def _comex_send(req, response_timeout=15.0):
            if response_timeout == _comex_default_t:
                response_timeout = 15.0
            return _comex_orig_send(req, response_timeout=response_timeout)
        _comex_send._comex_wrapped = True
        _comex_bh_h._send = _comex_send
except Exception:
    pass

def _is_retryable_ipc_error(_exc):
    return isinstance(_exc, (BrokenPipeError, ConnectionResetError, ConnectionRefusedError, EOFError, TimeoutError)) or (
        type(_exc).__name__ in ("_IPCResponseTimeout", "IPCResponseTimeout")
    )

def _retry_idempotent_ipc(_fn, _idempotent, *args, **kwargs):
    try:
        return _fn(*args, **kwargs)
    except Exception as _exc:
        if not _idempotent or not _is_retryable_ipc_error(_exc):
            raise
        _comex_time.sleep(0.05)
        return _fn(*args, **kwargs)

def _emit_progress(kind, msg="", watchdog_reset=False, **extra):
    _payload = {"kind": str(kind), "msg": str(msg), "watchdog_reset": bool(watchdog_reset)}
    _payload.update(extra)
    _comex_sys.stdout.write(("__COMEX_" "PROGRESS__:") + _comex_json.dumps(_payload, ensure_ascii=False, default=str) + "\\n")
    _comex_sys.stdout.flush()

def progress(msg, **extra):
    _emit_progress("milestone", msg=msg, watchdog_reset=True, op="progress", **extra)

_comex_orig_cdp = globals().get("cdp")
if callable(_comex_orig_cdp):
    def cdp(method, session_id=None, _response_timeout=15.0, **params):
        # Caller-supplied flags must never escalate generic JS/mutations into retryable ops.
        params.pop("read_only", None)
        _idem = method in _COMEX_IDEMPOTENT_CDP_METHODS
        _res = _retry_idempotent_ipc(
            _comex_orig_cdp,
            _idem,
            method,
            session_id=session_id,
            _response_timeout=_response_timeout,
            **params,
        )
        _emit_progress("telemetry", op=f"cdp:{method}", watchdog_reset=False)
        return _res

_comex_orig_js = globals().get("js")
if callable(_comex_orig_js):
    def js(*args, **kwargs):
        kwargs.pop("read_only", None)
        _res = _comex_orig_js(*args, **kwargs)
        _emit_progress("op", op="js", watchdog_reset=True)
        return _res

def _comex_probe_js(_expr):
    if not callable(_comex_orig_js):
        return js(_expr)
    _res = _retry_idempotent_ipc(_comex_orig_js, True, _expr)
    _emit_progress("op", op="js", watchdog_reset=True)
    return _res

_comex_orig_page_info = globals().get("page_info")
if callable(_comex_orig_page_info):
    def page_info(*args, **kwargs):
        _res = _retry_idempotent_ipc(_comex_orig_page_info, True, *args, **kwargs)
        _emit_progress("telemetry", op="page_info", watchdog_reset=False)
        return _res

def save_scratch(key, data):
    _path = _comex_os.environ.get("HARNESS_SCRATCHPAD_PATH")
    if not _path:
        return None
    _jsonl = _path + ".items.jsonl"
    try:
        _cap = int(_comex_os.environ.get("HARNESS_SCRATCHPAD_MAX_BYTES", str(10 * 1024 * 1024)))
    except Exception:
        _cap = 10 * 1024 * 1024
    _line = _comex_json.dumps({"key": str(key), "data": data}, ensure_ascii=False, default=str) + "\\n"
    try:
        _cur = _comex_os.path.getsize(_jsonl) if _comex_os.path.exists(_jsonl) else 0
        if _cur + len(_line.encode("utf-8", errors="replace")) > _cap:
            return None
        with open(_jsonl, "a", encoding="utf-8") as _fh:
            _fh.write(_line)
            _fh.flush()
    except OSError:
        return None
    return _jsonl

_comex_repo_root = _comex_os.environ.get("HARNESS_REPO_ROOT")
if _comex_repo_root and _comex_repo_root not in _comex_sys.path:
    _comex_sys.path.insert(0, _comex_repo_root)
try:
    from services.harness_helpers import (
        fast_fetch as _comex_fast_fetch,
        run_parallel_tabs,
        wait_for as _comex_wait_for,
        wait_for_dom_quiet as _comex_wait_for_dom_quiet,
        wait_for_network_quiet as _comex_wait_for_network_quiet,
        fast_type as _comex_fast_type,
        sniff_json as _comex_sniff_json,
        replay_fetch as _comex_replay_fetch,
        gdocs_read_text as _comex_gdocs_read_text,
        recent_downloads as _comex_recent_downloads,
        read_document,
        clipboard_read as _comex_clipboard_read,
        clipboard_write as _comex_clipboard_write,
        paste_clipboard as _comex_paste_clipboard,
    )

    def fast_fetch(urls, timeout_s=8.0, headers=None, cookies=False, **kw):
        if cookies:
            kw.setdefault("cdp_fn", globals().get("cdp"))
            kw.setdefault("target_id", globals().get("_t"))
        return _comex_fast_fetch(urls, timeout_s=timeout_s, headers=headers, cookies=cookies, **kw)

    def wait_for(selector=None, until_js=None, dom_quiet_ms=150, net_quiet_ms=0, timeout_s=5.0, **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_wait_for(
            selector=selector,
            until_js=until_js,
            dom_quiet_ms=dom_quiet_ms,
            net_quiet_ms=net_quiet_ms,
            timeout_s=timeout_s,
            **kw,
        )

    def wait_for_dom_quiet(ms=150, timeout_s=5.0, **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_wait_for_dom_quiet(ms=ms, timeout_s=timeout_s, **kw)

    def wait_for_network_quiet(ms=250, timeout_s=5.0, **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_wait_for_network_quiet(ms=ms, timeout_s=timeout_s, **kw)

    def fast_type(selector, text, clear_first=False, mode="instant", **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        return _comex_fast_type(selector, text, clear_first=clear_first, mode=mode, **kw)

    def sniff_json(url_pattern="", max_items=30, max_body_bytes=262144, **kw):
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_sniff_json(
            url_pattern=url_pattern,
            max_items=max_items,
            max_body_bytes=max_body_bytes,
            **kw,
        )

    intercept_network = sniff_json

    def replay_fetch(url, method="GET", headers=None, body=None, timeout_s=12.0, **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_replay_fetch(
            url,
            method=method,
            headers=headers,
            body=body,
            timeout_s=timeout_s,
            **kw,
        )

    def gdocs_read_text(**kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("js_fn", globals().get("js"))
        kw.setdefault("page_info_fn", globals().get("page_info"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_gdocs_read_text(**kw)

    def recent_downloads(limit=5, wait_s=3.0, **kw):
        kw.setdefault("cdp_url", _comex_os.environ.get("BU_CDP_URL"))
        return _comex_recent_downloads(limit=limit, wait_s=wait_s, **kw)

    def clipboard_read(timeout_s=2.0, **kw):
        return _comex_clipboard_read(timeout_s=timeout_s, **kw)

    def clipboard_write(text="", html=None, timeout_s=2.0, **kw):
        return _comex_clipboard_write(text=text, html=html, timeout_s=timeout_s, **kw)

    def paste_clipboard(text=None, html=None, timeout_s=2.0, **kw):
        kw.setdefault("cdp_fn", globals().get("cdp"))
        kw.setdefault("target_id", globals().get("_t"))
        return _comex_paste_clipboard(text=text, html=html, timeout_s=timeout_s, **kw)
except Exception:
    pass

def goto_fast(url, min_chars=300, limit=12):
    import time as _tm
    t = _tm.perf_counter()
    origin = _comex_probe_js("performance.timeOrigin")
    cdp("Page.navigate", url=url)
    last, since = -1, None
    while _tm.perf_counter() - t < limit:
        _tm.sleep(0.15)
        try:
            rs, n, o = _comex_probe_js("[document.readyState, document.body ? document.body.innerText.length : 0, performance.timeOrigin].join('|')").split('|')
            n = int(n)
        except Exception:
            continue
        if float(o) == origin or rs == "loading" or n < min_chars:
            last = -1
            continue
        now = _tm.perf_counter()
        if n == last and now - since >= 0.3:
            break
        if n != last:
            last, since = n, now
    _info = page_info()
    _emit_progress("milestone", msg=f"Loaded {url}", watchdog_reset=True, op="goto_fast", url=url)
    return _info
"""

# Harness output is echoed back into the prompt on the next turn, so keep the tail budget small.
HARNESS_OUTPUT_MAX_CHARS = 4000
HARNESS_OUTPUT_HEAD_CHARS = 2500
HARNESS_OUTPUT_TAIL_CHARS = 1500


# Per-stream in-memory cap (512 KB head+tail) so runaway prints cannot exhaust host RAM,
# while still draining the pipe completely to avoid child deadlocks.
STREAM_MEMORY_CAP_CHARS = 512_000


class _BoundedStreamBuffer:
    """Collect streamed text lines/chunks while bounding in-memory growth."""

    def __init__(
        self,
        cap_chars: int = STREAM_MEMORY_CAP_CHARS,
        on_append: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cap = max(4096, cap_chars)
        self._head_budget = self._cap // 2
        self._tail_budget = self._cap - self._head_budget
        self._head: list[str] = []
        self._head_len = 0
        self._tail: list[str] = []
        self._tail_len = 0
        self._on_append = on_append
        self.total_chars = 0

    def append(self, text: str) -> None:
        if not text:
            return
        self.total_chars += len(text)
        if self._on_append is not None:
            try:
                self._on_append(text)
            except Exception:
                pass
        if self._head_len < self._head_budget:
            take = self._head_budget - self._head_len
            head_part = text[:take]
            self._head.append(head_part)
            self._head_len += len(head_part)
            rem = text[take:]
            if not rem:
                return
            text = rem
        self._tail.append(text)
        self._tail_len += len(text)
        while self._tail_len > self._tail_budget and self._tail:
            dropped = self._tail.pop(0)
            self._tail_len -= len(dropped)
            if self._tail_len < self._tail_budget and len(dropped) > (self._tail_budget - self._tail_len):
                keep = self._tail_budget - self._tail_len
                self._tail.insert(0, dropped[-keep:])
                self._tail_len += keep
                break

    def render(self) -> str:
        head_str = "".join(self._head)
        if not self._tail:
            return head_str
        tail_str = "".join(self._tail)
        omitted = max(0, self.total_chars - len(head_str) - len(tail_str))
        if omitted == 0:
            return head_str + tail_str
        return f"{head_str}\n... [{omitted} stream characters omitted] ...\n{tail_str}"


async def _drain_stream(
    stream: Optional[asyncio.StreamReader],
    collector: _BoundedStreamBuffer,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> None:
    """Drain an asyncio pipe incrementally without StreamReader line-limit errors."""
    if stream is None:
        return
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""

    def _handle_complete_line(line: str) -> None:
        stripped = line.rstrip("\r")
        if on_progress is not None and stripped.startswith(PROGRESS_PREFIX):
            raw_json = stripped[len(PROGRESS_PREFIX):]
            try:
                payload = json.loads(raw_json)
            except Exception:
                collector.append(line + "\n")
                return
            if isinstance(payload, dict):
                on_progress(payload)
                return
        collector.append(line + "\n")

    while True:
        chunk = await stream.read(16384)
        if not chunk:
            tail = decoder.decode(b"", final=True)
            if tail:
                if on_progress is None:
                    collector.append(tail)
                else:
                    pending += tail
            if on_progress is not None and pending:
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    _handle_complete_line(line)
                if pending:
                    stripped = pending.rstrip("\r")
                    if stripped.startswith(PROGRESS_PREFIX):
                        try:
                            payload = json.loads(stripped[len(PROGRESS_PREFIX):])
                        except Exception:
                            collector.append(pending)
                        else:
                            if isinstance(payload, dict):
                                on_progress(payload)
                            else:
                                collector.append(pending)
                    else:
                        collector.append(pending)
            break

        text = decoder.decode(chunk, final=False)
        if not text:
            continue
        if on_progress is None:
            collector.append(text)
            continue

        pending += text
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            _handle_complete_line(line)
        if len(pending) >= 65536 and not PROGRESS_PREFIX.startswith(pending[:len(PROGRESS_PREFIX)]):
            collector.append(pending)
            pending = ""


async def _write_stdin_and_close(proc: asyncio.subprocess.Process, payload: bytes) -> None:
    """Write stdin payload safely even if the child exits immediately."""
    if proc.stdin is None:
        return
    try:
        proc.stdin.write(payload)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            proc.stdin.close()
            wait_closed = getattr(proc.stdin, "wait_closed", None)
            if callable(wait_closed):
                await wait_closed()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


async def _terminate_subprocess(
    proc: asyncio.subprocess.Process,
    slot: str,
    reader_tasks: tuple[asyncio.Task, ...],
) -> None:
    """Kill subprocess process group + slot daemon, cancel readers, and reap cleanly."""
    if getattr(proc, "pid", None):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    kill_harness_daemon(slot)
    for t in reader_tasks:
        t.cancel()
    await asyncio.gather(*reader_tasks, return_exceptions=True)
    try:
        await proc.wait()
    except BaseException:
        pass


def _parse_unclosed_ephemeral_entries(log_path: str) -> list[tuple[str, Optional[str]]]:
    """Read append-only OPEN/CLOSE records and return unclosed ``(target_id, tab_id)`` pairs."""
    if not log_path or not os.path.exists(log_path):
        return []
    opened: list[tuple[str, Optional[str]]] = []
    seen_ids: set[str] = set()
    closed: set[str] = set()
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                parts = raw_line.strip().split()
                if len(parts) < 2:
                    continue
                op, tid = parts[0], parts[1]
                tab_id = parts[2] if len(parts) >= 3 else None
                if op == "OPEN":
                    if tid not in seen_ids:
                        seen_ids.add(tid)
                        opened.append((tid, tab_id))
                elif op == "CLOSE":
                    closed.add(tid)
    except OSError:
        return []
    return [(tid, tab_id) for (tid, tab_id) in opened if tid not in closed]


def _parse_unclosed_ephemeral_targets(log_path: str) -> list[str]:
    """Read append-only OPEN/CLOSE records and return any unclosed CDP targetIds."""
    return [tid for (tid, _tab) in _parse_unclosed_ephemeral_entries(log_path)]


async def cleanup_ephemeral_targets(log_path: Optional[str], cdp_base_url: str) -> list[str]:
    """Force-close any ephemeral background CDP targets (and Electron tab entries) after a crash/timeout."""
    if not log_path:
        return []
    leftovers = _parse_unclosed_ephemeral_entries(log_path)
    if not leftovers:
        try:
            if os.path.exists(log_path):
                os.unlink(log_path)
        except OSError:
            pass
        return []

    closed_ids: list[str] = []
    base = str(cdp_base_url or "").strip().rstrip("/")
    if base.startswith("http"):
        try:
            import urllib.request as _ur
            from urllib.parse import urlparse as _urlparse
            import websockets as _ws

            def _discover_ws() -> tuple[Optional[str], Optional[str]]:
                bws = None
                ui_ws = None
                with _ur.urlopen(f"{base}/json/version", timeout=1.5) as resp:
                    ver = json.loads(resp.read().decode("utf-8", errors="replace"))
                    bws = ver.get("webSocketDebuggerUrl")
                with _ur.urlopen(f"{base}/json/list", timeout=1.5) as resp:
                    targets = json.loads(resp.read().decode("utf-8", errors="replace"))
                for t in targets:
                    if t.get("type") != "page":
                        continue
                    u = str(t.get("url") or "")
                    p = _urlparse(u)
                    if (
                        (p.scheme in ("http", "https") and p.netloc in ("localhost:5173", "127.0.0.1:5173") and p.path in ("", "/", "/index.html"))
                        or (p.scheme == "file" and os.path.normpath(p.path).endswith(os.path.join("dist", "index.html")))
                    ):
                        ui_ws = t.get("webSocketDebuggerUrl")
                        break
                return bws, ui_ws

            bws, ui_ws = await asyncio.to_thread(_discover_ws)
            if bws:
                async with _ws.connect(bws, open_timeout=1.5, close_timeout=1.0) as ws:
                    for idx, (tid, _tab_id) in enumerate(leftovers, start=1):
                        try:
                            await ws.send(json.dumps({
                                "id": idx,
                                "method": "Target.closeTarget",
                                "params": {"targetId": tid},
                            }))
                            await asyncio.wait_for(ws.recv(), timeout=1.5)
                            closed_ids.append(tid)
                        except Exception:
                            pass
            tab_ids_to_close = [tab_id for (_tid, tab_id) in leftovers if tab_id]
            if ui_ws and tab_ids_to_close:
                try:
                    async with _ws.connect(ui_ws, open_timeout=1.5, close_timeout=1.0) as uws:
                        for idx, tab_id in enumerate(tab_ids_to_close, start=1):
                            try:
                                expr = f"window.nexusNative.browser.command({json.dumps({'type': 'close-tab', 'tabId': tab_id})})"
                                await uws.send(json.dumps({
                                    "id": idx,
                                    "method": "Runtime.evaluate",
                                    "params": {"expression": expr, "awaitPromise": True, "returnByValue": True},
                                }))
                                await asyncio.wait_for(uws.recv(), timeout=1.5)
                            except Exception:
                                pass
                except Exception:
                    pass
        except Exception:
            pass
    try:
        if os.path.exists(log_path):
            os.unlink(log_path)
    except OSError:
        pass
    return closed_ids


class _ScratchpadWriter:
    """Append-only incremental run log under ~/.comex/harness/runs/ with per-run and aggregate caps."""

    def __init__(
        self,
        runs_dir: Optional[str] = None,
        *,
        max_run_bytes: int = HARNESS_SCRATCHPAD_MAX_BYTES,
        max_total_bytes: int = HARNESS_RUNS_MAX_TOTAL_BYTES,
    ) -> None:
        self._root = runs_dir or os.environ.get("COMEX_HARNESS_RUNS_DIR") or HARNESS_RUNS_DIR
        self._max_run_bytes = max(1024, int(max_run_bytes))
        self._max_total_bytes = max(self._max_run_bytes, int(max_total_bytes))
        self.path: Optional[str] = None
        self._fh = None
        self.chars_written = 0
        self.bytes_written = 0
        self.truncated = False
        try:
            os.makedirs(self._root, mode=0o700, exist_ok=True)
            _prune_old_runs(
                self._root,
                keep=HARNESS_RUNS_MAX_FILES,
                max_total_bytes=self._max_total_bytes,
            )
            fname = f"run_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.log"
            candidate = os.path.join(self._root, fname)
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            self._fh = os.fdopen(fd, "w", encoding="utf-8", errors="replace")
            self.path = candidate
        except OSError:
            self.path = None
            self._fh = None

    def write(self, text: str, prefix: str = "") -> None:
        if not text or self._fh is None or self.truncated:
            return
        try:
            payload = f"{prefix}{text}" if prefix else text
            encoded = payload.encode("utf-8", errors="replace")
            remaining = self._max_run_bytes - self.bytes_written
            if remaining <= 0:
                self._write_truncation_marker()
                return
            if len(encoded) > remaining:
                clipped = encoded[:remaining].decode("utf-8", errors="ignore")
                if clipped:
                    self._fh.write(clipped)
                    self.chars_written += len(clipped)
                    self.bytes_written += len(clipped.encode("utf-8", errors="replace"))
                self._write_truncation_marker()
                return
            self._fh.write(payload)
            self._fh.flush()
            self.chars_written += len(payload)
            self.bytes_written += len(encoded)
        except OSError:
            pass

    def _write_truncation_marker(self) -> None:
        if self.truncated or self._fh is None:
            return
        self.truncated = True
        try:
            note = f"\n[... scratchpad capped at {self._max_run_bytes} bytes ...]\n"
            self._fh.write(note)
            self._fh.flush()
        except OSError:
            pass

    def reset(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            self._fh.truncate(0)
            self._fh.flush()
        except OSError:
            pass
        self.chars_written = 0
        self.bytes_written = 0
        self.truncated = False

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            if self._root:
                _prune_old_runs(
                    self._root,
                    keep=HARNESS_RUNS_MAX_FILES,
                    max_total_bytes=self._max_total_bytes,
                )


def _prune_old_runs(
    root: str,
    keep: int = HARNESS_RUNS_MAX_FILES,
    max_total_bytes: int = HARNESS_RUNS_MAX_TOTAL_BYTES,
) -> None:
    """Best-effort file-count and aggregate-bytes retention bound for scratchpad logs."""
    try:
        entries = []
        total_bytes = 0
        for name in os.listdir(root):
            if not name.startswith("run_"):
                continue
            full = os.path.join(root, name)
            try:
                st = os.stat(full)
                entries.append((st.st_mtime, st.st_size, full))
                total_bytes += st.st_size
            except OSError:
                pass
        if len(entries) <= keep and total_bytes <= max_total_bytes:
            return
        entries.sort(key=lambda item: item[0])
        remaining = len(entries)
        for _, size, victim in entries:
            if remaining <= keep and total_bytes <= max_total_bytes:
                break
            try:
                os.unlink(victim)
                remaining -= 1
                total_bytes = max(0, total_bytes - size)
            except OSError:
                pass
    except OSError:
        pass


@dataclass(frozen=True)
class HarnessRunResult:
    """Result returned by :func:`execute_harness`."""

    output: str
    ok: bool
    executed: bool = True
    stderr: str = ""
    scratchpad_path: Optional[str] = None


def kill_harness_daemon(slot: str) -> None:
    """Terminate the harness daemon that belongs to this pool slot (best effort).

    The CLI is spawned in its own session and the work runs in a detached daemon, so killing the
    CLI alone leaves the daemon (and its tab attachment) behind. The daemon writes its pid to
    bu.pid in BH_RUNTIME_DIR, i.e. the slot directory.
    """
    try:
        with open(os.path.join(slot, "bu.pid"), "r", encoding="utf-8", errors="replace") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return  # no pid file, or not a pid: never guess a process to kill
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, ValueError, OSError):
        pass  # already gone or not ours


def truncate_harness_output(out: str, scratchpad_path: Optional[str] = None) -> str:
    """Keep the head and the tail of a long harness run (the tail usually holds the error)."""
    if len(out) <= HARNESS_OUTPUT_MAX_CHARS:
        return out
    cut = len(out) - HARNESS_OUTPUT_MAX_CHARS
    if scratchpad_path:
        banner = (
            f"\n... [{cut} characters cut (total {len(out)}); "
            f"full output saved to {scratchpad_path}] ...\n"
        )
    else:
        banner = f"\n... [{cut} characters cut] ...\n"
    return out[:HARNESS_OUTPUT_HEAD_CHARS] + banner + out[-HARNESS_OUTPUT_TAIL_CHARS:]


def build_harness_script(
    target_id: str,
    code: str,
    helpers_preamble: str = HARNESS_HELPERS,
) -> str:
    """Build the stdin Python script executed by the browser-harness CLI."""
    return (
        f"from browser_harness import helpers as _h; _t = {target_id!r}; "
        "_h._send({'meta': 'set_session', "
        "'session_id': cdp('Target.attachToTarget', targetId=_t, flatten=True)['sessionId'], 'target_id': _t})\n"
        + helpers_preamble
        + f"exec(compile({code!r}, '<harness>', 'exec'), globals())\n"
    )


async def _drain_stream_turn(
    stream: Optional[asyncio.StreamReader],
    carry: dict[str, Any],
    collector: _BoundedStreamBuffer,
    sentinel_prefix: str,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
    *,
    expect_rc: bool = False,
    turn_meta: Optional[dict[str, Any]] = None,
) -> tuple[bool, Optional[int]]:
    """Drain one framed turn from a persistent warm worker pipe until ``sentinel_prefix``."""
    if stream is None:
        return False, None
    decoder = carry.setdefault("decoder", codecs.getincrementaldecoder("utf-8")(errors="replace"))
    pending = carry.get("buf", "")

    def _consume_line(line: str) -> Optional[tuple[bool, Optional[int]]]:
        stripped = line.rstrip("\r")
        if expect_rc and stripped.startswith(sentinel_prefix):
            raw_rc = stripped[len(sentinel_prefix):]
            if raw_rc == WARM_PRE_EXEC_TRANSPORT_TAG:
                if turn_meta is not None:
                    turn_meta["pre_exec_transport"] = True
                return True, 1
            try:
                return True, int(raw_rc)
            except ValueError:
                return True, 0
        if not expect_rc and stripped == sentinel_prefix:
            return True, 0
        if on_progress is not None and stripped.startswith(PROGRESS_PREFIX):
            raw_json = stripped[len(PROGRESS_PREFIX):]
            try:
                payload = json.loads(raw_json)
            except Exception:
                collector.append(line + "\n")
                return None
            if isinstance(payload, dict):
                on_progress(payload)
                return None
        collector.append(line + "\n")
        return None

    while True:
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            done = _consume_line(line)
            if done is not None:
                carry["buf"] = pending
                return done

        if (
            len(pending) >= 65536
            and not PROGRESS_PREFIX.startswith(pending[:len(PROGRESS_PREFIX)])
            and not sentinel_prefix.startswith(pending[:len(sentinel_prefix)])
        ):
            collector.append(pending)
            pending = ""

        chunk = await stream.read(16384)
        if not chunk:
            tail = decoder.decode(b"", final=True)
            if tail:
                pending += tail
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                done = _consume_line(line)
                if done is not None:
                    carry["buf"] = pending
                    return done
            if pending:
                done = _consume_line(pending)
                if done is not None:
                    carry["buf"] = ""
                    return done
            carry["buf"] = ""
            return False, None
        text = decoder.decode(chunk, final=False)
        if text:
            pending += text


class _WarmSlotWorker:
    """Persistent warm Python worker bound to one pool slot and event loop."""

    def __init__(
        self,
        *,
        slot: str,
        python_bin: str,
        cdp_url: str,
        proc: asyncio.subprocess.Process,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.slot = slot
        self.python_bin = python_bin
        self.cdp_url = cdp_url
        self.proc = proc
        self.loop = loop
        self.stdout_carry: dict[str, Any] = {}
        self.stderr_carry: dict[str, Any] = {}


_WARM_WORKERS: dict[str, _WarmSlotWorker] = {}


def _resolve_warm_python(
    bh_bin: str,
    *,
    warm: Optional[bool],
    warm_python_bin: Optional[str],
) -> Optional[str]:
    """Return the Python interpreter for warm mode, or None to use the cold subprocess path."""
    if warm is False:
        return None
    if warm_python_bin:
        return warm_python_bin if os.path.exists(warm_python_bin) else None
    if os.environ.get("COMEX_WARM_HARNESS", "1") == "0" and warm is not True:
        return None
    try:
        with open(bh_bin, "r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline(256).strip()
    except OSError:
        return None
    if os.path.basename(bh_bin) == "browser-harness" and first_line.startswith("#!"):
        interp = first_line[2:].strip().split()[0]
        if interp and os.path.exists(interp) and "python" in os.path.basename(interp).lower():
            return interp
    if warm is True:
        import sys as _sys
        return _sys.executable
    return None


async def _discard_warm_worker(slot: str, *, kill_daemon: bool = False) -> None:
    worker = _WARM_WORKERS.pop(slot, None)
    if worker is None:
        return
    proc = worker.proc
    if getattr(proc, "pid", None):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    if kill_daemon:
        had_pid = os.path.exists(os.path.join(slot, "bu.pid"))
        kill_harness_daemon(slot)
        if had_pid:
            await asyncio.sleep(0.05)
    try:
        if worker.loop is asyncio.get_running_loop():
            await proc.wait()
    except BaseException:
        pass


async def _get_or_start_warm_worker(
    *,
    slot: str,
    python_bin: str,
    run_env: dict[str, str],
    startup_timeout: float,
) -> _WarmSlotWorker:
    cur_loop = asyncio.get_running_loop()
    cur_cdp = run_env.get("BU_CDP_URL", "")
    existing = _WARM_WORKERS.get(slot)
    if existing is not None:
        if (
            existing.loop is cur_loop
            and existing.python_bin == python_bin
            and existing.cdp_url == cur_cdp
            and existing.proc.returncode is None
        ):
            return existing
        await _discard_warm_worker(slot, kill_daemon=(existing.cdp_url != cur_cdp))

    os.makedirs(slot, mode=0o700, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        python_bin,
        "-u",
        WARM_WORKER_PATH,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=run_env,
        start_new_session=True,
    )
    worker = _WarmSlotWorker(
        slot=slot,
        python_bin=python_bin,
        cdp_url=cur_cdp,
        proc=proc,
        loop=cur_loop,
    )
    startup_out = _BoundedStreamBuffer()
    startup_err = _BoundedStreamBuffer()
    err_task = asyncio.create_task(_drain_stream(proc.stderr, startup_err))
    try:
        ok_ready, _ = await asyncio.wait_for(
            _drain_stream_turn(
                proc.stdout,
                worker.stdout_carry,
                startup_out,
                WARM_READY_LINE,
                expect_rc=False,
            ),
            timeout=max(0.2, startup_timeout),
        )
        err_task.cancel()
        await asyncio.gather(err_task, return_exceptions=True)
        if not ok_ready or proc.returncode is not None:
            detail = (startup_err.render() + "\n" + startup_out.render()).strip()
            raise RuntimeError(f"Warm worker exited during startup: {detail}")
    except BaseException:
        err_task.cancel()
        await asyncio.gather(err_task, return_exceptions=True)
        if getattr(proc, "pid", None):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except BaseException:
            pass
        raise
    _WARM_WORKERS[slot] = worker
    return worker


async def execute_harness(
    *,
    bh_bin: str,
    target_id: str,
    code: str,
    env: dict[str, str],
    slots: asyncio.Queue = HARNESS_SLOTS,
    timeout_s: int = 90,
    deadline_mono: Optional[float] = None,
    inactivity_timeout_s: float = HARNESS_INACTIVITY_TIMEOUT_S,
    on_progress: Optional[Callable[[dict[str, Any]], Any]] = None,
    scratch_dir: Optional[str] = None,
    max_scratch_bytes: int = HARNESS_SCRATCHPAD_MAX_BYTES,
    max_total_scratch_bytes: int = HARNESS_RUNS_MAX_TOTAL_BYTES,
    helpers_preamble: str = HARNESS_HELPERS,
    warm: Optional[bool] = None,
    warm_python_bin: Optional[str] = None,
) -> HarnessRunResult:
    """Run user harness Python inside a pooled browser-harness slot."""
    if not os.path.exists(bh_bin):
        return HarnessRunResult(
            output="Error: the browser-harness command is not installed (expected ~/.local/bin/browser-harness).",
            ok=False,
            executed=False,
        )

    script = build_harness_script(target_id, code, helpers_preamble=helpers_preamble)
    now_mono = time.monotonic()
    wait_budget = max(0.01, deadline_mono - now_mono) if deadline_mono is not None else 60.0
    try:
        slot = await asyncio.wait_for(slots.get(), timeout=wait_budget)
    except asyncio.TimeoutError:
        return HarnessRunResult(
            output=f"Error: no free harness slot within {wait_budget:.0f}s; other agents are still running.",
            ok=False,
            executed=False,
        )

    wall_cap = float(max(5, min(int(timeout_s), 300)))
    start_mono = time.monotonic()
    hard_deadline = start_mono + wall_cap
    if deadline_mono is not None:
        hard_deadline = min(hard_deadline, float(deadline_mono))
    eff_inactivity_s = max(0.05, float(inactivity_timeout_s))

    run_env = dict(env)
    run_env["BH_RUNTIME_DIR"] = run_env["BH_TMP_DIR"] = slot
    run_env["HARNESS_REPO_ROOT"] = HARNESS_REPO_ROOT
    ephemeral_targets_log = os.path.join(slot, f"ephemeral_targets_{uuid.uuid4().hex[:8]}.log")
    run_env["HARNESS_EPHEMERAL_TARGETS_LOG"] = ephemeral_targets_log
    run_env["HARNESS_DEADLINE_EPOCH"] = str(time.time() + max(0.0, hard_deadline - start_mono))
    scratch = _ScratchpadWriter(
        runs_dir=scratch_dir,
        max_run_bytes=max_scratch_bytes,
        max_total_bytes=max_total_scratch_bytes,
    )
    if scratch.path:
        run_env["HARNESS_SCRATCHPAD_PATH"] = scratch.path
        run_env["HARNESS_SCRATCHPAD_MAX_BYTES"] = str(scratch._max_run_bytes)
    out, stderr_out, ok = "", "", False
    progress_tasks: list[asyncio.Task] = []
    warm_python = _resolve_warm_python(bh_bin, warm=warm, warm_python_bin=warm_python_bin)
    try:
        if hard_deadline <= start_mono:
            return HarnessRunResult(
                output=(
                    "Error: the harness code did not finish within 0s and was stopped. "
                    "Work it already did on the page stays done."
                ),
                ok=False,
                executed=True,
                scratchpad_path=scratch.path,
            )

        for attempt in range(2):
            stdout_buf = _BoundedStreamBuffer(on_append=lambda text: scratch.write(text))
            stderr_buf = _BoundedStreamBuffer(on_append=lambda text: scratch.write(text, prefix="[stderr] "))
            last_progress_mono = time.monotonic()
            progress_event = asyncio.Event()
            turn_meta: dict[str, Any] = {}

            def _handle_progress(payload: dict[str, Any]) -> None:
                nonlocal last_progress_mono
                # Separate UI telemetry (page_info, diagnostic cdp) from watchdog-reset signals:
                # only verified goto_fast(), js(), and explicit progress() calls reset inactivity.
                kind = payload.get("kind")
                op_name = payload.get("op")
                resets_watchdog = bool(payload.get("watchdog_reset")) and (
                    (kind == "milestone" and op_name in (None, "progress", "goto_fast"))
                    or (kind == "op" and op_name in WATCHDOG_OP_NAMES)
                )
                if resets_watchdog:
                    last_progress_mono = time.monotonic()
                    progress_event.set()
                if on_progress is not None:
                    try:
                        maybe = on_progress(payload)
                        if inspect.isawaitable(maybe):
                            progress_tasks.append(asyncio.create_task(maybe))
                    except Exception:
                        pass

            worker: Optional[_WarmSlotWorker] = None
            if warm_python is not None:
                try:
                    worker = await _get_or_start_warm_worker(
                        slot=slot,
                        python_bin=warm_python,
                        run_env=run_env,
                        startup_timeout=min(10.0, max(0.5, hard_deadline - time.monotonic())),
                    )
                except asyncio.TimeoutError:
                    out = (
                        f"Error: the harness code did not finish within {max(0.0, hard_deadline - start_mono):.0f}s and was stopped. "
                        "Work it already did on the page stays done."
                    )
                    return HarnessRunResult(
                        output=truncate_harness_output(out, scratchpad_path=scratch.path),
                        ok=False,
                        executed=True,
                        scratchpad_path=scratch.path,
                    )
                except Exception:
                    # Transparently fall back to cold CLI path if warm startup fails for non-timeout reasons.
                    worker = None

            if worker is not None:
                proc = worker.proc
                turn_id = uuid.uuid4().hex[:12]
                stdout_sentinel = f"{WARM_RUN_END_PREFIX}{turn_id}:"
                stderr_sentinel = f"{WARM_RUN_END_PREFIX}{turn_id}"
                req_payload = json.dumps({
                    "run_id": turn_id,
                    "target_id": target_id,
                    "code": code,
                    "helpers_preamble": helpers_preamble,
                    "env": {
                        k: run_env[k]
                        for k in (
                            "HARNESS_SCRATCHPAD_PATH",
                            "HARNESS_SCRATCHPAD_MAX_BYTES",
                            "HARNESS_EPHEMERAL_TARGETS_LOG",
                            "HARNESS_DEADLINE_EPOCH",
                            "HARNESS_REPO_ROOT",
                            "BU_CDP_URL",
                            "BH_RUNTIME_DIR",
                            "BH_TMP_DIR",
                        )
                        if k in run_env
                    },
                }) + "\n"
                stdout_task = asyncio.create_task(
                    _drain_stream_turn(
                        proc.stdout,
                        worker.stdout_carry,
                        stdout_buf,
                        stdout_sentinel,
                        on_progress=_handle_progress,
                        expect_rc=True,
                        turn_meta=turn_meta,
                    )
                )
                stderr_task = asyncio.create_task(
                    _drain_stream_turn(
                        proc.stderr,
                        worker.stderr_carry,
                        stderr_buf,
                        stderr_sentinel,
                        on_progress=None,
                        expect_rc=False,
                    )
                )
                reader_tasks: tuple[asyncio.Task, ...] = (stdout_task, stderr_task)

                async def _run_and_drain() -> int:
                    assert proc.stdin is not None
                    try:
                        proc.stdin.write(req_payload.encode("utf-8"))
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        turn_meta["stdin_write_failed"] = True
                    (out_ok, rc_val), (err_ok, _) = await asyncio.gather(stdout_task, stderr_task)
                    turn_meta["out_ok"] = bool(out_ok and err_ok)
                    if not out_ok or not err_ok or rc_val is None:
                        # Worker exited/crashed unexpectedly mid-turn: evict from slot cache.
                        _WARM_WORKERS.pop(slot, None)
                        try:
                            proc_rc = await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except Exception:
                            proc_rc = 1
                        return proc_rc if proc_rc else 1
                    return int(rc_val)
            else:
                proc = await asyncio.create_subprocess_exec(
                    bh_bin,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=run_env,
                    start_new_session=True,
                )
                stdout_task = asyncio.create_task(_drain_stream(proc.stdout, stdout_buf, on_progress=_handle_progress))
                stderr_task = asyncio.create_task(_drain_stream(proc.stderr, stderr_buf, on_progress=None))
                reader_tasks = (stdout_task, stderr_task)

                async def _run_and_drain() -> int:
                    await _write_stdin_and_close(proc, script.encode())
                    await asyncio.gather(stdout_task, stderr_task)
                    return await proc.wait()

            last_progress_mono = time.monotonic()
            run_task = asyncio.create_task(_run_and_drain())
            timeout_reason: Optional[tuple[str, float]] = None
            try:
                while not run_task.done():
                    now = time.monotonic()
                    rem_hard = hard_deadline - now
                    rem_inact = (last_progress_mono + eff_inactivity_s) - now
                    if rem_hard <= 0:
                        timeout_reason = ("hard", max(0.0, hard_deadline - start_mono))
                        break
                    if rem_inact <= 0:
                        timeout_reason = ("inactivity", eff_inactivity_s)
                        break
                    wait_for_s = min(rem_hard, rem_inact)
                    progress_event.clear()
                    prog_wait = asyncio.create_task(progress_event.wait())
                    await asyncio.wait(
                        {run_task, prog_wait},
                        timeout=wait_for_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not prog_wait.done():
                        prog_wait.cancel()
                        await asyncio.gather(prog_wait, return_exceptions=True)

                if timeout_reason is not None:
                    _WARM_WORKERS.pop(slot, None)
                    run_task.cancel()
                    await _terminate_subprocess(proc, slot, reader_tasks)
                    await asyncio.gather(run_task, return_exceptions=True)
                    stderr_out = stderr_buf.render().strip()
                    kind, secs = timeout_reason
                    partial_note = (
                        f" Partial output saved to {scratch.path}."
                        if scratch.path and scratch.chars_written > 0
                        else ""
                    )
                    if kind == "inactivity":
                        out = (
                            f"Error: the harness made no meaningful progress for {secs:.1f}s and was stopped "
                            f"(arbitrary stdout alone does not reset inactivity). Work it already did on the page stays done.{partial_note}"
                        )
                    else:
                        out = (
                            f"Error: the harness code did not finish within {secs:.0f}s and was stopped. "
                            f"Work it already did on the page stays done.{partial_note}"
                        )
                    break

                rc = await run_task
                pre_exec_dropped = bool(
                    turn_meta.get("pre_exec_transport")
                    or (
                        turn_meta.get("stdin_write_failed")
                        and not turn_meta.get("out_ok")
                        and not stdout_buf.render()
                        and not stderr_buf.render()
                    )
                )
                if attempt == 0 and worker is not None and pre_exec_dropped and (hard_deadline - time.monotonic()) > 0.05:
                    if progress_tasks:
                        await asyncio.gather(*progress_tasks, return_exceptions=True)
                        progress_tasks.clear()
                    scratch.reset()
                    await _discard_warm_worker(slot, kill_daemon=True)
                    continue

                stdout_text = stdout_buf.render().strip()
                stderr_out = stderr_buf.render().strip()
                combined = stdout_text if not stderr_out else (
                    f"{stdout_text}\n{stderr_out}".strip() if stdout_text else stderr_out
                )
                ok = rc == 0
                if not ok:
                    out = f"Error: the harness code failed (exit code {rc}).\n{combined}"
                else:
                    out = combined
                break
            except BaseException:
                _WARM_WORKERS.pop(slot, None)
                run_task.cancel()
                await _terminate_subprocess(proc, slot, reader_tasks)
                await asyncio.gather(run_task, return_exceptions=True)
                raise
            finally:
                if progress_tasks:
                    await asyncio.gather(*progress_tasks, return_exceptions=True)
                    progress_tasks.clear()
        scratch.close()
    finally:
        scratch.close()
        await cleanup_ephemeral_targets(
            ephemeral_targets_log,
            run_env.get("BU_CDP_URL", "http://127.0.0.1:9222"),
        )
        slots.put_nowait(slot)

    return HarnessRunResult(
        output=truncate_harness_output(out, scratchpad_path=scratch.path),
        ok=ok,
        executed=True,
        stderr=stderr_out,
        scratchpad_path=scratch.path,
    )
