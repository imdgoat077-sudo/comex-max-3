"""Visual-Symbolic Perception Compiler (VSPC) core pipeline.

Implements Stages 1-4 of VSPC in pure Python with zero local ML/neural weights:
  Stage 1: Parallel multi-tree CDP fetch (AXTree + DOMSnapshot + OOPIF frames)
  Stage 2: 4-tree correlation + PaintOrderRemover (RectUnionPure) + fidelity oracle
  Stage 3: Landmark + XY-Cut++ spatial grouping, center (x, y), & structural fingerprints
  Stage 4: Compact VS-IR and live-agent/MCP payload projections
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

#: Interactive AX roles that receive actionable handles.
INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "listbox", "option",
    "checkbox", "radio", "switch", "slider", "spinbutton", "menuitem",
    "menuitemcheckbox", "menuitemradio", "tab", "treeitem", "gridcell", "cell",
    "row", "DisclosureTriangle",
})

INTERACTIVE_ROLES_LOWER = frozenset(r.lower() for r in INTERACTIVE_ROLES)

TEXT_ROLES = frozenset({"StaticText", "InlineTextBox", "text"})

LANDMARK_REGIONS: Dict[str, str] = {
    "banner": "header",
    "navigation": "nav",
    "main": "main",
    "complementary": "aside",
    "contentinfo": "footer",
    "search": "search",
    "form": "form",
    "dialog": "dialog",
    "alertdialog": "dialog",
    "menu": "menu",
    "menubar": "menu",
    "toolbar": "toolbar",
}

_KIND_MAP: Dict[str, str] = {
    "combobox": "dropdown",
}

_RGBA_RE = re.compile(
    r"rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)",
    re.I,
)
_HEX_RGBA_RE = re.compile(r"^#([0-9a-f]{6}|[0-9a-f]{8})$", re.I)


def parse_rgba_alpha(color: Any) -> float:
    """Return alpha channel in [0.0, 1.0] from CSS rgb()/rgba()/#RRGGBBAA string."""
    if not isinstance(color, str) or not color:
        return 0.0
    s = color.strip().lower()
    if s in ("transparent", "none"):
        return 0.0
    m = _RGBA_RE.match(s)
    if m:
        alpha = m.group(4)
        if alpha is None:
            return 1.0
        try:
            return max(0.0, min(1.0, float(alpha)))
        except ValueError:
            return 0.0
    hm = _HEX_RGBA_RE.match(s)
    if hm:
        hex_part = hm.group(1)
        if len(hex_part) == 6:
            return 1.0
        try:
            return int(hex_part[6:8], 16) / 255.0
        except ValueError:
            return 0.0
    return 1.0


def _snap_str(strings: Sequence[str], val: Any) -> str:
    """Resolve either a CDP DOMSnapshot string-table index or a literal string."""
    if isinstance(val, int) and 0 <= val < len(strings):
        return str(strings[val])
    if isinstance(val, str):
        return val
    return ""


@dataclass
class SnapshotNodeMeta:
    """Layout & paint-order metadata joined from DOMSnapshot.captureSnapshot."""

    backend_node_id: int
    bounds: Tuple[int, int, int, int]
    paint_order: Optional[int] = None
    bg_alpha: float = 0.0
    text_opacity: float = 1.0
    css_opacity: float = 1.0
    pointer_events: str = "auto"
    frame_id: Optional[str] = None
    session_id: Optional[str] = None
    tag: str = ""
    doc_index: int = 0
    node_index: int = -1
    parent_index: int = -1
    clip_bounds: Optional[Tuple[int, int, int, int]] = None


@dataclass
class OccluderRect:
    """Opaque box capable of occluding lower paintOrder nodes."""

    x: int
    y: int
    w: int
    h: int
    paint_order: int
    doc_index: int
    node_index: int
    backend_node_id: Optional[int] = None


@dataclass
class VspcElement:
    """Compiled interactive element in VSPC visual-symbolic space."""

    ref: int
    backend_node_id: Optional[int]
    role: str
    kind: str
    label: str
    tag: str = ""
    value: Optional[str] = None
    placeholder: Optional[str] = None
    href: Optional[str] = None
    selector: str = ""
    bounds: Optional[Tuple[int, int, int, int]] = None
    center: Optional[Tuple[int, int]] = None
    clip_bounds: Optional[Tuple[int, int, int, int]] = None
    region: str = "page"
    fp: str = ""
    rebound: bool = False
    in_viewport: bool = True
    state: Dict[str, Any] = field(default_factory=dict)
    frame_id: Optional[str] = None
    session_id: Optional[str] = None
    paint_order: Optional[int] = None
    source: str = "vspc"
    ancestor_tags: Tuple[str, ...] = ()
    stable_attrs: Dict[str, str] = field(default_factory=dict)
    sibling_slot: int = 0
    shadow_mode: Optional[str] = None

    def structural_fingerprint(self) -> Dict[str, Any]:
        """Structured pure-Python fingerprint tuple projection for ref auto-healing."""
        return {
            "region": self.region,
            "ancestor_tags": tuple(self.ancestor_tags[:4]),
            "role": self.role.lower(),
            "normalized_name": " ".join((self.label or "").split()).lower()[:80],
            "stable_attrs": dict(self.stable_attrs),
            "sibling_slot": int(self.sibling_slot),
            "digest": self.fp,
        }

    def to_inspect_item(self) -> Dict[str, Any]:
        """Project to the dict shape expected by agent_service._format_elements."""
        item: Dict[str, Any] = {
            "ref": self.ref,
            "kind": self.kind or self.role,
            "role": self.role,
            "label": self.label,
            "tag": self.tag or self.role,
            "selector": self.selector,
            "region": self.region,
            "fp": self.fp,
            "source": self.source,
        }
        if self.backend_node_id is not None:
            item["backend_node_id"] = self.backend_node_id
        if self.bounds is not None:
            item["bounds"] = list(self.bounds)
        if self.center is not None:
            item["center"] = list(self.center)
        if self.rebound:
            item["rebound"] = True
        if not self.in_viewport:
            item["in_viewport"] = False
        if self.placeholder:
            item["placeholder"] = self.placeholder
        if self.value is not None and self.value != "":
            item["value"] = self.value
        if self.href:
            item["href"] = self.href
        if "checked" in self.state:
            item["checked"] = self.state["checked"]
        if self.state.get("disabled"):
            item["disabled"] = True
        if self.state.get("expanded") is not None:
            item["expanded"] = self.state["expanded"]
        if self.frame_id:
            item["frame_id"] = self.frame_id
        if self.session_id:
            item["session_id"] = self.session_id
        if self.shadow_mode:
            item["shadow_mode"] = self.shadow_mode
        return item


@dataclass
class VspcSnapshotState:
    """Lightweight state kept across turns for fingerprint continuity."""

    url: Optional[str] = None
    fps: Dict[str, int] = field(default_factory=dict)
    backend_to_ref: Dict[int, int] = field(default_factory=dict)
    created_at: float = 0.0


#: Semantic region priority when projecting a compact prompt slice (`PAGE_VIEW_ELEMENTS`).
_REGION_PRIORITY: Dict[str, int] = {
    "dialog": 0,
    "search": 1,
    "form": 2,
    "main": 3,
    "toolbar": 4,
    "page": 5,
    "aside": 6,
    "sidebar": 6,
    "menu": 6,
    "nav": 7,
    "header": 8,
    "footer": 9,
}

_CHROME_REGIONS = frozenset({"nav", "header", "footer"})


