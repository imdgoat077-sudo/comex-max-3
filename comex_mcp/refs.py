"""
Accessibility-tree snapshot rendering, bounded server-side, plus the ref table.

The allow-listed ``Accessibility.getFullAXTree`` is reached through
``ComexToolService.cdp`` (never raw CDP) — see ``nervous/page_io.py:157-164``.
This module owns the *shape* of the readback:

* a compact, indented line grammar (cheaper than JSON per node, and stable);
* ``[ref=eN]`` handles, where ``eN`` maps to a ``backendDOMNodeId`` so an ``act``
  can re-bind the node at dispatch time;
* **server-side bounding** by depth, scope and ``max_bytes``; an oversized tree
  spills to a file path and returns only a bounded preview (axis 1, finding 109;
  axis 4, finding 115).

Refs are generation-scoped: a ref from a previous snapshot is reported as stale
(via :mod:`comex_mcp.errors`) rather than silently matching the first element.
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from comex_mcp.errors import ToolExecutionError

#: Roles that get an actionable ``eN`` handle.
INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "listbox", "option",
    "checkbox", "radio", "switch", "slider", "spinbutton", "menuitem", "menuitemcheckbox",
    "menuitemradio", "tab", "treeitem", "gridcell", "cell", "row", "DisclosureTriangle",
})

#: Roles whose content is plain text (rendered without a ref).
TEXT_ROLES = frozenset({"StaticText", "InlineTextBox", "text"})

MAX_SNAPSHOT_LINES = 4000
DEFAULT_MAX_BYTES = 20000
HARD_MAX_BYTES = 200000

#: Spilled full-snapshot files are read by the client *after* the call returns, so
#: they are bounded by age and count rather than deleted the moment a newer
#: snapshot supersedes them.
SPILL_TTL_S = 900.0
SPILL_MAX_FILES = 128

#: Roles that name the whole page (or carry no container meaning), so their name is
#: noise as an ancestor hint: every ref under one would say `in RootWebArea "…"`.
NON_CONTAINER_ROLES = frozenset({"RootWebArea", "WebArea", "document"})

#: An ancestor hint is a disambiguator, not a transcript. Long row/card names are
#: capped so the hint cannot cost as much as the tree it replaced.
CONTEXT_MAX_CHARS = 60


def _cap(text: str) -> str:
    return text if len(text) <= CONTEXT_MAX_CHARS else text[:CONTEXT_MAX_CHARS - 3] + "..."


def _context_label(role: str, name: str, text: str = "") -> Optional[str]:
    """`listitem "Product 3"` — the nearest *informative* ancestor, capped.

    A name is preferred, but an unnamed container still disambiguates through the
    text it contains. That fallback is not decoration: measured on a fixture of
    twelve `Add to cart` buttons in unnamed ``<li>`` rows, a name-only rule produced
    **zero** hints, leaving all twelve refs identical in a flat index.
    """
    if role in NON_CONTAINER_ROLES:
        return None
    label = name or text
    return f'{role} "{_cap(label)}"' if label else None


@dataclass
class RefEntry:
    ref: str
    backend_node_id: Optional[int]
    role: str
    name: str
    value: Optional[str] = None
    href: Optional[str] = None
    #: Present only for refs taken from the live DOM rather than the a11y tree.
    #: Such a ref is dispatched by CSS selector instead of a backend node id.
    selector: Optional[str] = None
    #: "ax" (accessibility tree) or "dom" (DOM supplement). Lets a client tell a
    #: possibly-lagging tree entry from a live DOM entry.
    source: str = "ax"
    #: Label of the nearest informative ancestor (``row "iPhone 15"``, or the row's own
    #: text when it has no name). The accessibility tree is the only place container
    #: nesting exists, so without this a flat ref index makes two identically-named
    #: elements indistinguishable. Carried only when the (role, name) pair is not
    #: unique in the snapshot.
    context: Optional[str] = None
    state: Optional[Dict[str, Any]] = None
    bounds: Optional[Tuple[int, int, int, int]] = None
    center: Optional[Tuple[int, int]] = None
    region: Optional[str] = None
    fp: Optional[str] = None
    rebound: bool = False

    def public(self, *, context: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {"ref": self.ref, "role": self.role, "name": self.name}
        if self.value is not None:
            out["value"] = self.value
        if self.href:
            out["href"] = self.href
        if self.selector:
            out["selector"] = self.selector
        if self.source != "ax":
            out["source"] = self.source
        if context and self.context:
            out["context"] = self.context
        if self.state:
            out["state"] = dict(self.state)
        if self.bounds is not None:
            out["bounds"] = list(self.bounds)
        if self.center is not None:
            out["center"] = list(self.center)
        if self.region:
            out["region"] = self.region
        if self.fp:
            out["fp"] = self.fp
        if self.rebound:
            out["rebound"] = True
        return out


@dataclass
class SnapshotState:
    generation: str
    entries: Dict[str, RefEntry] = field(default_factory=dict)
    order: List[str] = field(default_factory=list)
    created_at: float = 0.0
    #: The live document URL observed when this snapshot was taken. Used to tell a
    #: real navigation from a liveness blip.
    url: Optional[str] = None
    #: Path of the spilled full-snapshot file when this snapshot was truncated, so
    #: the registry can delete it when the snapshot is superseded or evicted.
    spilled_to: Optional[str] = None
    page_text: Optional[str] = None
    vspc_stats: Optional[Dict[str, Any]] = None


@dataclass
class SnapshotRender:
    text: str
    state: SnapshotState
    bytes_total: int
    truncated: bool
    spilled_to: Optional[str]
    node_count: int
    generation: str


def default_spill_dir() -> str:
    override = (os.getenv("COMEX_MCP_SPILL_DIR") or "").strip()
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".comex", "mcp", "spill")


def _prune_spills(directory: str, *, keep: str, ttl_s: float = SPILL_TTL_S,
                  max_files: int = SPILL_MAX_FILES) -> None:
    """Delete stale spill files, never the one just written.

    A spill file is read by the *client* after the call returns, so it must
    outlive the call — deleting it when a snapshot is superseded (e.g. by the
    `act` that follows a `snapshot` inside one `run`) can remove the file the
    response points at. Files are therefore collected by age and by count
    instead of by supersession.
    """
    try:
        entries = []
        for name in os.listdir(directory):
            if not name.startswith("snapshot-"):
                continue
            path = os.path.join(directory, name)
            if path == keep:
                continue
            try:
                entries.append((os.path.getmtime(path), path))
            except OSError:
                continue
    except OSError:
        return

    now = time.time()
    stale = [path for mtime, path in entries if now - mtime > ttl_s]
    # `max_files` caps the *total* number of spill files, including the one just
    # written, so `max_files=1` means "only the newest survives".
    keep_others = max(max_files - 1, 0)
    survivors = [p for _, p in sorted(entries) if p not in set(stale)]
    if len(survivors) > keep_others:
        stale.extend(survivors[:len(survivors) - keep_others])
    for path in stale:
        try:
            os.unlink(path)
        except OSError:
            pass


def _write_spill(text: str, *, generation: str, spill_dir: Optional[str]) -> str:
    directory = spill_dir or default_spill_dir()
    os.makedirs(directory, exist_ok=True)
    name = f"snapshot-{generation}-{secrets.token_hex(4)}.txt"
    path = os.path.join(directory, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    _prune_spills(directory, keep=path)
    return path


class RefRegistry:
    """Latest snapshot per (client, tab); used to resolve ``eN`` refs at act time."""

    #: Retained snapshots. A closed tab is never explicitly cleared, so an
    #: unbounded registry (and its spilled files) would grow for the life of the
    #: process. Oldest are evicted first, and their spill is deleted with them.
    MAX_STATES = 256

    def __init__(self, *, spill_dir: Optional[str] = None) -> None:
        self._spill_dir = spill_dir
        self._states: Dict[Tuple[str, str], SnapshotState] = {}

    def _key(self, client_id: str, tab_id: str) -> Tuple[str, str]:
        return (str(client_id), str(tab_id))

    def state_for(self, client_id: str, tab_id: str) -> Optional[SnapshotState]:
        return self._states.get(self._key(client_id, tab_id))

    def _unlink_spill(self, state: SnapshotState) -> None:
        path = getattr(state, "spilled_to", None)
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def store(self, client_id: str, tab_id: str, state: SnapshotState) -> None:
        key = self._key(client_id, tab_id)
        previous = self._states.get(key)
        self._states[key] = state
        # A superseded snapshot's spill file is NOT deleted here: the client may
        # still be reading the path this call's predecessor returned. Spills are
        # collected by age and count in `_prune_spills` instead.
        _ = previous
        overflow = len(self._states) - self.MAX_STATES
        if overflow > 0:
            for old_key, old_state in sorted(self._states.items(),
                                             key=lambda kv: kv[1].created_at)[:overflow]:
                self._states.pop(old_key, None)
                self._unlink_spill(old_state)

    def clear(self, client_id: str, tab_id: str) -> None:
        state = self._states.pop(self._key(client_id, tab_id), None)
        if state is not None:
            self._unlink_spill(state)

    def lookup(self, client_id: str, tab_id: str, ref: str) -> RefEntry:
        state = self.state_for(client_id, tab_id)
        if state is None:
            raise ToolExecutionError(
                "STALE_REF",
                f"Ref '{ref}' cannot be resolved: no snapshot has been taken for this tab.",
                recovery="Call `snapshot` first; its refs are the only valid handles.",
                data={"ref": ref, "generation": None, "refs_fresh": []},
            )
        entry = state.entries.get(ref)
        if entry is None:
            # P20: a stale ref must not cost another model turn. Ship the fresh
            # refs in the failure payload so the client can retry immediately.
            raise self.stale_error(
                client_id,
                tab_id,
                ref,
                f"Ref '{ref}' is not in the current snapshot (generation {state.generation}).",
            )
        return entry

    def stale_error(self, client_id: str, tab_id: str, ref: str, why: str) -> ToolExecutionError:
        """
        Build the one failure a client must be able to recover from in the same
        turn. Bounded to 50 entries: the fresh refs are a recovery hint, not a
        second snapshot (a dense DOM would otherwise overflow the context).
        """
        state = self.state_for(client_id, tab_id)
        fresh = [state.entries[r].public() for r in state.order[:50]] if state else []
        return ToolExecutionError(
            "STALE_REF",
            why,
            recovery=(
                "Use one of `details.refs_fresh` from this same response; do not call `snapshot` "
                "again unless none of them is the element you want."
            ),
            data={
                "ref": ref,
                "generation": state.generation if state else None,
                "refs_fresh": fresh,
                "refs_fresh_count": len(state.order) if state else 0,
            },
        )

    def fresh_public(self, client_id: str, tab_id: str, *, limit: int = 50) -> List[Dict[str, Any]]:
        """The current generation's refs, safe to embed in an error payload."""
        state = self.state_for(client_id, tab_id)
        if state is None:
            return []
        return [state.entries[r].public() for r in state.order[:limit]]

    # ── rendering ───────────────────────────────────────────────────────────
    def build(
        self,
        nodes: List[Dict[str, Any]],
        *,
        depth: int = 12,
        scope: Optional[str] = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        previous: Optional[SnapshotState] = None,
        dom_entries: Optional[List[Dict[str, Any]]] = None,
        url: Optional[str] = None,
        bounds_by_backend: Optional[Dict[int, Tuple[int, int, int, int]]] = None,
        meta_by_backend: Optional[Dict[int, Any]] = None,
        occluders: Optional[List[Any]] = None,
        parent_map_by_doc: Optional[Dict[int, Dict[int, int]]] = None,
    ) -> SnapshotRender:
        from vspc.compiler import (
            LANDMARK_REGIONS,
            build_structural_fingerprint,
            cull_occluded_elements,
        )

        generation = secrets.token_hex(8)
        by_id: Dict[str, Dict[str, Any]] = {}
        parent_of: Dict[str, str] = {}
        child_ids: set[str] = set()
        for node in nodes:
            nid = node.get("nodeId")
            if nid is None:
                continue
            nid_s = str(nid)
            by_id[nid_s] = node
            for child in node.get("childIds") or []:
                c_s = str(child)
                child_ids.add(c_s)
                parent_of[c_s] = nid_s

        root_ids = [nid for nid in by_id if nid not in child_ids]
        # AX trees are usually rooted at RootWebArea; fall back to insertion order.
        root_ids = root_ids or list(by_id)[:1]

        state = SnapshotState(generation=generation, created_at=time.monotonic(), url=url)

        # VSPC Stage 2 occlusion culling across actionable AX nodes (guarded by fidelity oracle)
        occluded_backend_ids: set[int] = set()
        occluded_culled = 0
        if meta_by_backend and occluders:
            raw_cand: List[Tuple[Dict[str, Any], Optional[Any]]] = []
            for node in nodes:
                if node.get("ignored"):
                    continue
                role = str((node.get("role") or {}).get("value") or "").strip()
                bid = node.get("backendDOMNodeId")
                if role in INTERACTIVE_ROLES and isinstance(bid, int):
                    raw_cand.append((node, meta_by_backend.get(bid)))
            if raw_cand:
                kept, occluded_culled = cull_occluded_elements(
                    raw_cand, occluders, parent_map_by_doc or {},
                )
                kept_obj_ids = {id(n) for n in kept}
                for n, _ in raw_cand:
                    if id(n) not in kept_obj_ids and isinstance(n.get("backendDOMNodeId"), int):
                        occluded_backend_ids.add(int(n["backendDOMNodeId"]))

        prev_fps: set[str] = set()
        prev_backends: set[int] = set()
        if previous is not None:
            for e in previous.entries.values():
                if e.fp:
                    prev_fps.add(e.fp)
                if e.backend_node_id is not None:
                    prev_backends.add(e.backend_node_id)
        slot_counts: Dict[Tuple[str, str, str], int] = {}

        def _region_of(node: Dict[str, Any]) -> str:
            cur = parent_of.get(str(node.get("nodeId") or ""))
            steps = 0
            while cur and steps < 16:
                pnode = by_id.get(cur)
                if pnode is None:
                    break
                prole = str((pnode.get("role") or {}).get("value") or "").lower()
                if prole in LANDMARK_REGIONS:
                    return LANDMARK_REGIONS[prole]
                cur = parent_of.get(cur)
                steps += 1
            return "page"

        max_bytes = max(256, min(int(max_bytes), HARD_MAX_BYTES))
        max_depth = max(1, min(int(depth), 64))

        scope_backend_id: Optional[int] = None
        scope_filter: Optional[str] = None
        if scope:
            # A ref-shaped scope must resolve as a ref. Falling through to the text
            # filter would silently turn `scope="e1"` into a search for "e1"
            # (audit F11).
            looks_like_ref = scope.startswith("e") and scope[1:].isdigit()
            if looks_like_ref:
                entry = previous.entries.get(scope) if previous is not None else None
                if entry is None or entry.backend_node_id is None:
                    raise ToolExecutionError(
                        "STALE_REF",
                        f"scope ref '{scope}' is not in the current snapshot.",
                        recovery="Call `snapshot` without `scope` first, then scope to one of its refs.",
                        data={"scope": scope,
                              "refs_fresh": list(previous.order)[:50] if previous is not None else []},
                    )
                scope_backend_id = entry.backend_node_id
            else:
                scope_filter = scope.strip().lower()

        lines: List[str] = []
        counter = [0]

        text_of_memo: Dict[str, str] = {}

        def subtree_text(node: Dict[str, Any]) -> str:
            """
            The static text inside `node`, breadth-first, capped.

            Used only to label an *unnamed* container, so the search stops as soon as
            it has enough to disambiguate (and a malformed tree cannot loop).
            """
            nid = str(node.get("nodeId") or "")
            if nid and nid in text_of_memo:
                return text_of_memo[nid]
            text_of_memo[nid] = ""
            bits: List[str] = []
            queue = [node]
            seen = 0
            while queue and seen < 500 and sum(len(b) + 1 for b in bits) < CONTEXT_MAX_CHARS:
                cur = queue.pop(0)
                seen += 1
                cur_role = str((cur.get("role") or {}).get("value") or "")
                label = str((cur.get("name") or {}).get("value") or "").strip()
                # `InlineTextBox` repeats its `StaticText` parent verbatim, so collapse
                # runs. Nested controls are skipped entirely: "Add to cart" is the
                # button's label, not the row's, and it is the same for every row.
                if cur_role in TEXT_ROLES and label and (not bits or bits[-1] != label):
                    bits.append(label)
                for cid in cur.get("childIds") or []:
                    child = by_id.get(str(cid))
                    if child is None:
                        continue
                    child_role = str((child.get("role") or {}).get("value") or "")
                    if child_role not in INTERACTIVE_ROLES:
                        queue.append(child)
            out = " ".join(bits)
            if nid:
                text_of_memo[nid] = out
            return out

        def context_for(node: Dict[str, Any], role: str, name: str) -> Optional[str]:
            """The hint to hand down to this node's children (name, else its own text)."""
            return _context_label(role, name, "" if name else subtree_text(node))

        def assign_ref(node: Dict[str, Any], role: str, name: str, value: Optional[str], href: Optional[str],
                       context: Optional[str] = None,
                       node_state: Optional[Dict[str, Any]] = None) -> str:
            counter[0] += 1
            ref = f"e{counter[0]}"
            backend = node.get("backendDOMNodeId")
            b_int = int(backend) if isinstance(backend, int) else None
            b_rect = bounds_by_backend.get(b_int) if (bounds_by_backend and b_int is not None) else None
            center = (round(b_rect[0] + b_rect[2] / 2.0), round(b_rect[1] + b_rect[3] / 2.0)) if b_rect is not None else None
            region = _region_of(node) if meta_by_backend is not None or bounds_by_backend is not None else None
            fp: Optional[str] = None
            rebound = False
            if meta_by_backend is not None or bounds_by_backend is not None:
                skey = (region or "page", role.lower(), name.lower()[:40])
                slot = slot_counts.get(skey, 0)
                slot_counts[skey] = slot + 1
                fp = build_structural_fingerprint(
                    role=role, name=name, region=region or "page", sibling_slot=slot,
                )
                rebound = (fp in prev_fps) or (b_int is not None and b_int in prev_backends)
            entry = RefEntry(
                ref=ref,
                backend_node_id=b_int,
                role=role,
                name=name,
                value=value,
                href=href,
                context=context,
                state=dict(node_state) if node_state else None,
                bounds=b_rect,
                center=center,
                region=region,
                fp=fp,
                rebound=rebound,
            )
            state.entries[ref] = entry
            state.order.append(ref)
            return ref

        def render_node(node: Dict[str, Any], level: int, context: Optional[str] = None) -> None:
            if len(lines) >= MAX_SNAPSHOT_LINES or level > max_depth:
                return
            role = str((node.get("role") or {}).get("value") or "").strip() or "generic"
            name = str((node.get("name") or {}).get("value") or "").strip()
            value = str((node.get("value") or {}).get("value") or "").strip() or None
            props = {p.get("name"): (p.get("value") or {}).get("value") for p in (node.get("properties") or [])}
            href = props.get("url") if isinstance(props.get("url"), str) else None
            backend = node.get("backendDOMNodeId")
            is_text = role in TEXT_ROLES
            is_occluded = isinstance(backend, int) and int(backend) in occluded_backend_ids
            actionable = (not is_text) and (not is_occluded) and role in INTERACTIVE_ROLES and isinstance(backend, int)

            node_state: Dict[str, Any] = {}
            for prop_name in ("checked", "disabled", "expanded", "focused", "selected", "pressed", "readonly", "required"):
                pval = props.get(prop_name)
                if pval in (True, "true", "mixed"):
                    node_state[prop_name] = True if pval in (True, "true") else str(pval)

            include = True
            if scope_filter is not None:
                hay = f"{role} {name}".lower()
                include = scope_filter in hay
            if include and not node.get("ignored") and (name or actionable or is_text or role == "generic"):
                indent = "  " * level
                if actionable and include:
                    ref = assign_ref(node, role, name, value, href, context, node_state=node_state or None)
                else:
                    ref = "-"
                parts = [f"{indent}{ref}", role]
                if name:
                    parts.append(f'"{name}"')
                if value:
                    parts.append(f'value="{value}"')
                flags = []
                if props.get("checked") in (True, "true", "mixed"):
                    flags.append("checked" if props.get("checked") is True else str(props.get("checked")))
                if props.get("disabled") is True:
                    flags.append("disabled")
                if props.get("expanded") in (True, "true"):
                    flags.append("expanded")
                if props.get("focused") is True:
                    flags.append("focused")
                if flags:
                    parts.append("[" + ",".join(flags) + "]")
                if href:
                    parts.append(f"-> {href}")
                lines.append(" ".join(parts))

            for child in node.get("childIds") or []:
                child_node = by_id.get(str(child))
                if child_node is not None:
                    render_node(child_node, level + 1, context_for(node, role, name) or context)

        def find_scope_node() -> Optional[Dict[str, Any]]:
            if scope_backend_id is None:
                return None
            for node in by_id.values():
                if node.get("backendDOMNodeId") == scope_backend_id:
                    return node
            return None

        if scope_backend_id is not None:
            scope_node = find_scope_node()
            if scope_node is None:
                raise ToolExecutionError(
                    "STALE_REF",
                    "The scope ref is no longer present in the accessibility tree.",
                    data={"scope": scope},
                )
            render_node(scope_node, 0)
        else:
            for rid in root_ids:
                render_node(by_id[rid], 0)

        # DOM supplement. Real sites routinely expose a sparse accessibility
        # tree (measured: 97 DOM links vs 7 AX refs on a search results page), so
        # a tree-only snapshot forces the client to pay for a second read. These
        # entries are addressed by CSS selector instead of a backend node id.
        if dom_entries:
            for item in dom_entries:
                if not isinstance(item, dict):
                    continue
                selector = item.get("selector")
                name = str(item.get("name") or "").strip()
                role = str(item.get("role") or "generic").strip() or "generic"
                href = item.get("href") if isinstance(item.get("href"), str) else None
                if not selector or not (name or href):
                    continue
                counter[0] += 1
                ref = f"e{counter[0]}"
                state.entries[ref] = RefEntry(
                    ref=ref,
                    backend_node_id=None,
                    role=role,
                    name=name,
                    href=href,
                    selector=str(selector),
                    source="dom",
                )
                state.order.append(ref)
                parts = [f"  {ref}", role]
                if name:
                    parts.append(f'"{name}"')
                if href:
                    parts.append(f"-> {href}")
                if item.get("disabled") is True:
                    parts.append("[disabled]")
                lines.append(" ".join(parts))

        text = "\n".join(lines)
        raw = text.encode("utf-8")
        truncated = False
        spilled_to: Optional[str] = None
        if len(raw) > max_bytes:
            truncated = True
            # Trim to a whole-line preview that fits the budget.
            budget = max_bytes
            acc: List[str] = []
            used = 0
            for line in lines:
                b = len(line.encode("utf-8")) + 1
                if used + b > budget:
                    break
                acc.append(line)
                used += b
            preview = "\n".join(acc)
            spilled_to = _write_spill(text, generation=generation, spill_dir=self._spill_dir)
            note = f"\n... [TRUNCATED: {len(raw)} bytes; full snapshot at {spilled_to}]"
            text = preview + note

        state.spilled_to = spilled_to
        state.vspc_stats = {
            "occluded_culled": occluded_culled,
            "snapshot_present": bool(meta_by_backend or bounds_by_backend),
            "rebound": sum(1 for e in state.entries.values() if e.rebound),
        }
        return SnapshotRender(
            text=text,
            state=state,
            bytes_total=len(raw),
            truncated=truncated,
            spilled_to=spilled_to,
            node_count=len(state.entries),
            generation=generation,
        )
