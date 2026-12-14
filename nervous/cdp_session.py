"""
Comex Browser Nervous System — Stage C: Per-Tab CDP Session & Controlled Mutation Plane.

Encapsulates per-tab WebSocket CDP sessions, ordered event queues with sequence
barriers, explicit DOM object resolution, Method E verification on bound remote
objects, and closed-loop execution through ActuatorGate.
"""

from __future__ import annotations

import asyncio
from collections import deque
import inspect
import json
import logging
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from comex_mcp.settle import (
    EffectEvent,
    IGNORABLE_RESOURCE_TYPES,
    LONG_REQUEST_IGNORE_S,
    PeriodicNoiseFilter,
)

from .actuator_gate import ActuatorGate, GateResult
from .executor import SelectorClickExecutor
from .method_e import METHOD_E_CHECK_FUNC
from .policy_registry import OverlayPolicyMatcher, PolicyRegistry, ReflexActionRouter, SafeOverlayHandler
from .target_binding import BindingFailureReason, TargetBinding
from .world_state import BrowserState, WorldStateTracker

logger = logging.getLogger("comex.nervous.cdp_session")

_EFFECT_WORLD_NAME = "comex_effects_v1"
_EFFECT_BINDING_NAME = "__comexEffectPush"
_MAX_DIRTY_ROOTS = 64

_EFFECT_OBSERVER_JS = r"""(() => {
  if (globalThis.__comexEffectInstalled) return;
  globalThis.__comexEffectInstalled = true;
  const bindingName = "__comexEffectPush";
  const docTag = Math.random().toString(36).slice(2, 7) + ":";
  const nodeIds = new WeakMap();
  const nodesById = new Map();
  let nextId = 1;
  function keyFor(node) {
    if (!node || (node.nodeType !== 1 && node.nodeType !== 3)) return "";
    let id = nodeIds.get(node);
    if (!id) {
      id = docTag + (nextId++);
      nodeIds.set(node, id);
      nodesById.set(id, node);
      if (nodesById.size > 4000) {
        const oldest = nodesById.keys().next().value;
        nodesById.delete(oldest);
      }
    }
    return id;
  }
  globalThis.__comexResolveLocalNode = (id) => nodesById.get(id) || null;

  let dirty = new Set();
  let overflow = 0;
  let kinds = new Set();
  let nonStyleMut = false;
  let styleOnlyMut = false;
  let busyCount = 0;
  let props = {};
  let scheduled = false;

  function checkBusy(node) {
    if (!node || node.nodeType !== 1) return false;
    try {
      const role = node.getAttribute && node.getAttribute("role");
      const ariaBusy = node.getAttribute && node.getAttribute("aria-busy");
      if (role === "progressbar" || ariaBusy === "true") return true;
      if (node.classList && (node.classList.contains("skeleton") || node.classList.contains("spinner"))) return true;
    } catch (_) {}
    return false;
  }

  function scanBusyCount() {
    try {
      return document.querySelectorAll('[role="progressbar"], [aria-busy="true"], .skeleton').length;
    } catch (_) {
      return 0;
    }
  }

  function addDirty(node) {
    const k = keyFor(node);
    if (!k) return;
    if (dirty.size < 64) dirty.add(k);
    else overflow++;
  }

  function scheduleFlush() {
    if (scheduled) return;
    scheduled = true;
    queueMicrotask(() => {
      scheduled = false;
      const fn = globalThis[bindingName];
      if (typeof fn !== "function") {
        dirty.clear(); overflow = 0; kinds.clear(); nonStyleMut = false; styleOnlyMut = false; props = {};
        return;
      }
      const curBusy = scanBusyCount();
      const busyDelta = curBusy !== busyCount;
      busyCount = curBusy;
      const payload = {
        kinds: Array.from(kinds),
        dirty: Array.from(dirty),
        overflow: overflow,
        styleOnly: Boolean(styleOnlyMut && !nonStyleMut && kinds.has("mutation") && kinds.size === 1),
        busy: curBusy > 0,
        busyDelta: busyDelta,
        props: props,
      };
      dirty.clear();
      overflow = 0;
      kinds.clear();
      nonStyleMut = false;
      styleOnlyMut = false;
      props = {};
      try { fn(JSON.stringify(payload)); } catch (_) {}
    });
  }

  const mo = new MutationObserver((records) => {
    let sawReal = false;
    for (let i = 0; i < records.length; i++) {
      const m = records[i];
      if (m.type === "attributes" && m.attributeName === "data-comex-mcp-ref") continue;
      if (m.type === "attributes" && m.attributeName === "style") {
        styleOnlyMut = true;
        addDirty(m.target);
        sawReal = true;
        continue;
      }
      nonStyleMut = true;
      sawReal = true;
      addDirty(m.target);
      if (m.addedNodes) {
        for (let j = 0; j < m.addedNodes.length && j < 16; j++) {
          const an = m.addedNodes[j];
          addDirty(an);
          if (checkBusy(an)) busyCount = Math.max(busyCount, 1);
        }
      }
    }
    if (sawReal) {
      kinds.add("mutation");
      scheduleFlush();
    }
  });

  function startObserver() {
    const root = document.documentElement || document;
    if (!root) return;
    try {
      mo.observe(root, { childList: true, subtree: true, attributes: true, characterData: true });
    } catch (_) {}
  }
  startObserver();
  if (!document.documentElement) {
    document.addEventListener("DOMContentLoaded", startObserver, { once: true });
  }

  function recordProp(el) {
    if (!el || el.nodeType !== 1) return;
    try {
      if ("value" in el && typeof el.value === "string") props.value = el.value.slice(0, 200);
      if ("checked" in el && typeof el.checked === "boolean") props.checked = el.checked;
      if ("selectedIndex" in el && typeof el.selectedIndex === "number") props.selectedIndex = el.selectedIndex;
      if ("open" in el && typeof el.open === "boolean") props.open = el.open;
    } catch (_) {}
  }

  for (const evtName of ["input", "change"]) {
    document.addEventListener(evtName, (e) => {
      const t = e.target;
      if (evtName === "change" && t && t.nodeType === 1) {
        const tag = t.tagName;
        const typ = (t.type || "").toLowerCase();
        const isText = tag === "TEXTAREA" || (tag === "INPUT" && !/^(checkbox|radio|file|range|color|date|time|datetime-local|month|week)$/.test(typ));
        if (isText && document.activeElement !== t) return;
      }
      kinds.add(evtName);
      addDirty(t);
      recordProp(t);
      scheduleFlush();
    }, { capture: true, passive: true });
  }
  document.addEventListener("scroll", (e) => {
    kinds.add("scroll");
    const target = (e.target === document || !e.target) ? (document.documentElement || document.body) : e.target;
    addDirty(target);
    props.scrollX = globalThis.scrollX || 0;
    props.scrollY = globalThis.scrollY || 0;
    scheduleFlush();
  }, { capture: true, passive: true });
})();"""