def select_prompt_elements(
    elements: Sequence["VspcElement"],
    max_elements: int = 20,
    *,
    include_offscreen: bool = False,
    max_chrome: int = 4,
) -> List["VspcElement"]:
    """
    Pick the highest-value `max_elements` slice for the agent's compact prompt view.

    Unlike full inspection (`browser_inspect`), the prompt slice:
      1. Drops off-screen / negative-coordinate elements whenever in-viewport elements exist.
      2. Allocates budget to primary regions (`dialog`, `search`, `form`, `main`, `toolbar`, `page`)
         before chrome (`nav`, `header`, `footer`) so top nav/footer links cannot starve page actions.
      3. Preserves visual reading order among the selected elements.
    """
    items = list(elements)
    if max_elements <= 0 or not items:
        return []

    if not include_offscreen:
        visible = [el for el in items if el.in_viewport]
        if visible:
            items = visible

    if len(items) <= max_elements:
        return items

    primary: List[Tuple[int, int, VspcElement]] = []
    secondary: List[Tuple[int, int, VspcElement]] = []
    chrome: List[Tuple[int, int, VspcElement]] = []

    for idx, el in enumerate(items):
        reg = (el.region or "page").lower()
        prio = _REGION_PRIORITY.get(reg, 5)
        if reg in _CHROME_REGIONS:
            chrome.append((prio, idx, el))
        elif prio <= 5:
            primary.append((prio, idx, el))
        else:
            secondary.append((prio, idx, el))

    # Preserve reading order within primary/secondary, ordering tiers by priority only when cutting
    chosen_indices: Set[int] = set()
    chosen: List[Tuple[int, VspcElement]] = []

    # First pass: primary content in priority-tier order, preserving reading order inside each tier
    primary_sorted = sorted(primary, key=lambda t: (t[0], t[1]))
    for _, idx, el in primary_sorted:
        if len(chosen) >= max_elements:
            break
        chosen_indices.add(idx)
        chosen.append((idx, el))

    # Second pass: secondary regions (aside/sidebar/menu)
    for _, idx, el in secondary:
        if len(chosen) >= max_elements:
            break
        if idx not in chosen_indices:
            chosen_indices.add(idx)
            chosen.append((idx, el))

    # Third pass: fill remaining budget with chrome (capped at max_chrome if primary/secondary existed)
    chrome_budget = max_elements if not chosen else min(max_chrome, max_elements - len(chosen))
    chrome_added = 0
    for _, idx, el in chrome:
        if len(chosen) >= max_elements or chrome_added >= chrome_budget:
            break
        if idx not in chosen_indices:
            chosen_indices.add(idx)
            chosen.append((idx, el))
            chrome_added += 1

    # Re-sort chosen subset into visual reading order (`items` index order)
    chosen.sort(key=lambda t: t[0])
    return [el for _, el in chosen]


@dataclass
class VspcOutput:
    """Full VSPC compilation output for a page."""

    title: str
    url: str
    elements: List[VspcElement]
    bounds_by_backend: Dict[int, Tuple[int, int, int, int]]
    meta_by_backend: Dict[int, SnapshotNodeMeta]
    regions: Dict[str, int]
    stats: Dict[str, Any]
    state: VspcSnapshotState

    def to_inspect_dict(
        self,
        max_elements: int = 50,
        *,
        prompt_prioritized: bool = False,
        include_offscreen: bool = True,
    ) -> Dict[str, Any]:
        if prompt_prioritized:
            capped = select_prompt_elements(
                self.elements,
                max_elements=max_elements,
                include_offscreen=include_offscreen,
            )
        elif not include_offscreen:
            visible = [el for el in self.elements if el.in_viewport]
            capped = (visible or self.elements)[:max_elements]
        else:
            capped = self.elements[:max_elements]
        return {
            "title": self.title,
            "url": self.url,
            "elements": [el.to_inspect_item() for el in capped],
            "total_found": len(self.elements),
            "returned": len(capped),
            "regions": dict(self.regions),
            "vspc": dict(self.stats),
        }

    def to_compact_ir(self, limit: int = 50) -> str:
        """Render token-efficient Visual-Symbolic IR lines."""
        lines: List[str] = []
        last_region: Optional[str] = None
        for el in self.elements[:limit]:
            if el.region != last_region:
                last_region = el.region
                lines.append(f"[{el.region}]")
            coord = f" @({el.center[0]},{el.center[1]})" if el.center else ""
            rebound = " ↺" if el.rebound else ""
            state_bits = [k for k, v in el.state.items() if v is True]
            st = f" [{','.join(state_bits)}]" if state_bits else ""
            val = f' val="{el.value}"' if el.value else ""
            lbl = f' "{el.label}"' if el.label else ""
            lines.append(f"[{el.ref}] {el.kind}{lbl}{coord}{val}{st}{rebound}")
        return "\n".join(lines)


def _compute_doc_offsets(docs: List[Dict[str, Any]], strings: Sequence[str]) -> Dict[int, Tuple[int, int]]:
    """Compute cumulative (offset_x, offset_y) for each sub-document via iframe bounds minus inner scroll."""
    offsets: Dict[int, Tuple[int, int]] = {i: (0, 0) for i in range(len(docs))}
    doc_rect_maps: List[Dict[int, Tuple[int, int, int, int]]] = []
    doc_scrolls: List[Tuple[int, int]] = []
    for doc in docs:
        layout = doc.get("layout") or {}
        n_idx_list = layout.get("nodeIndex") or []
        b_list = layout.get("bounds") or []
        rmap: Dict[int, Tuple[int, int, int, int]] = {}
        for idx, rect in zip(n_idx_list, b_list):
            if isinstance(idx, int) and isinstance(rect, list) and len(rect) >= 4:
                rmap[idx] = (round(rect[0]), round(rect[1]), round(rect[2]), round(rect[3]))
        doc_rect_maps.append(rmap)
        sx = round(float(doc.get("scrollOffsetX") or 0.0))
        sy = round(float(doc.get("scrollOffsetY") or 0.0))
        doc_scrolls.append((sx, sy))

    # Walk contentDocumentIndex edges from parent docs to child docs
    edges: Dict[int, Tuple[int, int, int]] = {}
    for p_idx, doc in enumerate(docs):
        nodes = doc.get("nodes") or {}
        cd_indices = nodes.get("contentDocumentIndex") or {}
        if isinstance(cd_indices, dict):
            n_list = cd_indices.get("index") or []
            v_list = cd_indices.get("value") or []
            for host_node_idx, child_doc_idx in zip(n_list, v_list):
                if isinstance(child_doc_idx, int) and 0 <= child_doc_idx < len(docs) and child_doc_idx != p_idx:
                    rect = doc_rect_maps[p_idx].get(host_node_idx)
                    if rect:
                        csx, csy = doc_scrolls[child_doc_idx]
                        edges[child_doc_idx] = (p_idx, rect[0] - csx, rect[1] - csy)

    def _resolve(d_idx: int, seen: Set[int]) -> Tuple[int, int]:
        if d_idx in seen or d_idx not in edges:
            return (0, 0)
        seen.add(d_idx)
        p_idx, rx, ry = edges[d_idx]
        px, py = _resolve(p_idx, seen)
        return (px + rx, py + ry)

    for d_idx in range(len(docs)):
        if d_idx in edges:
            offsets[d_idx] = _resolve(d_idx, set())
    return offsets


_COMPUTED_STYLE_PROPS: Tuple[str, ...] = (
    "display",
    "visibility",
    "opacity",
    "pointer-events",
    "background-color",
    "overflow-x",
    "overflow-y",
    "clip-path",
    "position",
    "z-index",
)


