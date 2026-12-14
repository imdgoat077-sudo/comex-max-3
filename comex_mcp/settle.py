"""
Deterministic two-stage action settle, periodic-noise filtering, adaptive late_bind,
and edge-triggered `until` state machine for Comex MCP.

Designed with an injected clock and event feed so every timing edge case can be
pinned deterministically in unit tests before wiring to live CDP sessions.
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Set, Tuple

# ── Tunable timing & filter constants ────────────────────────────────────────

T_FIRST_BY_KIND: Dict[str, float] = {
    "click": 0.500,
    "type": 0.700,
    "paste": 0.500,
    "select": 0.500,
    "press": 0.500,
    "drag": 0.600,
    "navigate": 1.000,
}
DEFAULT_T_FIRST_S = 0.500

#: Actions that never trigger a fast `no_effect` short-circuit.
EXEMPT_KINDS = frozenset({"scroll", "wait"})

STAGE2_QUIET_S = 0.150
STAGE2_CAP_S = 1.500
LONG_REQUEST_IGNORE_S = 3.000

LATE_BIND_QUIET_S = 0.150
LATE_BIND_IDLE_GRACE_S = 0.350
LATE_BIND_CAP_S = 0.600

NOISE_LOOKBACK_S = 3.000
NOISE_MIN_COUNT = 2
NOISE_DECAY_S = 4.000

UNTIL_DEFAULT_TIMEOUT_S = 3.000
UNTIL_MAX_TIMEOUT_S = 10.000
UNTIL_STABLE_CAP_S = 0.500
UNTIL_HEARTBEAT_S = 0.250

IGNORABLE_RESOURCE_TYPES = frozenset({"Beacon", "WebSocket", "EventSource", "Media", "Ping"})


# ── Event & Outcome dataclasses ──────────────────────────────────────────────

@dataclass(frozen=True)
class EffectEvent:
    seq: int
    t: float
    frame_id: str
    kind: str  # mutation|input|change|scroll|focusin|prop|nav|nav_same_doc|net_start|net_done|dialog|busy
    dirty: Tuple[str, ...] = ()
    overflow: int = 0
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SettleOutcome:
    status: str  # ok | no_effect | navigated
    reason: str  # quiet | cap | no_effect | dialog | exempt | canvas
    waited_ms: float
    unsettled: bool = False
    new_doc: bool = False
    dialog: Optional[Dict[str, Any]] = None
    first_effect_kind: Optional[str] = None


@dataclass
class UntilOutcome:
    matched: Optional[str]
    waited_ms: float
    timed_out: bool = False
    navigated: bool = False
    heuristic: bool = False
    delta: Optional[Dict[str, Any]] = None
    view: Optional[Any] = None
    dialog: Optional[Dict[str, Any]] = None


# ── Periodic noise learning with input-touch immunity & quiet decay ──────────

class PeriodicNoiseFilter:
    """
    Identifies periodic mutators (e.g. clocks/tickers/carousels) using:
      - same node mutated >= 2 times within ~3 s lookback before t0,
      - never marks nodes touched by `act` or an input/change event,
      - decays the noise label if the node goes quiet for >= NOISE_DECAY_S.
    """

    def __init__(
        self,
        *,
        lookback_s: float = NOISE_LOOKBACK_S,
        min_count: int = NOISE_MIN_COUNT,
        decay_s: float = NOISE_DECAY_S,
        immunity_s: float = 10.0,
    ) -> None:
        self.lookback_s = lookback_s
        self.min_count = min_count
        self.decay_s = decay_s
        self.immunity_s = immunity_s
        self._history: Dict[str, deque[float]] = {}
        self._last_seen: Dict[str, float] = {}
        self._noisy_since: Dict[str, float] = {}
        self._immune_until: Dict[str, float] = {}

    def reset(self) -> None:
        """Clear learned periodic-noise state on top-level document navigation."""
        self._history.clear()
        self._last_seen.clear()
        self._noisy_since.clear()
        self._immune_until.clear()

    def record_input_touch(self, node_keys: Iterable[str], now: float) -> None:
        until = now + self.immunity_s
        for key in node_keys:
            if not key:
                continue
            self._immune_until[key] = max(self._immune_until.get(key, -1.0), until)
            self._history.pop(key, None)
            self._noisy_since.pop(key, None)

    def _decay(self, now: float) -> None:
        stale = [k for k, t_last in self._last_seen.items() if (now - t_last) >= self.decay_s]
        for key in stale:
            self._noisy_since.pop(key, None)
            self._history.pop(key, None)
            self._last_seen.pop(key, None)

    def observe_mutation(self, node_key: str, t: float, *, touched: Optional[Set[str]] = None) -> None:
        if not node_key:
            return
        self._decay(t)
        if touched and node_key in touched:
            return
        if t < self._immune_until.get(node_key, -1.0):
            return
        q = self._history.setdefault(node_key, deque())
        cutoff = t - self.lookback_s
        while q and q[0] < cutoff:
            q.popleft()
        q.append(t)
        self._last_seen[node_key] = t
        if len(q) >= self.min_count:
            self._noisy_since[node_key] = t

    def is_noisy(self, node_key: str, now: float, *, touched: Optional[Set[str]] = None) -> bool:
        self._decay(now)
        if touched and node_key in touched:
            return False
        if now < self._immune_until.get(node_key, -1.0):
            return False
        return node_key in self._noisy_since

    def learn_before(
        self,
        events: Sequence[EffectEvent],
        t0: float,
        *,
        touched: Optional[Set[str]] = None,
    ) -> None:
        """Reset and learn periodic mutators strictly from pre-action events `[t0 - lookback, t0)`."""
        self._history.clear()
        self._last_seen.clear()
        self._noisy_since.clear()
        self._immune_until.clear()
        if touched:
            self.record_input_touch(touched, t0)
        for ev in events:
            if ev.t >= t0:
                continue
            if ev.kind in ("input", "change"):
                self.record_input_touch(ev.dirty, ev.t)
            elif ev.kind == "mutation" and not ev.meta.get("style_only"):
                for key in ev.dirty:
                    self.observe_mutation(key, ev.t, touched=touched)

    @property
    def noisy_keys(self) -> Set[str]:
        return set(self._noisy_since.keys())


def is_meaningful_event(
    ev: EffectEvent,
    noise_filter: PeriodicNoiseFilter,
    *,
    touched: Optional[Set[str]] = None,
) -> bool:
    """Return True if `ev` counts as a real browser effect in Stage 1 / Stage 2."""
    kind = ev.kind
    if kind in ("input", "change"):
        if ev.dirty:
            noise_filter.record_input_touch(ev.dirty, ev.t)
        return True
    if kind in ("scroll", "prop", "nav", "nav_same_doc", "dialog"):
        return True
    if kind == "net_start":
        rtype = str(ev.meta.get("resource_type") or "Other")
        return rtype not in IGNORABLE_RESOURCE_TYPES
    if kind == "mutation":
        if ev.meta.get("style_only"):
            return False
        if ev.overflow > 0:
            return True
        if not ev.dirty:
            return True
        return any(not noise_filter.is_noisy(k, ev.t, touched=touched) for k in ev.dirty)
    if kind == "busy":
        return bool(ev.meta.get("active"))
    return False


# ── EffectFeed Protocol & deterministic FakeEffectFeed ───────────────────────

class EffectFeed(Protocol):
    def now(self) -> float: ...
    def current_seq(self) -> int: ...
    def events_since(self, seq0: int) -> List[EffectEvent]: ...
    def events_before(self, t0: float, lookback_s: float) -> List[EffectEvent]: ...
    def has_dialog_since(self, seq0: int) -> Optional[Dict[str, Any]]: ...
    def has_nav_since(self, seq0: int) -> Optional[EffectEvent]: ...
    def has_new_doc_since(self, seq0: int) -> bool: ...
    def net_idle(self, t0: float, now: float) -> bool: ...
    def busy_present(self, seq0: int) -> bool: ...
    async def wait_event(self, timeout_s: float) -> bool: ...


class FakeEffectFeed:
    """
    Deterministic, zero-sleep fake clock + scripted event feed for unit tests.

    Events can be scheduled ahead of time via `schedule(at_t, ...)` and fire
    automatically as `wait_event(timeout_s)` advances the simulated clock.
    """

    def __init__(self, start_t: float = 0.0) -> None:
        self._t = float(start_t)
        self._seq = 0
        self._events: List[EffectEvent] = []
        self._scheduled: List[Tuple[float, Callable[[], None]]] = []
        self._inflight: Dict[str, Tuple[float, str]] = {}
        self._busy_nodes: Set[str] = set()
        self._busy_flag = False

    def now(self) -> float:
        return self._t

    def current_seq(self) -> int:
        return self._seq

    def push(
        self,
        kind: str,
        *,
        t: Optional[float] = None,
        frame_id: str = "main",
        dirty: Iterable[str] = (),
        overflow: int = 0,
        meta: Optional[Dict[str, Any]] = None,
    ) -> EffectEvent:
        ts = self._t if t is None else float(t)
        self._seq += 1
        m = dict(meta or {})
        ev = EffectEvent(
            seq=self._seq,
            t=ts,
            frame_id=frame_id,
            kind=kind,
            dirty=tuple(dirty),
            overflow=overflow,
            meta=m,
        )
        self._events.append(ev)
        if kind == "net_start":
            rid = str(m.get("request_id") or f"req-{self._seq}")
            rtype = str(m.get("resource_type") or "XHR")
            if rtype not in IGNORABLE_RESOURCE_TYPES:
                self._inflight[rid] = (ts, rtype)
        elif kind == "net_done":
            rid = str(m.get("request_id") or "")
            self._inflight.pop(rid, None)
        elif kind == "busy":
            nid = str(m.get("node") or "")
            active = bool(m.get("active", True))
            if nid:
                if active:
                    self._busy_nodes.add(nid)
                else:
                    self._busy_nodes.discard(nid)
            else:
                self._busy_flag = active
        return ev

    def schedule(self, at_t: float, fn: Callable[[], None]) -> None:
        self._scheduled.append((float(at_t), fn))
        self._scheduled.sort(key=lambda item: item[0])

    def schedule_event(
        self,
        at_t: float,
        kind: str,
        *,
        frame_id: str = "main",
        dirty: Iterable[str] = (),
        overflow: int = 0,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.schedule(
            at_t,
            lambda: self.push(kind, t=at_t, frame_id=frame_id, dirty=dirty, overflow=overflow, meta=meta),
        )

    def advance_to(self, target_t: float) -> bool:
        fired = False
        target_t = float(target_t)
        while self._scheduled and self._scheduled[0][0] <= target_t + 1e-9:
            fire_t, fn = self._scheduled.pop(0)
            self._t = max(self._t, fire_t)
            before_seq = self._seq
            fn()
            if self._seq > before_seq:
                fired = True
                # Stop at the first event so loops observe events one timestamp at a time.
                return True
        self._t = max(self._t, target_t)
        return fired

    async def wait_event(self, timeout_s: float) -> bool:
        await asyncio.sleep(0)
        return self.advance_to(self._t + max(0.0, float(timeout_s)))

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
        for req_t, _ in self._inflight.values():
            if req_t >= t0 - 1e-9 and (now - req_t) < LONG_REQUEST_IGNORE_S:
                return False
        return True

    def busy_present(self, seq0: int) -> bool:
        return self._busy_flag or bool(self._busy_nodes)


# ── Two-Stage Settle State Machine ───────────────────────────────────────────

def _last_meaningful_time(
    events: Sequence[EffectEvent],
    noise_filter: PeriodicNoiseFilter,
    touched: Set[str],
) -> Optional[float]:
    last: Optional[float] = None
    for ev in events:
        if ev.kind in ("net_done", "busy"):
            last = ev.t if last is None else max(last, ev.t)
        elif is_meaningful_event(ev, noise_filter, touched=touched):
            last = ev.t if last is None else max(last, ev.t)
    return last


async def run_two_stage_settle(
    feed: EffectFeed,
    *,
    seq0: int,
    t0: float,
    action_kinds: Sequence[str],
    touched: Optional[Set[str]] = None,
    noise_filter: Optional[PeriodicNoiseFilter] = None,
    canvas_target: bool = False,
    hidden: bool = False,
    value_readback_fn: Optional[Callable[[], Awaitable[bool]]] = None,
    canvas_changed_fn: Optional[Callable[[], Awaitable[bool]]] = None,
    sync_layout_fn: Optional[Callable[[], Awaitable[None]]] = None,
    wait_raf_fn: Optional[Callable[[], Awaitable[None]]] = None,
    quiet_s: float = STAGE2_QUIET_S,
    cap_s: float = STAGE2_CAP_S,
    t_first_override: Optional[float] = None,
) -> SettleOutcome:
    """Execute Stage 1 (wait for any effect up to T_first) + Stage 2 (settle to quiet/cap)."""
    touched_set: Set[str] = set(touched or ())
    nf = noise_filter or PeriodicNoiseFilter()
    nf.learn_before(feed.events_before(t0, nf.lookback_s), t0, touched=touched_set)

    kinds = [str(k).lower() for k in action_kinds] or ["click"]
    exempt = all(k in EXEMPT_KINDS for k in kinds) and not canvas_target
    t_first = (
        float(t_first_override)
        if t_first_override is not None
        else max((T_FIRST_BY_KIND.get(k, DEFAULT_T_FIRST_S) for k in kinds), default=DEFAULT_T_FIRST_S)
    )

    first_kind: Optional[str] = None

    # ── Stage 1: detect any effect within T_first ──
    if canvas_target:
        deadline = t0 + t_first
        while True:
            dialog = feed.has_dialog_since(seq0)
            if dialog is not None:
                return SettleOutcome(
                    status="ok",
                    reason="dialog",
                    waited_ms=round((feed.now() - t0) * 1000.0, 1),
                    dialog=dialog,
                    first_effect_kind="dialog",
                )
            if canvas_changed_fn is not None and await canvas_changed_fn():
                first_kind = "canvas"
                break
            rem = deadline - feed.now()
            if rem <= 1e-9:
                first_kind = "canvas_exempt"
                break
            await feed.wait_event(min(0.150, rem))
    elif exempt:
        first_kind = "exempt"
    else:
        deadline = t0 + t_first
        while True:
            dialog = feed.has_dialog_since(seq0)
            if dialog is not None:
                return SettleOutcome(
                    status="ok",
                    reason="dialog",
                    waited_ms=round((feed.now() - t0) * 1000.0, 1),
                    dialog=dialog,
                    first_effect_kind="dialog",
                )
            nav = feed.has_nav_since(seq0)
            if nav is not None:
                first_kind = nav.kind
                break
            evs = feed.events_since(seq0)
            meaningful = [e for e in evs if is_meaningful_event(e, nf, touched=touched_set)]
            if meaningful:
                first_kind = meaningful[0].kind
                break
            if kinds[-1] in ("type", "paste") and value_readback_fn is not None:
                if await value_readback_fn():
                    first_kind = "value_readback"
                    break
            rem = deadline - feed.now()
            if rem <= 1e-9:
                return SettleOutcome(
                    status="no_effect",
                    reason="no_effect",
                    waited_ms=round((feed.now() - t0) * 1000.0, 1),
                    unsettled=False,
                    new_doc=False,
                )
            await feed.wait_event(min(0.050, rem))

    # ── Stage 2: settle to quiet window Q or hard cap ──
    s2_start = feed.now()
    last_eff_t = _last_meaningful_time(feed.events_since(seq0), nf, touched_set) or s2_start
    reason = "quiet"
    unsettled = False
    dialog_found: Optional[Dict[str, Any]] = None

    while True:
        dialog_found = feed.has_dialog_since(seq0)
        if dialog_found is not None:
            reason = "dialog"
            break
        now = feed.now()
        cand_last = _last_meaningful_time(feed.events_since(seq0), nf, touched_set)
        if cand_last is not None and cand_last > last_eff_t:
            last_eff_t = cand_last
        quiet = (now - last_eff_t >= quiet_s) and feed.net_idle(t0, now)
        busy = feed.busy_present(seq0)
        if quiet and not busy:
            reason = "exempt" if exempt and first_kind == "exempt" and cand_last is None else "quiet"
            break
        rem_cap = (s2_start + cap_s) - now
        if rem_cap <= 1e-9:
            reason = "cap"
            unsettled = True
            break
        await feed.wait_event(min(0.050, rem_cap))

    if reason != "dialog":
        if hidden:
            if sync_layout_fn is not None:
                await sync_layout_fn()
        else:
            if wait_raf_fn is not None:
                await wait_raf_fn()

    new_doc = feed.has_new_doc_since(seq0)
    status = "navigated" if new_doc else "ok"
    return SettleOutcome(
        status=status,
        reason=reason,
        waited_ms=round((feed.now() - t0) * 1000.0, 1),
        unsettled=unsettled,
        new_doc=new_doc,
        dialog=dialog_found,
        first_effect_kind=first_kind,
    )


# ── Adaptive late_bind for batched actions/fields ────────────────────────────

async def adaptive_late_bind(
    resolve_fn: Callable[[], Awaitable[Any]],
    feed: EffectFeed,
    *,
    seq0: int,
    noise_filter: Optional[PeriodicNoiseFilter] = None,
    touched: Optional[Set[str]] = None,
    quiet_s: float = LATE_BIND_QUIET_S,
    idle_grace_s: float = LATE_BIND_IDLE_GRACE_S,
    cap_s: float = LATE_BIND_CAP_S,
) -> Tuple[Any, float]:
    """
    Wait until `resolve_fn()` returns a non-None target, or stop adaptively when:
      - a post-input DOM mutation occurred and then stayed quiet for `quiet_s`, OR
      - nothing mutated at all for `idle_grace_s`, OR
      - `cap_s` (~600ms) elapsed.
    Allows async UI timers (e.g. 250ms batch_form creation) to land while cutting dead waits fast.
    """
    nf = noise_filter or PeriodicNoiseFilter()
    touched_set = set(touched or ())
    start_t = feed.now()
    seq_enter = feed.current_seq()

    found = await resolve_fn()
    if found is not None:
        return found, 0.0

    saw_dom_change = False
    while True:
        now = feed.now()
        elapsed = now - start_t
        if elapsed >= cap_s:
            break

        post_evs = feed.events_since(seq_enter)
        dom_evs = [
            e for e in post_evs
            if e.kind == "mutation" and is_meaningful_event(e, nf, touched=touched_set)
        ]
        if dom_evs:
            saw_dom_change = True
            last_dom_t = dom_evs[-1].t
            if (now - last_dom_t) >= quiet_s and feed.net_idle(start_t, now):
                break
        elif elapsed >= idle_grace_s and feed.net_idle(start_t, now):
            break

        rem = cap_s - elapsed
        await feed.wait_event(min(0.050, rem))
        found = await resolve_fn()
        if found is not None:
            return found, round((feed.now() - start_t) * 1000.0, 1)

    found = await resolve_fn()
    return found, round((feed.now() - start_t) * 1000.0, 1)


# ── Edge-triggered `until` matcher ───────────────────────────────────────────

def _compile_text_matcher(spec: str) -> Callable[[str], bool]:
    raw = str(spec or "")
    if len(raw) >= 2 and raw.startswith("/"):
        last_slash = raw.rfind("/")
        if last_slash > 0:
            pattern = raw[1:last_slash]
            flag_str = raw[last_slash + 1:]
            flags = 0
            if "i" in flag_str:
                flags |= re.IGNORECASE
            if "m" in flag_str:
                flags |= re.MULTILINE
            if "s" in flag_str:
                flags |= re.DOTALL
            rx = re.compile(pattern, flags)
            return lambda haystack: bool(rx.search(haystack or ""))
    needle = raw.lower()
    return lambda haystack: needle in (haystack or "").lower()


def _node_matches(nodes: Sequence[Dict[str, Any]], spec: Dict[str, Any]) -> bool:
    want_role = (spec.get("role") or "").strip().lower() or None
    want_name = (spec.get("name") or "").strip().lower() or None
    want_present = bool(spec.get("present", True))
    found = False
    for n in nodes:
        r = str(n.get("role") or "").strip().lower()
        nm = str(n.get("name") or "").strip().lower()
        if want_role is not None and r != want_role:
            continue
        if want_name is not None and nm != want_name:
            continue
        found = True
        break
    return found if want_present else (not found)


def _scope_items_map(snapshot: Dict[str, Any], scope_key: Optional[str]) -> Dict[str, Dict[str, Any]]:
    regions = snapshot.get("regions") or {}
    if scope_key and scope_key in regions:
        reg = regions[scope_key]
        if isinstance(reg, dict):
            return {str(k): dict(v) for k, v in reg.items() if isinstance(v, dict)}
        if isinstance(reg, list):
            return {str(item.get("id") or i): dict(item) for i, item in enumerate(reg) if isinstance(item, dict)}
    return {}


def _diff_region_state(
    before_snap: Dict[str, Any],
    now_snap: Dict[str, Any],
    scope_key: Optional[str],
    *,
    exclude_ids: Set[str],
) -> Optional[Dict[str, Any]]:
    """
    Compare pre-dispatch scoped region state vs current state, ignoring nodes in `exclude_ids`
    (or items marked as descendants of excluded nodes via `ancestors`).
    Returns a compact diff dict if non-empty, else None.
    """
    regions_now = now_snap.get("regions") or {}
    regions_before = before_snap.get("regions") or {}
    if scope_key and scope_key not in regions_now:
        # Region missing now -> signal None or caller checks region disappearance on navigation.
        return None

    b_map = _scope_items_map(before_snap, scope_key)
    n_map = _scope_items_map(now_snap, scope_key)

    def _is_excluded(nid: str, item: Dict[str, Any]) -> bool:
        if nid in exclude_ids:
            return True
        anc = item.get("ancestors") or ()
        return any(a in exclude_ids for a in anc)

    added: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    changed: List[Dict[str, Any]] = []

    for nid, n_item in n_map.items():
        if _is_excluded(nid, n_item):
            continue
        if nid not in b_map:
            added.append({"id": nid, **n_item})
        else:
            b_item = b_map[nid]
            b_cmp = {k: v for k, v in b_item.items() if k != "ancestors"}
            n_cmp = {k: v for k, v in n_item.items() if k != "ancestors"}
            if b_cmp != n_cmp:
                changed.append({"id": nid, "was": b_cmp, "now": n_cmp})

    for nid, b_item in b_map.items():
        if _is_excluded(nid, b_item):
            continue
        if nid not in n_map:
            removed.append({"id": nid, **b_item})

    # Fallback scalar text comparison if region was stored as plain text/hash instead of node map
    if not b_map and not n_map and scope_key and scope_key in regions_before and scope_key in regions_now:
        if regions_before[scope_key] != regions_now[scope_key]:
            changed.append({"id": scope_key, "was": regions_before[scope_key], "now": regions_now[scope_key]})

    if added or removed or changed:
        return {"added": added, "removed": removed, "changed": changed}
    return None


def _region_missing(now_snap: Dict[str, Any], scope_key: Optional[str]) -> bool:
    if not scope_key:
        return False
    return scope_key not in (now_snap.get("regions") or {})


def _predicate_matches(
    pred: Dict[str, Any],
    before_snap: Dict[str, Any],
    now_snap: Dict[str, Any],
    *,
    exclude_ids: Set[str],
) -> Tuple[bool, bool, Optional[Dict[str, Any]]]:
    """
    Evaluate one predicate against PRE-dispatch `before_snap` and `now_snap`.
    Returns `(matched, heuristic, change_diff)`.
    """
    level = bool(pred.get("level", False))
    change_spec = pred.get("change")
    if change_spec is not None:
        # Both `{change: "@board"}` and `{region: "@board", change: "any"}` are supported.
        scope_key = change_spec if (isinstance(change_spec, str) and (change_spec.startswith("@") or change_spec.startswith("#") or change_spec.startswith("."))) else pred.get("region")
        if scope_key is None and isinstance(change_spec, str) and change_spec not in ("any", "text", "node", "value", "state"):
            scope_key = change_spec
        diff = _diff_region_state(before_snap, now_snap, scope_key, exclude_ids=exclude_ids)
        return (diff is not None, True, diff)

    if "text" in pred and pred["text"] is not None:
        matcher = _compile_text_matcher(str(pred["text"]))
        scope = pred.get("scope") or pred.get("region")
        if scope and scope != "page":
            now_txt = str((now_snap.get("region_text") or {}).get(scope, ""))
            pre_txt = str((before_snap.get("region_text") or {}).get(scope, ""))
        else:
            now_txt = str(now_snap.get("page_text") or "")
            pre_txt = str(before_snap.get("page_text") or "")
        now_ok = matcher(now_txt)
        pre_ok = matcher(pre_txt)
        return (now_ok and (level or not pre_ok), False, None)

    if "node" in pred and isinstance(pred["node"], dict):
        spec = pred["node"]
        now_ok = _node_matches(now_snap.get("nodes") or (), spec)
        pre_ok = _node_matches(before_snap.get("nodes") or (), spec)
        return (now_ok and (level or not pre_ok), False, None)

    if "url" in pred and pred["url"] is not None:
        matcher = _compile_text_matcher(str(pred["url"]))
        now_ok = matcher(str(now_snap.get("url") or ""))
        pre_ok = matcher(str(before_snap.get("url") or ""))
        return (now_ok and (level or not pre_ok), False, None)

    return (False, False, None)


async def wait_until(
    until_spec: Dict[str, Any],
    *,
    feed: EffectFeed,
    seq0: int,
    base_pre: Dict[str, Any],
    capture_now_fn: Callable[[], Awaitable[Dict[str, Any]]],
    acted_ids: Optional[Set[str]] = None,
    noise_filter: Optional[PeriodicNoiseFilter] = None,
    post_nav_settle_fn: Optional[Callable[[], Awaitable[None]]] = None,
    new_doc_already: bool = False,
) -> UntilOutcome:
    """
    Wait for any edge-triggered predicate in `until_spec["any_of"]` against `base_pre`.

    Rules pinned by the design:
      - `change` compares against `base_pre` minus `acted_ids`, so fast bot replies landing
        during Stage 2 match at once with `waited_ms ~ 0` and `heuristic=True`.
      - State predicates (`text`, `node`, `url`) are edge-triggered (false in `base_pre`,
        true now) unless `level=True`.
      - If navigation occurred, post-nav Stage 2 settles BEFORE evaluating predicates, and
        a `change` predicate whose region disappeared resolves as `navigated=True`.
    """
    any_of = list(until_spec.get("any_of") or [])
    timeout_ms = float(until_spec.get("timeout_ms") or (UNTIL_DEFAULT_TIMEOUT_S * 1000.0))
    timeout_s = min(max(0.050, timeout_ms / 1000.0), UNTIL_MAX_TIMEOUT_S)
    exclude_mode = until_spec.get("exclude", "acted")
    exclude_ids = set(acted_ids or ()) if exclude_mode == "acted" else set()
    stable = bool(until_spec.get("stable", True))

    t_start = feed.now()
    deadline = t_start + timeout_s
    nf = noise_filter or PeriodicNoiseFilter()
    post_nav_settled = False

    async def _settle_quiet(max_s: float = UNTIL_STABLE_CAP_S) -> None:
        st_start = feed.now()
        last_t = st_start
        while True:
            if feed.has_dialog_since(seq0) is not None:
                return
            now = feed.now()
            cand = _last_meaningful_time(feed.events_since(seq0), nf, set())
            if cand is not None and cand > last_t:
                last_t = cand
            if (now - last_t >= STAGE2_QUIET_S and feed.net_idle(t_start, now)) or (now - st_start >= max_s):
                return
            await feed.wait_event(min(0.050, (st_start + max_s) - now))

    while True:
        dialog = feed.has_dialog_since(seq0)
        if dialog is not None:
            now_snap = await capture_now_fn()
            return UntilOutcome(
                matched=None,
                waited_ms=round((feed.now() - t_start) * 1000.0, 1),
                timed_out=False,
                dialog=dialog,
                view=now_snap.get("view"),
            )

        nav_happened = new_doc_already or feed.has_new_doc_since(seq0)
        if nav_happened and not post_nav_settled:
            post_nav_settled = True
            if post_nav_settle_fn is not None:
                await post_nav_settle_fn()

        now_snap = await capture_now_fn()

        # Always evaluate `matches()` BEFORE short-circuiting on `new_doc`.
        for idx, pred in enumerate(any_of):
            label = str(pred.get("label") or f"p{idx}")
            matched, heuristic, diff = _predicate_matches(
                pred, base_pre, now_snap, exclude_ids=exclude_ids
            )
            if matched:
                if stable and (feed.now() > t_start or not nav_happened):
                    await _settle_quiet()
                    now_snap = await capture_now_fn()
                return UntilOutcome(
                    matched=label,
                    waited_ms=round((feed.now() - t_start) * 1000.0, 1),
                    timed_out=False,
                    navigated=nav_happened,
                    heuristic=heuristic,
                    delta=diff,
                    view=now_snap.get("view"),
                )

        if nav_happened:
            has_url_pred = any(p.get("url") is not None for p in any_of)
            missing_change_region = any(
                p.get("change") is not None and _region_missing(
                    now_snap,
                    p["change"] if isinstance(p["change"], str) and (p["change"].startswith("@") or p["change"].startswith("#") or p["change"].startswith(".")) else p.get("region"),
                )
                for p in any_of
            )
            if missing_change_region or not has_url_pred:
                return UntilOutcome(
                    matched=None,
                    waited_ms=round((feed.now() - t_start) * 1000.0, 1),
                    timed_out=False,
                    navigated=True,
                    view=now_snap.get("view"),
                )

        rem = deadline - feed.now()
        if rem <= 1e-9:
            return UntilOutcome(
                matched=None,
                waited_ms=round((feed.now() - t_start) * 1000.0, 1),
                timed_out=True,
                navigated=nav_happened,
                view=now_snap.get("view"),
            )
        await feed.wait_event(min(UNTIL_HEARTBEAT_S, rem))
