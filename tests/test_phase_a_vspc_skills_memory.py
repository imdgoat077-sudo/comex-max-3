"""Phase A tests: VSPC visibility/semantic prioritization, strict skill retrieval, and memory deduplication."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from graph.recall import recall
from graph.store import SKILL_DEMOTE_FAILURES
from nervous.cdp_session import TabSessionContext
from vspc.compiler import VspcElement, VspcOutput, VspcSnapshotState, compile_vspc, group_and_order_xy_cut


def _ax_node(nid, role, name, backend_id=None, children=None, props=None):
    return {
        "nodeId": str(nid),
        "role": {"value": role},
        "name": {"value": name},
        "childIds": [str(c) for c in (children or [])],
        **({"backendDOMNodeId": backend_id} if backend_id is not None else {}),
        "properties": props or [],
    }


def test_vspc_excludes_negative_y_offscreen_and_keeps_full_inspect_path():
    # Simulate YouTube: 4 in-viewport player controls + 15 off-screen Ask-panel items at y=-8731 + 1 huge wrapper spanning across top
    elements = [
        VspcElement(ref=0, backend_node_id=i, role="button", kind="button", label=f"OffscreenAsk{i}",
                    bounds=(700, -8731, 80, 32), region="aside")
        for i in range(1, 16)
    ]
    elements.append(
        VspcElement(ref=0, backend_node_id=99, role="button", kind="button", label="GiantWrapperBleed",
                    bounds=(700, -17490, 120, 17500), region="aside")
    )
    for j in range(1, 5):
        elements.append(
            VspcElement(ref=0, backend_node_id=100 + j, role="button", kind="button", label=f"PlayerBtn{j}",
                        bounds=(100 * j, 400, 80, 36), region="main")
        )

    ordered = group_and_order_xy_cut(elements, viewport_width=1280, viewport_height=800)
    for idx, el in enumerate(ordered, 1):
        el.ref = idx
    out = VspcOutput(
        title="YouTube", url="https://www.youtube.com/watch?v=1",
        elements=ordered, bounds_by_backend={}, meta_by_backend={},
        regions={}, stats={}, state=VspcSnapshotState(),
    )

    # Full inspection path preserves all elements up to limit
    full = out.to_inspect_dict(max_elements=50)
    assert full["total_found"] == 20
    assert full["returned"] == 20

    # Prompt view drops off-screen negative-y nodes and hairline GiantWrapperBleed
    prompt_view = out.to_inspect_dict(max_elements=20, prompt_prioritized=True, include_offscreen=False)
    labels = [e["label"] for e in prompt_view["elements"]]
    assert labels == ["PlayerBtn1", "PlayerBtn2", "PlayerBtn3", "PlayerBtn4"]
    assert all(e["center"][1] >= 0 for e in prompt_view["elements"])


def test_vspc_partial_visibility_clamped_centers_and_hairline_rejection():
    elements = [
        # Partially visible at top edge (40px inside [0, 40])
        VspcElement(ref=1, backend_node_id=1, role="button", kind="button", label="TopPartial",
                    bounds=(100, -60, 120, 100), region="main"),
        # Partially visible at bottom edge (40px inside [760, 800])
        VspcElement(ref=2, backend_node_id=2, role="button", kind="button", label="BottomPartial",
                    bounds=(100, 760, 120, 120), region="main"),
        # Partially visible at right edge (40px inside [1240, 1280])
        VspcElement(ref=3, backend_node_id=3, role="button", kind="button", label="RightPartial",
                    bounds=(1240, 300, 100, 40), region="main"),
        # 2px hairline bleed at top edge -> rejected
        VspcElement(ref=4, backend_node_id=4, role="button", kind="button", label="HairlineBleed",
                    bounds=(300, -98, 120, 100), region="main"),
    ]
    ordered = group_and_order_xy_cut(elements, viewport_width=1280, viewport_height=800)
    by_lbl = {e.label: e for e in ordered}
    assert by_lbl["TopPartial"].in_viewport is True
    assert by_lbl["TopPartial"].center == (160, 20)
    assert by_lbl["BottomPartial"].in_viewport is True
    assert by_lbl["BottomPartial"].center == (160, 780)
    assert by_lbl["RightPartial"].in_viewport is True
    assert by_lbl["RightPartial"].center == (1260, 320)
    assert by_lbl["HairlineBleed"].in_viewport is False


async def test_vspc_nested_scroll_container_clipping_and_partial_visibility():
    ax = [
        _ax_node(1, "RootWebArea", "NestedScroll", backend_id=1, children=[2]),
        _ax_node(2, "main", "", children=[10, 11, 12]),
        _ax_node(10, "button", "VisibleInScroll", backend_id=101),
        _ax_node(11, "button", "PartialAtScrollBottom", backend_id=102),
        _ax_node(12, "button", "ScrolledBelowContainer", backend_id=103),
    ]
    # node indices in DOMSnapshot: 0=scrollBox(overflow-y:auto, y=150..450), 1=btn101, 2=btn102, 3=btn103
    snap = {
        "strings": ["f0", "DIV", "BUTTON", "visible", "auto", "rgba(0,0,0,0)"],
        "documents": [{
            "frameId": 0,
            "nodes": {
                "backendNodeId": [50, 101, 102, 103],
                "parentIndex": [-1, 0, 0, 0],
                "nodeName": [1, 2, 2, 2],
            },
            "layout": {
                "nodeIndex": [0, 1, 2, 3],
                "bounds": [
                    [200, 150, 400, 300],   # nested scroll container [y: 150..450]
                    [220, 200, 180, 36],    # fully inside container
                    [220, 430, 180, 40],    # partially visible inside container [430..450]
                    [220, 520, 180, 36],    # inside 1280x800 page, but clipped below container!
                ],
                "paintOrders": [1, 2, 3, 4],
                "blendedBackgroundColors": [5, 5, 5, 5],
                "textColorOpacities": [1.0, 1.0, 1.0, 1.0],
                "styles": [
                    [3, 4],  # overflow-x: visible, overflow-y: auto
                    [3, 3],
                    [3, 3],
                    [3, 3],
                ],
            },
        }],
    }

    async def cdp_call(method, params=None, *, session_id=None):
        if method == "Accessibility.getFullAXTree":
            return {"nodes": ax}
        if method == "DOMSnapshot.captureSnapshot":
            return snap
        return {}

    out = await compile_vspc(cdp_call, url="https://scroll.test/", viewport_width=1280, viewport_height=800)
    by_lbl = {e.label: e for e in out.elements}
    assert by_lbl["VisibleInScroll"].in_viewport is True
    assert by_lbl["VisibleInScroll"].center == (310, 218)
    assert by_lbl["PartialAtScrollBottom"].in_viewport is True
    assert by_lbl["PartialAtScrollBottom"].center == (310, 440)
    assert by_lbl["ScrolledBelowContainer"].in_viewport is False

    prompt = out.to_inspect_dict(max_elements=20, prompt_prioritized=True, include_offscreen=False)
    assert [e["label"] for e in prompt["elements"]] == ["VisibleInScroll", "PartialAtScrollBottom"]


def test_vspc_prioritizes_main_and_search_ahead_of_github_chrome():
    # Simulate GitHub Online-Mind2Web: 18 header/nav/footer chrome links + 15 main/search/form controls
    elements = []
    for i in range(12):
        elements.append(VspcElement(
            ref=0, backend_node_id=100 + i, role="link", kind="link", label=f"HeaderNav{i}",
            bounds=(20 + i * 70, 20, 60, 24), region="nav",
        ))
    elements.append(VspcElement(
        ref=0, backend_node_id=200, role="searchbox", kind="searchbox", label="Search GitHub",
        bounds=(400, 20, 220, 32), region="search",
    ))
    for i in range(14):
        elements.append(VspcElement(
            ref=0, backend_node_id=300 + i, role="link", kind="link", label=f"RepoItem{i}",
            bounds=(260, 220 + i * 32, 180, 24), region="main",
        ))
    for i in range(6):
        elements.append(VspcElement(
            ref=0, backend_node_id=400 + i, role="link", kind="link", label=f"FooterLink{i}",
            bounds=(100 + i * 90, 760, 80, 20), region="footer",
        ))

    ordered = group_and_order_xy_cut(elements, viewport_width=1280, viewport_height=800)
    for idx, el in enumerate(ordered, 1):
        el.ref = idx
    out = VspcOutput(
        title="GitHub", url="https://github.com/OSU-NLP-Group/Online-Mind2Web",
        elements=ordered, bounds_by_backend={}, meta_by_backend={},
        regions={}, stats={}, state=VspcSnapshotState(),
    )

    # Full inspection preserves naive visual reading order starting with HeaderNav0..11
    full_labels = [e["label"] for e in out.to_inspect_dict(max_elements=20)["elements"]]
    assert full_labels[:4] == ["HeaderNav0", "HeaderNav1", "HeaderNav2", "HeaderNav3"]

    # Prompt-prioritized slice keeps ALL 15 primary search/main items + caps chrome at 4
    prompt_labels = [
        e["label"]
        for e in out.to_inspect_dict(max_elements=20, prompt_prioritized=True, include_offscreen=False)["elements"]
    ]
    assert "Search GitHub" in prompt_labels
    for i in range(14):
        assert f"RepoItem{i}" in prompt_labels
    chrome_count = sum(1 for lbl in prompt_labels if lbl.startswith(("HeaderNav", "FooterLink")))
    assert chrome_count <= 4
    assert len(prompt_labels) == 19  # 15 primary + 4 chrome


async def test_tab_session_inspect_preserves_full_path_and_supports_prompt_prioritized():
    ax = [_ax_node(1, "RootWebArea", "Repo", backend_id=1, children=[2, 3, 4])]
    nav_children = []
    main_children = []
    nodes_meta = []
    # 15 top nav links + 8 main links + 5 offscreen negative-y links
    for i in range(15):
        nid = 10 + i
        nav_children.append(nid)
        ax.append(_ax_node(nid, "link", f"TopNav{i}", backend_id=100 + i))
        nodes_meta.append((100 + i, [10 + i * 50, 20, 40, 20]))
    for i in range(8):
        nid = 40 + i
        main_children.append(nid)
        ax.append(_ax_node(nid, "link", f"MainFile{i}", backend_id=200 + i))
        nodes_meta.append((200 + i, [240, 200 + i * 35, 160, 24]))
    for i in range(5):
        nid = 70 + i
        main_children.append(nid)
        ax.append(_ax_node(nid, "button", f"OffscreenBtn{i}", backend_id=300 + i))
        nodes_meta.append((300 + i, [732, -8731 + i * 40, 100, 30]))

    ax.insert(1, _ax_node(2, "navigation", "", children=nav_children))
    ax.insert(2, _ax_node(3, "main", "", children=main_children))
    ax.insert(3, _ax_node(4, "generic", ""))

    snap = {
        "strings": ["f0", "A", "rgba(0,0,0,0)"],
        "documents": [{
            "frameId": 0,
            "nodes": {
                "backendNodeId": [b for b, _ in nodes_meta],
                "parentIndex": [-1] * len(nodes_meta),
                "nodeName": [1] * len(nodes_meta),
            },
            "layout": {
                "nodeIndex": list(range(len(nodes_meta))),
                "bounds": [b for _, b in nodes_meta],
                "paintOrders": list(range(1, len(nodes_meta) + 1)),
                "blendedBackgroundColors": [2] * len(nodes_meta),
                "textColorOpacities": [1.0] * len(nodes_meta),
            },
        }],
    }

    class _MockCDP:
        ws_url = "ws://127.0.0.1:9222/devtools/page/T"

        async def send(self, method, params=None, *, session_id=None):
            if method == "Runtime.evaluate":
                return {"result": {"value": {"title": "Repo", "url": "https://github.com/a/b", "vw": 1280, "vh": 800}}}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": ax}
            if method == "DOMSnapshot.captureSnapshot":
                return snap
            return {}

    session = TabSessionContext("tab-1", "tgt-1", _MockCDP(), main_frame_id="main_f")
    prompt_res = await session.inspect_elements(max_elements=12, include_offscreen=False, prompt_prioritized=True)
    prompt_labels = [e["label"] for e in prompt_res["elements"]]
    assert all(f"MainFile{i}" in prompt_labels for i in range(8))
    assert not any(lbl.startswith("OffscreenBtn") for lbl in prompt_labels)

    full_res = await session.inspect_elements(max_elements=28)
    assert full_res["returned"] == 28


def test_strict_domain_skills_exclude_wildcards_by_default_and_auto_demote(graph_store):
    for name, desc in [
        ("wordle-solver-loop", "Play Wordle puzzle grid automatically"),
        ("chessground-board-play", "Play Lichess chessground board moves"),
        ("candy-crush-ruffle-solver", "Play Candy Crush Ruffle flash game"),
    ]:
        sid = graph_store.save_skill(name, "*", desc, f"# {name}\npass")
        for _ in range(10):
            graph_store.record_skill_use([sid], True)

    gh_id = graph_store.save_skill("github-repo-read", "github.com", "Read GitHub repo files", "pass")
    yt_id = graph_store.save_skill("youtube-ask-gemini-chat", "www.youtube.com", "Ask YouTube Gemini panel", "pass")

    # Default find_skills_for_domain (include_wildcard=False) excludes all '*' game skills on github.com and youtube.com
    gh_skills = graph_store.find_skills_for_domain("github.com", limit=5)
    assert [s["id"] for s in gh_skills] == [gh_id]

    yt_skills = graph_store.find_skills_for_domain("youtube.com", limit=5)
    assert [s["id"] for s in yt_skills] == [yt_id]

    # Explicit include_wildcard=True ranks exact domain strictly ahead of '*' wildcards
    opt_in_gh = graph_store.find_skills_for_domain("github.com", limit=5, include_wildcard=True)
    assert opt_in_gh[0]["id"] == gh_id and len(opt_in_gh) > 1

    # With task_text + include_wildcard=True, irrelevant site tasks do not pull in game solvers
    assert [s["id"] for s in graph_store.find_skills_for_domain(
        "github.com", limit=5, task_text="inspect repository README and files", include_wildcard=True
    )] == [gh_id]

    # Keyword-matching task CAN still opt into wildcard when explicitly requested
    wordle_hit = graph_store.find_skills_for_domain(
        "nytimes.com", limit=5, task_text="solve today's wordle puzzle", include_wildcard=True
    )
    assert any(s["name"] == "wordle-solver-loop" for s in wordle_hit)

    # Recipe skill auto-demotes after repeated failures exceeding successes
    flaky_id = graph_store.save_skill("flaky-gh-btn", "github.com", "Old brittle selector", "click('#old')")
    for _ in range(SKILL_DEMOTE_FAILURES):
        graph_store.record_skill_use([flaky_id], False)
    after = graph_store.find_skills_for_domain("github.com", limit=5, include_wildcard=False)
    assert flaky_id not in [s["id"] for s in after]


def test_memory_recall_deduplicates_duplicate_excerpts_and_recent_outcomes(graph_store):
    graph_store.save_artifact(
        "a1",
        "Node.js LTS docs",
        "report",
        "Latest Node.js LTS version is v22.14.0 on nodejs.org/en/download",
    )
    graph_store.save_artifact(
        "a2",
        "Node.js LTS docs duplicate",
        "report",
        "Latest Node.js LTS version is v22.14.0 on nodejs.org/en/download",
    )
    graph_store.save_artifact(
        "a3",
        "Node.js HTTP module API reference",
        "report",
        "HTTP module reference lives at nodejs.org/api/http.html with createServer guide",
    )

    # Duplicate content across run-1 and run-2 collapses to one recalled item
    res = recall(graph_store, "Node.js LTS version HTTP documentation", site="nodejs.org")
    assert len(res["results"]) == 2

    # When LTS outcome is already in [RECENT TASK OUTCOME] / [DONE EARLIER], recall omits it
    res_dedup = recall(
        graph_store,
        "Node.js LTS version HTTP documentation",
        site="nodejs.org",
        exclude_texts=["Latest Node.js LTS version is v22.14.0 on nodejs.org/en/download"],
    )
    excerpts = "\n".join(r["content_excerpt"] for r in res_dedup["results"])
    assert "api/http.html" in excerpts
    assert "v22.14.0" not in excerpts