def _safe_float(val: Any, default: float = 1.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def correlate_dom_snapshot(
    snapshot_data: Any,
    *,
    session_id: Optional[str] = None,
    external_offset: Tuple[int, int] = (0, 0),
) -> Tuple[Dict[int, SnapshotNodeMeta], List[OccluderRect], Dict[int, Dict[int, int]]]:
    """Correlate DOMSnapshot.captureSnapshot documents into bounds, paintOrder, & occluders.

    Returns:
      - meta_by_backend: backendDOMNodeId -> SnapshotNodeMeta (in top-level viewport coords)
      - occluders: candidate opaque boxes with paintOrder for z-order occlusion culling
      - parent_map_by_doc: doc_index -> {node_index: parent_node_index}
    """
    if not isinstance(snapshot_data, dict):
        return {}, [], {}
    data = snapshot_data.get("result") if isinstance(snapshot_data.get("result"), dict) and "documents" not in snapshot_data else snapshot_data
    docs = data.get("documents") or []
    strings = data.get("strings") or []
    if not isinstance(docs, list) or not docs:
        return {}, [], {}

    offsets = _compute_doc_offsets(docs, strings)
    ext_ox, ext_oy = int(external_offset[0] or 0), int(external_offset[1] or 0)
    meta_by_backend: Dict[int, SnapshotNodeMeta] = {}
    occluders: List[OccluderRect] = []
    parent_map_by_doc: Dict[int, Dict[int, int]] = {}

    for doc_idx, doc in enumerate(docs):
        if not isinstance(doc, dict):
            continue
        doc_ox, doc_oy = offsets.get(doc_idx, (0, 0))
        ox, oy = doc_ox + ext_ox, doc_oy + ext_oy
        frame_id = _snap_str(strings, doc.get("frameId")) or None
        nodes = doc.get("nodes") or {}
        bids = nodes.get("backendNodeId") or []
        parent_indices = nodes.get("parentIndex") or []
        node_names = nodes.get("nodeName") or []

        pmap: Dict[int, int] = {}
        for ni, pi in enumerate(parent_indices):
            if isinstance(pi, int) and pi >= 0:
                pmap[ni] = pi
        parent_map_by_doc[doc_idx] = pmap

        layout = doc.get("layout") or {}
        n_indices = layout.get("nodeIndex") or []
        b_list = layout.get("bounds") or []
        p_orders = layout.get("paintOrders") or []
        bg_colors = layout.get("blendedBackgroundColors") or []
        text_opacities = layout.get("textColorOpacities") or []
        styles_list = layout.get("styles") or []

        # Build node layout rects & identify overflow-clipping ancestors for nested scroll containers
        node_rects: Dict[int, Tuple[int, int, int, int]] = {}
        overflow_clip_rects: Dict[int, Tuple[int, int, int, int]] = {}
        _CLIP_OVERFLOW = {"auto", "scroll", "hidden", "clip"}
        for l_i, (node_idx, rect) in enumerate(zip(n_indices, b_list)):
            if not (isinstance(node_idx, int) and 0 <= node_idx < len(bids)):
                continue
            if not (isinstance(rect, list) and len(rect) >= 4):
                continue
            r_tuple = (round(rect[0]) + ox, round(rect[1]) + oy, round(rect[2]), round(rect[3]))
            node_rects[node_idx] = r_tuple
            if l_i < len(styles_list) and isinstance(styles_list[l_i], list):
                st_vals = [_snap_str(strings, si).lower() for si in styles_list[l_i]]
                ov_vals = (st_vals[5], st_vals[6]) if len(st_vals) >= 7 else tuple(st_vals)
                if any(v in _CLIP_OVERFLOW for v in ov_vals) and r_tuple[2] > 0 and r_tuple[3] > 0:
                    overflow_clip_rects[node_idx] = r_tuple

        clip_memo: Dict[int, Optional[Tuple[int, int, int, int]]] = {}

        def _ancestor_clip(ni: int) -> Optional[Tuple[int, int, int, int]]:
            if ni in clip_memo:
                return clip_memo[ni]
            cur = pmap.get(ni, -1)
            clip: Optional[Tuple[int, int, int, int]] = None
            steps = 0
            while cur >= 0 and steps < 64:
                c_rect = overflow_clip_rects.get(cur)
                if c_rect is not None:
                    if clip is None:
                        clip = c_rect
                    else:
                        x1 = max(clip[0], c_rect[0])
                        y1 = max(clip[1], c_rect[1])
                        x2 = min(clip[0] + clip[2], c_rect[0] + c_rect[2])
                        y2 = min(clip[1] + clip[3], c_rect[1] + c_rect[3])
                        clip = (x1, y1, max(0, x2 - x1), max(0, y2 - y1))
                cur = pmap.get(cur, -1)
                steps += 1
            clip_memo[ni] = clip
            return clip

        for l_i, (node_idx, rect) in enumerate(zip(n_indices, b_list)):
            if not (isinstance(node_idx, int) and 0 <= node_idx < len(bids)):
                continue
            if not (isinstance(rect, list) and len(rect) >= 4):
                continue
            rx, ry, rw, rh = round(rect[0]) + ox, round(rect[1]) + oy, round(rect[2]), round(rect[3])
            bid = bids[node_idx]
            if not isinstance(bid, int):
                continue
            po = p_orders[l_i] if l_i < len(p_orders) and isinstance(p_orders[l_i], int) else None
            bg_str = _snap_str(strings, bg_colors[l_i]) if l_i < len(bg_colors) else ""
            bg_alpha = parse_rgba_alpha(bg_str) if bg_str else 0.0
            txt_op = 1.0
            if l_i < len(text_opacities) and isinstance(text_opacities[l_i], (int, float)):
                txt_op = float(text_opacities[l_i])

            css_opacity = 1.0
            pointer_events = "auto"
            if l_i < len(styles_list) and isinstance(styles_list[l_i], list) and len(styles_list[l_i]) >= 5:
                st_vals = [_snap_str(strings, si).lower() for si in styles_list[l_i]]
                disp = st_vals[0]
                vis = st_vals[1]
                css_opacity = _safe_float(st_vals[2], 1.0)
                pointer_events = st_vals[3] or "auto"
                if bg_alpha <= 0.0 and st_vals[4]:
                    bg_alpha = parse_rgba_alpha(st_vals[4])
                if disp == "none" or vis in ("hidden", "collapse") or css_opacity <= 0.01:
                    txt_op = 0.0

            tag = _snap_str(strings, node_names[node_idx]).lower() if node_idx < len(node_names) else ""
            p_idx = pmap.get(node_idx, -1)
            clip_bounds = _ancestor_clip(node_idx) if overflow_clip_rects else None

            meta = SnapshotNodeMeta(
                backend_node_id=bid,
                bounds=(rx, ry, rw, rh),
                paint_order=po,
                bg_alpha=bg_alpha,
                text_opacity=txt_op,
                css_opacity=css_opacity,
                pointer_events=pointer_events,
                frame_id=frame_id,
                session_id=session_id,
                tag=tag,
                doc_index=doc_idx,
                node_index=node_idx,
                parent_index=p_idx,
                clip_bounds=clip_bounds,
            )
            # Keep the largest non-empty rect if same backendNodeId appears twice in layout
            prev = meta_by_backend.get(bid)
            if prev is None or (rw * rh > prev.bounds[2] * prev.bounds[3]):
                meta_by_backend[bid] = meta

            # Only genuinely opaque, pointer-blocking boxes occlude lower paintOrder elements
            eff_opacity = min(css_opacity, txt_op if css_opacity == 1.0 else css_opacity)
            if (
                po is not None
                and rw >= 16 and rh >= 16
                and eff_opacity >= 0.9
                and bg_alpha >= 0.85
                and pointer_events != "none"
            ):
                occluders.append(
                    OccluderRect(
                        x=rx, y=ry, w=rw, h=rh,
                        paint_order=po, doc_index=doc_idx, node_index=node_idx, backend_node_id=bid,
                    )
                )

    return meta_by_backend, occluders, parent_map_by_doc


def _is_ancestor(
    parent_map: Dict[int, int],
    candidate_ancestor_idx: int,
    node_idx: int,
) -> bool:
    """Return True if candidate_ancestor_idx is an ancestor of node_idx."""
    cur = parent_map.get(node_idx, -1)
    steps = 0
    while cur >= 0 and steps < 64:
        if cur == candidate_ancestor_idx:
            return True
        cur = parent_map.get(cur, -1)
        steps += 1
    return False


def _rect_union_covered_ratio(
    target: Tuple[int, int, int, int],
    cover_rects: List[Tuple[int, int, int, int]],
) -> float:
    """Exact pure-Python RectUnion sweep computing fraction of target area covered."""
    tx, ty, tw, th = target
    if tw <= 0 or th <= 0 or not cover_rects:
        return 0.0
    tx2, ty2 = tx + tw, ty + th
    clipped: List[Tuple[int, int, int, int]] = []
    for ox, oy, ow, oh in cover_rects:
        ix1 = max(tx, ox)
        iy1 = max(ty, oy)
        ix2 = min(tx2, ox + ow)
        iy2 = min(ty2, oy + oh)
        if ix2 > ix1 and iy2 > iy1:
            # Fast-path single full cover
            if ix1 == tx and iy1 == ty and ix2 == tx2 and iy2 == ty2:
                return 1.0
            clipped.append((ix1, iy1, ix2, iy2))
    if not clipped:
        return 0.0

    ys = sorted({y for r in clipped for y in (r[1], r[3])})
    covered_area = 0
    for i in range(len(ys) - 1):
        y1, y2 = ys[i], ys[i + 1]
        dy = y2 - y1
        if dy <= 0:
            continue
        x_spans = sorted((r[0], r[2]) for r in clipped if r[1] <= y1 and r[3] >= y2)
        if not x_spans:
            continue
        cur_s, cur_e = x_spans[0]
        span_w = 0
        for sx, ex in x_spans[1:]:
            if sx <= cur_e:
                if ex > cur_e:
                    cur_e = ex
            else:
                span_w += cur_e - cur_s
                cur_s, cur_e = sx, ex
        span_w += cur_e - cur_s
        covered_area += span_w * dy

    return min(1.0, covered_area / float(tw * th))


def cull_occluded_elements(
    candidates: List[Tuple[Dict[str, Any], Optional[SnapshotNodeMeta]]],
    occluders: List[OccluderRect],
    parent_map_by_doc: Dict[int, Dict[int, int]],
    *,
    occlusion_threshold: float = 0.85,
) -> Tuple[List[Dict[str, Any]], int]:
    """Filter zero-size / z-order occluded interactive nodes with fidelity protection.

    Returns (kept_ax_nodes, culled_count).
    """
    if not candidates:
        return [], 0
    if not occluders and all(m is None for _, m in candidates):
        return [n for n, _ in candidates], 0

    kept: List[Dict[str, Any]] = []
    kept_flags: List[bool] = []
    has_dialog = any(
        str((n.get("role") or {}).get("value") or "").lower() in ("dialog", "alertdialog", "menu")
        for n, _ in candidates
    )
    has_paint_orders = any(m is not None and m.paint_order is not None for _, m in candidates)

    for node, meta in candidates:
        props = {p.get("name"): (p.get("value") or {}).get("value") for p in (node.get("properties") or [])}
        role_l = str((node.get("role") or {}).get("value") or "").lower()
        is_focused = props.get("focused") is True
        if is_focused or role_l in ("option", "menuitem", "menuitemcheckbox", "menuitemradio") or meta is None:
            kept.append(node)
            kept_flags.append(True)
            continue

        rx, ry, rw, rh = meta.bounds
        # Invisible 0-area or fully transparent element
        if rw <= 0 or rh <= 0 or meta.text_opacity <= 0.01:
            kept_flags.append(False)
            continue

        if not has_paint_orders or meta.paint_order is None or not occluders:
            kept.append(node)
            kept_flags.append(True)
            continue

        pmap = parent_map_by_doc.get(meta.doc_index, {})
        covering: List[Tuple[int, int, int, int]] = []
        for occ in occluders:
            if occ.doc_index != meta.doc_index:
                continue
            if occ.paint_order <= meta.paint_order:
                continue
            if occ.node_index == meta.node_index or _is_ancestor(pmap, occ.node_index, meta.node_index):
                continue
            if _is_ancestor(pmap, meta.node_index, occ.node_index):
                continue
            # Quick AABB check before union
            if occ.x < rx + rw and occ.x + occ.w > rx and occ.y < ry + rh and occ.y + occ.h > ry:
                covering.append((occ.x, occ.y, occ.w, occ.h))

        if covering and _rect_union_covered_ratio((rx, ry, rw, rh), covering) >= occlusion_threshold:
            kept_flags.append(False)
            continue

        kept.append(node)
        kept_flags.append(True)

    culled = len(candidates) - len(kept)
    kept_safe, safe_culled = filter_fidelity_safe(
        [n for n, _ in candidates],
        kept,
        culled_count=culled,
        has_dialog=has_dialog,
    )
    return kept_safe, safe_culled


def filter_fidelity_safe(
    raw_nodes: List[Dict[str, Any]],
    culled_nodes: List[Dict[str, Any]],
    *,
    culled_count: int,
    has_dialog: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """Raw-AXTree fidelity check: prevent >60% over-culling when no modal is open."""
    if not raw_nodes:
        return culled_nodes, culled_count
    if len(raw_nodes) >= 6 and not has_dialog:
        dropped_ratio = culled_count / float(len(raw_nodes))
        if dropped_ratio > 0.60:
            return raw_nodes, 0
    return culled_nodes, culled_count


def _xy_cut_band_region(
    el_bounds: Optional[Tuple[int, int, int, int]],
    vw: int,
    vh: int,
) -> str:
    """Geometric XY-Cut++ zone classification fallback when no ARIA landmark exists."""
    if el_bounds is None:
        return "page"
    x, y, w, h = el_bounds
    cx = x + w / 2.0
    cy = y + h / 2.0
    if cy < min(120.0, vh * 0.16):
        return "header"
    if cy > max(vh - 120.0, vh * 0.88):
        return "footer"
    if vw >= 900 and cx < vw * 0.22:
        return "sidebar"
    if vw >= 900 and cx > vw * 0.80:
        return "aside"
    return "main"


def group_and_order_xy_cut(
    elements: List[VspcElement],
    *,
    viewport_width: int = 1280,
    viewport_height: int = 800,
) -> List[VspcElement]:
    """Assign spatial XY-Cut++ regions (when unlabelled) and sort in visual reading order."""
    vw = max(320, int(viewport_width or 1280))
    vh = max(240, int(viewport_height or 800))

    for el in elements:
        if el.bounds is not None:
            bx, by, bw, bh = el.bounds
            cx = bx + bw / 2.0
            cy = by + bh / 2.0
            vx1, vy1, vx2, vy2 = 0.0, 0.0, float(vw), float(vh)
            if el.clip_bounds is not None:
                cbx, cby, cbw, cbh = el.clip_bounds
                vx1 = max(vx1, float(cbx))
                vy1 = max(vy1, float(cby))
                vx2 = min(vx2, float(cbx + cbw))
                vy2 = min(vy2, float(cby + cbh))
            vis_x1 = max(vx1, float(bx))
            vis_y1 = max(vy1, float(by))
            vis_x2 = min(vx2, float(bx + bw))
            vis_y2 = min(vy2, float(by + bh))
            vis_w = vis_x2 - vis_x1
            vis_h = vis_y2 - vis_y1
            min_vis_w = min(8.0, float(bw) * 0.5) if bw > 0 else 0.0
            min_vis_h = min(8.0, float(bh) * 0.5) if bh > 0 else 0.0
            center_in_clip = (vx1 <= cx <= vx2 and vy1 <= cy <= vy2)
            intersects = (
                bw > 0 and bh > 0
                and vis_w >= min_vis_w and vis_h >= min_vis_h
            )
            if intersects and bh > vh * 1.5 and not center_in_clip and vis_h < vh * 0.25:
                intersects = False
            if intersects and bw > vw * 1.5 and not center_in_clip and vis_w < vw * 0.25:
                intersects = False
            el.in_viewport = intersects
            if intersects:
                el.center = (round((vis_x1 + vis_x2) / 2.0), round((vis_y1 + vis_y2) / 2.0))
            else:
                el.center = (round(cx), round(cy))
        if el.region in ("", "page") and el.bounds is not None:
            el.region = _xy_cut_band_region(el.bounds, vw, vh)

    # In-viewport first, then visual reading band (28px vertical snap) left-to-right
    def _sort_key(el: VspcElement) -> Tuple[int, int, int, int]:
        vp_rank = 0 if el.in_viewport else 1
        if el.center is not None:
            band_y = el.center[1] // 28
            return (vp_rank, band_y, el.center[0], el.ref)
        return (vp_rank, 999999, 999999, el.ref)

    return sorted(elements, key=_sort_key)


_STABLE_ATTR_KEYS = ("id", "data-testid", "aria-label", "name", "type")
_DOM_INTERACTIVE_TAGS = frozenset({"button", "a", "input", "select", "textarea", "summary"})


def _parse_dom_attrs(raw_attrs: Any) -> Dict[str, str]:
    if not isinstance(raw_attrs, list):
        return {}
    out: Dict[str, str] = {}
    for i in range(0, len(raw_attrs) - 1, 2):
        k = str(raw_attrs[i] or "").strip().lower()
        v = str(raw_attrs[i + 1] or "").strip()
        if k and v:
            out[k] = v[:160]
    return out


def _stable_attrs_subset(attrs: Dict[str, str], href: Optional[str] = None) -> Dict[str, str]:
    sub: Dict[str, str] = {}
    for k in _STABLE_ATTR_KEYS:
        val = attrs.get(k)
        if val:
            sub[k] = val
    raw_href = href or attrs.get("href")
    if raw_href:
        try:
            path = urlparse(raw_href).path
            if path:
                sub["href_path"] = path[:120]
        except Exception:
            pass
    return sub


def _walk_pierced_dom(
    doc_data: Any,
    *,
    session_id: Optional[str] = None,
) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, int], List[Dict[str, Any]]]:
    """Traverse DOM.getDocument({depth:-1, pierce:true}) including closed shadowRoots and iframes.

    Returns:
      - info_by_backend: backendNodeId -> {tag, ancestor_tags, stable_attrs, sibling_slot, shadow_mode, frame_id}
      - frame_to_iframe_backend: child frameId -> hosting <iframe> backendNodeId
      - closed_shadow_candidates: synthetic DOM node descriptors inside closed/open shadowRoots
    """
    info_by_backend: Dict[int, Dict[str, Any]] = {}
    frame_to_iframe_backend: Dict[str, int] = {}
    closed_shadow_candidates: List[Dict[str, Any]] = []

    if not isinstance(doc_data, dict):
        return info_by_backend, frame_to_iframe_backend, closed_shadow_candidates
    root = doc_data.get("root")
    if root is None and isinstance(doc_data.get("result"), dict):
        root = doc_data["result"].get("root")
    if not isinstance(root, dict) or not (root.get("children") or root.get("shadowRoots") or root.get("contentDocument") or root.get("backendNodeId")):
        return info_by_backend, frame_to_iframe_backend, closed_shadow_candidates

    def _visit(
        node: Dict[str, Any],
        ancestors: Tuple[str, ...],
        sibling_slot: int,
        shadow_mode: Optional[str],
        cur_frame_id: Optional[str],
    ) -> None:
        if not isinstance(node, dict):
            return
        ntype = int(node.get("nodeType") or 0)
        tag = str(node.get("localName") or node.get("nodeName") or "").strip().lower()
        attrs = _parse_dom_attrs(node.get("attributes"))
        fid = node.get("frameId") or cur_frame_id
        bid = node.get("backendNodeId")

        if tag == "iframe" and isinstance(bid, int):
            cd = node.get("contentDocument")
            if isinstance(cd, dict) and cd.get("frameId"):
                frame_to_iframe_backend[str(cd["frameId"])] = bid
            elif fid and fid != cur_frame_id:
                frame_to_iframe_backend[str(fid)] = bid

        if ntype == 1 and isinstance(bid, int):
            stable = _stable_attrs_subset(attrs)
            info_by_backend[bid] = {
                "tag": tag,
                "ancestor_tags": tuple(ancestors[:4]),
                "stable_attrs": stable,
                "sibling_slot": sibling_slot,
                "shadow_mode": shadow_mode,
                "frame_id": fid,
                "attrs": attrs,
            }
            if shadow_mode is not None:
                role_attr = (attrs.get("role") or "").lower()
                is_int_tag = tag in _DOM_INTERACTIVE_TAGS and not (tag == "input" and attrs.get("type", "").lower() == "hidden")
                is_int_role = role_attr in INTERACTIVE_ROLES_LOWER
                if is_int_tag or is_int_role:
                    label_guess = (
                        attrs.get("aria-label")
                        or attrs.get("title")
                        or attrs.get("placeholder")
                        or attrs.get("value")
                        or attrs.get("name")
                        or attrs.get("id")
                        or ""
                    )
                    if not label_guess:
                        for ch in node.get("children") or []:
                            if int(ch.get("nodeType") or 0) == 3 and ch.get("nodeValue"):
                                label_guess = str(ch["nodeValue"]).strip()
                                break
                    inferred_role = role_attr or (
                        "link" if tag == "a" else (
                            "combobox" if tag == "select" else (
                                "textbox" if tag in ("textarea", "input") else "button"
                            )
                        )
                    )
                    closed_shadow_candidates.append({
                        "backend_node_id": bid,
                        "role": inferred_role,
                        "tag": tag,
                        "label": " ".join(label_guess.split())[:120],
                        "ancestor_tags": tuple(ancestors[:4]),
                        "stable_attrs": stable,
                        "sibling_slot": sibling_slot,
                        "shadow_mode": shadow_mode,
                        "frame_id": fid,
                        "session_id": session_id,
                    })

        next_ancestors = ((tag,) + ancestors)[:4] if (ntype == 1 and tag and tag not in ("html", "body", "#document", "#document-fragment")) else ancestors

        for sr in node.get("shadowRoots") or []:
            sr_mode = str(sr.get("shadowRootType") or "open").lower()
            _visit(sr, next_ancestors, 0, sr_mode, fid)

        if isinstance(node.get("contentDocument"), dict):
            cd = node["contentDocument"]
            cd_fid = str(cd.get("frameId") or fid or "") or None
            if cd_fid and isinstance(bid, int):
                frame_to_iframe_backend[cd_fid] = bid
            _visit(cd, next_ancestors, 0, shadow_mode, cd_fid)

        tag_counts: Dict[str, int] = {}
        for child in node.get("children") or []:
            ctag = str(child.get("localName") or child.get("nodeName") or "").strip().lower()
            cslot = tag_counts.get(ctag, 0)
            tag_counts[ctag] = cslot + 1
            _visit(child, next_ancestors, cslot, shadow_mode, fid)

    _visit(root, (), 0, None, root.get("frameId"))
    return info_by_backend, frame_to_iframe_backend, closed_shadow_candidates