class SessionEffectFeed:
    """Real-clock EffectFeed backed by TabSessionContext CDP & binding notifications."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._seq = 0
        self._events: deque[EffectEvent] = deque(maxlen=2000)
        self._inflight: Dict[str, Tuple[float, str]] = {}
        self._busy_frames: Dict[str, bool] = {}
        self._wakeup = asyncio.Event()
        self.noise_filter = PeriodicNoiseFilter()
        self.last_props: Dict[str, Any] = {}

    def now(self) -> float:
        return self._clock()

    def current_seq(self) -> int:
        return self._seq

    def push(
        self,
        kind: str,
        *,
        frame_id: str = "main",
        dirty: Iterable[str] = (),
        overflow: int = 0,
        meta: Optional[Dict[str, Any]] = None,
    ) -> EffectEvent:
        ts = self._clock()
        self._seq += 1
        m = dict(meta or {})
        ev = EffectEvent(
            seq=self._seq,
            t=ts,
            frame_id=frame_id,
            kind=kind,
            dirty=tuple(dirty),
            overflow=int(overflow),
            meta=m,
        )
        self._events.append(ev)
        if kind == "net_start":
            rid = str(m.get("request_id") or f"req-{self._seq}")
            rtype = str(m.get("resource_type") or "Other")
            if rtype not in IGNORABLE_RESOURCE_TYPES:
                self._inflight[rid] = (ts, rtype)
        elif kind == "net_done":
            rid = str(m.get("request_id") or "")
            self._inflight.pop(rid, None)
        elif kind == "busy":
            self._busy_frames[frame_id] = bool(m.get("active", False))
        elif kind == "nav":
            self._busy_frames.clear()
            self._inflight.clear()
        self._wakeup.set()
        return ev

    def events_since(self, seq0: int) -> List[EffectEvent]:
        return [e for e in self._events if e.seq > seq0]

    def events_before(self, t0: float, lookback_s: float) -> List[EffectEvent]:
        lo = t0 - lookback_s
        return [e for e in self._events if lo <= e.t < t0]

    def has_dialog_since(self, seq0: int) -> Optional[Dict[str, Any]]:
        for e in self._events:
            if e.seq > seq0 and e.kind == "dialog":
                return dict(e.meta)
        return None

    def has_nav_since(self, seq0: int) -> Optional[EffectEvent]:
        for e in self._events:
            if e.seq > seq0 and e.kind in ("nav", "nav_same_doc"):
                return e
        return None

    def has_new_doc_since(self, seq0: int) -> bool:
        return any(e.seq > seq0 and e.kind == "nav" for e in self._events)

    def net_idle(self, t0: float, now: float) -> bool:
        stale = [rid for rid, (rt, _) in self._inflight.items() if (now - rt) >= LONG_REQUEST_IGNORE_S]
        for rid in stale:
            self._inflight.pop(rid, None)
        for req_t, _ in self._inflight.values():
            if req_t >= t0 - 1e-9:
                return False
        return True

    def busy_present(self, seq0: int) -> bool:
        return any(self._busy_frames.values())

    async def wait_event(self, timeout_s: float) -> bool:
        self._wakeup.clear()
        if timeout_s <= 0:
            return False
        try:
            await asyncio.wait_for(self._wakeup.wait(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            return False

# Bounds the links returned by extract_read_only (each link is capped at ~400 chars)
MAX_EXTRACT_LINKS = 60

# Attribute used to give page elements stable numeric references ("refs") agents can act on.
REF_ATTRIBUTE = "data-comex-ref"


_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "auth", "authorization", "key", "api_key", "apikey",
    "secret", "password", "passwd", "pwd", "sig", "signature", "code", "session", "jwt",
})

_STALE_NODE_MARKERS = (
    "no node with given id",
    "could not find node",
    "node is detached",
    "not attached to the dom",
    "stale",
    "cannot find context with specified id",
    "does not belong to the document",
    "could not resolve vspc backendnodeid",
)


def _is_stale_backend_error(exc_or_msg: Any) -> bool:
    msg = str(exc_or_msg or "").lower()
    return any(tok in msg for tok in _STALE_NODE_MARKERS)


def _sanitize_failed_xhr_url(raw_url: str, max_len: int = 180) -> str:
    if not raw_url:
        return ""
    try:
        p = urlparse(raw_url)
        if not p.query:
            return raw_url[:max_len]
        pairs = []
        for k, v in parse_qsl(p.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                pairs.append((k, "REDACTED"))
            else:
                pairs.append((k, v[:40]))
        rebuilt = urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(pairs), ""))
        return rebuilt[:max_len]
    except Exception:
        return raw_url[:max_len]


def ref_selector(ref: Any) -> str:
    """CSS selector for an element ref assigned by inspect_elements/find_by_text."""
    return f'[{REF_ATTRIBUTE}="{int(ref)}"]'


# Shared in-page helpers for numbered element inspection. Refs are kept on the element and
# numbered from a per-document counter, so re-inspecting a page keeps existing numbers stable.
_REF_HELPERS_JS = (
    "const INTERACTIVE_SELECTOR = 'a[href], button, input:not([type=hidden]), select, textarea, summary,"
    " [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=radio], [role=option],"
    " [role=switch], [role=combobox], [role=searchbox], [role=textbox], [contenteditable=true], [tabindex=\"0\"]';"
    "const isVisible = (el) => {"
    "  const r = el.getBoundingClientRect();"
    "  if (r.width < 1 || r.height < 1) return false;"
    # Accessibility-only labels are parked far off-screen (left: -10000px): no scroll can ever reach them
    "  if (r.right + window.scrollX <= 0 || r.bottom + window.scrollY <= 0) return false;"
    "  const cs = window.getComputedStyle(el);"
    "  return cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0';"
    "};"
    "const clean = (s, n) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);"
    "const labelOf = (el) => {"
    "  const byId = el.id ? document.querySelector(`label[for=\"${CSS.escape(el.id)}\"]`) : null;"
    "  const img = el.querySelector ? el.querySelector('img[alt]') : null;"
    "  const titled = el.querySelector ? el.querySelector('[title], [aria-label]') : null;"
    "  return clean(el.getAttribute('aria-label') || el.innerText || (byId && byId.innerText) ||"
    "    el.getAttribute('placeholder') || el.getAttribute('title') || (img && img.alt) ||"
    "    (titled && (titled.getAttribute('aria-label') || titled.getAttribute('title'))) || el.value || el.name || '', 100);"
    "};"
    "const kindOf = (el) => {"
    "  const role = el.getAttribute('role'); if (role) return role;"
    "  const tag = el.tagName.toLowerCase();"
    "  if (tag === 'a') return 'link';"
    "  if (tag === 'select') return 'dropdown';"
    "  if (tag === 'textarea' || el.isContentEditable) return 'textbox';"
    "  if (tag === 'input') {"
    "    const t = (el.type || 'text').toLowerCase();"
    "    if (['submit', 'button', 'reset', 'image'].includes(t)) return 'button';"
    "    if (['checkbox', 'radio'].includes(t)) return t;"
    "    return t === 'search' ? 'searchbox' : (t === 'text' ? 'textbox' : t + ' input');"
    "  }"
    "  return tag;"
    "};"
    f"const REF_ATTR = '{REF_ATTRIBUTE}';"
    "const refOf = (el) => {"
    "  let ref = el.getAttribute(REF_ATTR);"
    "  if (!ref) { window.__comexRefSeq = (window.__comexRefSeq || 0) + 1; ref = String(window.__comexRefSeq); el.setAttribute(REF_ATTR, ref); }"
    "  return Number(ref);"
    "};"
    "const describe = (el) => {"
    "  const item = { ref: refOf(el), kind: kindOf(el), label: labelOf(el), tag: el.tagName.toLowerCase() };"
    "  item.selector = `[${REF_ATTR}=\"${item.ref}\"]`;"
    "  if (el.href) item.href = clean(el.href, 200);"
    "  if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {"
    "    if (el.value) item.value = clean(el.value, 60);"
    "    if (el.placeholder) item.placeholder = clean(el.placeholder, 60);"
    "  }"
    "  if (el.type === 'checkbox' || el.type === 'radio') item.checked = !!el.checked;"
    "  if (el.disabled || el.getAttribute('aria-disabled') === 'true') item.disabled = true;"
    "  return item;"
    "};"
)



class TabSessionContext:
    """
    Per-tab session context holding the target's dedicated WorldStateTracker,
    ordered event-processing queue, ActuatorGate, and SelectorClickExecutor.
    """

    def __init__(
        self,
        tab_id: str,
        target_id: str,
        cdp_client: Any,
        main_frame_id: Optional[str] = None,
        worker_id: Optional[str] = None,
        action_lock: Optional[asyncio.Lock] = None,
    ) -> None:
        self.tab_id = tab_id
        self.target_id = target_id
        self.worker_id = worker_id
        self.cdp = cdp_client
        self.main_frame_id = main_frame_id

        # Canonical per-tab lock: shared across all worker sessions targeting this tab.
        # Production invariant: all sessions targeting the same canonical Chromium target share the same lock.
        # Explicit lock injection is strictly reserved for controlled testing and isolation fixtures;
        # in production (and by default), the shared lock is always derived from the canonical target registry.
        canonical_id = extract_canonical_target_id(getattr(cdp_client, "ws_url", ""), target_id or tab_id)
        if action_lock is not None:
            self.action_lock = action_lock
        else:
            self.action_lock = get_canonical_tab_lock(canonical_id)

        # Wire notification handler if client supports it
        if hasattr(cdp_client, "set_notification_handler"):
            handler_res = cdp_client.set_notification_handler(self.on_cdp_notification)
            if asyncio.iscoroutine(handler_res):
                handler_res.close()

        # Dedicated per-tab nervous system components
        self.tracker = WorldStateTracker(tab_id=tab_id, target_ws_url=getattr(cdp_client, "ws_url", ""))
        self.executor = SelectorClickExecutor(self.cdp, self.tracker.state, tab_id=tab_id, target_id=target_id)
        self.policy_registry = PolicyRegistry()
        self.overlay_handler = SafeOverlayHandler(self.policy_registry, self)
        self.action_router = ReflexActionRouter(overlay_handler=self.overlay_handler)
        self.gate = ActuatorGate(self.tracker.state, self.executor, handler=self.action_router)
        self.matcher = OverlayPolicyMatcher(self.policy_registry, self.cdp)

        # Monotonic event sequence & barrier primitives
        self._rx_seq: int = 0
        self._processed_watermark: int = 0
        self._event_queue: asyncio.Queue[Tuple[int, str, Dict[str, Any]]] = asyncio.Queue()
        self._watermark_cond = asyncio.Condition()
        self._pump_task: Optional[asyncio.Task] = None
        self._running: bool = False

        # VSPC perception state & direct ref -> VspcElement index
        self._vspc_state: Optional[Any] = None
        self._vspc_ref_map: Dict[int, Any] = {}
        self._ref_table: Dict[int, Dict[str, Any]] = {}
        self._live_page_model: Optional[Any] = None
        self._last_healed_ref_id: Optional[int] = None

        # Geometry of the latest screenshot taken in this tab: coordinates are only valid against it
        self.last_viewport: Optional[Any] = None

        # Auto-answered JavaScript dialogs (see _auto_answer_dialog)
        self.last_dialog: Optional[Dict[str, Any]] = None
        self._dialog_tasks: set = set()
        self.on_dialog_mode: str = "auto"  # auto | accept | dismiss

        # EffectTracker + isolated world + bounded OOPIF plumbing
        self.effect_feed = SessionEffectFeed()
        self._world_contexts: Dict[int, str] = {}  # executionContextId -> frameId
        self._child_sessions: Set[str] = set()
        self._session_depth: Dict[str, int] = {}
        self._frame_to_session: Dict[str, str] = {}
        self._session_to_frame: Dict[str, str] = {}
        self._binding_scoped: bool = True
        self._effects_installed: bool = False

        # Passive failed-XHR / Fetch ring buffer + download notification timestamp
        self._recent_failed_xhr: deque[Dict[str, Any]] = deque(maxlen=5)
        self._xhr_requests: Dict[str, Tuple[str, str]] = {}
        self._last_download_event_ms: int = 0

    async def start(self) -> None:
        """Start the sequential event processing loop and isolated effect plumbing."""
        if self._running:
            return
        self._running = True
        self._pump_task = asyncio.create_task(self._process_events_loop())
        await self.ensure_effect_plumbing()

    async def ensure_effect_plumbing(self, session_id: Optional[str] = None) -> None:
        """Install Runtime.addBinding + isolated-world MutationObserver/event listeners cleanly."""
        if session_id is None and self._effects_installed:
            return
        try:
            await self.cdp.send(
                "Runtime.addBinding",
                {"name": _EFFECT_BINDING_NAME, "executionContextName": _EFFECT_WORLD_NAME},
                **({"session_id": session_id} if session_id else {}),
            )
        except Exception:
            self._binding_scoped = False
            try:
                await self.cdp.send(
                    "Runtime.addBinding",
                    {"name": _EFFECT_BINDING_NAME},
                    **({"session_id": session_id} if session_id else {}),
                )
            except Exception:
                pass
        try:
            await self.cdp.send(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": _EFFECT_OBSERVER_JS, "worldName": _EFFECT_WORLD_NAME},
                **({"session_id": session_id} if session_id else {}),
            )
        except Exception:
            try:
                await self.cdp.send(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": _EFFECT_OBSERVER_JS},
                    **({"session_id": session_id} if session_id else {}),
                )
            except Exception:
                pass
        try:
            tree = await self.cdp.send(
                "Page.getFrameTree",
                {},
                **({"session_id": session_id} if session_id else {}),
            )
            frames: List[str] = []

            def _collect(ft: Dict[str, Any]) -> None:
                if not isinstance(ft, dict):
                    return
                f = ft.get("frame") or {}
                if isinstance(f, dict) and f.get("id"):
                    frames.append(str(f["id"]))
                for c in ft.get("childFrames") or []:
                    _collect(c)

            if isinstance(tree, dict):
                _collect(tree.get("frameTree") or {})
            for fid in frames:
                try:
                    w = await self.cdp.send(
                        "Page.createIsolatedWorld",
                        {"frameId": fid, "worldName": _EFFECT_WORLD_NAME, "grantUniveralAccess": True},
                        **({"session_id": session_id} if session_id else {}),
                    )
                    ctx_id = w.get("executionContextId") if isinstance(w, dict) else None
                    if isinstance(ctx_id, int):
                        self._world_contexts[ctx_id] = fid
                        await self.cdp.send(
                            "Runtime.evaluate",
                            {"contextId": ctx_id, "expression": _EFFECT_OBSERVER_JS, "silent": True},
                            **({"session_id": session_id} if session_id else {}),
                        )
                except Exception:
                    pass
        except Exception:
            pass
        if session_id is None:
            self._effects_installed = True
            await self._enable_oopif_auto_attach(session_id=None)

    async def _enable_oopif_auto_attach(self, *, session_id: Optional[str] = None) -> None:
        """Enable filtered flattened Target.setAutoAttach (ignoring non-iframe/extension frames)."""
        filtered = {
            "autoAttach": True,
            "waitForDebuggerOnStart": False,
            "flatten": True,
            "filter": [{"type": "iframe", "exclude": False}],
        }
        kw: Dict[str, Any] = {"session_id": session_id} if session_id else {}
        try:
            await self.cdp.send("Target.setAutoAttach", filtered, **kw)
        except Exception:
            try:
                await self.cdp.send(
                    "Target.setAutoAttach",
                    {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                    **kw,
                )
            except Exception:
                pass

    async def stop(self) -> None:
        """Stop the event processing loop."""
        self._running = False
        if self._pump_task:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass

    def set_visual_cursor_hook(self, hook: Optional[Callable[[float, float, str, str], None]]) -> None:
        """Set or update the non-blocking visual cursor hook on the executor."""
        self.executor.set_visual_cursor_hook(hook)

    def on_cdp_notification(self, method: str, params: Dict[str, Any], session_id: Optional[str] = None) -> int:
        """
        Called synchronously by the WebSocket receive loop upon receiving a CDP event.
        Assigns a monotonically increasing sequence number and enqueues the event.
        Returns the assigned sequence number.
        """
        self._rx_seq += 1
        seq = self._rx_seq
        self._event_queue.put_nowait((seq, method, params))
        if method == "Page.javascriptDialogOpening":
            self._auto_answer_dialog(params, session_id=session_id)
        elif method == "Page.javascriptDialogClosed":
            self.effect_feed.push("dialog_closed", frame_id=session_id or "main")
        elif method == "Runtime.executionContextCreated":
            ctx = params.get("context") or {}
            if ctx.get("name") == _EFFECT_WORLD_NAME and isinstance(ctx.get("id"), int):
                fid = str((ctx.get("auxData") or {}).get("frameId") or session_id or "main")
                self._world_contexts[int(ctx["id"])] = fid
        elif method == "Runtime.executionContextDestroyed":
            cid = params.get("executionContextId")
            if isinstance(cid, int):
                self._world_contexts.pop(cid, None)
        elif method == "Runtime.executionContextsCleared":
            if session_id is None:
                self._world_contexts.clear()
        elif method == "Runtime.bindingCalled" and params.get("name") == _EFFECT_BINDING_NAME:
            cid = params.get("executionContextId")
            if (not self._binding_scoped) or (not self._world_contexts) or (cid in self._world_contexts):
                frame_id = self._world_contexts.get(cid, session_id or "main") if isinstance(cid, int) else (session_id or "main")
                try:
                    payload = json.loads(params.get("payload") or "{}")
                except Exception:
                    payload = {}
                if isinstance(payload, dict):
                    dirty = [str(x) for x in (payload.get("dirty") or [])]
                    overflow = int(payload.get("overflow") or 0)
                    style_only = bool(payload.get("styleOnly", False))
                    props = payload.get("props")
                    if isinstance(props, dict) and props:
                        self.effect_feed.last_props.update(props)
                    for k in (payload.get("kinds") or []):
                        k_str = str(k)
                        if k_str in ("input", "change"):
                            self.effect_feed.noise_filter.record_input_touch(dirty, self.effect_feed.now())
                        self.effect_feed.push(
                            k_str,
                            frame_id=frame_id,
                            dirty=dirty,
                            overflow=overflow,
                            meta={"style_only": style_only} if (k_str == "mutation" and style_only) else None,
                        )
                    if payload.get("busyDelta") or payload.get("busy"):
                        self.effect_feed.push(
                            "busy",
                            frame_id=frame_id,
                            meta={"active": bool(payload.get("busy"))},
                        )
        elif method == "Page.navigatedWithinDocument":
            self.effect_feed.push(
                "nav_same_doc",
                frame_id=str(params.get("frameId") or session_id or "main"),
                meta={"url": params.get("url", "")},
            )
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId") and session_id is None:
                self.effect_feed.noise_filter.reset()
                self.effect_feed.push("nav", frame_id=str(frame.get("id") or "main"), meta={"url": frame.get("url", "")})
        elif method == "Network.requestWillBeSent":
            req_id = str(params.get("requestId") or "")
            rtype = str(params.get("type") or "Other")
            if req_id and rtype in ("XHR", "Fetch"):
                req_obj = params.get("request") or {}
                self._xhr_requests[req_id] = (
                    str(req_obj.get("method") or "GET").upper()[:12],
                    str(req_obj.get("url") or ""),
                )
                if len(self._xhr_requests) > 200:
                    oldest_key = next(iter(self._xhr_requests))
                    self._xhr_requests.pop(oldest_key, None)
            self.effect_feed.push(
                "net_start",
                frame_id=str(params.get("frameId") or session_id or "main"),
                meta={"request_id": req_id, "resource_type": rtype},
            )
        elif method == "Network.responseReceived":
            req_id = str(params.get("requestId") or "")
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            rtype = str(params.get("type") or "")
            tracked = self._xhr_requests.get(req_id)
            if status >= 400 and (rtype in ("XHR", "Fetch") or tracked is not None):
                req_method = tracked[0] if tracked else "GET"
                raw_url = str(resp.get("url") or (tracked[1] if tracked else ""))
                self._recent_failed_xhr.append({
                    "method": req_method,
                    "url": _sanitize_failed_xhr_url(raw_url),
                    "status": status,
                    "status_text": str(resp.get("statusText") or "")[:60],
                    "ts_ms": int(time.time() * 1000),
                })
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            req_id = str(params.get("requestId") or "")
            if req_id:
                self._xhr_requests.pop(req_id, None)
            self.effect_feed.push(
                "net_done",
                frame_id=session_id or "main",
                meta={"request_id": req_id},
            )
        elif method in ("Page.downloadWillBegin", "Browser.downloadWillBegin"):
            self._last_download_event_ms = int(time.time() * 1000)
        elif method == "Target.attachedToTarget":
            child_sid = params.get("sessionId")
            tinfo = params.get("targetInfo") or {}
            ttype = str(tinfo.get("type") or "")
            turl = str(tinfo.get("url") or "")
            if child_sid and ttype == "iframe" and not turl.startswith(("chrome-extension://", "devtools://")):
                parent_depth = self._session_depth.get(session_id, 0) if session_id else 0
                next_depth = parent_depth + 1
                if next_depth <= 2 and len(self._child_sessions) < 5:
                    sid_str = str(child_sid)
                    self._child_sessions.add(sid_str)
                    self._session_depth[sid_str] = next_depth
                    fid = tinfo.get("openerFrameId") or tinfo.get("frameId")
                    if fid:
                        self._frame_to_session[str(fid)] = sid_str
                        self._session_to_frame[sid_str] = str(fid)
                    self._spawn_oopif_setup(sid_str, bool(params.get("waitingForDebugger")), depth=next_depth)
        elif method == "Target.detachedFromTarget":
            child_sid = params.get("sessionId")
            if child_sid:
                sid_str = str(child_sid)
                self._child_sessions.discard(sid_str)
                self._session_depth.pop(sid_str, None)
                old_fid = self._session_to_frame.pop(sid_str, None)
                if old_fid and self._frame_to_session.get(old_fid) == sid_str:
                    self._frame_to_session.pop(old_fid, None)
                for fid_k in [k for k, v in list(self._frame_to_session.items()) if v == sid_str]:
                    self._frame_to_session.pop(fid_k, None)
                for rnum in [
                    r for r, el in list(self._vspc_ref_map.items())
                    if (el.get("session_id") if isinstance(el, dict) else getattr(el, "session_id", None)) == sid_str
                ]:
                    self._vspc_ref_map.pop(rnum, None)
                    self._ref_table.pop(rnum, None)
        return seq

    def get_recent_failed_xhr(self, max_age_s: float = 15.0) -> List[Dict[str, Any]]:
        """Return recent 4xx/5xx XHR/Fetch failures within max_age_s (empty on happy paths)."""
        if not self._recent_failed_xhr:
            return []
        cutoff_ms = int((time.time() - max(0.0, float(max_age_s))) * 1000)
        return [dict(item) for item in self._recent_failed_xhr if int(item.get("ts_ms") or 0) >= cutoff_ms]

    def _spawn_oopif_setup(self, child_sid: str, waiting: bool, *, depth: int = 1) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _setup() -> None:
            try:
                await self.cdp.send("Page.enable", session_id=child_sid)
                await self.cdp.send("Runtime.enable", session_id=child_sid)
                try:
                    tree = await self.cdp.send("Page.getFrameTree", {}, session_id=child_sid)
                    rfid = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
                    if rfid:
                        self._frame_to_session[str(rfid)] = child_sid
                        self._session_to_frame[child_sid] = str(rfid)
                except Exception:
                    pass
                await self.ensure_effect_plumbing(session_id=child_sid)
                if depth < 2:
                    await self._enable_oopif_auto_attach(session_id=child_sid)
                if waiting:
                    await self.cdp.send("Runtime.runIfWaitingForDebugger", session_id=child_sid)
            except Exception:
                pass

        task = loop.create_task(_setup())
        self._dialog_tasks.add(task)
        task.add_done_callback(self._dialog_tasks.discard)

    def _auto_answer_dialog(self, params: Dict[str, Any], *, session_id: Optional[str] = None) -> None:
        """
        Answer blocking JS dialogs immediately respecting `on_dialog_mode` (`auto | accept | dismiss`),
        waking up Stage 1/2/until and storing `nav.dialog` / `last_dialog`.
        """
        dialog_type = params.get("type", "alert")
        mode = self.on_dialog_mode
        if mode == "accept":
            accept = True
        elif mode == "dismiss":
            accept = False
        else:
            accept = dialog_type in ("alert", "beforeunload")
        handled = "accepted" if accept else "dismissed"
        msg = str(params.get("message", ""))[:300]
        self.last_dialog = {
            "type": dialog_type,
            "message": msg,
            "action": handled,
            "handled": handled,
        }
        self.effect_feed.push("dialog", frame_id=session_id or "main", meta=dict(self.last_dialog))
        logger.info("Auto-%s %s dialog on tab %s: %s", handled, dialog_type, self.tab_id, msg[:120])
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        send_kw: Dict[str, Any] = {"session_id": session_id} if session_id else {}
        task = loop.create_task(self.cdp.send("Page.handleJavaScriptDialog", {"accept": accept}, **send_kw))
        # Keep a reference so the task isn't garbage-collected; surface failures in the log only.
        self._dialog_tasks.add(task)
        task.add_done_callback(self._dialog_tasks.discard)
        task.add_done_callback(lambda t: t.cancelled() or (t.exception() and logger.warning(
            "Could not answer dialog on tab %s: %s", self.tab_id, t.exception())))

    def take_last_dialog(self) -> Optional[Dict[str, Any]]:
        """Return and clear the most recent auto-answered dialog, if any."""
        dialog, self.last_dialog = self.last_dialog, None
        return dialog

    async def _process_events_loop(self) -> None:
        """Sequential consumer applying CDP events in FIFO order to WorldStateTracker."""
        while self._running:
            try:
                seq, method, params = await self._event_queue.get()
                self._apply_event_to_tracker(method, params)
                async with self._watermark_cond:
                    self._processed_watermark = seq
                    self._watermark_cond.notify_all()
                self._event_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Error processing CDP event in TabSessionContext: %s", e)

    def _apply_event_to_tracker(self, method: str, params: Dict[str, Any]) -> None:
        """Route CDP event to WorldStateTracker."""
        if method == "DOM.documentUpdated":
            self.tracker.handle_document_updated()
        elif method == "DOM.childNodeInserted":
            self.tracker.handle_child_node_inserted(
                params.get("parentNodeId", 0),
                params.get("node", {}).get("nodeId", 0),
            )
        elif method == "DOM.childNodeRemoved":
            self.tracker.handle_child_node_removed(
                params.get("parentNodeId", 0),
                params.get("nodeId", 0),
            )
        elif method == "DOM.attributeModified":
            self.tracker.handle_attribute_modified(
                params.get("nodeId", 0),
                params.get("name", ""),
                params.get("value", ""),
            )
        elif method == "DOM.attributeRemoved":
            self.tracker.handle_attribute_removed(
                params.get("nodeId", 0),
                params.get("name", ""),
            )
        elif method == "DOM.characterDataModified":
            self.tracker.handle_character_data_modified(
                params.get("nodeId", 0),
                params.get("characterData", ""),
            )
        elif method == "DOM.setChildNodes":
            self.tracker.handle_set_child_nodes(
                params.get("parentId", 0),
                params.get("nodes", []),
            )
        elif method == "Page.frameNavigated":
            frame = params.get("frame", {})
            is_main = not frame.get("parentId")
            if is_main and frame.get("id"):
                self.main_frame_id = frame.get("id")
            self.tracker.handle_frame_navigated(frame.get("url", ""), is_main_frame=is_main)
        elif method == "Page.domContentEventFired":
            self.tracker.handle_dom_content_loaded()
        elif method == "Page.loadEventFired":
            self.tracker.handle_load_event_fired()
        elif method == "Page.javascriptDialogOpening":
            self.tracker.handle_javascript_dialog_opening(
                params.get("type", "alert"),
                params.get("message", ""),
                params.get("defaultPrompt", ""),
            )
        elif method == "Page.javascriptDialogClosed":
            self.tracker.handle_javascript_dialog_closed()
        elif method == "Network.requestWillBeSent":
            self.tracker.handle_request_will_be_sent(
                params.get("requestId", ""),
                params.get("type", "Other"),
            )
        elif method == "Network.loadingFinished":
            self.tracker.handle_loading_finished(params.get("requestId", ""))
        elif method == "Network.loadingFailed":
            self.tracker.handle_loading_failed(params.get("requestId", ""))

    async def wait_until_processed(self, sequence_watermark: int, timeout: float = 3.0) -> None:
        """
        Ordered event barrier: Wait until all CDP events received up to sequence_watermark
        have been applied to WorldStateTracker.
        """
        t_deadline = time.monotonic() + timeout
        async with self._watermark_cond:
            while self._processed_watermark < sequence_watermark:
                remaining = t_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for watermark {sequence_watermark} "
                        f"(current: {self._processed_watermark})"
                    )
                try:
                    await asyncio.wait_for(self._watermark_cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise TimeoutError(
                        f"Timed out waiting for watermark {sequence_watermark} "
                        f"(current: {self._processed_watermark})"
                    )

    async def flush_and_sync(self) -> int:
        """
        Send a round-trip probe over CDP and await processing of all preceding events.
        Guarantees that WorldStateTracker reflects all events dispatched prior to the probe.
        """
        # 1. Send round-trip probe
        doc_res = await self.cdp.send("DOM.getDocument", {"depth": 0})
        # 2. Capture the sequence number at this point
        watermark = self._rx_seq
        # 3. Wait until event processing loop drains through watermark
        await self.wait_until_processed(watermark)
        return watermark

    async def evaluate_overlay_state(self) -> None:
        """Evaluate overlay presence and policy match against current DOM state."""
        await self.matcher.evaluate_overlay_state(self.tracker.state)

    async def resolve_and_bind(self, selector: str) -> TargetBinding:
        """
        Resolve the selector via CDP (or VSPC direct ref->backendNodeId index),
        evaluate Method E against the resolved remote object, and construct an
        immutable TargetBinding.
        """
        # Step 1: Flush event queue so tracker is fully up-to-date
        watermark = await self.flush_and_sync()
        await self.evaluate_overlay_state()

        self._last_healed_ref_id = None
        m_ref = re.match(r'^\[data-comex-ref="(\d+)"\]$', str(selector or "").strip())
        if m_ref:
            ref_num = int(m_ref.group(1))
            v_entry = self._vspc_ref_map.get(ref_num)
            t_entry = self._ref_table.get(ref_num)
            entry_bid = (
                v_entry.get("backend_node_id")
                if isinstance(v_entry, dict)
                else getattr(v_entry, "backend_node_id", None)
            )
            if entry_bid is None and isinstance(t_entry, dict):
                entry_bid = t_entry.get("backend_node_id")
            if entry_bid is not None:
                ref_source = v_entry if v_entry is not None else t_entry
                try:
                    return await self._bind_vspc_entry(selector, ref_source, watermark, ref_num=ref_num)
                except Exception as bind_err:
                    if _is_stale_backend_error(bind_err):
                        healed = await self.heal_vspc_ref(ref_num, ref_source)
                        if healed is not None:
                            binding = await self._bind_vspc_entry(selector, healed, watermark, ref_num=ref_num)
                            self._last_healed_ref_id = ref_num
                            return binding
                        raise RuntimeError(
                            f"Stale ref {ref_num} (backendNodeId {entry_bid}) could not be healed: {bind_err}"
                        ) from bind_err
                    raise

        # Step 2: Resolve selector to DOM nodeId with full descendant tree population
        doc = await self.cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        root = doc.get("root", {})
        root_node_id = root.get("nodeId", 1)
        self.tracker.populate_tree_hierarchy(root)

        q_res = await self.cdp.send("DOM.querySelector", {
            "nodeId": root_node_id,
            "selector": selector,
        })
        node_id = q_res.get("nodeId", 0)
        if not node_id:
            raise RuntimeError(f"Selector '{selector}' not found in document")

        # Step 2b: Ensure target subtree descendants are requested and monitored in CDP DOM agent
        try:
            await self.cdp.send("DOM.requestChildNodes", {"nodeId": node_id, "depth": -1})
        except Exception:
            pass

        # Step 3: Describe node to extract backend_node_id and frame_id
        desc_res = await self.cdp.send("DOM.describeNode", {"nodeId": node_id})
        node_desc = desc_res.get("node", {})
        backend_node_id = node_desc.get("backendNodeId")
        frame_id = node_desc.get("frameId")

        if backend_node_id is None:
            raise RuntimeError(f"Could not extract backendNodeId for selector '{selector}'")

        # Step 4: Main-frame safety assertion (Milestone 1)
        if self.main_frame_id and frame_id and frame_id != self.main_frame_id:
            raise RuntimeError(
                f"Selector '{selector}' resolves inside iframe ({frame_id}). "
                "Cross-frame targets are explicitly out of scope for Milestone 1."
            )

        # Step 5: Resolve remote object to evaluate Method E on the identical node handle
        obj_res = await self.cdp.send("DOM.resolveNode", {"nodeId": node_id})
        remote_obj = obj_res.get("object", {})
        object_id = remote_obj.get("objectId")
        if not object_id:
            raise RuntimeError(f"Could not resolve remote object handle for selector '{selector}'")

        # Step 6: Evaluate frozen Method E on the bound remote object
        call_res = await self.cdp.send("Runtime.callFunctionOn", {
            "objectId": object_id,
            "functionDeclaration": METHOD_E_CHECK_FUNC,
            "returnByValue": True,
        })
        eval_val = call_res.get("result", {}).get("value", {})
        is_actionable = bool(eval_val.get("actionable", False))
        box = eval_val.get("box", {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0})

        # Release the remote object handle
        try:
            await self.cdp.send("Runtime.releaseObject", {"objectId": object_id})
        except Exception:
            pass

        now = time.monotonic()

        # Step 7: Create immutable TargetBinding
        binding = TargetBinding(
            tab_id=self.tab_id,
            target_id=self.target_id,
            session_id=None,
            frame_id=frame_id,
            selector=selector,
            node_id=node_id,
            backend_node_id=backend_node_id,
            document_generation=self.tracker.state.document_generation,
            target_subtree_mutation_generation=self.tracker.state.target_subtree_mutation_generation,
            state_watermark=watermark,
            bounding_box=box,
            resolved_at_mono=now,
        )

        # Step 8: Update WorldStateTracker observed state (is_stable=False requires consecutive observation)
        self.tracker.state.assign_target(
            locator=selector,
            node_id=node_id,
            backend_node_id=backend_node_id,
            is_actionable=is_actionable,
            is_stable=False,
            bounding_box=box,
        )

        # Step 9: Sample consecutive observation to establish initial geometric stability
        await self.update_target_position()

        return binding

    async def _bind_vspc_entry(
        self,
        selector: str,
        v_entry: Any,
        watermark: int,
        *,
        ref_num: Optional[int] = None,
    ) -> TargetBinding:
        """Bind directly via VSPC backendDOMNodeId (supporting stitched OOPIF sessions)."""
        t_entry = self._ref_table.get(ref_num) if ref_num is not None else None
        raw_bid = (
            v_entry.get("backend_node_id")
            if isinstance(v_entry, dict)
            else getattr(v_entry, "backend_node_id", None)
        )
        if raw_bid is None and isinstance(t_entry, dict):
            raw_bid = t_entry.get("backend_node_id")
        backend_node_id = int(raw_bid)
        child_sid = (
            v_entry.get("session_id")
            if isinstance(v_entry, dict)
            else getattr(v_entry, "session_id", None)
        )
        if not child_sid and isinstance(t_entry, dict):
            child_sid = t_entry.get("session_id")
        send_kw: Dict[str, Any] = {"session_id": child_sid} if child_sid else {}

        desc_res = await self.cdp.send("DOM.describeNode", {"backendNodeId": backend_node_id}, **send_kw)
        node_desc = desc_res.get("node", {})
        node_id = int(node_desc.get("nodeId") or 0)
        v_frame = v_entry.get("frame_id") if isinstance(v_entry, dict) else getattr(v_entry, "frame_id", None)
        frame_id = node_desc.get("frameId") or v_frame

        obj_res = await self.cdp.send("DOM.resolveNode", {"backendNodeId": backend_node_id}, **send_kw)
        object_id = (obj_res.get("object") or {}).get("objectId")
        if not object_id:
            raise RuntimeError(f"Could not resolve VSPC backendNodeId {backend_node_id} for '{selector}'")

        call_res = await self.cdp.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": METHOD_E_CHECK_FUNC,
                "returnByValue": True,
            },
            **send_kw,
        )
        eval_val = call_res.get("result", {}).get("value", {})
        is_actionable = bool(eval_val.get("actionable", False))
        local_box = eval_val.get("box", {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0})
        box = dict(local_box) if isinstance(local_box, dict) else {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}

        raw_bounds = (
            (v_entry.get("bounds") or v_entry.get("rect"))
            if isinstance(v_entry, dict)
            else getattr(v_entry, "bounds", None)
        )
        if not raw_bounds and isinstance(t_entry, dict):
            raw_bounds = t_entry.get("rect")
        if child_sid and raw_bounds and len(raw_bounds) >= 4:
            vx, vy, vw, vh = raw_bounds[:4]
            if vw > 0 and vh > 0:
                box = {"x": float(vx), "y": float(vy), "width": float(vw), "height": float(vh)}

        try:
            await self.cdp.send("Runtime.releaseObject", {"objectId": object_id}, **send_kw)
        except Exception:
            pass

        now = time.monotonic()
        binding = TargetBinding(
            tab_id=self.tab_id,
            target_id=self.target_id,
            session_id=child_sid,
            frame_id=frame_id,
            selector=selector,
            node_id=node_id,
            backend_node_id=backend_node_id,
            document_generation=self.tracker.state.document_generation,
            target_subtree_mutation_generation=self.tracker.state.target_subtree_mutation_generation,
            state_watermark=watermark,
            bounding_box=box,
            resolved_at_mono=now,
        )
        self.tracker.state.assign_target(
            locator=selector,
            node_id=node_id,
            backend_node_id=backend_node_id,
            is_actionable=is_actionable,
            is_stable=False,
            bounding_box=local_box,
        )
        await self.update_target_position(session_id=child_sid)
        return binding

    async def heal_vspc_ref(self, ref_num: int, old_entry: Any = None) -> Optional[Any]:
        """Auto-heal a stale VSPC ref using a single unambiguous structural_fingerprint match."""
        entry = old_entry or self._vspc_ref_map.get(ref_num)
        table_row = self._ref_table.get(ref_num) or {}
        if entry is not None and hasattr(entry, "structural_fingerprint"):
            fp_detail = entry.structural_fingerprint()
        else:
            fp_detail = table_row.get("structural_fingerprint")
        if not isinstance(fp_detail, dict):
            return None

        from vspc.compiler import compile_vspc, resolve_fingerprint_candidate

        async def _cdp_call(method: str, params: Optional[Dict[str, Any]] = None, *, session_id: Optional[str] = None) -> Any:
            if session_id:
                return await self.cdp.send(method, params or {}, session_id=session_id)
            return await self.cdp.send(method, params or {})

        vspc_out = await compile_vspc(
            _cdp_call,
            child_session_ids=sorted(self._child_sessions),
            frame_to_session=dict(self._frame_to_session),
            previous_state=self._vspc_state,
        )
        healed = resolve_fingerprint_candidate(fp_detail, vspc_out.elements)
        if healed is None:
            return None

        healed.ref = ref_num
        healed.selector = f'[{REF_ATTRIBUTE}="{ref_num}"]'
        healed.rebound = True
        self._vspc_ref_map[ref_num] = healed
        self._ref_table[ref_num] = {
            "backend_node_id": healed.backend_node_id,
            "session_id": healed.session_id,
            "structural_fingerprint": healed.structural_fingerprint(),
            "rect": healed.bounds,
        }
        return healed

    async def update_target_position(self, session_id: Optional[str] = None) -> None:
        """
        Sample target position via CDP and update WorldStateTracker to establish
        geometric stability across consecutive observations.
        """
        target = self.tracker.state.current_target
        if not target:
            return
        send_kw: Dict[str, Any] = {"session_id": session_id} if session_id else {}
        try:
            if target.backend_node_id is not None:
                box_res = await self.cdp.send(
                    "DOM.getBoxModel",
                    {"backendNodeId": target.backend_node_id},
                    **send_kw,
                )
            elif target.node_id is not None:
                box_res = await self.cdp.send(
                    "DOM.getBoxModel",
                    {"nodeId": target.node_id},
                    **send_kw,
                )
            else:
                return
            model = box_res.get("model", {})
            border_quad = model.get("border") or model.get("content")
            if border_quad and len(border_quad) >= 8:
                xs = [border_quad[0], border_quad[2], border_quad[4], border_quad[6]]
                ys = [border_quad[1], border_quad[3], border_quad[5], border_quad[7]]
                min_x = min(xs)
                min_y = min(ys)
                width = float(model.get("width", max(xs) - min_x))
                height = float(model.get("height", max(ys) - min_y))
                self.tracker.state.update_target_position(min_x, min_y, width, height)
        except Exception as e:
            logger.debug("Failed to sample target position: %s", e)

    async def navigate(self, url: str) -> Dict[str, Any]:
        """
        Navigate tab to url with scheme validation and lifecycle settlement.
        """
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"Disallowed navigation scheme: '{parsed.scheme}'. Only http:// and https:// are permitted.")

        t0 = time.monotonic()
        nav_res = await self.cdp.send("Page.navigate", {"url": url})
        frame_id = nav_res.get("frameId")
        error_text = nav_res.get("errorText")
        if error_text:
            raise RuntimeError(f"Navigation error: {error_text}")

        # Wait briefly for document settlement
        await asyncio.sleep(0.5)
        try:
            await self.flush_and_sync()
        except Exception:
            pass
        dur_ms = int((time.monotonic() - t0) * 1000)
        return {
            "navigated": True,
            "url": url,
            "frameId": frame_id,
            "duration_ms": dur_ms,
        }

    async def extract_read_only(self, selector: Optional[str] = None, max_chars: int = 8000) -> Dict[str, Any]:
        """
        Pure read-only extraction of document or element content.
        Does not mutate DOM or dispatch physical inputs.

        A selector matches ALL elements (e.g. every product card), not just the first, and the
        result includes the links inside the extracted content. Without both, agents asked for
        "a link for each product" looped through selector guesses, since innerText drops hrefs.
        """
        js_code = (
            "(function() {"
            f"  const sel = {json.dumps(selector)};"
            f"  const maxLen = {int(max_chars)};"
            f"  const maxLinks = {int(MAX_EXTRACT_LINKS)};"
            "  let els = sel ? Array.from(document.querySelectorAll(sel)) : [document.body || document.documentElement];"
            "  if (sel && els.length === 0) return { error: `Selector '${sel}' not found` };"
            "  const text = els.map(e => (e.innerText || e.textContent || '').trim()).filter(Boolean).join('\\n---\\n');"
            "  const links = []; const seen = new Set();"
            "  for (const root of els) {"
            "    const anchors = root.tagName === 'A' ? [root] : root.querySelectorAll('a[href]');"
            "    for (const a of anchors) {"
            "      if (links.length >= maxLinks) break;"
            "      if (!/^https?:/i.test(a.href || '')) continue;"
            "      if (a.closest('header, nav, footer, [role=\"navigation\"], [role=\"banner\"]')) continue;"
            # Unwrap redirect/tracking links (e.g. Amazon sponsored /sspa/click?url=/item/dp/...)
            "      let u = new URL(a.href);"
            "      const target = u.searchParams.get('url') || u.searchParams.get('u');"
            "      if (target && (target.startsWith('/') || /^https?:/i.test(target))) {"
            "        try { u = new URL(target, u.origin); } catch (e) {}"
            "      }"
            # Long paths identify the page (/dp/ASIN, /p/itm...): drop tracking queries and collapse
            # duplicate links to the same item (rating count, colour variants). Short paths keep the query (?q=).
            "      const href = u.pathname.length > 20 ? u.origin + u.pathname : u.origin + u.pathname + u.search;"
            "      if (seen.has(href)) continue;"
            "      const label = (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().replace(/\\s+/g, ' ');"
            "      if (!label) continue;"
            "      seen.add(href);"
            "      links.push({ text: label.slice(0, 100), href: href.slice(0, 300) });"
            "    }"
            "  }"
            "  return {"
            "    title: document.title,"
            "    url: window.location.href,"
            "    matched: els.length,"
            "    text: text.slice(0, maxLen),"
            "    truncated: text.length > maxLen,"
            "    length: text.length,"
            "    links: links"
            "  };"
            "})()"
        )
        res = await self.cdp.send("Runtime.evaluate", {
            "expression": js_code,
            "returnByValue": True,
            "awaitPromise": False,
        })
        val = res.get("result", {}).get("value", {})
        if isinstance(val, dict) and "error" in val:
            raise RuntimeError(val["error"])
        return val

    async def _inspect_elements_dom_fallback(self, max_elements: int = 50, *, ref_floor: int = 0) -> Dict[str, Any]:
        """Sparse/legacy DOM interactive scan used only when AXTree is empty or < 5 nodes."""
        js_code = (
            "(function() {"
            f"  const limit = {int(max_elements)};"
            f"  const minRef = {int(ref_floor)};"
            f"  {_REF_HELPERS_JS}"
            "  if (minRef > 0) window.__comexRefSeq = Math.max(window.__comexRefSeq || 0, minRef);"
            "  const all = Array.from(document.querySelectorAll(INTERACTIVE_SELECTOR)).filter(isVisible);"
            "  const vh = window.innerHeight;"
            "  const vw = window.innerWidth;"
            "  const inView = (el) => { const r = el.getBoundingClientRect(); return r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw; };"
            "  const ordered = all.filter(inView).concat(all.filter(el => !inView(el)));"
            "  const items = ordered.slice(0, limit).map(el => {"
            "    const d = describe(el);"
            "    const r = el.getBoundingClientRect();"
            "    d.bounds = [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];"
            "    d.center = [Math.round(r.left + r.width / 2), Math.round(r.top + r.height / 2)];"
            "    d.source = 'dom_fallback';"
            "    return d;"
            "  });"
            "  return {"
            "    title: document.title,"
            "    url: window.location.href,"
            "    elements: items,"
            "    total_found: all.length,"
            "    returned: items.length"
            "  };"
            "})()"
        )
        res = await self.cdp.send("Runtime.evaluate", {
            "expression": js_code,
            "returnByValue": True,
            "awaitPromise": False,
        })
        return res.get("result", {}).get("value", {})

    async def inspect_elements(
        self,
        max_elements: int = 50,
        *,
        include_offscreen: bool = True,
        prompt_prioritized: bool = False,
        delta: bool = False,
    ) -> Dict[str, Any]:
        """VSPC perception compiler replacing legacy DOM-only inspection.

        Fetches Accessibility.getFullAXTree + DOMSnapshot.captureSnapshot (paintOrder,
        rects, blendedBackgroundColors, textColorOpacities) + pierced DOM.getDocument
        + OOPIF child sessions in parallel, applies z-order occlusion culling with
        raw-AXTree fidelity protection, groups elements via landmarks + XY-Cut++,
        computes structural fingerprints, and indexes refs directly to backendDOMNodeId
        without mutating the page DOM. Falls back to DOM scan only if AXTree is empty or sparse.
        """
        from vspc.compiler import LivePageModel, compile_vspc, compute_semantic_delta

        async def _cdp_call(method: str, params: Optional[Dict[str, Any]] = None, *, session_id: Optional[str] = None) -> Any:
            if session_id:
                return await self.cdp.send(method, params or {}, session_id=session_id)
            return await self.cdp.send(method, params or {})

        async def _read_meta() -> Dict[str, Any]:
            try:
                res = await self.cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": "({title: document.title || '', url: window.location.href || '', vw: window.innerWidth || 1280, vh: window.innerHeight || 800})",
                        "returnByValue": True,
                        "awaitPromise": False,
                        "silent": True,
                    },
                )
                val = (res.get("result") or {}).get("value")
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

        page_meta, vspc_out = await asyncio.gather(
            _read_meta(),
            compile_vspc(
                _cdp_call,
                child_session_ids=sorted(self._child_sessions),
                frame_to_session=dict(self._frame_to_session),
                previous_state=self._vspc_state,
            ),
        )

        vw = int(page_meta.get("vw") or 1280)
        vh = int(page_meta.get("vh") or 800)
        if vw != 1280 or vh != 800:
            from vspc.compiler import group_and_order_xy_cut
            vspc_out.elements = group_and_order_xy_cut(
                vspc_out.elements, viewport_width=vw, viewport_height=vh,
            )

        if page_meta.get("title"):
            vspc_out.title = str(page_meta["title"])
        if page_meta.get("url"):
            vspc_out.url = str(page_meta["url"])

        if self._live_page_model is None:
            self._live_page_model = LivePageModel()
        prev_out, page_rev = self._live_page_model.update(vspc_out)

        self._vspc_state = vspc_out.state
        self._vspc_ref_map = {el.ref: el for el in vspc_out.elements}
        self._ref_table = {
            el.ref: {
                "backend_node_id": el.backend_node_id,
                "session_id": el.session_id,
                "structural_fingerprint": el.structural_fingerprint(),
                "rect": el.bounds,
            }
            for el in vspc_out.elements
        }

        sem_delta = None
        if delta and prompt_prioritized and prev_out is not None and vspc_out.stats.get("ax_nodes", 0) > 0:
            sem_delta = compute_semantic_delta(prev_out, vspc_out)

        # Sparse / non-AX fallback (e.g. non-semantic div clickables or legacy Runtime.evaluate-only mocks)
        if vspc_out.stats.get("ax_nodes", 0) == 0 or len(vspc_out.elements) < 5:
            try:
                fb = await self._inspect_elements_dom_fallback(
                    max_elements=max_elements, ref_floor=len(vspc_out.elements),
                )
            except Exception:
                fb = {}
            fb_els = fb.get("elements") if isinstance(fb, dict) else None
            if vspc_out.stats.get("ax_nodes", 0) == 0 and isinstance(fb_els, list) and fb_els:
                if not vspc_out.title and fb.get("title"):
                    fb["title"] = fb["title"]
                return fb
            if isinstance(fb_els, list) and fb_els:
                result = vspc_out.to_inspect_dict(
                    max_elements=max_elements,
                    prompt_prioritized=prompt_prioritized,
                    include_offscreen=include_offscreen,
                )
                seen = {(e.get("role") or e.get("kind"), (e.get("label") or "").lower()[:60]) for e in result["elements"]}
                for item in fb_els:
                    sig = (item.get("kind"), (item.get("label") or "").lower()[:60])
                    if sig not in seen and len(result["elements"]) < max_elements:
                        seen.add(sig)
                        result["elements"].append(item)
                result["returned"] = len(result["elements"])
                result["total_found"] = max(result["total_found"], len(result["elements"]))
                result["vspc"]["dom_supplemented"] = True
                result["vspc"]["page_rev"] = page_rev
                return result

        out = vspc_out.to_inspect_dict(
            max_elements=max_elements,
            prompt_prioritized=prompt_prioritized,
            include_offscreen=include_offscreen,
        )
        out["vspc"]["page_rev"] = page_rev
        if sem_delta is not None:
            out["semantic_delta"] = sem_delta
        return out

    async def find_by_text(self, text: str, max_results: int = 5) -> Dict[str, Any]:
        """
        Find visible elements whose label matches `text` (exact, then prefix, then substring; case-insensitive),
        preferring interactive elements. Matches are tagged with refs like inspect_elements.
        """
        js_code = (
            "(function() {"
            f"  const query = {json.dumps(text)}.trim().toLowerCase().replace(/\\s+/g, ' ');"
            f"  const limit = {int(max_results)};"
            f"  {_REF_HELPERS_JS}"
            "  if (!query) return { title: document.title, url: location.href, elements: [], returned: 0 };"
            "  const interactive = Array.from(document.querySelectorAll(INTERACTIVE_SELECTOR)).filter(isVisible);"
            "  const textual = Array.from(document.querySelectorAll('label, h1, h2, h3, h4, li, span, div, p, td'))"
            "    .filter(el => el.children.length === 0 && isVisible(el));"
            "  const scored = [];"
            "  const consider = (el, bonus, label) => {"
            "    const l = label.toLowerCase().replace(/\\s+/g, ' ');"
            "    if (!l) return;"
            "    let score = l === query ? 3 : l.startsWith(query) ? 2 : l.includes(query) ? 1 : 0;"
            "    if (score) scored.push({ el, score: score + bonus, len: l.length });"
            "  };"
            "  interactive.forEach(el => consider(el, 3, labelOf(el)));"
            # Text in a plain span/div inside a link or button: the clickable thing is the enclosing control
            "  textual.forEach(el => { const ctl = el.closest(INTERACTIVE_SELECTOR); consider(ctl || el, ctl ? 2 : 0, labelOf(el)); });"
            "  scored.sort((a, b) => b.score - a.score || a.len - b.len);"
            "  const seen = new Set(); const items = [];"
            "  for (const s of scored) {"
            "    if (seen.has(s.el)) continue; seen.add(s.el);"
            "    items.push(describe(s.el));"
            "    if (items.length >= limit) break;"
            "  }"
            "  return { title: document.title, url: location.href, elements: items, returned: items.length };"
            "})()"
        )
        res = await self.cdp.send("Runtime.evaluate", {
            "expression": js_code,
            "returnByValue": True,
            "awaitPromise": False,
        })
        return res.get("result", {}).get("value", {})


class WebSocketCDPClient:
    """Async WebSocket CDP client managing request/response routing and notifications."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._ws: Optional[Any] = None
        self._msg_id: int = 0
        self._pending: Dict[int, asyncio.Future[Dict[str, Any]]] = {}
        self._notification_handler: Optional[Callable[..., None]] = None
        self._handler_takes_session_id: bool = False
        self._listen_task: Optional[asyncio.Task] = None

    async def connect(self) -> None:
        if self._ws:
            return
        import websockets
        self._ws = await websockets.connect(
            self.ws_url,
            max_size=20 * 1024 * 1024,
            ping_interval=None,
            ping_timeout=None,
        )
        self._listen_task = asyncio.create_task(self._listen_loop())

    async def close(self) -> None:
        if self._listen_task:
            self._listen_task.cancel()
        if self._ws:
            await self._ws.close()
            self._ws = None

    def set_notification_handler(self, handler: Callable[..., None]) -> None:
        self._notification_handler = handler
        try:
            sig = inspect.signature(handler)
            self._handler_takes_session_id = "session_id" in sig.parameters or len(sig.parameters) >= 3
        except Exception:
            self._handler_takes_session_id = False

    async def _listen_loop(self) -> None:
        try:
            async for raw in self._ws:
                data = json.loads(raw)
                msg_id = data.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        if "error" in data:
                            fut.set_exception(RuntimeError(data["error"].get("message", "CDP Error")))
                        else:
                            fut.set_result(data.get("result", {}))
                elif "method" in data and self._notification_handler:
                    if self._handler_takes_session_id:
                        self._notification_handler(data["method"], data.get("params", {}), session_id=data.get("sessionId"))
                    else:
                        self._notification_handler(data["method"], data.get("params", {}))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning("CDP listen loop error on %s: %s", self.ws_url, e)

    async def send(self, method: str, params: Optional[Dict[str, Any]] = None, *, session_id: Optional[str] = None) -> Dict[str, Any]:
        if not self._ws:
            await self.connect()
        self._msg_id += 1
        call_id = self._msg_id
        fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = fut
        payload: Dict[str, Any] = {"id": call_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        await self._ws.send(json.dumps(payload))
        return await fut


_GLOBAL_SESSIONS: Dict[str, TabSessionContext] = {}
_CANONICAL_TAB_LOCKS: Dict[str, asyncio.Lock] = {}


def extract_canonical_target_id(ws_url: Optional[str], fallback_tab_id: str) -> str:
    """Extract stable canonical Chromium target ID from CDP WebSocket URL or tab identity."""
    if ws_url:
        if "/devtools/page/" in ws_url:
            return ws_url.split("/devtools/page/")[-1].split("?")[0].strip()
        if "/page/" in ws_url:
            return ws_url.split("/page/")[-1].split("?")[0].strip()
    return fallback_tab_id.strip() if fallback_tab_id else "default_tab"


def get_canonical_tab_lock(canonical_target_id: str) -> asyncio.Lock:
    """
    Returns the shared serialization lock for the specified canonical tab target.
    All sessions and workers targeting the same underlying Chromium page share this lock.
    """
    if not canonical_target_id:
        canonical_target_id = "default_tab"
    if canonical_target_id not in _CANONICAL_TAB_LOCKS:
        _CANONICAL_TAB_LOCKS[canonical_target_id] = asyncio.Lock()
    return _CANONICAL_TAB_LOCKS[canonical_target_id]


def reset_tab_locks() -> None:
    """Reset canonical locks and global sessions (for test isolation)."""
    _CANONICAL_TAB_LOCKS.clear()
    _GLOBAL_SESSIONS.clear()


async def get_or_create_tab_session(tab_id: str, ws_url: str, worker_id: Optional[str] = None) -> TabSessionContext:
    """Retrieve or initialize a persistent TabSessionContext for tab_id and optional worker_id."""
    if not ws_url or not ws_url.startswith("ws"):
        raise ValueError(f"Invalid WebSocket CDP URL: {ws_url!r}")

    session_key = f"{worker_id}:{tab_id}" if worker_id else tab_id
    session = _GLOBAL_SESSIONS.get(session_key)

    if session and getattr(session.cdp, "ws_url", "") == ws_url:
        return session

    # If session exists for this key but ws_url changed, gracefully close the stale session first
    if session:
        try:
            await session.stop()
            if hasattr(session.cdp, "close"):
                await session.cdp.close()
        except Exception as e:
            logger.warning("Error stopping stale session %s: %s", session_key, e)
        _GLOBAL_SESSIONS.pop(session_key, None)

    # Close any orphaned session under another key that is still attached to the same ws_url
    for k, existing in list(_GLOBAL_SESSIONS.items()):
        if k != session_key and getattr(existing.cdp, "ws_url", "") == ws_url:
            await close_tab_session(k)

    client = WebSocketCDPClient(ws_url)
    await client.connect()
    # Enable core domains
    await asyncio.gather(
        client.send("Page.enable"),
        client.send("DOM.enable"),
        client.send("Runtime.enable"),
        client.send("Network.enable"),
        client.send("Emulation.setFocusEmulationEnabled", {"enabled": True}),
    )

    canonical_id = extract_canonical_target_id(ws_url, tab_id)
    shared_lock = get_canonical_tab_lock(canonical_id)

    new_session = TabSessionContext(
        tab_id=tab_id,
        target_id=canonical_id,
        cdp_client=client,
        worker_id=worker_id,
        action_lock=shared_lock,
    )
    if hasattr(client, "set_notification_handler"):
        notif_res = client.set_notification_handler(new_session.on_cdp_notification)
        if asyncio.iscoroutine(notif_res):
            notif_res.close()

    await new_session.start()
    _GLOBAL_SESSIONS[session_key] = new_session
    return new_session


async def close_tab_session(session_key: str) -> None:
    """Closes and unregisters a tab session by its session key."""
    session = _GLOBAL_SESSIONS.pop(session_key, None)
    if session:
        try:
            await session.stop()
            if hasattr(session.cdp, "close"):
                await session.cdp.close()
        except Exception as e:
            logger.warning("Error closing tab session %s: %s", session_key, e)


async def cleanup_worker_sessions(worker_id: str) -> None:
    """Clean up all sessions associated with a worker_id."""
    prefix = f"{worker_id}:"
    keys_to_clean = [k for k in list(_GLOBAL_SESSIONS.keys()) if k.startswith(prefix) or k == worker_id]
    for k in keys_to_clean:
        await close_tab_session(k)


def validate_worker_tab_authorization(
    worker_id: Optional[str],
    target_tab: str,
    assigned_tab: Optional[str] = None
) -> None:
    """
    Enforce server-level worker-to-tab authorization.
    Fail closed on missing, ambiguous, or mismatched context.
    Never permits worker fallback to 'active_tab'.
    """
    if not worker_id:
        return  # Single-agent foreground session without worker context

    if not target_tab or target_tab == "active_tab":
        raise PermissionError(
            f"Worker '{worker_id}' attempted to access unassigned/foreground tab '{target_tab}'. "
            "Workers must operate exclusively on their explicitly authorized tab."
        )

    if assigned_tab and target_tab != assigned_tab:
        raise PermissionError(
            f"Worker authorization mismatch: worker '{worker_id}' is assigned to tab '{assigned_tab}', "
            f"not target tab '{target_tab}'."
        )



