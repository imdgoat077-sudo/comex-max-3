"""
The five MCP tool adapters: ``session``, ``tab``, ``snapshot``, ``act``, ``run``.

Design rules this module enforces (from the plan and axis 1/4):

* Adapters call **``ComexToolService``** — the single authority boundary — and
  never raw CDP. Page reads go through ``svc.cdp`` on the allow-list; page
  actions go through ``svc.click``/``type``/``navigate``/... so leases, the
  per-tab action lock, Method E and the actuator gate all still apply.
* Every tool takes an explicit ``target`` handle. There is no connection-scoped
  browser state.
* ``snapshot`` renders a bounded accessibility tree with ``[ref=eN]`` handles.
* ``act`` batches ``actions[]`` and ``fields[]`` and returns a settled structural
  delta under a ``diff`` control.
* Failures are :class:`ToolExecutionError` (``isError`` with a named cause), never
  a bare traceback.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from comex_mcp.auth import ClientCredential, ClientTokenRegistry
from comex_mcp.errors import ToolExecutionError, from_tool_result
from comex_mcp.refs import DEFAULT_MAX_BYTES, INTERACTIVE_ROLES, RefEntry, RefRegistry, SnapshotState
from comex_mcp.settle import adaptive_late_bind, run_two_stage_settle, wait_until
from comex_mcp.targets import TabHandle, TargetRegistry

#: Map an ``act`` verb to the ComexToolService operation it is authorized under.
ACTION_OPERATION: Dict[str, str] = {
    "click": "click",
    "type": "type",
    "paste": "cdp",
    "select": "select_option",
    "press": "press_keys",
    "scroll": "scroll",
    "wait": "wait_for",
    "navigate": "navigate",
}

DEFAULT_SESSION_TTL_S = 1800.0
DEFAULT_CONTEXT_TIMEOUT_S = 60.0

#: The settle window is a deliberate trade: a small, bounded wait on every read
#: (so the read is not a race) instead of a probabilistic retry that costs a whole
#: client turn. Typical cost is the quiet window; the hard cap bounds a page that
#: never settles. Both are env-tunable so the "settle tax" can be measured.
_SETTLE_QUIET_MS = int(os.environ.get("COMEX_MCP_SETTLE_QUIET_MS", "250") or 250)
_SETTLE_HARD_MS = int(os.environ.get("COMEX_MCP_SETTLE_HARD_MS", "4000") or 4000)

#: A snapshot with fewer actionable refs than this is treated as sparse and gets
#: a live-DOM supplement. Measured on a search results page: 97 DOM links vs 7
#: accessibility refs, which otherwise costs the client a second read.
_SPARSE_REF_THRESHOLD = 25
_MAX_DOM_SUPPLEMENT = 200

#: Resolves when the document stops *structurally* changing, or after ``hard``.
#: Only childList/attributes are observed. Character-data and text length are
#: ignored on purpose: canvas apps (Sheets, Docs) churn text forever and would
#: never settle.
_SETTLE_JS = """(() => new Promise((resolve) => {
  const quiet = %d, hard = %d, start = Date.now();
  let last = Date.now(), obs = null, done = false;
  const finish = (reason) => {
    if (done) return; done = true;
    try { if (obs) obs.disconnect(); } catch (e) {}
    resolve({settled: reason !== 'timeout', reason: reason,
             waited_ms: Date.now() - start, ready: document.readyState, url: location.href});
  };
  try {
    obs = new MutationObserver(() => { last = Date.now(); });
    obs.observe(document.documentElement, {subtree: true, childList: true, attributes: true});
  } catch (e) {}
  const tick = () => {
    const now = Date.now();
    if (now - start >= hard) return finish('timeout');
    // 'interactive' counts: a page that never reaches 'complete' (streaming,
    // long-poll) would otherwise always burn the whole hard cap on every read.
    // The mutation-quiet window is the real signal.
    if (document.readyState !== 'loading' && now - last >= quiet) return finish('quiet');
    setTimeout(tick, 40);
  };
  tick();
}))()"""

#: Pure-read DOM scan: every visible interactive element, with a unique CSS path.
#: It writes nothing, so ``snapshot`` keeps its read-only contract.
_DOM_SUPPLEMENT_JS = """(() => {
  const SEL = 'a[href],button,input,select,textarea,[role=button],[role=link],[role=textbox],' +
              '[role=searchbox],[role=combobox],[role=checkbox],[role=radio],[role=tab],[role=menuitem],' +
              '[contenteditable=""],[contenteditable="true"],[onclick]';
  const cap = %d;
  const esc = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/([^a-zA-Z0-9_-])/g, '\\\\$1');
  const pathOf = (el) => {
    if (el.id) {
      const byId = '#' + esc(el.id);
      try { if (document.querySelectorAll(byId).length === 1) return byId; } catch (e) {}
    }
    const parts = [];
    let n = el, guard = 0;
    while (n && n.nodeType === 1 && guard++ < 8) {
      let sel = n.tagName.toLowerCase();
      const parent = n.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter((c) => c.tagName === n.tagName);
        if (same.length > 1) sel += ':nth-of-type(' + (same.indexOf(n) + 1) + ')';
      }
      parts.unshift(sel);
      n = parent;
      if (!n || n === document.documentElement) break;
    }
    return parts.join(' > ');
  };
  const out = [];
  for (const el of document.querySelectorAll(SEL)) {
    if (out.length >= cap) break;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    let cs; try { cs = getComputedStyle(el); } catch (e) { continue; }
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
    const tag = el.tagName.toLowerCase();
    const text = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') ||
                  el.getAttribute('alt') || el.innerText || el.textContent || el.value || '')
                 .trim().replace(/\\s+/g, ' ').slice(0, 120);
    const href = (tag === 'a' && el.href) ? String(el.href).slice(0, 300) : null;
    if (!text && !href) continue;
    let role = el.getAttribute('role') || '';
    if (!role) {
      role = tag === 'a' ? 'link'
           : tag === 'button' ? 'button'
           : tag === 'select' ? 'combobox'
           : tag === 'textarea' ? 'textbox'
           : tag === 'input' ? (el.type === 'checkbox' || el.type === 'radio' ? el.type
                                : el.type === 'range' ? 'slider'
                                : el.type === 'submit' || el.type === 'button' ? 'button' : 'textbox')
           : el.isContentEditable ? 'textbox' : 'button';
    }
    const sel = pathOf(el);
    if (!sel || sel.length > 300) continue;
    out.push({selector: sel, role: role, name: text, href: href, disabled: !!el.disabled});
  }
  return {entries: out, dom_nodes: document.querySelectorAll('*').length};
})()"""


@dataclass
class AdapterOutcome:
    structured: Dict[str, Any]
    text: List[str] = field(default_factory=list)
    extra_content: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class RequestContext:
    """Per-request identity. Constructed from a verified credential (no state)."""
    client_id: str
    client_name: str
    scopes: Set[str]
    credential: Optional[ClientCredential] = None


class _DefaultProvisioner:
    """Live tab provisioning via the existing Electron/UI seam (never raw CDP)."""

    def __init__(self, cdp_url: str) -> None:
        self._cdp_url = cdp_url

    async def open(self, *, tab_id: str, url: str, label: str) -> Dict[str, Any]:
        from nervous.action_policy import get_target_registry
        from services.tab_provisioning import bring_tab_to_front, open_agent_tab

        target_id, ws_url = await open_agent_tab(tab_id, url, label, self._cdp_url)
        get_target_registry().register_tab_target(tab_id, target_id, ws_url)
        await bring_tab_to_front(tab_id, self._cdp_url)
        return {"tab_id": tab_id, "target_id": target_id, "ws_url": ws_url, "url": url}

    async def describe(self, tab_id: str) -> Optional[Dict[str, Any]]:
        from services.tab_provisioning import describe_tab

        return await describe_tab(tab_id, self._cdp_url)

    async def close(self, tab_id: str) -> None:
        """Release the MCP's hold on a tab **without destroying it**.

        Deliberately not a browser-level close: the tab stays visible in the tab
        strip (marked ``completed``) so a human can inspect what the agent did, and
        the tab bar — not the MCP — owns its lifetime. What this *does* end is the
        agent's lease: the target is unregistered and the handle is revoked, so the
        tab is no longer addressable by that client. An agent must therefore not read
        a successful ``close`` as "the tab is gone".
        """
        from nervous.action_policy import get_target_registry
        from services.tab_provisioning import set_agent_tab_status

        get_target_registry().unregister_tab_target(tab_id)
        await set_agent_tab_status(tab_id, "completed", self._cdp_url)
        return None

    async def list_tabs(self) -> List[Dict[str, Any]]:
        return []


class McpAdapters:
    def __init__(
        self,
        *,
        service_provider: Callable[[], Any],
        targets: TargetRegistry,
        refs: RefRegistry,
        auth: ClientTokenRegistry,
        lease_registry: Any,
        context_factory: Callable[..., Any],
        provisioner: Any = None,
        cdp_url: str = "http://localhost:9222",
        now: Optional[Callable[[], float]] = None,
        session_ttl: float = DEFAULT_SESSION_TTL_S,
    ) -> None:
        self._service_provider = service_provider
        self._targets = targets
        self._refs = refs
        self._auth = auth
        self._lease_registry = lease_registry
        self._context_factory = context_factory
        self._provisioner = provisioner or _DefaultProvisioner(cdp_url)
        self._now = now or time.monotonic
        self._session_ttl = float(session_ttl)
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._active_session: Dict[str, str] = {}

    # ── plumbing ────────────────────────────────────────────────────────────
    def _service(self) -> Any:
        svc = self._service_provider() if callable(self._service_provider) else self._service_provider
        if svc is None:
            raise ToolExecutionError(
                "BACKEND_UNAVAILABLE",
                "ComexToolService is not available.",
            )
        return svc

    def _require_scope(self, ctx: RequestContext, scope: str) -> None:
        if scope not in ctx.scopes:
            raise ToolExecutionError(
                "SCOPE_DENIED",
                f"Client '{ctx.client_name}' is not scoped for '{scope}'.",
                data={"scope": scope, "granted": sorted(ctx.scopes)},
            )

    @staticmethod
    def _ensure_ok(res: Any) -> Any:
        if getattr(res, "success", False):
            return res
        raise from_tool_result(res)

    def _build_context(self, handle: TabHandle, ops: Set[str], *, timeout_s: float = DEFAULT_CONTEXT_TIMEOUT_S) -> Any:
        try:
            return self._context_factory(
                task_id=f"mcp_{secrets.token_hex(4)}",
                run_id=secrets.token_hex(8),
                target_tab=handle.tab_id,
                worker_id=handle.worker_id,
                worker_token=handle.lease_token,
                timeout_seconds=timeout_s,
                permitted_operations=set(ops),
            )
        except PermissionError as pe:
            raise ToolExecutionError("UNAUTHORIZED", f"Execution context refused: {pe}") from pe
        except ToolExecutionError:
            raise
        except Exception as e:  # pragma: no cover - defensive
            raise ToolExecutionError("BACKEND_UNAVAILABLE", f"Could not build execution context: {e}") from e

    def _acquire_lease(self, *, worker_id: str, tab_id: str, target_id: Optional[str], ws_url: Optional[str], ttl: Optional[float]) -> Any:
        try:
            return self._lease_registry.acquire_lease(
                worker_id=worker_id,
                tab_id=tab_id,
                cdp_ws_url=ws_url,
                canonical_target_id=target_id,
                ttl_seconds=ttl,
                trusted_issuer=True,
            )
        except PermissionError as pe:
            raise ToolExecutionError(
                "OPERATION_FAILED",
                f"Could not lease the tab: {pe}",
                recovery="Another client already holds this tab. Pick a different tab with the `tab` tool.",
            ) from pe
        except Exception as e:
            raise ToolExecutionError("OPERATION_FAILED", f"Could not lease the tab: {e}") from e

    # ── session ─────────────────────────────────────────────────────────────
    async def session(self, ctx: RequestContext, args: Dict[str, Any]) -> AdapterOutcome:
        self._require_scope(ctx, "session")
        op = str(args.get("op") or "start").strip().lower()
        name = str(args.get("name") or "comex-run").strip()[:120]
        category = str(args.get("category") or "general").strip()[:64]

        if op == "get":
            sid = self._active_session.get(ctx.client_id)
            record = self._sessions.get(sid) if sid else None
            if not record:
                raise ToolExecutionError("NO_SESSION", "No active session for this client.")
            return AdapterOutcome(structured=dict(record), text=[f"session {record['session_id']} ({record['name']})"])

        if op == "stop":
            sid = self._active_session.pop(ctx.client_id, None)
            record = self._sessions.pop(sid, None) if sid else None
            if record and record.get("handle"):
                self._targets.revoke(record["handle"])
            return AdapterOutcome(
                structured={"stopped": True, "session_id": sid},
                text=[f"session {sid or '(none)'} stopped"],
            )

        if op != "start":
            raise ToolExecutionError("VALIDATION_ERROR", f"Unknown session op '{op}'.", data={"allowed": ["start", "get", "stop"]})

        handle = self._targets.resolve(str(args.get("target") or ""), ctx.client_id)
        session_id = f"sess_{secrets.token_hex(8)}"
        now = self._now()
        record = {
            "session_id": session_id,
            "client_id": ctx.client_id,
            "name": name,
            "category": category,
            "handle": handle.handle,
            "tab_id": handle.tab_id,
            "fallback": handle.fallback(),
            "created_at": now,
            "expires_at": now + self._session_ttl,
        }
        self._sessions[session_id] = record
        self._active_session[ctx.client_id] = session_id
        handle.session_id = session_id
        return AdapterOutcome(structured=dict(record), text=[f"session {session_id} ({name}) bound to tab {handle.tab_id}"])

    # ── tab ─────────────────────────────────────────────────────────────────
    async def tab(self, ctx: RequestContext, args: Dict[str, Any]) -> AdapterOutcome:
        self._require_scope(ctx, "tab")
        action = str(args.get("action") or "list").strip().lower()

        if action == "list":
            handles = self._targets.list_for_client(ctx.client_id)
            tabs = [h.public() for h in handles]
            lines = [f"{t['handle']} tab={t['tab_id']} url={t.get('url') or ''}" for t in tabs]
            return AdapterOutcome(structured={"tabs": tabs, "count": len(tabs)}, text=lines or ["no tabs leased to this client"])

        if action == "new":
            tab_id = f"mcp-{secrets.token_hex(6)}"
            url = str(args.get("url") or "https://www.google.com/")
            label = str(args.get("name") or "comex-mcp")
            worker_id = f"mcp-{ctx.client_id}-{secrets.token_hex(4)}"
            opened = await self._provisioner.open(tab_id=tab_id, url=url, label=label)
            tab_id = str(opened.get("tab_id") or tab_id)
            target_id = opened.get("target_id")
            ws_url = opened.get("ws_url")
            lease = self._acquire_lease(worker_id=worker_id, tab_id=tab_id, target_id=target_id, ws_url=ws_url, ttl=None)
            handle = self._targets.issue(
                client_id=ctx.client_id,
                tab_id=tab_id,
                worker_id=worker_id,
                lease_token=lease.lease_token,
                target_id=target_id,
                url=str(opened.get("url") or url),
                index=int(args.get("index") or 0),
            )
            return AdapterOutcome(
                structured={"handle": handle.handle, "tab": handle.public()},
                text=[f"opened tab {tab_id} -> handle {handle.handle} (fallback {handle.fallback()})"],
            )

        if action == "select":
            target = str(args.get("target") or "")
            existing = None
            try:
                existing = self._targets.resolve(target, ctx.client_id)
            except ToolExecutionError:
                existing = self._targets.reattach(ctx.client_id, target)
            if existing is None:
                raise ToolExecutionError(
                    "TARGET_NOT_BOUND",
                    "Could not select that tab: the handle is unknown and the `url@index` fallback matched nothing.",
                    data={"target": target},
                )
            refreshed = self._targets.issue(
                client_id=existing.client_id,
                tab_id=existing.tab_id,
                worker_id=existing.worker_id,
                lease_token=existing.lease_token,
                target_id=existing.target_id,
                url=existing.url,
                index=existing.index,
                session_id=existing.session_id,
            )
            return AdapterOutcome(
                structured={"handle": refreshed.handle, "tab": refreshed.public()},
                text=[f"selected tab {refreshed.tab_id} -> handle {refreshed.handle}"],
            )

        if action == "close":
            handle = self._targets.resolve(str(args.get("target") or ""), ctx.client_id)
            try:
                self._lease_registry.revoke_lease(handle.worker_id, handle.tab_id, trusted_caller=True)
            except Exception:
                pass
            try:
                from nervous.cdp_session import cleanup_worker_sessions

                await cleanup_worker_sessions(handle.worker_id)
            except Exception:
                pass
            await self._provisioner.close(handle.tab_id)
            self._targets.revoke_for_tab(handle.tab_id)
            self._refs.clear(ctx.client_id, handle.tab_id)
            return AdapterOutcome(structured={"closed": True, "tab_id": handle.tab_id}, text=[f"closed tab {handle.tab_id}"])

        raise ToolExecutionError("VALIDATION_ERROR", f"Unknown tab action '{action}'.", data={"allowed": ["new", "select", "close", "list"]})

    # ── snapshot ────────────────────────────────────────────────────────────
    async def snapshot(self, ctx: RequestContext, args: Dict[str, Any]) -> AdapterOutcome:
        self._require_scope(ctx, "snapshot")
        handle = self._targets.resolve(str(args.get("target") or ""), ctx.client_id)
        depth = int(args.get("depth", 12))
        scope = args.get("scope")
        max_bytes = int(args.get("max_bytes", DEFAULT_MAX_BYTES))
        settle = bool(args.get("settle", True))
        include_text = bool(args.get("include_text", True))
        svc = self._service()
        context = self._build_context(handle, {"cdp"})

        previous = self._refs.state_for(ctx.client_id, handle.tab_id)
        render, supplemented = await self._read_page(
            svc,
            context,
            depth=depth,
            scope=str(scope) if scope else None,
            max_bytes=max_bytes,
            previous=previous,
            settle=settle,
        )
        self._refs.store(ctx.client_id, handle.tab_id, render.state)

        # Read the page's text when requested (`include_text=False` skips the innerText dump for compact VSPC IR).
        page_text = ""
        if include_text:
            try:
                txt_res = await svc.cdp(context, "Runtime.evaluate",
                                        {"expression": "document.body ? document.body.innerText : ''",
                                         "returnByValue": True})
                if getattr(txt_res, "success", False):
                    data = getattr(txt_res, "data", None)
                    if isinstance(data, dict):
                        r = data.get("result") if isinstance(data.get("result"), dict) else data
                        if isinstance(r, dict):
                            page_text = str(r.get("value") or "")
            except Exception:
                page_text = ""
            page_text = page_text[:8000]
        render.state.page_text = page_text

        ref_entries = [render.state.entries[r] for r in render.state.order]
        # Two elements that differ only by the container they sit in are
        # indistinguishable in a flat ref index — the indented tree that used to be
        # re-rendered into `content` was the only carrier of nesting. So the ancestor
        # hint is paid for only where it is load-bearing: a (role, name) that is not
        # unique in this snapshot.
        ambiguous: Dict[Any, int] = {}
        for entry in ref_entries:
            key = (entry.role, entry.name)
            ambiguous[key] = ambiguous.get(key, 0) + 1

        structured = {
            "ok": True,
            "target": handle.handle,
            "tab_id": handle.tab_id,
            "url": render.state.url or handle.url,
            "generation": render.generation,
            "node_count": render.node_count,
            "bytes": render.bytes_total,
            "truncated": render.truncated,
            "spilled_to": render.spilled_to,
            "dom_supplemented": supplemented,
            "vspc": render.state.vspc_stats or {},
            "refs": [entry.public(context=ambiguous[(entry.role, entry.name)] > 1)
                     for entry in ref_entries],
            "page_text": page_text,
            "untrusted": True,
        }
        return AdapterOutcome(structured=structured,
                             text=_snapshot_text_blocks(structured, page_text))

    # ── act ─────────────────────────────────────────────────────────────────
    async def act(self, ctx: RequestContext, args: Dict[str, Any]) -> AdapterOutcome:
        self._require_scope(ctx, "act")
        handle = self._targets.resolve(str(args.get("target") or ""), ctx.client_id)
        actions = args.get("actions") or []
        fields = args.get("fields") or []
        if not isinstance(actions, list) or not isinstance(fields, list):
            raise ToolExecutionError("VALIDATION_ERROR", "`actions` and `fields` must be arrays.")
        if not actions and not fields:
            raise ToolExecutionError("VALIDATION_ERROR", "Provide at least one action or field.")
        if len(actions) + len(fields) > 15:
            raise ToolExecutionError("VALIDATION_ERROR", "At most 15 batched actions/fields per call.")

        diff = args.get("diff", "summary")
        diff_limit = _normalize_diff(diff)
        timeout_ms = int(args.get("timeout_ms", 15000))
        on_dialog = str(args.get("on_dialog") or "auto").strip().lower()
        if on_dialog not in ("auto", "accept", "dismiss"):
            raise ToolExecutionError("VALIDATION_ERROR", "`on_dialog` must be auto, accept, or dismiss.")
        until_spec = args.get("until")
        if until_spec is not None and not isinstance(until_spec, dict):
            raise ToolExecutionError("VALIDATION_ERROR", "`until` must be an object.")

        planned: List[tuple[str, Dict[str, Any]]] = []
        ops: Set[str] = set()
        for raw in actions:
            if not isinstance(raw, dict):
                raise ToolExecutionError("VALIDATION_ERROR", "Each `actions[]` entry must be an object.")
            verb = str(raw.get("op") or "click").strip().lower()
            if verb not in ACTION_OPERATION:
                raise ToolExecutionError("VALIDATION_ERROR", f"Unknown action op '{verb}'.", data={"allowed": sorted(ACTION_OPERATION)})
            planned.append((verb, raw))
            ops.add(ACTION_OPERATION[verb])
            if verb == "paste" and raw.get("submit"):
                ops.add("press_keys")
        for raw in fields:
            if not isinstance(raw, dict):
                raise ToolExecutionError("VALIDATION_ERROR", "Each `fields[]` entry must be an object.")
            verb = str(raw.get("op") or "type").strip().lower()
            if verb not in ACTION_OPERATION:
                raise ToolExecutionError("VALIDATION_ERROR", f"Unknown action op '{verb}'.", data={"allowed": sorted(ACTION_OPERATION)})
            planned.append((verb, raw))
            ops.add(ACTION_OPERATION[verb])
            if verb == "paste" and raw.get("submit"):
                ops.add("press_keys")
        # Ref resolution (DOM.resolveNode, Runtime.callFunctionOn) and post-action
        # diff (Accessibility.getFullAXTree) both go through svc.cdp(context, ...).
        context = self._build_context(handle, (ops or {"click"}) | {"cdp"})

        svc = self._service()
        before = self._refs.state_for(ctx.client_id, handle.tab_id)
        steps: List[Dict[str, Any]] = []

        legacy_settle = os.environ.get("COMEX_MCP_SETTLE_MODE", "two_stage").strip().lower() == "legacy"
        session = None
        if hasattr(svc, "acquire_act_session"):
            sess, err_res = await svc.acquire_act_session(context)
            if err_res is not None:
                raise from_tool_result(err_res)
            session = sess
        feed = None if legacy_settle else (getattr(session, "effect_feed", None) if session is not None else getattr(svc, "effect_feed", None))

        seq0 = feed.current_seq() if feed is not None else 0
        t0 = feed.now() if feed is not None else time.monotonic()
        last_typed_selector: Optional[str] = None
        last_typed_text: Optional[str] = None
        acted_selectors: List[str] = []
        until_scopes: List[str] = []
        base_pre: Optional[Dict[str, Any]] = None
        if isinstance(until_spec, dict) and until_spec.get("any_of"):
            for pred in until_spec.get("any_of") or []:
                if isinstance(pred, dict):
                    ch = pred.get("change")
                    if isinstance(ch, str) and (ch.startswith("@") or ch.startswith("#") or ch.startswith(".")):
                        sc = ch
                    else:
                        sc = pred.get("region") or (pred.get("scope") if pred.get("scope") != "page" else None)
                    if sc and str(sc) not in until_scopes:
                        until_scopes.append(str(sc))
            base_pre = await self._capture_until_snapshot(svc, context, until_scopes, before)

        until_out = None
        if session is not None:
            session.take_last_dialog()
            session.on_dialog_mode = on_dialog
        try:
            for idx, (verb, action) in enumerate(planned):
                try:
                    step_result = await self._run_action(svc, context, ctx, handle, verb, action, timeout_ms)
                except ToolExecutionError as exc:
                    missing_target = (
                        exc.cause in ("ELEMENT_NOT_FOUND", "STALE_REF")
                        or ("not found" in (exc.message or "").lower())
                    )
                    if idx > 0 and feed is not None and missing_target:
                        # Adaptive wait for dynamic fields (e.g. batch_form 250ms field creation)
                        async def _retry_resolve() -> Optional[str]:
                            try:
                                sel = await self._selector_for(
                                    svc, context, ctx, handle, action,
                                    required=verb in ("click", "type", "select", "paste"),
                                    interactive_only=verb in ("click", "type", "select", "paste", "scroll"),
                                )
                                if sel:
                                    res = await svc.cdp(context, "Runtime.evaluate", {
                                        "expression": f"Boolean(document.querySelector({_js_literal(sel)}))",
                                        "returnByValue": True,
                                        "silent": True,
                                    })
                                    if not _remote_value(res):
                                        return None
                                return sel
                            except ToolExecutionError:
                                return None

                        resolved, _ = await adaptive_late_bind(
                            _retry_resolve, feed, seq0=seq0, noise_filter=feed.noise_filter
                        )
                        if resolved is not None:
                            step_result = await self._run_action(svc, context, ctx, handle, verb, action, timeout_ms)
                        else:
                            raise
                    else:
                        raise
                steps.append(step_result)
                if step_result.get("_selector"):
                    acted_selectors.append(str(step_result["_selector"]))
                if verb in ("type", "paste"):
                    last_typed_selector = step_result.get("_selector")
                    last_typed_text = str(action.get("text", ""))
                elif verb == "select":
                    last_typed_selector = step_result.get("_selector")
                    last_typed_text = str(action.get("value", ""))

            settle_out = None
            hidden = False
            if feed is not None:
                hidden = await self._is_tab_hidden(svc, context)
                canvas_target = await self._is_canvas_target(svc, context, steps)

                async def _readback() -> bool:
                    if not last_typed_selector or last_typed_text is None:
                        return False
                    return await self._value_readback_matches(svc, context, last_typed_selector, last_typed_text)

                async def _sync_layout() -> None:
                    try:
                        await svc.cdp(context, "Runtime.evaluate", {
                            "expression": "document.body ? document.body.getBoundingClientRect().height : 0",
                            "returnByValue": True, "silent": True,
                        })
                    except Exception:
                        pass

                async def _wait_raf() -> None:
                    try:
                        await svc.cdp(context, "Runtime.evaluate", {
                            "expression": "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(1))))",
                            "awaitPromise": True, "returnByValue": True, "silent": True,
                        })
                    except Exception:
                        pass

                settle_out = await run_two_stage_settle(
                    feed,
                    seq0=seq0,
                    t0=t0,
                    action_kinds=[v for v, _ in planned],
                    noise_filter=feed.noise_filter,
                    canvas_target=canvas_target,
                    hidden=hidden,
                    value_readback_fn=_readback if (last_typed_selector is not None) else None,
                    sync_layout_fn=_sync_layout,
                    wait_raf_fn=_wait_raf,
                )
                if settle_out.reason == "dialog" and session is not None:
                    # Wait for Page.handleJavaScriptDialog tasks & synchronous post-dialog JS updates
                    tasks = list(getattr(session, "_dialog_tasks", ()))
                    if tasks:
                        await asyncio.wait(tasks, timeout=0.5)
                    seq_after_dlg = feed.current_seq()
                    t_after_dlg = feed.now()
                    await run_two_stage_settle(
                        feed,
                        seq0=seq_after_dlg,
                        t0=t_after_dlg,
                        action_kinds=["wait"],
                        noise_filter=feed.noise_filter,
                        hidden=hidden,
                        sync_layout_fn=_sync_layout,
                        wait_raf_fn=_wait_raf,
                        cap_s=0.400,
                    )
                if (
                    isinstance(until_spec, dict)
                    and until_spec.get("any_of")
                    and base_pre is not None
                    and settle_out.status != "no_effect"
                ):
                    acted_ids = await self._resolve_acted_node_ids(svc, context, acted_selectors)

                    async def _cap_until_now() -> Dict[str, Any]:
                        return await self._capture_until_snapshot(svc, context, until_scopes, before)

                    async def _post_nav_settle() -> None:
                        await run_two_stage_settle(
                            feed,
                            seq0=feed.current_seq(),
                            t0=feed.now(),
                            action_kinds=["wait"],
                            noise_filter=feed.noise_filter,
                            hidden=hidden,
                            sync_layout_fn=_sync_layout,
                            wait_raf_fn=_wait_raf,
                        )

                    until_out = await wait_until(
                        until_spec,
                        feed=feed,
                        seq0=seq0,
                        base_pre=base_pre,
                        capture_now_fn=_cap_until_now,
                        acted_ids=acted_ids,
                        noise_filter=feed.noise_filter,
                        post_nav_settle_fn=_post_nav_settle,
                        new_doc_already=bool(settle_out.new_doc),
                    )
        finally:
            if session is not None:
                session.on_dialog_mode = "auto"

        last_selector = next((s.get("_selector") for s in reversed(steps) if s.get("_selector")), None)

        # Strip internal _selector before returning steps
        for s in steps:
            s.pop("_selector", None)

        expectations = [s["expect"] for s in steps if isinstance(s.get("expect"), dict)]
        expect_failed = any(e.get("met") is False for e in expectations)
        expect_met = any(e.get("met") is True for e in expectations)

        delta: Dict[str, Any] = {"status": "skipped"}
        delta_unavailable = False
        structure_changed = False
        full_view_text: Optional[str] = None
        baseline = before is not None

        dialog_info = settle_out.dialog if settle_out is not None else None
        if dialog_info is None and session is not None:
            dialog_info = session.take_last_dialog()

        if settle_out is not None and settle_out.status == "no_effect" and not expect_met:
            hit_diag = await self._hit_test_selector(svc, context, last_selector) if last_selector else None
            delta = {"status": "no_effect"}
            if hit_diag is not None:
                delta["hit_test"] = hit_diag
            measured = True
        elif diff_limit > 0 and baseline:
            try:
                after = await self._post_snapshot(svc, handle, context, settle=(settle_out is None))
                after_text = await self._read_page_text(svc, context)
                after.page_text = after_text
                delta = _compute_delta(before, after, diff_limit)
                text_diff = _diff_page_text(before.page_text, after_text)
                if text_diff:
                    delta["text_added"] = text_diff
                structure_changed = bool(delta.get("changed") or delta.get("added") or delta.get("removed"))
                if before.url and after.url and _urls_differ(before.url, after.url):
                    structure_changed = True
                    delta["url_changed"] = {"from": before.url, "to": after.url}
                self._refs.store(ctx.client_id, handle.tab_id, after)
                if (settle_out is not None and settle_out.new_doc) or delta.get("url_changed") or (delta["added"] + delta["removed"] + delta["changed"] > diff_limit):
                    full_view_text = self._render_inline_view(after, max_refs=50, page_text=after_text)
            except ToolExecutionError as exc:
                delta = {"status": "unavailable", "cause": exc.cause, "message": exc.message}
                delta_unavailable = True
            measured = not delta_unavailable
        elif diff_limit > 0:
            if settle_out is not None:
                try:
                    after = await self._post_snapshot(svc, handle, context, settle=False)
                    after_text = await self._read_page_text(svc, context)
                    after.page_text = after_text
                    self._refs.store(ctx.client_id, handle.tab_id, after)
                    delta = {"status": "ok" if settle_out.status in ("ok", "navigated") else "no-baseline",
                             "added": [after.entries[r].public() for r in after.order[:diff_limit]]}
                    if after_text:
                        delta["text_added"] = after_text[:1200]
                    full_view_text = self._render_inline_view(after, max_refs=50, page_text=after_text)
                    structure_changed = True
                except ToolExecutionError as exc:
                    delta = {"status": "unavailable", "cause": exc.cause, "message": exc.message}
                    delta_unavailable = True
                measured = not delta_unavailable
            else:
                delta = {"status": "no-baseline"}
                measured = False
        else:
            delta = {"status": "none"}
            measured = False

        if expect_failed:
            verification = "no-op"
        elif expect_met or (measured and structure_changed):
            verification = "confirmed"
        elif settle_out is not None and settle_out.status == "no_effect":
            verification = "no-op"
        elif measured:
            verification = "no-op"
        else:
            verification = "unavailable"

        page_changed = any(bool(s.get("changed")) for s in steps)
        current = self._refs.state_for(ctx.client_id, handle.tab_id)
        act_status = settle_out.status if settle_out is not None else ("no_effect" if verification == "no-op" else "ok")
        if until_out is not None:
            if until_out.timed_out:
                act_status = "timeout_partial"
            elif until_out.navigated and not any(
                isinstance(p, dict) and p.get("url") is not None for p in (until_spec or {}).get("any_of") or []
            ):
                act_status = "navigated"
            if until_out.dialog is not None and dialog_info is None:
                dialog_info = until_out.dialog
        structured: Dict[str, Any] = {
            "ok": True,
            "status": act_status,
            "target": handle.handle,
            "tab_id": handle.tab_id,
            "verification": verification,
            "page_changed": page_changed,
            "steps": steps,
            "delta": delta,
            "refs_fresh": list(current.order) if (diff_limit > 0 and current is not None) else [],
            "untrusted": True,
        }
        if settle_out is not None:
            structured["settle"] = {
                "reason": settle_out.reason,
                "waited_ms": settle_out.waited_ms,
                "unsettled": settle_out.unsettled,
            }
        if until_out is not None:
            u_payload: Dict[str, Any] = {
                "matched": until_out.matched,
                "waited_ms": until_out.waited_ms,
                "timed_out": until_out.timed_out,
                "heuristic": until_out.heuristic,
            }
            if until_out.navigated:
                u_payload["navigated"] = True
            if until_out.delta is not None:
                u_payload["delta"] = until_out.delta
            if until_out.view is not None:
                u_payload["view"] = until_out.view
            structured["until"] = u_payload
        nav_payload: Dict[str, Any] = {}
        if current is not None and current.url:
            nav_payload["url"] = current.url
        if settle_out is not None and settle_out.new_doc:
            nav_payload["new_document"] = True
        if dialog_info is not None:
            nav_payload["dialog"] = dialog_info
        if nav_payload:
            structured["nav"] = nav_payload
        if full_view_text is not None:
            structured["full_view"] = full_view_text
        if expect_failed:
            structured["expectations_failed"] = [
                {"index": i, **e} for i, e in enumerate(expectations) if e.get("met") is False
            ]
            structured["recovery"] = (
                "An explicit expectation failed, so the action did not take effect. Act on "
                "`refs_fresh` in this same response; do not re-snapshot."
            )
        elif any(e.get("met") is None for e in expectations):
            # A check that could not run is not a failure, but it must be visible
            # without the client drilling into `steps[]`. The usual cause is a V8
            # side-effect refusal: `document.getElementById` is not evaluable under
            # `throwOnSideEffect`; `document.querySelector` is.
            structured["expectations_unavailable"] = [
                {"index": i, **e} for i, e in enumerate(expectations) if e.get("met") is None
            ]
            structured["recovery"] = (
                "An `expect` could not be evaluated, so it neither confirmed nor denied anything. "
                "Prefer a value read through `document.querySelector` (or the declarative "
                "`text_contains` / `url_contains` / `selector` keys); `document.getElementById` "
                "is refused by the engine."
            )
        elif verification == "no-op" and page_changed:
            structured["recovery"] = (
                "The page reported a liveness change but the structure is unchanged. If you expected "
                "a visible effect, add an `expect` (e.g. {\"text_contains\": \"...\"}) or act on `refs_fresh`."
            )
        elif verification == "unavailable":
            structured["recovery"] = (
                "This call measured nothing: there was no `snapshot` baseline, or `diff` was \"none\". "
                "Take a `snapshot` first, or pass `diff` (\"summary\" or an integer) or an `expect` to decide."
            )
        return AdapterOutcome(structured=structured, text=_act_text_blocks(structured))

    # ── run (composite) ─────────────────────────────────────────────────────
    async def run(self, ctx: RequestContext, args: Dict[str, Any]) -> AdapterOutcome:
        """
        Execute a declarative chain of steps in one call.

        This is the turn-reduction lever: a whole ``navigate → act → snapshot``
        chain that would otherwise cost the model several round-trips costs one.
        Each step is dispatched through this module's own granular adapter method,
        so Method E, the action lock, leases and scope checks all still apply —
        there is no new primitive and no code execution.

        Addressing: inside a single ``run`` the agent authors every step before it
        sees the page, so ``act`` steps must use a CSS ``selector`` (or a ``ref``
        carried over from a *previous* turn's snapshot). A ``snapshot`` step's
        refs are returned for the *next* turn. Execution stops at the first failed
        step; the partial result and the failure cause are returned.
        """
        self._require_scope(ctx, "act")
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ToolExecutionError("VALIDATION_ERROR", "`steps` must be a non-empty array.")
        if len(steps) > 40:
            raise ToolExecutionError("VALIDATION_ERROR", "At most 40 steps per `run`.")

        default_diff = args.get("diff", "summary")
        timeout_ms = int(args.get("timeout_ms", 30000))
        # Resolve once so a bad handle fails before any step has side effects.
        handle = self._targets.resolve(str(args.get("target") or ""), ctx.client_id)

        results: List[Dict[str, Any]] = []
        last_out: Optional[AdapterOutcome] = None
        # Aggregate the *last meaningful* step's verdict, not the strongest and not
        # the last. Two corrections, both found adversarially:
        #   * a trailing `wait`/`read` runs `act` with diff="none" and so reports
        #     `unavailable` — it measured nothing and must not overwrite an earlier
        #     `confirmed` (that would make a working chain look inert);
        #   * but a step that *did* measure and found nothing (`no-op`) is real
        #     negative evidence, and must not be hidden behind an earlier
        #     `confirmed` (that would report success for a chain whose last goal
        #     did not take effect).
        # A failed expectation anywhere denies the whole chain, exactly as it does
        # inside a single `act`.
        verification = "unavailable"
        any_expect_failed = False
        for index, raw in enumerate(steps):
            if not isinstance(raw, dict):
                return self._run_failure(ctx, handle, index, "?", results, "VALIDATION_ERROR",
                                         "Each `steps[]` entry must be an object.")
            op = str(raw.get("op") or "").strip().lower()
            try:
                out = await self._run_step(ctx, handle, op, raw, default_diff, timeout_ms)
            except ToolExecutionError as exc:
                return self._run_failure(ctx, handle, index, op or "?", results, exc.cause, exc.message,
                                         recovery=exc.recovery)
            last_out = out
            step_verification = out.structured.get("verification")
            if out.structured.get("expectations_failed"):
                any_expect_failed = True
            if step_verification in ("confirmed", "no-op"):
                verification = step_verification
            results.append({"index": index, "op": op, "ok": True, "result": out.structured})

        if any_expect_failed:
            verification = "no-op"

        current = self._refs.state_for(ctx.client_id, handle.tab_id)
        structured = {
            "ok": True,
            "target": handle.handle,
            "tab_id": handle.tab_id,
            "verification": verification,
            "step_count": len(results),
            "failed_step": None,
            "cause": None,
            "steps": results,
            "refs_fresh": list(current.order) if current is not None else [],
            "untrusted": True,
        }
        if any_expect_failed:
            structured["expectations_failed"] = [
                {"step": r["index"], **e}
                for r in results
                for e in ((r["result"].get("expectations_failed")) or [])
            ]
            structured["recovery"] = (
                "A step's explicit expectation failed, so that step did not take effect even though "
                "the chain continued. Act on `refs_fresh`; do not re-snapshot."
            )
        return AdapterOutcome(
            structured=structured,
            text=self._run_text_blocks(structured, results, current, last_out=last_out),
        )

    async def _run_step(
        self,
        ctx: RequestContext,
        handle: TabHandle,
        op: str,
        raw: Dict[str, Any],
        default_diff: Any,
        timeout_ms: int,
    ) -> AdapterOutcome:
        if op == "navigate":
            url = raw.get("url")
            if not url:
                raise ToolExecutionError("VALIDATION_ERROR", "navigate step needs a `url`.")
            return await self.act(ctx, {
                "target": handle.handle,
                "actions": [{"op": "navigate", "url": url}],
                "diff": raw.get("diff", default_diff),
                "timeout_ms": timeout_ms,
            })
        if op == "snapshot":
            snap_args: Dict[str, Any] = {"target": handle.handle}
            for key in ("depth", "scope", "max_bytes"):
                if raw.get(key) is not None:
                    snap_args[key] = raw[key]
            return await self.snapshot(ctx, snap_args)
        if op == "act":
            return await self.act(ctx, {
                "target": handle.handle,
                "actions": raw.get("actions") or [],
                "fields": raw.get("fields") or [],
                "diff": raw.get("diff", default_diff),
                "timeout_ms": timeout_ms,
            })
        if op == "wait":
            action = {"op": "wait", "condition": raw.get("condition") or raw.get("for") or {}}
            return await self.act(ctx, {
                "target": handle.handle,
                "actions": [action],
                "diff": raw.get("diff", "none"),
                "timeout_ms": int(raw.get("timeout_ms", timeout_ms)),
            })
        if op == "read":
            return self._read_ref(ctx, handle, raw)
        raise ToolExecutionError(
            "VALIDATION_ERROR",
            f"Unknown run op '{op}'.",
            data={"allowed": ["navigate", "snapshot", "act", "read", "wait"]},
        )

    def _read_ref(self, ctx: RequestContext, handle: TabHandle, raw: Dict[str, Any]) -> AdapterOutcome:
        """Cheap, CDP-free read of an element's last-seen role/name/value."""
        ref = str(raw.get("ref") or "")
        if not ref:
            raise ToolExecutionError("VALIDATION_ERROR", "read step needs a `ref` from `snapshot`.")
        entry = self._refs.lookup(ctx.client_id, handle.tab_id, ref)
        structured = {
            "ok": True,
            "ref": entry.ref,
            "role": entry.role,
            "name": entry.name,
            "value": entry.value,
            "href": entry.href,
            "untrusted": True,
        }
        return AdapterOutcome(structured=structured, text=[_fence(f"{entry.role}: {entry.name or entry.value or ''}", "READ")])

    def _run_text_blocks(
        self,
        structured: Dict[str, Any],
        results: List[Dict[str, Any]],
        current: Optional[SnapshotState],
        *,
        last_out: Optional[AdapterOutcome] = None,
        failed_index: Optional[int] = None,
        failed_op: Optional[str] = None,
        failed_cause: Optional[str] = None,
        failed_message: Optional[str] = None,
    ) -> List[str]:
        """Format compact per-step status lines + bounded final-state view for `run()`."""
        lines: List[str] = []
        if failed_index is not None:
            lines.append(f"run failed at step {failed_index} ({failed_op}): [{failed_cause}] {failed_message}")
        else:
            lines.append(f"run: {len(results)} step(s), verification={structured.get('verification')}")

        for r in results:
            res = r.get("result") or {}
            op = r.get("op") or "?"
            idx = r.get("index")
            if op == "snapshot":
                lines.append(f"  [{idx}] snapshot: ok (refs={len(res.get('refs') or [])}, url={res.get('url') or ''})")
            elif op == "read":
                lines.append(f"  [{idx}] read: ok ({res.get('role')} {res.get('name') or res.get('value') or ''})")
            else:
                st = res.get("status") or "ok"
                ver = res.get("verification") or "unavailable"
                lines.append(f"  [{idx}] {op}: {st} (verification={ver})")

        if failed_index is not None:
            lines.append(f"  [{failed_index}] {failed_op}: FAIL [{failed_cause}] {failed_message}")

        if structured.get("expectations_failed"):
            lines.append(f"expectations_failed: {structured['expectations_failed']}")
        if structured.get("recovery"):
            lines.append(f"recovery: {structured['recovery']}")

        view_parts: List[str] = []
        has_view_already = False
        if failed_index is None and last_out is not None and results:
            last_op = results[-1].get("op")
            last_structured = results[-1].get("result") or {}
            if last_op in ("snapshot", "read"):
                view_parts.extend(str(t) for t in (last_out.text or []) if t)
                has_view_already = bool(view_parts)
            else:
                delta_lines = _act_text_lines(last_structured)
                if delta_lines:
                    view_parts.append("\n".join(delta_lines))
                if last_structured.get("full_view"):
                    has_view_already = True

        if not has_view_already and current is not None:
            view_parts.append(
                self._render_inline_view(current, max_refs=50, page_text=current.page_text or "")
            )
        elif not has_view_already and structured.get("refs_fresh"):
            view_parts.append("refs_fresh: " + " ".join(str(r) for r in structured["refs_fresh"][:50]))

        body = "\n".join(lines + ([p for p in view_parts if p] if view_parts else []))
        max_chars = 6500
        if len(body) > max_chars:
            suffix = '\n... (truncated; call snapshot(scope="eN") for a subtree or full view)'
            body = body[: max_chars - len(suffix)] + suffix
        return [_fence(body, "RUN_RESULT")] if structured.get("untrusted") else [body]

    def _run_failure(
        self,
        ctx: RequestContext,
        handle: TabHandle,
        index: int,
        op: str,
        results: List[Dict[str, Any]],
        cause: str,
        message: str,
        recovery: Optional[str] = None,
    ) -> AdapterOutcome:
        current = self._refs.state_for(ctx.client_id, handle.tab_id)
        structured: Dict[str, Any] = {
            "ok": False,
            "target": handle.handle,
            "tab_id": handle.tab_id,
            "verification": "unavailable",
            "step_count": len(results),
            "failed_step": index,
            "cause": cause,
            "message": message,
            "steps": results + [{"index": index, "op": op, "ok": False, "cause": cause, "message": message}],
            "refs_fresh": list(current.order) if current is not None else [],
            "untrusted": True,
        }
        if recovery:
            structured["recovery"] = recovery
        return AdapterOutcome(
            structured=structured,
            text=self._run_text_blocks(
                structured,
                results,
                current,
                failed_index=index,
                failed_op=op,
                failed_cause=cause,
                failed_message=message,
            ),
        )

    async def _run_action(
        self,
        svc: Any,
        context: Any,
        ctx: RequestContext,
        handle: TabHandle,
        verb: str,
        action: Dict[str, Any],
        timeout_ms: int,
    ) -> Dict[str, Any]:
        if not isinstance(action, dict):
            raise ToolExecutionError("VALIDATION_ERROR", "Each action must be an object.")
        selector = await self._selector_for(
            svc, context, ctx, handle, action,
            required=verb in ("click", "type", "select", "paste"),
            # Every verb that resolves a target resolves it to an *interactive*
            # element, so role+name is never a stronger capability than a ref. A
            # non-interactive element (a container, say) is reachable by `selector`.
            interactive_only=verb in ("click", "type", "select", "paste", "scroll"),
        )
        try:
            if verb == "click":
                res = await svc.click(context, selector)
            elif verb == "type":
                res = await svc.type(
                    context,
                    selector,
                    str(action.get("text", "")),
                    clear_first=bool(action.get("clear_first", True)),
                    submit=bool(action.get("submit", False)),
                )
            elif verb == "paste":
                res = await self._paste_into(svc, context, selector, str(action.get("text", "")))
                if action.get("submit"):
                    self._ensure_ok(await svc.press_keys(context, keys=["Enter"]))
            elif verb == "select":
                res = await svc.select_option(context, selector, str(action.get("value", "")))
            elif verb == "press":
                res = await svc.press_keys(context, keys=action.get("keys"), text=action.get("text"))
            elif verb == "scroll":
                # Use the *resolved* target: a ref or role+name was resolved above,
                # and dispatching `action['selector']` instead would silently scroll
                # the window while reporting success.
                res = await svc.scroll(context, delta_y=float(action.get("delta_y") or 0), delta_x=float(action.get("delta_x") or 0),
                                       selector=selector)
            elif verb == "wait":
                res = await svc.wait_for(context, action.get("condition") or action.get("for") or {}, timeout_ms=timeout_ms)
            elif verb == "navigate":
                url = action.get("url")
                if not url:
                    raise ToolExecutionError("VALIDATION_ERROR", "navigate needs a `url`.")
                res = await svc.navigate(context, str(url))
            else:  # pragma: no cover - guarded above
                raise ToolExecutionError("UNKNOWN_TOOL", f"Unknown action op '{verb}'.")
        except ToolExecutionError:
            raise
        except Exception as e:  # service raised unexpectedly
            raise ToolExecutionError("OPERATION_FAILED", f"Action '{verb}' failed: {e}") from e
        res = self._ensure_ok(res)
        data = getattr(res, "data", None)
        changed = bool(isinstance(data, dict) and data.get("page_changed"))
        step: Dict[str, Any] = {"op": verb, "ok": True, "changed": changed, "result": data}
        if selector:
            step["_selector"] = selector
        expect = action.get("expect")
        if isinstance(expect, dict) and expect:
            step["expect"] = await self._evaluate_expectation(svc, context, selector, expect)
        return step

    async def _selector_for(
        self,
        svc: Any,
        context: Any,
        ctx: RequestContext,
        handle: TabHandle,
        action: Dict[str, Any],
        *,
        required: bool,
        interactive_only: bool = False,
    ) -> Optional[str]:
        ref = action.get("ref")
        if ref:
            return await self._selector_for_ref(svc, context, ctx, handle, str(ref))
        selector = action.get("selector")
        if selector:
            return str(selector)
        role, name = action.get("role"), action.get("name")
        if role is not None or name is not None:
            # Addressing without an observation. A ref only exists after a
            # `snapshot`; an accessible role+name is authored in advance, so the
            # same action costs one call fewer. The node is not clicked by
            # position — it is tagged and dispatched exactly as a ref is, so the
            # whole path below (Method E, quiescence, delta) is unchanged.
            backend_id = await self._backend_node_for_addressing(
                svc, context, role, name, action.get("nth"), interactive_only=interactive_only)
            return await self._tag_backend_node(
                svc, context, backend_id, label=f"role={role!r} name={name!r}")
        if required:
            raise ToolExecutionError(
                "VALIDATION_ERROR",
                "This action needs a `ref` (from `snapshot`), a `selector`, or a `role`+`name`.")
        return None

    async def _backend_node_for_addressing(
        self,
        svc: Any,
        context: Any,
        role: Any,
        name: Any,
        nth: Any,
        *,
        interactive_only: bool = False,
    ) -> int:
        """Resolve ``role``/``name`` to exactly one node's backend id.

        This is the turn the V0 account said is avoidable. Fails closed, and every
        failure hands back the candidates, so a client corrects itself in the same
        turn instead of paying for another observation:

        * nothing matches -> ``ELEMENT_NOT_FOUND`` + the addressable candidates;
        * several match and no ``nth`` -> ``AMBIGUOUS_TARGET`` + the match count;
        * a non-interactive match for a selector verb -> ``TARGET_NOT_INTERACTIVE``.

        The last rule keeps the property that makes this honest: a ``snapshot`` only
        ever hands out refs for ``INTERACTIVE_ROLES``, so role+name addresses the
        same *kind* of target a ref would name — a real interactive element, never a
        container or the document root. It is deliberately **not** the same bounded
        *set*: this reads the whole tree, so a node deeper than a snapshot's `depth`
        or past its `max_bytes` is still addressable. That is a feature (an element
        must not become unreachable because a read budget hid it), but it is why the
        claim is "never a stronger capability" only in the sense of *what kind of
        thing can be aimed at*, not *how much of the page*. Use a CSS `selector`
        for anything non-interactive.
        """
        # A label that folds to empty is *absent*, not a wildcard: `name=""` must
        # never degrade into "any unnamed node of this role", which would be a
        # fail-open in the one path that must fail closed.
        want_role = _normalize_label(role) if role is not None else None
        want_name = _normalize_label(name) if name is not None else None
        want_role = want_role or None
        want_name = want_name or None
        if want_role is None and want_name is None:
            raise ToolExecutionError(
                "VALIDATION_ERROR",
                "role/name addressing needs a non-empty `role` or `name`.")

        res = self._ensure_ok(await svc.cdp(context, "Accessibility.getFullAXTree"))
        nodes = _extract_ax_nodes(getattr(res, "data", None))
        matches: List[Dict[str, Any]] = []
        for node in nodes:
            if node.get("ignored"):
                continue
            if not isinstance(node.get("backendDOMNodeId"), int):
                continue
            node_role = _normalize_label((node.get("role") or {}).get("value"))
            node_name = _normalize_label((node.get("name") or {}).get("value"))
            if want_role is not None and node_role != want_role:
                continue
            if want_name is not None and node_name != want_name:
                continue
            matches.append(node)

        # One physical element can appear as several AX nodes (a container and its
        # text child, or shadow-DOM views) sharing a `backendDOMNodeId`. Counting
        # them twice is a *false* ambiguity, and a false ambiguity costs a turn.
        seen_backends: set = set()
        unique: List[Dict[str, Any]] = []
        for node in matches:
            backend = int(node["backendDOMNodeId"])
            if backend in seen_backends:
                continue
            seen_backends.add(backend)
            unique.append(node)
        matches = unique

        label = f"role={role!r} name={name!r}"
        if not matches:
            raise ToolExecutionError(
                "ELEMENT_NOT_FOUND",
                f"No accessible node matches {label}.",
                recovery=("Pick a target from `details.candidates` (the interactive role/name pairs on this "
                          "page) and retry in this same turn; `snapshot` gives the full tree."),
                data={"role": role, "name": name,
                      "candidates": _addressable_candidates(nodes, interactive_only=interactive_only)},
            )
        if interactive_only:
            interactive = [m for m in matches
                           if _normalize_label((m.get("role") or {}).get("value")) in _INTERACTIVE_ROLES_NORMALIZED]
            if not interactive:
                roles = sorted({str((m.get("role") or {}).get("value") or "") for m in matches})
                raise ToolExecutionError(
                    "TARGET_NOT_INTERACTIVE",
                    f"{label} matches {len(matches)} node(s), but its role is not interactive "
                    f"({', '.join(roles)}).",
                    recovery=("A `snapshot` only refs interactive elements, so this action cannot be aimed by "
                              "role+name. Use a CSS `selector` to aim at a non-interactive element."),
                    data={"role": role, "name": name, "roles": roles},
                )
            matches = interactive
        if nth is None and len(matches) > 1:
            raise ToolExecutionError(
                "AMBIGUOUS_TARGET",
                f"{len(matches)} accessible nodes match {label}.",
                recovery="Pass `nth` (0-based) to choose one; the matches are in `details.candidates`.",
                data={"role": role, "name": name, "match_count": len(matches),
                      "candidates": _addressable_candidates(matches)},
            )
        index = int(nth or 0)
        if not 0 <= index < len(matches):
            raise ToolExecutionError(
                "ELEMENT_NOT_FOUND",
                f"`nth`={index} is out of range: {len(matches)} node(s) match {label}.",
                data={"role": role, "name": name, "match_count": len(matches)},
            )
        return int(matches[index]["backendDOMNodeId"])

    async def _tag_backend_node(self, svc: Any, context: Any, backend_node_id: int, *, label: str) -> str:
        """Mark a backend node so it can be dispatched by CSS, exactly as refs are.

        Tagging keeps every downstream guarantee intact: the click still goes
        through Method E against a real element, so nothing about the action path
        changes just because the addressing did.
        """
        resolved = self._ensure_ok(
            await svc.cdp(context, "DOM.resolveNode", {"backendNodeId": backend_node_id})
        )
        obj = getattr(resolved, "data", None) or {}
        object_id = (obj.get("object") or {}).get("objectId") if isinstance(obj, dict) else None
        if not object_id:
            raise ToolExecutionError("ELEMENT_NOT_FOUND", f"{label} is no longer in the DOM.")
        token = f"mcp-{secrets.token_hex(8)}"
        self._ensure_ok(
            await svc.cdp(
                context,
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": "function(t){this.setAttribute('data-comex-mcp-ref', t); return t;}",
                    "arguments": [{"value": token}],
                    "returnByValue": True,
                },
            )
        )
        return f'[data-comex-mcp-ref="{token}"]'

    async def _selector_for_ref(self, svc: Any, context: Any, ctx: RequestContext, handle: TabHandle, ref: str) -> str:
        entry = self._refs.lookup(ctx.client_id, handle.tab_id, ref)
        # DOM-supplement refs carry their own CSS path; nothing needs to be tagged.
        if entry.selector:
            # A CSS path can survive a reload and resolve to a *different*
            # element, so never dispatch one without checking it still names the
            # same thing. Acting on the wrong element is the worst outcome.
            if not await self._dom_ref_still_matches(svc, context, entry):
                raise self._refs.stale_error(
                    ctx.client_id,
                    handle.tab_id,
                    ref,
                    f"Ref '{ref}' no longer resolves to the element it named (the page changed).",
                )
            return entry.selector
        if entry.backend_node_id is None:
            raise ToolExecutionError("ELEMENT_NOT_FOUND", f"Ref '{ref}' has no backend node and cannot be dispatched.", data={"ref": ref})
        return await self._tag_backend_node(svc, context, int(entry.backend_node_id), label=f"Ref '{ref}'")

    async def _dom_ref_still_matches(self, svc: Any, context: Any, entry: RefEntry) -> bool:
        """
        A DOM ref is a CSS path, and a CSS path can outlive the page it was taken
        from and resolve to a different element. Check the identity before use.

        Tolerant on purpose: a dynamic suffix on a label must not fail an action.
        Only "gone" or "names something else entirely" fails.
        """
        expression = (
            "(() => { const e = document.querySelector(%s); if (!e) return null;"
            " const t = (e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText ||"
            " e.textContent || e.value || '').trim().replace(/\\s+/g, ' ').slice(0, 120).toLowerCase();"
            " return t; })()" % _js_literal(entry.selector or "")
        )
        try:
            res = self._ensure_ok(
                await svc.cdp(
                    context,
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True, "silent": True},
                )
            )
        except Exception:
            # A check that cannot run must not authorise a blind dispatch: acting on
            # the wrong element is the worst outcome, and a `stale_ref` carrying the
            # fresh refs is recoverable in the same turn.
            return False
        value = _remote_value(res)
        if value is None:
            return False  # the element is gone
        want = (entry.name or "").strip().lower()
        if not want:
            return True
        got = str(value).strip().lower()
        if not got:
            return False  # still there, but says nothing: identity cannot be confirmed
        return want in got or got in want

    async def _paste_into(self, svc: Any, context: Any, selector: Optional[str], text: str) -> Any:
        """
        Insert text through ``Input.insertText`` instead of synthesising key
        events. Rich editors (canvases, contenteditable, spreadsheet grids) accept
        a real insertion where synthetic keys are silently dropped.

        Focus is set without clicking: a click can toggle the control being filled.
        """
        if not selector:
            raise ToolExecutionError("VALIDATION_ERROR", "paste needs a `ref` or `selector`.")
        if not text:
            raise ToolExecutionError("VALIDATION_ERROR", "paste needs a non-empty `text`.")
        focus_js = (
            "(() => { const e = document.querySelector(%s); if (!e) return 'missing';"
            " try { e.focus({preventScroll: true}); } catch (x) { try { e.focus(); } catch (y) {} }"
            " return (document.activeElement === e || e.contains(document.activeElement)) ? 'focused' : 'not-focused'; })()"
            % _js_literal(selector)
        )
        focus = self._ensure_ok(
            await svc.cdp(context, "Runtime.evaluate", {"expression": focus_js, "returnByValue": True, "silent": True})
        )
        state = _remote_value(focus)
        if state == "missing":
            raise ToolExecutionError(
                "ELEMENT_NOT_FOUND",
                f"paste target {selector!r} is not in the DOM.",
                data={"selector": selector},
            )
        if state != "focused":
            # `Input.insertText` goes to whatever holds focus. Proceeding without
            # focus would type the text into some other element and report success.
            raise ToolExecutionError(
                "ELEMENT_NOT_FOCUSABLE",
                f"Could not focus {selector!r}, so refusing to insert text into whatever else has focus.",
                recovery="Give a focusable `selector`/`ref`, or click it first.",
                data={"selector": selector},
            )
        return await svc.cdp(context, "Input.insertText", {"text": text})

    async def _evaluate_expectation(
        self,
        svc: Any,
        context: Any,
        selector: Optional[str],
        expect: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Engine-enforced read-only check of what the action was supposed to do."""
        expression = _expectation_expression(selector, expect)
        if expression is None:
            return {"met": None, "detail": "no supported expectation key"}
        try:
            res = self._ensure_ok(
                await svc.cdp(
                    context,
                    "Runtime.evaluate",
                    {
                        "expression": expression,
                        "returnByValue": True,
                        "throwOnSideEffect": True,
                        "silent": True,
                    },
                )
            )
        except Exception as exc:  # a check that cannot run is never a pass
            return {"met": None, "detail": f"unavailable: {str(exc)[:200]}"}
        raw = getattr(res, "data", None)
        raw = raw if isinstance(raw, dict) else {}
        if raw.get("exceptionDetails"):
            # V8 refused the read (throwOnSideEffect) or the expression threw. That
            # is "cannot tell", never "the expectation failed" — reporting it as a
            # failure would force a spurious `no-op`.
            return {"met": None, "detail": "the expectation could not be evaluated"}
        value = _remote_value(res)
        if isinstance(value, dict):
            met = value.get("met")
            return {"met": met, "detail": str(value.get("detail") or "")[:200]} if met is not None else {
                "met": None, "detail": str(value.get("detail") or "")[:200]
            }
        remote = raw.get("result") if isinstance(raw.get("result"), dict) else raw
        if value is None and not (isinstance(remote, dict) and "value" in remote):
            # The expression produced nothing at all (undefined): no observation was made.
            return {"met": None, "detail": "the expectation produced no value"}
        return {"met": bool(value), "detail": str(value)[:200]}

    # ── page reading: settle, retry, a11y + DOM supplement ──────────────────
    async def _settle(self, svc: Any, context: Any, *, quiet_ms: Optional[int] = None,
                      hard_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """
        Wait for the document to stop changing *structurally* before reading it.

        Best-effort by design: a page that never settles must not turn a read into
        an error. It only removes the mid-navigation race that used to cost the
        client a whole extra tool call.
        """
        expression = _SETTLE_JS % (max(50, int(quiet_ms if quiet_ms is not None else _SETTLE_QUIET_MS)),
                                   max(200, int(hard_ms if hard_ms is not None else _SETTLE_HARD_MS)))
        try:
            res = await svc.cdp(
                context,
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "returnByValue": True,
                    "awaitPromise": True,
                    "timeout": int(hard_ms if hard_ms is not None else _SETTLE_HARD_MS) + 1000,
                    "silent": True,
                },
            )
        except Exception:
            return None
        if not getattr(res, "success", False):
            return None
        value = _remote_value(res)
        return value if isinstance(value, dict) else None

    async def _dom_entries(self, svc: Any, context: Any) -> List[Dict[str, Any]]:
        expression = _DOM_SUPPLEMENT_JS % _MAX_DOM_SUPPLEMENT
        try:
            res = self._ensure_ok(
                await svc.cdp(
                    context,
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True, "silent": True},
                )
            )
        except Exception:
            return []
        value = _remote_value(res)
        entries = value.get("entries") if isinstance(value, dict) else None
        return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []

    async def _read_page(
        self,
        svc: Any,
        context: Any,
        *,
        depth: int,
        scope: Optional[str],
        max_bytes: int,
        previous: Optional[SnapshotState],
        settle: bool = True,
    ) -> tuple[Any, bool]:
        live_url: Optional[str] = None
        if settle:
            settled = await self._settle(svc, context)
            if isinstance(settled, dict) and isinstance(settled.get("url"), str):
                live_url = settled["url"]

        last_error: Optional[ToolExecutionError] = None
        nodes: List[Dict[str, Any]] = []
        snap_payload: tuple[Dict[int, Any], List[Any], Dict[int, Dict[int, int]]] = ({}, [], {})
        for attempt in (0, 1):
            try:
                if attempt == 0:
                    ax_res, snap_res = await asyncio.gather(
                        svc.cdp(context, "Accessibility.getFullAXTree"),
                        self._capture_vspc_snapshot_raw(svc, context),
                        return_exceptions=True,
                    )
                    if isinstance(ax_res, ToolExecutionError):
                        raise ax_res
                    if isinstance(ax_res, Exception):
                        raise ax_res
                    res = self._ensure_ok(ax_res)
                    nodes = _extract_ax_nodes(getattr(res, "data", None))
                    if not isinstance(snap_res, Exception):
                        snap_payload = snap_res
                else:
                    res = self._ensure_ok(await svc.cdp(context, "Accessibility.getFullAXTree"))
                    nodes = _extract_ax_nodes(getattr(res, "data", None))
            except ToolExecutionError as exc:
                last_error = exc
                nodes = []
            if nodes:
                last_error = None
            # A tree that belongs to the *previous* document is worse than an
            # empty one: it yields refs that silently point at the wrong page.
            # Chromium commits the AX tree across IPC, so compare its document
            # URL(s) with the live one before accepting it. Every RootWebArea is
            # considered: an iframe adds candidates, so a mismatch needs *all* of
            # them to disagree. (Measured 2026-10-19: Chromium's RootWebArea url
            # does follow `history.pushState`, so same-document SPA routes do not
            # trip this.)
            ax_urls = _ax_tree_urls(nodes) if nodes else []
            ax_url = ax_urls[0] if ax_urls else None
            stale_tree = bool(live_url and ax_urls
                              and all(_urls_differ(live_url, u) for u in ax_urls))
            if nodes and not stale_tree:
                if attempt > 0 and not snap_payload[0]:
                    snap_payload = await self._capture_vspc_snapshot_raw(svc, context)
                break
            if attempt == 0:
                await asyncio.sleep(0.15)
                if settle:
                    await self._settle(svc, context, quiet_ms=120, hard_ms=2000)

        if last_error is not None and not nodes:
            # Both reads failed: report the real cause rather than a fake empty page.
            raise last_error
        if nodes and stale_tree:
            # The tree still describes the previous document after a settle and a
            # retry. Returning it would hand out refs that silently point at the
            # wrong page, so refuse instead.
            raise ToolExecutionError(
                "STALE_AX_TREE",
                "The accessibility tree still describes a different document after retrying.",
                recovery="Re-`snapshot` once the page has finished navigating.",
                data={"live_url": live_url, "tree_url": ax_url, "tree_urls": ax_urls},
            )

        meta_by_backend, occluders, parent_map_by_doc = snap_payload
        bounds_by_backend = {bid: m.bounds for bid, m in meta_by_backend.items()}
        render = self._refs.build(
            nodes, depth=depth, scope=scope, max_bytes=max_bytes, previous=previous,
            url=live_url, bounds_by_backend=bounds_by_backend or None,
            meta_by_backend=meta_by_backend or None,
            occluders=occluders or None,
            parent_map_by_doc=parent_map_by_doc or None,
        )

        supplemented = False
        if scope is None and len(render.state.order) < _SPARSE_REF_THRESHOLD:
            dom_entries = await self._dom_entries(svc, context)
            if dom_entries:
                seen = {
                    (e.role.strip().lower(), (e.name or "").strip().lower()[:60])
                    for e in render.state.entries.values()
                }
                unique = [
                    d for d in dom_entries
                    if (str(d.get("role") or "").strip().lower(),
                        str(d.get("name") or "").strip().lower()[:60]) not in seen
                ]
                if unique:
                    render = self._refs.build(
                        nodes,
                        depth=depth,
                        scope=scope,
                        max_bytes=max_bytes,
                        previous=previous,
                        dom_entries=unique,
                        url=live_url,
                        bounds_by_backend=bounds_by_backend or None,
                        meta_by_backend=meta_by_backend or None,
                        occluders=occluders or None,
                        parent_map_by_doc=parent_map_by_doc or None,
                    )
                    supplemented = True

        return render, supplemented

    async def _is_tab_hidden(self, svc: Any, context: Any) -> bool:
        try:
            res = await svc.cdp(context, "Runtime.evaluate", {"expression": "Boolean(document.hidden)", "returnByValue": True, "silent": True})
            return bool(_remote_value(res))
        except Exception:
            return False

    async def _is_canvas_target(self, svc: Any, context: Any, steps: Sequence[Dict[str, Any]]) -> bool:
        for s in reversed(steps):
            sel = s.get("_selector")
            if sel:
                try:
                    expr = "(() => { const e = document.querySelector(%s); return Boolean(e && e.tagName === 'CANVAS'); })()" % _js_literal(sel)
                    res = await svc.cdp(context, "Runtime.evaluate", {"expression": expr, "returnByValue": True, "silent": True})
                    return bool(_remote_value(res))
                except Exception:
                    return False
        return False

    async def _value_readback_matches(self, svc: Any, context: Any, selector: str, want: str) -> bool:
        try:
            expr = "(() => { const e = document.querySelector(%s); if (!e) return null; return String(e.value ?? e.textContent ?? ''); })()" % _js_literal(selector)
            res = await svc.cdp(context, "Runtime.evaluate", {"expression": expr, "returnByValue": True, "silent": True})
            got = _remote_value(res)
            return got is not None and str(got) == want
        except Exception:
            return False

    async def _read_page_text(self, svc: Any, context: Any) -> str:
        try:
            res = await svc.cdp(context, "Runtime.evaluate", {
                "expression": "document.body ? document.body.innerText : ''",
                "returnByValue": True,
                "silent": True,
            })
            val = _remote_value(res)
            return str(val or "")[:8000] if isinstance(val, str) else ""
        except Exception:
            return ""

    def _render_inline_view(self, state: SnapshotState, *, max_refs: int = 50, page_text: str = "") -> str:
        header = f"COMEX view {state.url or ''} gen={state.generation} refs={len(state.order)}"
        lines = [_compact_ref_line(state.entries[r].public()) for r in state.order[:max_refs]]
        out = header + ("\n" + "\n".join(lines) if lines else "")
        if page_text:
            out += "\n\n[PAGE_TEXT]\n" + page_text[:2500]
        return out

    async def _hit_test_selector(self, svc: Any, context: Any, selector: str) -> Optional[Dict[str, Any]]:
        try:
            expr = (
                "(() => { const e = document.querySelector(%s); if (!e) return null; "
                "const r = e.getBoundingClientRect(); "
                "return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2), "
                "tag: e.tagName, id: e.id || ''}; })()" % _js_literal(selector)
            )
            res = await svc.cdp(context, "Runtime.evaluate", {"expression": expr, "returnByValue": True, "silent": True})
            pt = _remote_value(res)
            if not isinstance(pt, dict):
                return None
            hit = await svc.cdp(context, "DOM.getNodeForLocation", {"x": int(pt["x"]), "y": int(pt["y"]), "includeUserAgentShadowDOM": False})
            bid = (getattr(hit, "data", None) or {}).get("backendNodeId")
            info: Dict[str, Any] = {"target": pt, "backendNodeId": bid}
            if isinstance(bid, int):
                desc = await svc.cdp(context, "DOM.describeNode", {"backendNodeId": bid})
                node = (getattr(desc, "data", None) or {}).get("node") or {}
                info["hit_tag"] = node.get("nodeName")
                attrs = node.get("attributes") or []
                amap = {attrs[i]: attrs[i + 1] for i in range(0, len(attrs) - 1, 2)}
                if amap.get("id"):
                    info["hit_id"] = amap["id"]
            return info
        except Exception:
            return None

    async def _capture_vspc_snapshot_raw(
        self, svc: Any, context: Any,
    ) -> tuple[Dict[int, Any], List[Any], Dict[int, Dict[int, int]]]:
        """Extract VSPC layout bounds, paintOrder, & occluders via DOMSnapshot.captureSnapshot."""
        from vspc.compiler import correlate_dom_snapshot

        try:
            res = await svc.cdp(
                context,
                "DOMSnapshot.captureSnapshot",
                {
                    "computedStyles": [],
                    "includeDOMRects": True,
                    "includePaintOrder": True,
                    "includeBlendedBackgroundColors": True,
                    "includeTextColorOpacities": True,
                },
            )
            if not getattr(res, "success", False):
                return {}, [], {}
            data = getattr(res, "data", None)
            return correlate_dom_snapshot(data)
        except Exception:
            return {}, [], {}

    async def _capture_layout_bounds(self, svc: Any, context: Any) -> Dict[int, tuple]:
        """Extract backendNodeId -> (x, y, w, h) rects via allow-listed DOMSnapshot.captureSnapshot."""
        meta_by_backend, _, _ = await self._capture_vspc_snapshot_raw(svc, context)
        return {bid: m.bounds for bid, m in meta_by_backend.items()}

    async def _resolve_acted_node_ids(self, svc: Any, context: Any, selectors: Sequence[str]) -> Set[str]:
        if not selectors:
            return set()
        try:
            expr = (
                "((sels) => {"
                "  function keyOf(el) {"
                "    if (!el) return '';"
                "    if (el.id) return el.id;"
                "    const parts = [];"
                "    let cur = el;"
                "    while (cur && cur.nodeType === 1 && cur !== document.body) {"
                "      let ix = 1, sib = cur.previousElementSibling;"
                "      while (sib) { if (sib.tagName === cur.tagName) ix++; sib = sib.previousElementSibling; }"
                "      parts.unshift(cur.tagName.toLowerCase() + ':' + ix);"
                "      cur = cur.parentElement;"
                "    }"
                "    return parts.join('/');"
                "  }"
                "  const out = [];"
                "  for (const s of sels) { const el = document.querySelector(s); if (el) out.push(keyOf(el)); }"
                "  return out;"
                "})(%s)" % json.dumps(list(selectors))
            )
            res = await svc.cdp(context, "Runtime.evaluate", {"expression": expr, "returnByValue": True, "silent": True})
            vals = _remote_value(res)
            return {str(v) for v in vals if v} if isinstance(vals, list) else set()
        except Exception:
            return set()

    async def _capture_until_snapshot(
        self,
        svc: Any,
        context: Any,
        scopes: Sequence[str],
        ref_state: Optional[SnapshotState],
    ) -> Dict[str, Any]:
        """Collect URL, page text, role/name nodes, and keyed child states for scoped regions."""
        resolved_selectors: Dict[str, str] = {}
        for sc in scopes:
            if sc.startswith("@") and ref_state is not None:
                entry = ref_state.entries.get(sc[1:])
                if entry and entry.selector:
                    resolved_selectors[sc] = entry.selector
                elif entry and entry.backend_node_id is not None:
                    try:
                        sel = await self._tag_backend_node(svc, context, int(entry.backend_node_id), label=sc)
                        resolved_selectors[sc] = sel
                    except Exception:
                        pass
            else:
                resolved_selectors[sc] = sc
        try:
            expr = (
                "((scopeMap) => {"
                "  function keyOf(el) {"
                "    if (!el) return '';"
                "    if (el.id) return el.id;"
                "    const parts = [];"
                "    let cur = el;"
                "    while (cur && cur.nodeType === 1 && cur !== document.body) {"
                "      let ix = 1, sib = cur.previousElementSibling;"
                "      while (sib) { if (sib.tagName === cur.tagName) ix++; sib = sib.previousElementSibling; }"
                "      parts.unshift(cur.tagName.toLowerCase() + ':' + ix);"
                "      cur = cur.parentElement;"
                "    }"
                "    return parts.join('/');"
                "  }"
                "  function ancestorsOf(el) {"
                "    const a = []; let p = el.parentElement;"
                "    while (p && p !== document.body) { a.push(keyOf(p)); p = p.parentElement; }"
                "    return a;"
                "  }"
                "  const regions = {}; const region_text = {}; let view = null;"
                "  for (const [label, sel] of Object.entries(scopeMap)) {"
                "    const root = document.querySelector(sel);"
                "    if (!root) continue;"
                "    const map = {};"
                "    const children = root.querySelectorAll('*');"
                "    for (let i = 0; i < children.length && i < 200; i++) {"
                "      const el = children[i];"
                "      const k = keyOf(el);"
                "      const rec = {tag: el.tagName.toLowerCase(), ancestors: ancestorsOf(el)};"
                "      const txt = (el.textContent || '').trim();"
                "      if (el.children.length === 0 && txt) rec.text = txt.slice(0, 120);"
                "      if ('value' in el && typeof el.value === 'string' && el.value) rec.value = el.value.slice(0, 120);"
                "      if ('checked' in el && typeof el.checked === 'boolean') rec.checked = el.checked;"
                "      if (el.disabled) rec.disabled = true;"
                "      map[k] = rec;"
                "    }"
                "    regions[label] = map;"
                "    region_text[label] = (root.innerText || root.textContent || '').trim().slice(0, 4000);"
                "    if (view === null) view = region_text[label];"
                "  }"
                "  const nodes = [];"
                "  document.querySelectorAll('[role], button, a, input, select, textarea').forEach((el) => {"
                "    if (nodes.length >= 150) return;"
                "    const role = (el.getAttribute('role') || el.tagName.toLowerCase());"
                "    const name = (el.getAttribute('aria-label') || el.innerText || el.value || '').trim().slice(0, 80);"
                "    nodes.push({role, name});"
                "  });"
                "  return {url: location.href, page_text: (document.body ? document.body.innerText : '').slice(0, 8000), regions, region_text, nodes, view};"
                "})(%s)" % json.dumps(resolved_selectors)
            )
            res = await svc.cdp(context, "Runtime.evaluate", {"expression": expr, "returnByValue": True, "silent": True})
            val = _remote_value(res)
            return val if isinstance(val, dict) else {"url": "", "page_text": "", "regions": {}, "region_text": {}, "nodes": []}
        except Exception:
            return {"url": "", "page_text": "", "regions": {}, "region_text": {}, "nodes": []}

    async def _post_snapshot(self, svc: Any, handle: TabHandle, context: Any, *, settle: bool = True) -> SnapshotState:
        render, _ = await self._read_page(
            svc,
            context,
            depth=10,
            scope=None,
            max_bytes=DEFAULT_MAX_BYTES,
            previous=None,
            settle=settle,
        )
        return render.state


# ── helpers ──────────────────────────────────────────────────────────────────

def _fence(text: str, label: str) -> str:
    from comex_mcp.untrusted import fence

    return fence(text, label=label)


#: Whether a snapshot's legacy text view carries a compact ref index.
#:
#: ``structuredContent`` always carries the machine form (refs + page_text); the text
#: blocks exist for a client that reads only ``content``. Measured on real pages,
#: re-rendering the whole accessibility tree there duplicated **51-61% of every
#: snapshot's bytes** (30-link page: 6,367 B of 10,474 B was the same refs again).
#:
#: True  — one compact line per ref (`e1 button "Save" -> /save`): drops the
#:         indentation, the ``StaticText`` lines and the JSON key overhead, and keeps
#:         every element addressable for a content-only client. Residual cost on a
#:         link-heavy page ~2.2 kB (mostly the hrefs).
#: False — the header plus the page text only: the largest saving, but a client that
#:         reads only ``content`` can no longer enumerate refs (it would have to fall
#:         back to role+name addressing).
SNAPSHOT_TEXT_INCLUDES_REF_INDEX = True


def _snapshot_header(structured: Dict[str, Any]) -> str:
    """One line that describes the observation without re-listing it."""
    header = (f"COMEX snapshot {structured.get('url') or ''} gen={structured.get('generation')} "
              f"nodes={structured.get('node_count')} refs={len(structured.get('refs') or [])} "
              f"truncated={str(bool(structured.get('truncated'))).lower()}")
    spill = structured.get("spilled_to")
    if structured.get("truncated") and spill:
        header += f" full-tree-spill={spill}"
    return header


def _compact_ref_line(entry: Dict[str, Any]) -> str:
    """`e1 button "Save" (in row "iPhone 15")` — address, label, container.

    Link targets are deliberately *not* repeated here. They are the single largest
    field in ``refs`` (1,881 B of a 30-link page, 27% of the whole call) and the text
    view exists so that a client which reads only ``content`` can still *address*
    every element — reading the page is what ``page_text`` is for, and the machine
    form always carries the hrefs.
    """
    parts = [str(entry.get("ref") or "?"), str(entry.get("role") or "generic")]
    if entry.get("name"):
        parts.append(f'"{entry["name"]}"')
    if entry.get("context"):
        parts.append(f"(in {entry['context']})")
    if entry.get("center"):
        parts.append(f"@({entry['center'][0]},{entry['center'][1]})")
    if entry.get("rebound"):
        parts.append("↺")
    return " ".join(parts)


def _snapshot_text_blocks(structured: Dict[str, Any], page_text: str) -> List[str]:
    """
    The ``content`` text blocks for a snapshot.

    The reading channel is ``page_text``; the addressing channel is the ref index.
    Neither needs the indented accessibility tree that used to be re-rendered here,
    so it is not re-rendered (see :data:`SNAPSHOT_TEXT_INCLUDES_REF_INDEX`).
    """
    body = _snapshot_header(structured)
    if SNAPSHOT_TEXT_INCLUDES_REF_INDEX:
        index = "\n".join(_compact_ref_line(e) for e in (structured.get("refs") or []))
        if index:
            body = f"{body}\n{index}"
    return [_fence(body, "SNAPSHOT"), _fence(page_text, "PAGE_TEXT")]


def _extract_ax_nodes(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, dict):
        nodes = data.get("nodes")
        if nodes is None and isinstance(data.get("result"), dict):
            nodes = data["result"].get("nodes")
        if isinstance(nodes, list):
            return [n for n in nodes if isinstance(n, dict)]
    return []


def _normalize_label(value: Any) -> str:
    """Fold a role or an accessible name for comparison.

    A role is a fixed vocabulary and an accessible name is display text, so
    neither is case- or whitespace-significant: ``Button`` is ``button`` and
    ``"  Submit "`` is ``"submit"``. Folding only ever *broadens* the match set,
    which fails closed as ``AMBIGUOUS_TARGET`` — it can never make the wrong
    element become the single winner.
    """
    return " ".join(str(value or "").split()).casefold()


#: ``INTERACTIVE_ROLES`` folded the same way a node's role is, so membership
#: tests agree with `_normalize_label` (the source set is mixed-case).
_INTERACTIVE_ROLES_NORMALIZED = frozenset(_normalize_label(r) for r in INTERACTIVE_ROLES)


def _addressable_candidates(
    nodes: List[Dict[str, Any]],
    limit: int = 25,
    *,
    interactive_only: bool = False,
) -> List[Dict[str, str]]:
    """The role/name pairs a client could address, for a recovery hint.

    Only named, DOM-backed nodes are listed: an unnamed node is not addressable by
    name, so offering it would send the client into a second failed call. When the
    verb needs an interactive target, only those are offered — a hint that the
    action itself would reject is worse than no hint. Bounded, because this rides
    inside an error payload: a recovery hint must not become a second snapshot.
    """
    out: List[Dict[str, str]] = []
    for node in nodes:
        if node.get("ignored") or not isinstance(node.get("backendDOMNodeId"), int):
            continue
        name = " ".join(str((node.get("name") or {}).get("value") or "").split())
        if not name:
            continue
        role = str((node.get("role") or {}).get("value") or "").strip()
        if interactive_only and _normalize_label(role) not in _INTERACTIVE_ROLES_NORMALIZED:
            continue
        out.append({"role": role, "name": name})
        if len(out) >= limit:
            break
    return out


def _remote_value(res: Any) -> Any:
    """Pull the by-value result out of a ``Runtime.evaluate`` ToolResult."""
    data = getattr(res, "data", None)
    if not isinstance(data, dict):
        return None
    remote = data.get("result") if isinstance(data.get("result"), dict) else data
    if isinstance(remote, dict) and "value" in remote:
        return remote["value"]
    if isinstance(remote, dict) and remote.get("type") == "undefined":
        return None
    return remote if isinstance(remote, (str, int, float, bool, list)) else None


def _js_literal(value: str) -> str:
    return json.dumps(str(value))


def _expectation_expression(selector: Optional[str], expect: Dict[str, Any]) -> Optional[str]:
    """
    Build one read-only JS expression for an ``expect`` block.

    Deliberately declarative and never executed via a side-effecting channel: it
    runs under ``throwOnSideEffect``, so V8 refuses anything that could change the
    page. There is no free-form code channel here.
    """
    js = expect.get("js")
    if isinstance(js, str) and js.strip():
        body = f"!!({js})"
    else:
        checks: List[str] = []
        if isinstance(expect.get("text_contains"), str):
            checks.append(f"(document.body ? document.body.innerText : '').includes({_js_literal(expect['text_contains'])})")
        if isinstance(expect.get("url_contains"), str):
            checks.append(f"location.href.includes({_js_literal(expect['url_contains'])})")
        if isinstance(expect.get("selector"), str):
            checks.append(f"!!document.querySelector({_js_literal(expect['selector'])})")
        if isinstance(expect.get("value_equals"), str) and selector:
            checks.append(
                f"((document.querySelector({_js_literal(selector)}) || {{}}).value === "
                f"{_js_literal(expect['value_equals'])})"
            )
        if not checks:
            return None
        body = " && ".join(checks)
    return (
        "(() => { try { return {met: " + body + "}; } "
        "catch (e) { return {met: null, detail: String(e).slice(0, 160)}; } })()"
    )


def _norm_url(url: str) -> str:
    text = str(url).split("#", 1)[0]
    return text[:-1] if text.endswith("/") else text


def _urls_differ(a: str, b: str) -> bool:
    return _norm_url(a) != _norm_url(b)


def _ax_tree_urls(nodes: List[Dict[str, Any]]) -> List[str]:
    """Every document URL the accessibility tree claims, outermost first.

    A page with iframes contributes more than one ``RootWebArea``. Returning only
    the first makes the staleness check depend on which one Chromium happens to
    list first, so the caller compares against all of them and accepts the tree if
    *any* entry matches the live document.
    """
    found: List[str] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        role = n.get("role")
        role = role.get("value") if isinstance(role, dict) else role
        if str(role) != "RootWebArea":
            continue
        direct = n.get("url")
        if isinstance(direct, str) and direct and direct not in found:
            found.append(direct)
            continue
        for prop in n.get("properties") or []:
            if isinstance(prop, dict) and prop.get("name") == "url":
                value = prop.get("value")
                value = value.get("value") if isinstance(value, dict) else value
                if isinstance(value, str) and value and value not in found:
                    found.append(value)
    return found


def _ax_tree_url(nodes: List[Dict[str, Any]]) -> Optional[str]:
    """The outermost document URL the accessibility tree was built for, if it says."""
    urls = _ax_tree_urls(nodes)
    return urls[0] if urls else None


def _normalize_diff(diff: Any) -> int:
    """``"none"`` → 0, ``"summary"`` → 20, ``n`` → n (capped at 200)."""
    if isinstance(diff, bool):
        raise ToolExecutionError("VALIDATION_ERROR", "`diff` must be \"none\", \"summary\" or an integer.")
    if isinstance(diff, int):
        if diff <= 0:
            return 0
        return min(int(diff), 200)
    text = str(diff or "summary").strip().lower()
    if text == "none":
        return 0
    if text in ("summary", "default", ""):
        return 20
    raise ToolExecutionError("VALIDATION_ERROR", "`diff` must be \"none\", \"summary\" or an integer.")


def _node_key(entry: Any) -> Any:
    if getattr(entry, "backend_node_id", None) is not None:
        return ("bn", entry.backend_node_id)
    return ("rn", getattr(entry, "role", ""), getattr(entry, "name", ""))


def _diff_page_text(before_text: Optional[str], after_text: str, *, max_chars: int = 1200) -> str:
    if not after_text:
        return ""
    if not before_text:
        return after_text[:max_chars]
    prev_lines = {ln.strip() for ln in before_text.splitlines() if ln.strip()}
    added = [ln.strip() for ln in after_text.splitlines() if ln.strip() and ln.strip() not in prev_lines]
    if not added:
        return ""
    return "\n".join(added)[:max_chars]


def _act_text_lines(structured: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    steps = structured.get("steps") or []
    head = f"act: {len(steps)} step(s), status={structured.get('status')}, verification={structured.get('verification')}"
    st = structured.get("settle")
    if isinstance(st, dict):
        head += f", settle={st.get('reason')}({st.get('waited_ms')}ms)"
    lines.append(head)

    nav = structured.get("nav")
    if isinstance(nav, dict):
        if nav.get("url"):
            lines.append(f"url: {nav['url']}" + (" [new_document]" if nav.get("new_document") else ""))
        dlg = nav.get("dialog")
        if isinstance(dlg, dict):
            lines.append(f"dialog: {dlg.get('type')} {dlg.get('handled') or dlg.get('action')} ({dlg.get('message')})")

    u = structured.get("until")
    if isinstance(u, dict):
        u_line = f"until: matched={u.get('matched')} waited={u.get('waited_ms')}ms timed_out={u.get('timed_out')}"
        if u.get("heuristic"):
            u_line += " heuristic=true"
        lines.append(u_line)
        if u.get("view"):
            lines.append(f"until_view: {str(u['view'])[:600]}")

    delta = structured.get("delta")
    if isinstance(delta, dict):
        dstatus = delta.get("status")
        if dstatus == "no_effect":
            ht = delta.get("hit_test") or {}
            lines.append(f"delta: no_effect target={ht.get('target')} hit_tag={ht.get('hit_tag')} hit_id={ht.get('hit_id')}")
        elif dstatus == "ok":
            lines.append(f"delta: +{delta.get('added', 0)} ~{delta.get('changed', 0)} -{delta.get('removed', 0)}")
            for n in (delta.get("added_nodes") or [])[:15]:
                if isinstance(n, dict):
                    extra = f' value="{n["value"]}"' if n.get("value") is not None else ""
                    st_str = f" state={n['state']}" if n.get("state") else ""
                    lines.append(f"  + {_compact_ref_line(n)}{extra}{st_str}")
            for n in (delta.get("changed_nodes") or [])[:15]:
                if isinstance(n, dict):
                    extra = f' value="{n["value"]}"' if n.get("value") is not None else ""
                    st_str = f" state={n['state']}" if n.get("state") else ""
                    lines.append(f"  ~ {_compact_ref_line(n)}{extra}{st_str}")
            for n in (delta.get("removed_nodes") or [])[:10]:
                if isinstance(n, dict):
                    lines.append(f"  - {n.get('role')} \"{n.get('name') or ''}\"")
            for note in (delta.get("notes") or []):
                lines.append(f"  ({note})")
            if delta.get("text_added"):
                lines.append(f"text_added:\n{delta['text_added']}")

    if structured.get("expectations_failed"):
        lines.append(f"expectations_failed: {structured['expectations_failed']}")
    if structured.get("recovery"):
        lines.append(f"recovery: {structured['recovery']}")
    if structured.get("full_view"):
        lines.append(str(structured["full_view"]))
    elif structured.get("refs_fresh"):
        lines.append("refs_fresh: " + " ".join(str(r) for r in structured["refs_fresh"][:50]))
    return lines


def _act_text_blocks(structured: Dict[str, Any]) -> List[str]:
    body = "\n".join(_act_text_lines(structured))
    if structured.get("untrusted"):
        return [_fence(body, "ACT_RESULT")]
    return [body]


def _delta_priority(entry: Any) -> int:
    role = (getattr(entry, "role", "") or "").lower()
    if role in ("dialog", "alertdialog", "menu", "menuitem", "listbox"):
        return 0
    if role in ("alert", "status"):
        return 1
    if role in ("textbox", "searchbox", "combobox", "checkbox", "radio", "switch", "select"):
        return 2
    return 3


def _bounds_shifted(a: Any, b: Any, threshold: int = 8) -> bool:
    if a is None or b is None or a == b:
        return False
    return any(abs(int(x) - int(y)) > threshold for x, y in zip(a, b))


def _compute_delta(before: Optional[SnapshotState], after: SnapshotState, limit: int) -> Dict[str, Any]:
    before_map: Dict[Any, Any] = {}
    if before is not None:
        for ref in before.order:
            entry = before.entries[ref]
            before_map[_node_key(entry)] = entry
    after_map: Dict[Any, Any] = {}
    for ref in after.order:
        entry = after.entries[ref]
        after_map[_node_key(entry)] = entry

    added_scored: List[tuple] = []
    removed_scored: List[tuple] = []
    changed_scored: List[tuple] = []
    for key, entry in after_map.items():
        prio = _delta_priority(entry)
        if key not in before_map:
            added_scored.append((prio, entry.public()))
        else:
            old = before_map[key]
            was: Dict[str, Any] = {}
            if (old.role, old.name) != (entry.role, entry.name):
                was["role"] = old.role
                was["name"] = old.name
            if old.value != entry.value:
                was["value"] = old.value
            if (old.state or {}) != (entry.state or {}):
                was["state"] = dict(old.state or {})
            if _bounds_shifted(old.bounds, entry.bounds):
                was["bounds"] = list(old.bounds) if old.bounds is not None else None
            if was:
                item = entry.public()
                item["was"] = was
                # Value or state change gets elevated above plain layout jitter
                c_prio = min(prio, 2) if ("value" in was or "state" in was or "name" in was) else prio
                changed_scored.append((c_prio, item))
    for key, entry in before_map.items():
        if key not in after_map:
            removed_scored.append((_delta_priority(entry), {"role": entry.role, "name": entry.name}))

    added_scored.sort(key=lambda x: x[0])
    changed_scored.sort(key=lambda x: x[0])
    removed_scored.sort(key=lambda x: x[0])

    added = [x[1] for x in added_scored]
    changed = [x[1] for x in changed_scored]
    removed = [x[1] for x in removed_scored]

    notes: List[str] = []
    if len(added) > limit:
        notes.append(f"+{len(added) - limit} more added")
    if len(changed) > limit:
        notes.append(f"+{len(changed) - limit} more changed")
    if len(removed) > limit:
        notes.append(f"+{len(removed) - limit} more removed")

    out: Dict[str, Any] = {
        "status": "ok",
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "added_nodes": added[:limit],
        "changed_nodes": changed[:limit],
        "removed_nodes": removed[:limit],
        "truncated": (len(added) + len(removed) + len(changed)) > limit,
        "untrusted": True,
    }
    if notes:
        out["notes"] = notes
    return out