def build_structural_fingerprint(
    *,
    role: str,
    name: str,
    region: str,
    ancestry: str = "",
    sibling_slot: int = 0,
    ancestor_tags: Sequence[str] = (),
    stable_attrs: Optional[Dict[str, str]] = None,
) -> str:
    """Deterministic 8-char SHA-1 structural fingerprint surviving SPA re-renders."""
    norm_name = " ".join((name or "").split()).lower()[:80]
    anc_part = ">".join(str(t).lower() for t in ancestor_tags[:4]) if ancestor_tags else ancestry.lower()
    attr_part = ""
    if stable_attrs:
        attr_bits = [f"{k}={v}" for k, v in sorted(stable_attrs.items()) if v and k != "aria-label"]
        if attr_bits:
            attr_part = "|" + ",".join(attr_bits)
    raw = f"{role.lower()}|{norm_name}|{region.lower()}|{anc_part}|{sibling_slot}{attr_part}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:8]


def resolve_fingerprint_candidate(
    target_fp: Dict[str, Any],
    candidates: Sequence[VspcElement],
) -> Optional[VspcElement]:
    """Resolve a stale element's structural_fingerprint unambiguously against compiled elements.

    Returns a single unique VspcElement on high-confidence match; returns None on 0 or >=2 ambiguous matches.
    """
    if not isinstance(target_fp, dict) or not candidates:
        return None
    old_attrs = target_fp.get("stable_attrs") if isinstance(target_fp.get("stable_attrs"), dict) else {}
    old_role = str(target_fp.get("role") or "").lower()
    old_name = " ".join(str(target_fp.get("normalized_name") or "").split()).lower()[:80]
    old_region = str(target_fp.get("region") or "").lower()
    old_anc = tuple(str(x).lower() for x in (target_fp.get("ancestor_tags") or ()))[:4]
    old_slot = int(target_fp.get("sibling_slot") or 0)

    # Tier 1: exact unique data-testid or id match
    for attr_key in ("data-testid", "id"):
        aval = old_attrs.get(attr_key)
        if not aval:
            continue
        hits = [c for c in candidates if (c.stable_attrs or {}).get(attr_key) == aval]
        if len(hits) > 1 and old_role:
            role_hits = [c for c in hits if c.role.lower() == old_role]
            if len(role_hits) == 1:
                return role_hits[0]
        if len(hits) == 1:
            return hits[0]

    # Tier 2: (role, normalized_name, region/ancestor_tags)
    if not old_role or not old_name:
        return None
    base_hits = [
        c for c in candidates
        if c.role.lower() == old_role
        and " ".join((c.label or "").split()).lower()[:80] == old_name
    ]
    if not base_hits:
        return None
    if len(base_hits) == 1:
        el = base_hits[0]
        if (not old_region or el.region.lower() == old_region) and (
            not old_anc or tuple(el.ancestor_tags[:4]) == old_anc
        ):
            return el
        # Even if region shifted slightly on a unique label+role match, allow if no conflicting attrs
        return el if (not old_anc or tuple(el.ancestor_tags[:4]) == old_anc or el.region.lower() == old_region) else None

    narrowed = base_hits
    if old_anc:
        anc_hits = [c for c in narrowed if tuple(c.ancestor_tags[:4]) == old_anc]
        if len(anc_hits) == 1:
            return anc_hits[0]
        if anc_hits:
            narrowed = anc_hits
    if old_region:
        reg_hits = [c for c in narrowed if c.region.lower() == old_region]
        if len(reg_hits) == 1:
            return reg_hits[0]
        if reg_hits:
            narrowed = reg_hits
    for k in ("name", "type", "href_path"):
        if old_attrs.get(k):
            attr_hits = [c for c in narrowed if (c.stable_attrs or {}).get(k) == old_attrs[k]]
            if len(attr_hits) == 1:
                return attr_hits[0]
            if attr_hits:
                narrowed = attr_hits
    slot_hits = [c for c in narrowed if int(c.sibling_slot) == old_slot]
    if len(slot_hits) == 1:
        return slot_hits[0]
    return None


