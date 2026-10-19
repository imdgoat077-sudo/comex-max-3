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

        # Read the page's actual text directly so the agent can *read* the page
        # even when the tree is sparse, while refs still come from the tree/DOM.
        page_text = ""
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
            "refs": [render.state.entries[r].public() for r in render.state.order],
            "page_text": page_text,
            "untrusted": True,
        }
        return AdapterOutcome(structured=structured,
                             text=[_fence(render.text, "A11Y_TREE"),
                                   _fence(page_text, "PAGE_TEXT")])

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

        for verb, action in planned:
            step_result = await self._run_action(svc, context, ctx, handle, verb, action, timeout_ms)
            steps.append(step_result)

        delta: Dict[str, Any] = {"status": "skipped"}
        delta_unavailable = False
        structure_changed = False
        # A diff needs a baseline. Without one, every node in `after` looks "added",
        # so any action would be reported as confirmed — including one that did
        # nothing. No baseline means no measurement, not a changed page.
        baseline = before is not None
        if diff_limit > 0 and baseline:
            try:
                after = await self._post_snapshot(svc, handle, context)
                delta = _compute_delta(before, after, diff_limit)
                structure_changed = bool(delta.get("changed") or delta.get("added") or delta.get("removed"))
                # A navigation is a real, verifiable effect even when the new
                # document's structure happens to match the old one.
                if before.url and after.url and _urls_differ(before.url, after.url):
                    structure_changed = True
                    delta["url_changed"] = {"from": before.url, "to": after.url}
                self._refs.store(ctx.client_id, handle.tab_id, after)
            except ToolExecutionError as exc:
                # Never silently lose verification (axis 1 / plan §5).
                delta = {"status": "unavailable", "cause": exc.cause, "message": exc.message}
                delta_unavailable = True
        elif diff_limit > 0:
            delta = {"status": "no-baseline"}
        else:
            delta = {"status": "none"}

        # Honest tri-state (plan v3 V1.2). `page_changed` is a liveness probe and
        # must never be promoted to "confirmed": it cannot see input values or an
        # equal-length text substitution. Only a structural delta or an explicit
        # `expect` can confirm an action — and when nothing was measured at all, the
        # honest answer is "unavailable": `no-op` would claim an observation never made.
        expectations = [s["expect"] for s in steps if isinstance(s.get("expect"), dict)]
        expect_failed = any(e.get("met") is False for e in expectations)
        expect_met = any(e.get("met") is True for e in expectations)
        measured = diff_limit > 0 and baseline and not delta_unavailable
        if expect_failed:
            verification = "no-op"
        elif expect_met or (measured and structure_changed):
            verification = "confirmed"
        elif measured:
            verification = "no-op"
        else:
            verification = "unavailable"

        page_changed = any(bool(s.get("changed")) for s in steps)
        current = self._refs.state_for(ctx.client_id, handle.tab_id)
        structured = {
            "ok": True,
            "target": handle.handle,
            "tab_id": handle.tab_id,
            "verification": verification,
            "page_changed": page_changed,
            "steps": steps,
            "delta": delta,
            "refs_fresh": list(current.order) if (diff_limit > 0 and current is not None) else [],
            "untrusted": True,
        }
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
        summary = f"act: {len(steps)} step(s), verification={verification}"
        return AdapterOutcome(structured=structured, text=[summary])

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
        summary = f"run: {len(results)} step(s), verification={verification}"
        return AdapterOutcome(structured=structured, text=[summary])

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
            text=[f"run failed at step {index} ({op}): [{cause}] {message}"],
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
        for attempt in (0, 1):
            try:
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

        render = self._refs.build(
            nodes, depth=depth, scope=scope, max_bytes=max_bytes, previous=previous, url=live_url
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
                    )
                    supplemented = True

        return render, supplemented

    async def _post_snapshot(self, svc: Any, handle: TabHandle, context: Any) -> SnapshotState:
        render, _ = await self._read_page(
            svc,
            context,
            depth=10,
            scope=None,
            max_bytes=DEFAULT_MAX_BYTES,
            previous=None,
            settle=True,
        )
        return render.state


# ── helpers ──────────────────────────────────────────────────────────────────

def _fence(text: str, label: str) -> str:
    from comex_mcp.untrusted import fence

    return fence(text, label=label)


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

    added, removed, changed = [], [], []
    for key, entry in after_map.items():
        if key not in before_map:
            added.append(entry.public())
        else:
            old = before_map[key]
            if (old.role, old.name) != (entry.role, entry.name):
                changed.append({"ref": entry.ref, "role": entry.role, "name": entry.name, "was": {"role": old.role, "name": old.name}})
    for key, entry in before_map.items():
        if key not in after_map:
            removed.append({"role": entry.role, "name": entry.name})

    return {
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
