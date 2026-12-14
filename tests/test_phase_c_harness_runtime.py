"""Unit tests for Phase C (`services/harness_runtime.py`)."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from services import harness_runtime as hr


def _make_fake_bh(tmp_path: Path, body: str) -> str:
    py_file = tmp_path / "fake_bh_impl.py"
    py_file.write_text(f"{body}\n", encoding="utf-8")
    bh = tmp_path / "fake-browser-harness"
    bh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_file}" "$@"\n', encoding="utf-8")
    bh.chmod(0o755)
    return str(bh)


def test_c1_build_harness_script_binds_target_and_code():
    script = hr.build_harness_script("TAB_123", "print('hello')")
    assert "'TAB_123'" in script
    assert "Target.attachToTarget" in script
    assert "goto_fast" in script
    assert "exec(compile(\"print('hello')\", '<harness>', 'exec'), globals())" in script


async def test_c1_missing_binary_returns_unexecuted(tmp_path):
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(tmp_path / "slot0"))
    res = await hr.execute_harness(
        bh_bin=str(tmp_path / "missing-bin"),
        target_id="T1",
        code="print(1)",
        env={},
        slots=slots,
    )
    assert res.executed is False
    assert res.ok is False
    assert "not installed" in res.output
    assert slots.qsize() == 1


async def test_c1_slot_wait_timeout_under_deadline(tmp_path):
    bh = _make_fake_bh(tmp_path, "import sys; sys.stdin.read(); print('ok')")
    empty_slots: asyncio.Queue = asyncio.Queue()
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="print(1)",
        env={},
        slots=empty_slots,
        deadline_mono=time.monotonic() + 0.05,
    )
    assert res.executed is False
    assert res.ok is False
    assert "no free harness slot" in res.output


async def test_c1_execute_harness_success_and_slot_env(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_bh(
        tmp_path,
        (
            "import os, sys\n"
            "script = sys.stdin.read()\n"
            "assert 'Target.attachToTarget' in script\n"
            "print(os.environ['BH_RUNTIME_DIR'] + '|' + os.environ['BH_TMP_DIR'])\n"
        ),
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="TARGET_ABC",
        code="print('run')",
        env={"CUSTOM_FLAG": "1"},
        slots=slots,
    )
    assert res.executed is True
    assert res.ok is True
    assert res.output == f"{slot_dir}|{slot_dir}"
    assert slots.qsize() == 1


async def test_c1_nonzero_exit_formats_error_with_output(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_bh(
        tmp_path,
        "import sys; sys.stdin.read(); print('boom line'); sys.exit(7)",
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="x = 1",
        env={},
        slots=slots,
    )
    assert res.executed is True
    assert res.ok is False
    assert res.output.startswith("Error: the harness code failed (exit code 7).")
    assert "boom line" in res.output


async def test_c1_timeout_kills_process_and_daemon_pid(tmp_path, monkeypatch):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    (slot_dir / "bu.pid").write_text("54321", encoding="utf-8")
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))

    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_bh(
        tmp_path,
        "import sys, time; sys.stdin.read(); time.sleep(10)",
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=30,
        deadline_mono=time.monotonic() + 0.15,
    )
    assert res.executed is True
    assert res.ok is False
    assert "did not finish within" in res.output
    assert (54321, signal.SIGTERM) in killed
    assert slots.qsize() == 1


async def test_c2_concurrent_large_stdout_and_stderr_do_not_deadlock(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    # Write >256KB across both stdout and stderr, including a 120KB single line
    # (exceeds default asyncio 64KB StreamReader readline limit) to verify incremental draining.
    bh = _make_fake_bh(
        tmp_path,
        (
            "import sys\n"
            "sys.stdin.read()\n"
            "sys.stdout.write('HEAD_OUT:' + ('A' * 120000) + '\\n')\n"
            "sys.stderr.write('HEAD_ERR:' + ('B' * 120000) + '\\n')\n"
            "for i in range(150):\n"
            "    sys.stdout.write(f'OUT_{i}:' + ('x' * 1000) + '\\n')\n"
            "    sys.stderr.write(f'ERR_{i}:' + ('y' * 1000) + '\\n')\n"
            "sys.stdout.write('TAIL_OUT_MARKER\\n')\n"
            "sys.stderr.write('TAIL_ERR_MARKER\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stderr.flush()\n"
        ),
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
    )
    assert res.executed is True
    assert res.ok is True
    assert "HEAD_OUT:" in res.output
    assert "TAIL_ERR_MARKER" in res.output
    assert "HEAD_ERR:" in res.stderr
    assert "TAIL_ERR_MARKER" in res.stderr
    assert slots.qsize() == 1


async def test_c2_early_child_exit_before_stdin_does_not_raise_broken_pipe(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_bh(
        tmp_path,
        (
            "import sys\n"
            "sys.stderr.write('early stderr diagnostic\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(2)\n"
        ),
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="print('big payload ' * 5000)",
        env={},
        slots=slots,
        timeout_s=5,
    )
    assert res.executed is True
    assert res.ok is False
    assert "exit code 2" in res.output
    assert "early stderr diagnostic" in res.output
    assert "early stderr diagnostic" in res.stderr
    assert slots.qsize() == 1


def test_c3_timeout_hierarchy_constants():
    assert hr.CDP_OP_TIMEOUT_S == 15.0
    assert hr.HARNESS_INACTIVITY_TIMEOUT_S == 35.0
    assert hr.CDP_OP_TIMEOUT_S < hr.HARNESS_INACTIVITY_TIMEOUT_S
    compile(hr.HARNESS_HELPERS, "<helpers>", "exec")


def _make_fake_sh(tmp_path: Path, body: str) -> str:
    bh = tmp_path / "fake-browser-harness-sh"
    bh.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    bh.chmod(0o755)
    return str(bh)


async def test_c3_arbitrary_stdout_noise_still_triggers_inactivity_kill(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "i=0\n"
            "while [ $i -lt 60 ]; do\n"
            "  printf 'noisy heartbeat %d\\n' \"$i\"\n"
            "  i=$((i + 1))\n"
            "  sleep 0.05\n"
            "done\n"
        ),
    )
    t0 = time.monotonic()
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        deadline_mono=time.monotonic() + 3.0,
        inactivity_timeout_s=0.35,
    )
    elapsed = time.monotonic() - t0
    assert res.executed is True
    assert res.ok is False
    assert "no meaningful progress" in res.output
    assert elapsed < 1.5, f"expected ~0.35s inactivity kill, took {elapsed:.2f}s"
    assert slots.qsize() == 1


async def test_c3_meaningful_progress_keeps_run_alive_and_strips_markers(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "i=0\n"
            "while [ $i -lt 14 ]; do\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"milestone\",\"op\":\"progress\",\"msg\":\"step %d\",\"step\":%d,\"watchdog_reset\":true}\\n' \"$i\" \"$i\"\n"
            "  i=$((i + 1))\n"
            "  sleep 0.12\n"
            "done\n"
            "printf 'FINAL_RESULT_LINE\\n'\n"
        ),
    )
    seen = []
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        deadline_mono=time.monotonic() + 6.0,
        inactivity_timeout_s=1.0,
        on_progress=lambda p: seen.append(p),
        scratch_dir=str(tmp_path / "runs"),
    )
    assert res.executed is True
    assert res.ok is True
    assert [p["step"] for p in seen] == list(range(14))
    assert "FINAL_RESULT_LINE" in res.output
    assert "__COMEX_PROGRESS__" not in res.output


async def test_c3_hard_deadline_always_wins_over_progress_markers(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "i=0\n"
            "while [ $i -lt 100 ]; do\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"op\",\"op\":\"js\",\"watchdog_reset\":true,\"i\":%d}\\n' \"$i\"\n"
            "  i=$((i + 1))\n"
            "  sleep 0.12\n"
            "done\n"
        ),
    )
    seen = []
    t0 = time.monotonic()
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=30,
        deadline_mono=time.monotonic() + 2.8,
        inactivity_timeout_s=1.8,
        on_progress=lambda p: seen.append((round(time.monotonic() - t0, 3), p.get("i"))),
        scratch_dir=str(tmp_path / "runs"),
    )
    elapsed = time.monotonic() - t0
    assert res.executed is True
    assert res.ok is False
    assert "did not finish within" in res.output, f"elapsed={elapsed:.3f} seen={seen} out={res.output}"
    assert len(seen) >= 4
    assert elapsed < 4.0, f"hard deadline must win cleanly, took {elapsed:.2f}s"
    assert slots.qsize() == 1


async def test_c3_telemetry_page_info_cdp_and_stderr_do_not_reset_watchdog(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    # Continuous telemetry (page_info, diagnostic cdp, spoofed watchdog_reset on telemetry),
    # stdout noise, and stderr noise must NEVER extend the inactivity timer.
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "printf '__COMEX_PROGRESS__:{\"kind\":\"milestone\",\"op\":\"progress\",\"msg\":\"started\",\"watchdog_reset\":true}\\n'\n"
            "i=0\n"
            "while [ $i -lt 80 ]; do\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"telemetry\",\"op\":\"page_info\",\"watchdog_reset\":false}\\n'\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"telemetry\",\"op\":\"cdp:Page.getLayoutMetrics\",\"watchdog_reset\":true}\\n'\n"
            "  printf 'plain stdout %d\\n' \"$i\"\n"
            "  printf 'stderr noise %d\\n' \"$i\" >&2\n"
            "  i=$((i + 1))\n"
            "  sleep 0.06\n"
            "done\n"
        ),
    )
    seen_telemetry = []
    t0 = time.monotonic()
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        deadline_mono=time.monotonic() + 5.0,
        inactivity_timeout_s=1.1,
        on_progress=lambda p: seen_telemetry.append(p),
        scratch_dir=str(tmp_path / "runs"),
    )
    elapsed = time.monotonic() - t0
    assert res.executed is True
    assert res.ok is False
    assert "no meaningful progress" in res.output
    assert elapsed < 3.0
    assert any(ev.get("op") == "page_info" for ev in seen_telemetry), f"elapsed={elapsed:.3f} seen={seen_telemetry} out={res.output}"


def test_c3_helpers_wrap_cdp_js_and_goto_fast(capsys):
    import json

    cdp_calls = []
    js_calls = []

    def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
        cdp_calls.append((method, _response_timeout, params))
        return {"ok": True}

    def fake_js(expr):
        js_calls.append(expr)
        if "timeOrigin" in expr and "readyState" in expr:
            return "complete|500|200.0"
        if "timeOrigin" in expr:
            return 100.0
        return "js-value"

    ns = {
        "cdp": fake_cdp,
        "js": fake_js,
        "page_info": lambda: {"url": "https://example.com", "title": "Ex"},
    }
    exec(hr.HARNESS_HELPERS, ns)
    assert ns["cdp"]("DOM.getDocument")["ok"] is True
    assert cdp_calls[-1][1] == 15.0
    assert ns["js"]("1+1") == "js-value"
    info = ns["goto_fast"]("https://example.com")
    assert info["url"] == "https://example.com"

    events = [
        json.loads(ln[len(hr.PROGRESS_PREFIX):])
        for ln in capsys.readouterr().out.splitlines()
        if ln.startswith(hr.PROGRESS_PREFIX)
    ]
    assert events
    assert all(e["watchdog_reset"] is True for e in events if e.get("op") in ("js", "goto_fast", "progress"))
    assert all(e["watchdog_reset"] is False for e in events if e.get("op") in ("page_info", "cdp:DOM.getDocument", "cdp:Page.navigate"))


async def test_c4_ten_step_run_preserves_full_output_in_scratchpad_with_bounded_return(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "pad='Z'\n"
            "for k in 1 2 3 4 5 6; do pad=\"$pad$pad\"; done\n"
            "pad=\"$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad$pad\"\n"
            "i=0\n"
            "while [ $i -lt 10 ]; do\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"milestone\",\"msg\":\"step %d\",\"step\":%d}\\n' \"$i\" \"$i\"\n"
            "  printf 'STEP_%02d_START_%s_END\\n' \"$i\" \"$pad\"\n"
            "  i=$((i + 1))\n"
            "done\n"
        ),
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        scratch_dir=str(runs_dir),
    )
    assert res.executed is True
    assert res.ok is True
    assert res.scratchpad_path is not None
    scratch_text = Path(res.scratchpad_path).read_text(encoding="utf-8")
    assert len(scratch_text) > 12_000
    for i in range(10):
        assert f"STEP_{i:02d}_START_" in scratch_text
    assert "__COMEX_PROGRESS__" not in scratch_text
    # Bounded prompt output includes head, tail, and the recovery scratchpad path
    assert len(res.output) < 4300
    assert res.scratchpad_path in res.output
    assert "STEP_00_START_" in res.output
    assert "STEP_09_START_" in res.output
    assert "STEP_05_START_" not in res.output


async def test_c4_midrun_timeout_preserves_partial_steps_on_disk(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "i=0\n"
            "while [ $i -lt 5 ]; do\n"
            "  printf '__COMEX_PROGRESS__:{\"kind\":\"milestone\",\"msg\":\"step %d\"}\\n' \"$i\"\n"
            "  printf 'PARTIAL_STEP_%02d\\n' \"$i\"\n"
            "  i=$((i + 1))\n"
            "done\n"
            "sleep 5\n"
        ),
    )
    res = await hr.execute_harness(
        bh_bin=bh,
        target_id="T1",
        code="pass",
        env={},
        slots=slots,
        timeout_s=10,
        deadline_mono=time.monotonic() + 5.0,
        inactivity_timeout_s=1.2,
        scratch_dir=str(runs_dir),
    )
    assert res.executed is True
    assert res.ok is False
    assert res.scratchpad_path is not None
    assert res.scratchpad_path in res.output
    scratch_text = Path(res.scratchpad_path).read_text(encoding="utf-8")
    for i in range(5):
        assert f"PARTIAL_STEP_{i:02d}" in scratch_text


def test_c4_save_scratch_helper_writes_structured_jsonl(tmp_path, monkeypatch):
    import json

    base = tmp_path / "run_demo.log"
    monkeypatch.setenv("HARNESS_SCRATCHPAD_PATH", str(base))
    ns = {}
    exec(hr.HARNESS_HELPERS, ns)
    jsonl_path = ns["save_scratch"]("extracted_rows", [{"a": 1}, {"a": 2}])
    assert jsonl_path == f"{base}.items.jsonl"
    lines = Path(jsonl_path).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"key": "extracted_rows", "data": [{"a": 1}, {"a": 2}]}


async def test_c4_per_run_and_aggregate_scratchpad_storage_budgets(tmp_path):
    slot_dir = tmp_path / "slot0"
    slot_dir.mkdir()
    runs_dir = tmp_path / "runs"
    slots: asyncio.Queue = asyncio.Queue()
    slots.put_nowait(str(slot_dir))
    bh = _make_fake_sh(
        tmp_path,
        (
            "while IFS= read -r _; do :; done\n"
            "pad='M'\n"
            "for k in 1 2 3 4 5 6 7 8; do pad=\"$pad$pad\"; done\n"
            "i=0\n"
            "while [ $i -lt 12 ]; do\n"
            "  printf 'ROW_%02d_%s\\n' \"$i\" \"$pad\"\n"
            "  i=$((i + 1))\n"
            "done\n"
        ),
    )
    # Run 3 times under a 1200-byte per-run cap and 2600-byte aggregate storage budget
    for _ in range(3):
        res = await hr.execute_harness(
            bh_bin=bh,
            target_id="T1",
            code="pass",
            env={},
            slots=slots,
            timeout_s=10,
            scratch_dir=str(runs_dir),
            max_scratch_bytes=1200,
            max_total_scratch_bytes=2600,
        )
        assert res.ok is True
        assert res.scratchpad_path is not None
        raw = Path(res.scratchpad_path).read_text(encoding="utf-8")
        assert "ROW_00_" in raw
        assert "scratchpad capped at 1200 bytes" in raw
        assert Path(res.scratchpad_path).stat().st_size <= 1350

    files = list(runs_dir.glob("run_*"))
    total_size = sum(f.stat().st_size for f in files)
    assert total_size <= 2600, f"aggregate storage budget exceeded: {total_size}"


class _IPCResponseTimeout(TimeoutError):
    pass


class _PreDispatchBrokenPipe(BrokenPipeError):
    pass


def test_c5_idempotent_cdp_and_page_info_retry_once_before_and_after_dispatch():
    compile(hr.HARNESS_HELPERS, "<helpers>", "exec")
    attempts = {"cdp": 0, "page_info": 0}

    def flaky_pre_dispatch_cdp(method, session_id=None, _response_timeout=5.0, **params):
        assert "read_only" not in params
        attempts["cdp"] += 1
        if attempts["cdp"] == 1:
            raise ConnectionRefusedError("daemon socket not ready before dispatch")
        return {"ok": True, "method": method, "timeout": _response_timeout}

    def flaky_post_dispatch_page_info():
        attempts["page_info"] += 1
        if attempts["page_info"] == 1:
            raise _IPCResponseTimeout("timed out after dispatch")
        return {"url": "https://example.com", "title": "Recovered"}

    ns = {"cdp": flaky_pre_dispatch_cdp, "js": lambda e: e, "page_info": flaky_post_dispatch_page_info}
    exec(hr.HARNESS_HELPERS, ns)

    res = ns["cdp"]("Accessibility.getFullAXTree")
    assert res["ok"] is True and res["timeout"] == 15.0
    assert attempts["cdp"] == 2

    info = ns["page_info"]()
    assert info["title"] == "Recovered"
    assert attempts["page_info"] == 2


@pytest.mark.parametrize(
    ("exc_factory", "phase"),
    [
        (lambda: ConnectionRefusedError("before request dispatch"), "before_dispatch"),
        (lambda: _PreDispatchBrokenPipe("before request dispatch"), "before_dispatch"),
        (lambda: _IPCResponseTimeout("after request dispatch"), "after_dispatch"),
        (lambda: BrokenPipeError("after request dispatch"), "after_dispatch"),
    ],
)
def test_c5_generic_runtime_evaluate_and_js_never_retry_even_with_read_only_flag(exc_factory, phase):
    cdp_calls = []
    js_calls = []

    def flaky_cdp(method, session_id=None, _response_timeout=5.0, **params):
        cdp_calls.append((method, dict(params), phase))
        raise exc_factory()

    def flaky_js(expr):
        js_calls.append((expr, phase))
        raise exc_factory()

    ns = {"cdp": flaky_cdp, "js": flaky_js, "page_info": lambda: {}}
    exec(hr.HARNESS_HELPERS, ns)

    # Arbitrary Runtime.evaluate with read_only=True MUST NOT activate retry; flag is stripped.
    with pytest.raises(type(exc_factory())):
        ns["cdp"]("Runtime.evaluate", read_only=True, expression="window.__mutate()")
    assert len(cdp_calls) == 1
    assert cdp_calls[0][1] == {"expression": "window.__mutate()"}

    # Arbitrary js(..., read_only=True) MUST NOT activate retry.
    with pytest.raises(type(exc_factory())):
        ns["js"]("document.querySelector('#submit').click()", read_only=True)
    assert len(js_calls) == 1


@pytest.mark.parametrize(
    ("method", "params", "exc_cls"),
    [
        ("Page.navigate", {"url": "https://example.com"}, BrokenPipeError),
        ("Page.navigate", {"url": "https://example.com"}, _IPCResponseTimeout),
        ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 10, "y": 20}, BrokenPipeError),
        ("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 10, "y": 20}, _IPCResponseTimeout),
        ("Input.insertText", {"text": "secret"}, BrokenPipeError),
    ],
)
def test_c5_mutating_cdp_never_auto_retries(method, params, exc_cls):
    calls = []

    def flaky_cdp(m, session_id=None, _response_timeout=5.0, **kw):
        calls.append((m, kw))
        raise exc_cls("do not duplicate")

    ns = {"cdp": flaky_cdp, "js": lambda e: e, "page_info": lambda: {}}
    exec(hr.HARNESS_HELPERS, ns)

    with pytest.raises(exc_cls):
        ns["cdp"](method, **params)
    assert len(calls) == 1


def test_c5_non_ipc_runtime_error_does_not_retry_even_for_reads():
    calls = []

    def semantic_err_cdp(method, session_id=None, _response_timeout=5.0, **kw):
        calls.append(method)
        raise RuntimeError("CDP protocol error: node not found")

    ns = {"cdp": semantic_err_cdp, "js": lambda e: e, "page_info": lambda: {}}
    exec(hr.HARNESS_HELPERS, ns)

    with pytest.raises(RuntimeError):
        ns["cdp"]("DOM.getDocument")
    assert len(calls) == 1
