"""Visual-Symbolic Perception Compiler (VSPC) for Comex.

Pure-Python, zero-local-ML perception pipeline correlating CDP
Accessibility, DOMSnapshot (paint-order + rects + blended colors), and
OOPIF child sessions into compact, coordinate-grounded VS-IR elements.
"""

from vspc.compiler import (
    INTERACTIVE_ROLES,
    VspcElement,
    VspcOutput,
    VspcSnapshotState,
    build_structural_fingerprint,
    compile_vspc,
    correlate_dom_snapshot,
    cull_occluded_elements,
    filter_fidelity_safe,
    group_and_order_xy_cut,
    parse_rgba_alpha,
)

__all__ = [
    "INTERACTIVE_ROLES",
    "VspcElement",
    "VspcOutput",
    "VspcSnapshotState",
    "build_structural_fingerprint",
    "compile_vspc",
    "correlate_dom_snapshot",
    "cull_occluded_elements",
    "filter_fidelity_safe",
    "group_and_order_xy_cut",
    "parse_rgba_alpha",
]