@dataclass
class LivePageModel:
    """Per-tab cached perception snapshot enabling compact semantic deltas."""

    rev: int = 0
    url: str = ""
    last_output: Optional[VspcOutput] = None
    elements_by_fp: Dict[str, VspcElement] = field(default_factory=dict)
    active_modals: Tuple[str, ...] = ()

    def update(self, output: VspcOutput) -> Tuple[Optional[VspcOutput], int]:
        prev = self.last_output
        self.rev += 1
        self.url = output.url or self.url
        self.last_output = output
        self.elements_by_fp = {el.fp: el for el in output.elements}
        self.active_modals = tuple(
            el.label or el.kind for el in output.elements if el.region == "dialog"
        )
        return prev, self.rev


def _same_origin_and_path(u1: str, u2: str) -> bool:
    if not u1 or not u2:
        return False
    p1, p2 = urlparse(u1), urlparse(u2)
    return (p1.scheme, p1.netloc, p1.path.rstrip("/")) == (p2.scheme, p2.netloc, p2.path.rstrip("/"))


def _element_state_sig(el: VspcElement) -> Tuple[Any, ...]:
    return (
        el.label,
        el.value or "",
        bool(el.state.get("disabled")),
        el.state.get("checked"),
        el.state.get("expanded"),
        el.state.get("selected"),
        el.state.get("pressed"),
        el.region,
    )


