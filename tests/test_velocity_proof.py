"""
Pins the *verification* helpers of the live Sheets proof
(``scripts/velocity_live_paste.py``).

These decide whether the proof's `PASS` means anything, so they are tested
directly rather than only inside a live run. Three adversarial findings from the
2026-10-19 audit are pinned here:

* the in-call `expect` must be **cell-attributed** — checking only the value
  passes while a different cell is active;
* the name-box/formula-bar split must follow the page's real shape and **fail
  closed** instead of guessing;
* the out-of-band export must be asserted **positionally** — markers in one row,
  consecutive columns — because a substring search proves neither.
"""

from __future__ import annotations

import json

from scripts.velocity_live_paste import (
    _formula_bar_js,
    _gviz_position_js,
    _name_and_formula,
)

MARKERS = ["cmx9a1b2c3da", "cmx9a1b2c3db", "cmx9a1b2c3dc"]


# ── the name-box / formula-bar split ─────────────────────────────────────────

def test_the_split_matches_the_live_toolbar_shape():
    """The exact AX shape measured on the live sheet on 2026-10-19."""
    refs = [
        {"ref": "e2", "role": "textbox", "name": "Rename", "value": "Untitled spreadsheet"},
        {"ref": "e29", "role": "textbox", "name": "Zoom", "value": "100%"},
        {"ref": "e52", "role": "textbox", "name": "", "value": "A1"},
        {"ref": "e54", "role": "textbox", "name": "", "value": MARKERS[0]},
        {"ref": "e58", "role": "textbox", "name": ""},
        {"ref": "e60", "role": "textbox", "name": ""},
    ]
    assert _name_and_formula(refs, "A1") == ("A1", MARKERS[0])
    assert _name_and_formula(refs, "a1") == ("A1", MARKERS[0]), "the address is case-insensitive"


def test_the_split_fails_closed_when_the_address_never_appeared():
    refs = [
        {"role": "textbox", "name": "", "value": "A1"},
        {"role": "textbox", "name": "", "value": MARKERS[0]},
    ]
    assert _name_and_formula(refs, "B2") == (None, None)


def test_the_split_fails_closed_without_a_following_value_box():
    """Only the name box is present: there is nothing to read a value from."""
    refs = [{"role": "textbox", "name": "", "value": "A1"}]
    assert _name_and_formula(refs, "A1") == ("A1", None)


# ── the in-call check ────────────────────────────────────────────────────────

def test_the_in_call_check_is_cell_attributed():
    expr = _formula_bar_js("C1", MARKERS[2])
    assert "#t-name-box" in expr, "without the name box the check verifies a value, not a cell"
    assert "#t-formula-bar-input" in expr
    assert '"C1"' in expr and f'"{MARKERS[2]}"' in expr


def test_the_expect_expression_never_uses_getelementbyid():
    """V8 refuses `document.getElementById` under `throwOnSideEffect` (measured
    live 2026-10-19: it yields `met: null`, "could not be evaluated"), so an
    expect built on it would silently verify nothing."""
    assert "getElementById" not in _formula_bar_js("A1", "x")
    assert "querySelector" in _formula_bar_js("A1", "x")


# ── the out-of-band positional assertion ─────────────────────────────────────

def test_the_positional_check_binds_every_marker_to_its_own_value():
    expr = _gviz_position_js(MARKERS)
    # The requested markers are embedded literally, and each is looked up as a
    # whole cell text rather than as a substring of the page.
    for marker in MARKERS:
        assert f'"{marker}"' in expr
    assert "textContent" in expr and "parentNode" in expr
    assert expr.endswith(json.dumps(MARKERS) + ")")


def test_the_positional_check_requires_one_row_and_consecutive_columns():
    expr = _gviz_position_js(MARKERS)
    assert "idx[k] !== idx[k-1] + 1" in expr, "consecutive columns must be required"
    assert "parentNode !== tds[idx[k-1]].parentNode" in expr, "one row must be required"
    assert "if (idx.some((i)=> i < 0)) return false;" in expr, "a missing marker must fail"


def test_the_positional_check_is_a_single_expression_for_the_expect_channel():
    """`expect` wraps the string as `!!(...)`, so it must be one boolean
    expression — a statement list, or a throw-based probe, would not evaluate."""
    expr = _gviz_position_js(MARKERS)
    assert expr.startswith("((want)=>{") and "})([" in expr
    assert expr.endswith(json.dumps(MARKERS) + ")")
    assert "return true;" in expr and "return false;" in expr