def compute_semantic_delta(
    prev_output: Optional[VspcOutput],
    curr_output: VspcOutput,
    *,
    max_items: int = 25,
) -> Optional[Dict[str, Any]]:
    """Compute a compact +/-/~ semantic delta on in-page updates.

    Returns None (triggering full prioritized snapshot fallback) when:
      - prev_output is None
      - URL origin+path changed
      - added + removed + changed exceeds 50% of visible baseline elements
    """
    if prev_output is None or not _same_origin_and_path(prev_output.url, curr_output.url):
        return None

    prev_vis = [e for e in prev_output.elements if e.in_viewport] or list(prev_output.elements)
    curr_vis = [e for e in curr_output.elements if e.in_viewport] or list(curr_output.elements)

    def _keyed(els: Sequence[VspcElement]) -> Dict[str, VspcElement]:
        counts: Dict[str, int] = {}
        out: Dict[str, VspcElement] = {}
        for el in els:
            occ = counts.get(el.fp, 0)
            counts[el.fp] = occ + 1
            out[f"{el.fp}#{occ}"] = el
        return out

    p_map = _keyed(prev_vis)
    c_map = _keyed(curr_vis)

    added: List[VspcElement] = [el for k, el in c_map.items() if k not in p_map]
    removed: List[VspcElement] = [el for k, el in p_map.items() if k not in c_map]
    changed: List[Tuple[VspcElement, VspcElement]] = []
    for k, c_el in c_map.items():
        p_el = p_map.get(k)
        if p_el is not None and _element_state_sig(p_el) != _element_state_sig(c_el):
            changed.append((p_el, c_el))

    base_n = max(len(prev_vis), len(curr_vis), 1)
    churn_count = len(added) + len(removed) + len(changed)
    churn_ratio = churn_count / float(base_n)
    if churn_ratio > 0.50:
        return None

    prev_modals = {e.label or e.kind for e in prev_vis if e.region == "dialog"}
    curr_modals = {e.label or e.kind for e in curr_vis if e.region == "dialog"}
    modals_opened = sorted(curr_modals - prev_modals)
    modals_closed = sorted(prev_modals - curr_modals)

    lines: List[str] = [f"Page delta ({curr_output.title or curr_output.url}):"]
    for m in modals_opened[:3]:
        lines.append(f"+ [dialog opened] {m}")
    for m in modals_closed[:3]:
        lines.append(f"- [dialog closed] {m}")

    emitted = 0
    for el in added:
        if emitted >= max_items:
            break
        coord = f" @({el.center[0]},{el.center[1]})" if el.center else ""
        lbl = f' "{el.label}"' if el.label else ""
        lines.append(f"+ [{el.ref}] {el.kind}{lbl}{coord} [{el.region}]")
        emitted += 1
    for p_el, c_el in changed:
        if emitted >= max_items:
            break
        diffs: List[str] = []
        if p_el.label != c_el.label:
            diffs.append(f'label="{c_el.label}"')
        if (p_el.value or "") != (c_el.value or ""):
            diffs.append(f'val="{c_el.value or ""}"')
        if bool(p_el.state.get("disabled")) != bool(c_el.state.get("disabled")):
            diffs.append("disabled" if c_el.state.get("disabled") else "enabled")
        for st_k in ("checked", "expanded", "selected", "pressed"):
            if p_el.state.get(st_k) != c_el.state.get(st_k):
                diffs.append(f"{st_k}={c_el.state.get(st_k)}")
        if p_el.region != c_el.region:
            diffs.append(f"region={c_el.region}")
        coord = f" @({c_el.center[0]},{c_el.center[1]})" if c_el.center else ""
        lbl = f' "{c_el.label}"' if c_el.label else ""
        lines.append(f"~ [{c_el.ref}] {c_el.kind}{lbl}{coord} ({', '.join(diffs)})")
        emitted += 1
    for el in removed:
        if emitted >= max_items:
            break
        lbl = f' "{el.label}"' if el.label else ""
        lines.append(f"- [{el.ref}] {el.kind}{lbl} [{el.region}]")
        emitted += 1

    if emitted == 0 and not modals_opened and not modals_closed:
        lines.append("(no visible interactive element changes)")

    return {
        "url": curr_output.url,
        "title": curr_output.title,
        "added": [el.to_inspect_item() for el in added],
        "removed": [el.to_inspect_item() for el in removed],
        "changed": [c.to_inspect_item() for _, c in changed],
        "modals_opened": modals_opened,
        "modals_closed": modals_closed,
        "churn_ratio": round(churn_ratio, 3),
        "text": "\n".join(lines),
    }


async def _fetch_ax_and_snapshot(
    cdp_call: Any,
    session_id: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Any, Any]:
    """Fetch Accessibility.getFullAXTree + DOMSnapshot.captureSnapshot + pierced DOM.getDocument in parallel."""
    snap_params = {
        "computedStyles": list(_COMPUTED_STYLE_PROPS),
        "includeDOMRects": True,
        "includePaintOrder": True,
        "includeBlendedBackgroundColors": True,
        "includeTextColorOpacities": True,
    }

    async def _get_ax() -> List[Dict[str, Any]]:
        try:
            res = await cdp_call("Accessibility.getFullAXTree", {}, session_id=session_id)
            if isinstance(res, dict):
                nodes = res.get("nodes")
                if nodes is None and isinstance(res.get("result"), dict):
                    nodes = res["result"].get("nodes")
                if isinstance(nodes, list):
                    return [n for n in nodes if isinstance(n, dict)]
        except Exception:
            pass
        return []

    async def _get_snap() -> Any:
        try:
            return await cdp_call("DOMSnapshot.captureSnapshot", snap_params, session_id=session_id)
        except Exception:
            return None

    async def _get_dom() -> Any:
        try:
            return await cdp_call("DOM.getDocument", {"depth": -1, "pierce": True}, session_id=session_id)
        except Exception:
            return None

    ax_nodes, snap_data, dom_data = await asyncio.gather(_get_ax(), _get_snap(), _get_dom())
    return ax_nodes, snap_data, dom_data


async def compile_vspc(
    cdp_call: Any,
    *,
    child_session_ids: Iterable[str] = (),
    frame_to_session: Optional[Dict[str, str]] = None,
    previous_state: Optional[VspcSnapshotState] = None,
    url: str = "",
    title: str = "",
    viewport_width: int = 1280,
    viewport_height: int = 800,
    ref_start: int = 1,
) -> VspcOutput:
    """Run full VSPC Stages 1-4 over a CDP caller `(method, params, session_id=...)`."""
    t0 = time.perf_counter()

    # Stage 1: Parallel main-target + OOPIF child-session CDP capture
    tasks = [_fetch_ax_and_snapshot(cdp_call, session_id=None)]
    child_sids = [str(s) for s in child_session_ids if s]
    for sid in child_sids:
        tasks.append(_fetch_ax_and_snapshot(cdp_call, session_id=sid))
    results = await asyncio.gather(*tasks)

    all_ax: List[Tuple[Dict[str, Any], Optional[str]]] = []
    meta_by_backend: Dict[int, SnapshotNodeMeta] = {}
    dom_info_by_backend: Dict[int, Dict[str, Any]] = {}
    iframe_backend_by_frame: Dict[str, int] = {}
    closed_shadow_extras: List[Dict[str, Any]] = []
    all_occluders: List[OccluderRect] = []
    parent_maps: Dict[int, Dict[int, int]] = {}
    doc_offset_base = 0
    seen_frame_ids: Set[str] = set()

    def _root_frame_of(ax_list: List[Dict[str, Any]], snap_obj: Any) -> Optional[str]:
        if isinstance(snap_obj, dict):
            s_data = snap_obj.get("result") if isinstance(snap_obj.get("result"), dict) and "documents" not in snap_obj else snap_obj
            docs = s_data.get("documents") or []
            strs = s_data.get("strings") or []
            if docs and isinstance(docs[0], dict):
                fid = _snap_str(strs, docs[0].get("frameId"))
                if fid:
                    return fid
        for n in ax_list:
            if str((n.get("role") or {}).get("value") or "") == "RootWebArea":
                props = {p.get("name"): (p.get("value") or {}).get("value") for p in (n.get("properties") or [])}
                if props.get("frameId"):
                    return str(props["frameId"])
        return None

    # First correlate main document + pierced DOM so OOPIF sessions can look up parent <iframe> viewport offsets
    main_ax, main_snap, main_dom = results[0]
    for n in main_ax:
        all_ax.append((n, None))
    if main_dom:
        d_info, f_map, cs_cands = _walk_pierced_dom(main_dom, session_id=None)
        dom_info_by_backend.update(d_info)
        iframe_backend_by_frame.update(f_map)
        closed_shadow_extras.extend(cs_cands)
    if main_snap:
        m_map, occs, p_maps = correlate_dom_snapshot(main_snap, session_id=None)
        for bid, meta in m_map.items():
            meta.doc_index += doc_offset_base
            meta_by_backend[bid] = meta
            if meta.frame_id:
                seen_frame_ids.add(meta.frame_id)
        for occ in occs:
            occ.doc_index += doc_offset_base
            all_occluders.append(occ)
        for d_idx, pm in p_maps.items():
            parent_maps[d_idx + doc_offset_base] = pm
        doc_offset_base += max(p_maps.keys(), default=0) + 1

    sid_to_frame: Dict[str, str] = {}
    if frame_to_session:
        for fid, s in frame_to_session.items():
            if s:
                sid_to_frame[str(s)] = str(fid)

    for idx, (ax_nodes, snap_data, dom_data) in enumerate(results[1:], start=1):
        sid = child_sids[idx - 1]
        for n in ax_nodes:
            all_ax.append((n, sid))
        if dom_data:
            d_info, f_map, cs_cands = _walk_pierced_dom(dom_data, session_id=sid)
            dom_info_by_backend.update(d_info)
            iframe_backend_by_frame.update(f_map)
            closed_shadow_extras.extend(cs_cands)
        child_fid = sid_to_frame.get(sid) or _root_frame_of(ax_nodes, snap_data)
        ext_offset = (0, 0)
        if child_fid and child_fid in iframe_backend_by_frame:
            iframe_bid = iframe_backend_by_frame[child_fid]
            iframe_meta = meta_by_backend.get(iframe_bid)
            if iframe_meta is not None:
                ext_offset = (iframe_meta.bounds[0], iframe_meta.bounds[1])
                if isinstance(snap_data, dict):
                    s_data = snap_data.get("result") if isinstance(snap_data.get("result"), dict) and "documents" not in snap_data else snap_data
                    s_docs = s_data.get("documents") or []
                    if s_docs and isinstance(s_docs[0], dict):
                        sx = round(float(s_docs[0].get("scrollOffsetX") or 0.0))
                        sy = round(float(s_docs[0].get("scrollOffsetY") or 0.0))
                        ext_offset = (ext_offset[0] - sx, ext_offset[1] - sy)
        if snap_data:
            m_map, occs, p_maps = correlate_dom_snapshot(snap_data, session_id=sid, external_offset=ext_offset)
            for bid, meta in m_map.items():
                meta.doc_index += doc_offset_base
                meta_by_backend[bid] = meta
            for occ in occs:
                occ.doc_index += doc_offset_base
                all_occluders.append(occ)
            for d_idx, pm in p_maps.items():
                parent_maps[d_idx + doc_offset_base] = pm
            doc_offset_base += max(p_maps.keys(), default=0) + 1

    # Append closed/open shadow DOM interactive nodes if absent from AXTree
    ax_bids = {
        int(n["backendDOMNodeId"])
        for n, _ in all_ax
        if not n.get("ignored") and isinstance(n.get("backendDOMNodeId"), int)
    }
    for cs in closed_shadow_extras:
        cs_bid = cs["backend_node_id"]
        if cs_bid in ax_bids:
            continue
        ax_bids.add(cs_bid)
        synth_node = {
            "nodeId": f"shadow_{cs_bid}",
            "role": {"value": cs["role"]},
            "name": {"value": cs["label"]},
            "backendDOMNodeId": cs_bid,
            "properties": [],
            "_shadow_synth": cs,
        }
        all_ax.append((synth_node, cs.get("session_id")))

    # Derive live URL / title from RootWebArea if caller didn't pass them
    for n, sid in all_ax:
        if sid is None and str((n.get("role") or {}).get("value") or "") == "RootWebArea":
            props = {p.get("name"): (p.get("value") or {}).get("value") for p in (n.get("properties") or [])}
            if not url and isinstance(props.get("url"), str):
                url = props["url"]
            if not title:
                title = str((n.get("name") or {}).get("value") or "")
            break

    # Build AX parent lookup + landmark region propagation
    by_id: Dict[str, Dict[str, Any]] = {}
    parent_of: Dict[str, str] = {}
    for n, sid in all_ax:
        nid = n.get("nodeId")
        if nid is None:
            continue
        key = f"{sid or 'main'}:{nid}"
        by_id[key] = n
        for cid in n.get("childIds") or []:
            parent_of[f"{sid or 'main'}:{cid}"] = key

    def _landmark_and_ancestry(key: str) -> Tuple[str, str]:
        region = "page"
        ancestry: List[str] = []
        cur = parent_of.get(key)
        steps = 0
        while cur and steps < 16:
            pnode = by_id.get(cur)
            if pnode is None:
                break
            prole = str((pnode.get("role") or {}).get("value") or "").lower()
            if region == "page" and prole in LANDMARK_REGIONS:
                region = LANDMARK_REGIONS[prole]
            if prole not in ("generic", "none", "rootwebarea", "webarea") and len(ancestry) < 4:
                ancestry.append(prole)
            cur = parent_of.get(cur)
            steps += 1
        return region, ">".join(ancestry)

    # Filter actionable AX candidates before occlusion culling
    raw_candidates: List[Tuple[Dict[str, Any], Optional[SnapshotNodeMeta], Optional[str]]] = []
    for n, sid in all_ax:
        if n.get("ignored"):
            continue
        role = str((n.get("role") or {}).get("value") or "").strip()
        if role.lower() not in INTERACTIVE_ROLES_LOWER:
            continue
        bid = n.get("backendDOMNodeId")
        if not isinstance(bid, int):
            continue
        meta = meta_by_backend.get(bid)
        raw_candidates.append((n, meta, sid))

    kept_nodes, culled_count = cull_occluded_elements(
        [(n, m) for n, m, _ in raw_candidates],
        all_occluders,
        parent_maps,
    )
    kept_set = {id(n) for n in kept_nodes}

    # Build elements with structural fingerprints and continuity check
    prev_fps = previous_state.fps if previous_state is not None else {}
    prev_backend = previous_state.backend_to_ref if previous_state is not None else {}
    slot_counts: Dict[Tuple[str, str, str], int] = {}
    elements: List[VspcElement] = []
    sid_by_node_obj = {id(n): sid for n, _, sid in raw_candidates}

    for n, meta, sid in raw_candidates:
        if id(n) not in kept_set:
            continue
        bid = int(n["backendDOMNodeId"])
        role = str((n.get("role") or {}).get("value") or "generic").strip()
        kind = _KIND_MAP.get(role.lower(), role.lower() if role.lower() != "disclosuretriangle" else role)
        name = " ".join(str((n.get("name") or {}).get("value") or "").split())[:120]
        value_raw = (n.get("value") or {}).get("value")
        value = str(value_raw)[:120] if value_raw not in (None, "") else None

        props = {p.get("name"): (p.get("value") or {}).get("value") for p in (n.get("properties") or [])}
        href = props.get("url") if isinstance(props.get("url"), str) else None
        placeholder = str(props.get("placeholder") or "")[:80] or None

        state: Dict[str, Any] = {}
        for pname in ("checked", "disabled", "expanded", "focused", "selected", "pressed", "readonly", "required"):
            pval = props.get(pname)
            if pval in (True, "true", "mixed"):
                state[pname] = True if pval in (True, "true") else str(pval)

        key = f"{sid_by_node_obj.get(id(n)) or 'main'}:{n.get('nodeId')}"
        region, ancestry = _landmark_and_ancestry(key)
        dom_info = dom_info_by_backend.get(bid) or {}
        shadow_synth = n.get("_shadow_synth") or {}
        ancestor_tags = tuple(dom_info.get("ancestor_tags") or shadow_synth.get("ancestor_tags") or ())
        stable_attrs = dict(dom_info.get("stable_attrs") or shadow_synth.get("stable_attrs") or {})
        if href and "href_path" not in stable_attrs:
            try:
                hp = urlparse(href).path
                if hp:
                    stable_attrs["href_path"] = hp[:120]
            except Exception:
                pass
        if placeholder and "placeholder" not in stable_attrs:
            stable_attrs["placeholder"] = placeholder
        shadow_mode = dom_info.get("shadow_mode") or shadow_synth.get("shadow_mode")

        slot_key = (region, role.lower(), name.lower()[:40])
        slot = slot_counts.get(slot_key, 0)
        slot_counts[slot_key] = slot + 1
        eff_slot = int(dom_info["sibling_slot"]) if "sibling_slot" in dom_info and dom_info.get("sibling_slot") is not None else slot
        fp = build_structural_fingerprint(
            role=role,
            name=name,
            region=region,
            ancestry=ancestry,
            sibling_slot=slot,
            ancestor_tags=ancestor_tags,
            stable_attrs=stable_attrs,
        )
        rebound = fp in prev_fps or bid in prev_backend

        bounds = meta.bounds if meta is not None else None
        clip_bounds = meta.clip_bounds if meta is not None else None
        center = (round(bounds[0] + bounds[2] / 2.0), round(bounds[1] + bounds[3] / 2.0)) if bounds else None
        frame_id = (meta.frame_id if meta is not None else None) or dom_info.get("frame_id") or shadow_synth.get("frame_id")
        tag = (meta.tag if (meta and meta.tag) else "") or dom_info.get("tag") or kind

        elements.append(
            VspcElement(
                ref=0,
                backend_node_id=bid,
                role=role,
                kind=kind,
                label=name,
                tag=tag,
                value=value,
                placeholder=placeholder,
                href=href,
                selector="",
                bounds=bounds,
                center=center,
                clip_bounds=clip_bounds,
                region=region,
                fp=fp,
                rebound=rebound,
                state=state,
                frame_id=frame_id,
                session_id=sid,
                paint_order=meta.paint_order if meta else None,
                ancestor_tags=ancestor_tags,
                stable_attrs=stable_attrs,
                sibling_slot=eff_slot,
                shadow_mode=shadow_mode,
            )
        )

    # Stage 3: XY-Cut++ grouping + visual reading order
    ordered = group_and_order_xy_cut(
        elements, viewport_width=viewport_width, viewport_height=viewport_height,
    )

    new_fps: Dict[str, int] = {}
    new_b2r: Dict[int, int] = {}
    region_counts: Dict[str, int] = {}
    rebound_count = 0
    for idx, el in enumerate(ordered):
        rnum = ref_start + idx
        el.ref = rnum
        el.selector = f'[data-comex-ref="{rnum}"]'
        new_fps[el.fp] = rnum
        if el.backend_node_id is not None:
            new_b2r[el.backend_node_id] = rnum
        region_counts[el.region] = region_counts.get(el.region, 0) + 1
        if el.rebound:
            rebound_count += 1

    bounds_by_backend = {bid: m.bounds for bid, m in meta_by_backend.items()}
    compile_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return VspcOutput(
        title=title,
        url=url,
        elements=ordered,
        bounds_by_backend=bounds_by_backend,
        meta_by_backend=meta_by_backend,
        regions=region_counts,
        stats={
            "ax_nodes": len(all_ax),
            "interactive_raw": len(raw_candidates),
            "occluded_culled": culled_count,
            "occluded_count": culled_count,
            "kept": len(ordered),
            "rebound": rebound_count,
            "snapshot_present": bool(meta_by_backend),
            "oopif_sessions": len(child_sids),
            "compile_ms": compile_ms,
        },
        state=VspcSnapshotState(
            url=url or None,
            fps=new_fps,
            backend_to_ref=new_b2r,
            created_at=time.monotonic(),
        ),
    )
