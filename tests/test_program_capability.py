"""
WO-5: the safe `ComexToolService.program()` entry point.

A program runs as free Python but only inside the deny-by-default macOS Seatbelt sandbox, behind the static
AST check, and every browser operation it makes is mediated through the real ComexToolService. These tests
drive the service method itself (not ProgramRunner), assert that the sandbox really denies the network, that
the static gate refuses before execution, that the wall-clock cap holds, and that a normal browser-mediated
program still succeeds with its post-exit checks applied.

Sandbox behaviour is OS-specific (macOS Seatbelt): the sandbox-dependent tests skip with a reason elsewhere,
they are not weakened. The browser-mediated test additionally needs a Chrome install.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import time

import pytest

from services import program_runtime
from services.tool_service import (
    DEFAULT_PERMITTED_OPERATIONS,
    MAX_PROGRAM_WALL_S,
    ComexToolService,
    create_tool_execution_context,
)
from tests.browser_lab import find_chrome

_SANDBOX_OK, _SANDBOX_WHY = program_runtime.sandbox_status()
requires_sandbox = pytest.mark.skipif(not _SANDBOX_OK, reason=f"macOS Seatbelt program sandbox unavailable: {_SANDBOX_WHY}")

pytestmark = [pytest.mark.skipif(sys.platform != "darwin", reason="the program sandbox is macOS Seatbelt")]


def _service_and_context(**ctx_kw):
    """A real ComexToolService and a real server-issued execution context (no browser needed for these)."""
    svc = ComexToolService()
    ctx = create_tool_execution_context(
        task_id="wo5-" + str(id(svc)),
        trusted_server_context=True,
        target_tab="active_tab",
        timeout_seconds=ctx_kw.pop("timeout_seconds", 30),
        **ctx_kw,
    )
    return svc, ctx


# ── the static gate (second, independent check) ──────────────────────────────────────────────────────

async def test_a_script_the_static_check_bans_is_refused_before_any_process_starts(monkeypatch):
    """A banned program (forbidden import + dynamic execution) is refused by the AST gate, pre-execution."""
    svc, ctx = _service_and_context()

    constructed = []
    real_runner = program_runtime.ProgramRunner

    class Tripwire(real_runner):
        def __init__(self, *a, **kw):
            constructed.append(True)
            super().__init__(*a, **kw)

    monkeypatch.setattr(program_runtime, "ProgramRunner", Tripwire)

    code = "import subprocess\nsubprocess.run(['/bin/echo', 'x'])\nprint('never')\n"
    res = await svc.program(ctx, code)

    assert not res.success and res.error_code == "ACTION_BLOCKED", res.to_dict()
    assert "refused" in (res.error_message or "").lower()
    assert constructed == [], "the static gate must refuse before a runner (and its process) is created"


async def test_dynamic_execution_and_reflection_are_refused_by_the_static_gate():
    for payload in ("exec(\"print(1)\")", "eval(\"1 + 1\")", "fn = getattr(object, 'x')",
                    "__builtins__['exec'](\"pass\")"):
        svc, ctx = _service_and_context()
        res = await svc.program(ctx, payload)
        assert not res.success and res.error_code == "ACTION_BLOCKED", (payload, res.to_dict())


async def test_a_context_that_does_not_permit_program_is_refused():
    svc, ctx = _service_and_context(permitted_operations=set(DEFAULT_PERMITTED_OPERATIONS) - {"program"})
    res = await svc.program(ctx, "print('hi')")
    assert not res.success and res.error_code == "UNAUTHORIZED"
    assert "not permitted" in (res.error_message or "")


async def test_a_malformed_post_condition_is_refused_and_a_non_string_program_is_refused():
    svc, ctx = _service_and_context()
    bad_check = await svc.program(ctx, "print('x')", checks=[{"type": "nonsense"}])
    assert not bad_check.success and bad_check.error_code == "VALIDATION_ERROR"
    empty = await svc.program(ctx, "   ")
    assert not empty.success and empty.error_code == "VALIDATION_ERROR"


# ── the sandbox is the primary containment: the network is denied, not filtered ───────────────────────

@requires_sandbox
async def test_network_connections_from_inside_a_program_are_denied():
    """A real loopback listener must never see a connection, and the program must report the denial.

    `socket` is itself banned by the static gate, so the program reaches the network through unbanned modules
    (`urllib.request` for an outbound HTTP request, `http.client` for a raw socket connect). The denial is the
    OS sandbox, not a name-pattern filter.
    """
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    port = server.getsockname()[1]
    accepted = []

    def accept():
        try:
            accepted.append(server.accept())
        except OSError:
            pass  # the listener is closed at the end of the test

    threading.Thread(target=accept, daemon=True).start()

    svc, ctx = _service_and_context()
    code = (
        "import urllib.request, http.client\n"
        "try:\n"
        f"    urllib.request.urlopen('http://127.0.0.1:{port}/x', timeout=2)\n"
        "    print('ALLOWED-urllib')\n"
        "except Exception as e:\n"
        "    print('DENIED-urllib', type(e).__name__)\n"
        "try:\n"
        f"    http.client.HTTPConnection('127.0.0.1', {port}, timeout=2).connect()\n"
        "    print('ALLOWED-socket')\n"
        "except Exception as e:\n"
        "    print('DENIED-socket', type(e).__name__)\n"
    )
    res = await svc.program(ctx, code, timeout_s=15)
    server.close()

    assert res.success, res.error_message
    out = res.data["stdout"]
    assert "DENIED-urllib" in out and "DENIED-socket" in out, out
    assert "ALLOWED" not in out
    assert not accepted, "the sandbox let a TCP connection reach a real listener"


@requires_sandbox
async def test_an_unhandled_network_attempt_makes_the_program_fail_with_an_error():
    """When the program does not catch the denial, the call is reported as an error (non-zero exit)."""
    svc, ctx = _service_and_context()
    code = ("import urllib.request\n"
            "urllib.request.urlopen('http://127.0.0.1:9/x', timeout=2)\n"
            "print('reached the network')\n")
    res = await svc.program(ctx, code, timeout_s=15)

    assert not res.success and res.error_code == "OPERATION_FAILED", res.to_dict()
    assert "reached the network" not in res.data["stdout"]
    assert res.data["exit_code"] not in (0, None)
    assert res.data["stderr"].strip(), "the denial must surface as an error message"


# ── limits: wall-clock cap and cancellation ──────────────────────────────────────────────────────────

@requires_sandbox
async def test_the_wall_clock_cap_is_enforced_and_never_past_the_task_deadline():
    assert MAX_PROGRAM_WALL_S <= 30.0, "the program capability must stay within the plan's 30 s cap"
    svc, ctx = _service_and_context(timeout_seconds=3)  # the task's own deadline is 3 s
    t0 = time.monotonic()
    # the caller asks for 600 s; both the module cap and the task deadline must bind, and be reported
    res = await svc.program(ctx, "while True:\n    pass\n", timeout_s=600)
    elapsed = time.monotonic() - t0

    assert not res.success and res.error_code == "DEADLINE_EXCEEDED", res.to_dict()
    assert res.data["timed_out"] is True and res.data["wall_ms"] <= int(elapsed * 1000) + 50
    assert elapsed < 8.0, f"took {elapsed:.1f}s; the cap must stop it near the 3 s task deadline"
    assert res.evidence["wall_cap_s"] <= 3.0


@requires_sandbox
async def test_cancelling_the_task_stops_the_program_promptly():
    svc, ctx = _service_and_context(cancellation_event=asyncio.Event())
    task = asyncio.create_task(svc.program(ctx, "while True:\n    pass\n", timeout_s=30))
    await asyncio.sleep(1.0)
    ctx.cancellation_event.set()
    t0 = time.monotonic()
    res = await asyncio.wait_for(task, timeout=5)

    assert not res.success and res.error_code == "CANCELLED", res.to_dict()
    assert time.monotonic() - t0 < 3


# ── post-exit checks: the program's claim is checked by the service, not by the program ───────────────

@requires_sandbox
async def test_a_run_whose_post_condition_does_not_pass_is_reported_as_a_failure():
    """The program exits 0 (its own claim) but the service's independent check fails, so the call fails."""
    svc, ctx = _service_and_context()
    res = await svc.program(ctx, "print('I did it')\n",
                            checks=[{"type": "js_equals", "expression": "6 * 7", "expected": 42}])

    assert not res.success, "a failed post-condition must never be reported as success"
    assert res.error_code == "OPERATION_FAILED" and "post-condition" in (res.error_message or "")
    assert res.data["ok"] is False
    assert res.data["checks"] and res.data["checks"][0]["passed"] is False
    assert res.data["checks"][0]["detail"]


# ── the authority model still applies to each mediated call, and a normal program still succeeds ──────

@requires_sandbox
async def test_a_program_cannot_use_an_operation_its_context_does_not_permit():
    svc, ctx = _service_and_context(permitted_operations=set(DEFAULT_PERMITTED_OPERATIONS) - {"evaluate"})
    code = ("try:\n"
            "    read_js('document.title')\n"
            "    print('allowed')\n"
            "except ComexError as e:\n"
            "    print('refused:', e)\n")
    res = await svc.program(ctx, code, timeout_s=15)

    assert res.success, res.error_message
    assert "refused:" in res.data["stdout"] and "not permitted" in res.data["stdout"]
    assert "allowed" not in res.data["stdout"]
    assert res.data["failed_ops"] and res.data["failed_ops"][0].startswith("read_js")


@pytest.mark.skipif(find_chrome() is None, reason="no Chrome/Chromium installed")
@requires_sandbox
async def test_a_normal_browser_mediated_program_succeeds_and_its_checks_pass(rig):
    await rig.open("shop.html")
    ctx = rig.ctx()
    title = await rig.js(ctx, "document.title")

    good = await rig.service.program(
        ctx, "print(read_js('document.title'))\n", timeout_s=20,
        checks=[{"type": "js_equals", "expression": "document.title", "expected": title}],
    )
    assert good.success, good.error_message
    assert good.data["rpc_calls"] >= 1 and good.data["ops"].get("read_js", 0) >= 1
    assert good.data["checks"][0]["passed"] is True

    bad = await rig.service.program(
        ctx, "print('ran anyway')\n", timeout_s=20,
        checks=[{"type": "js_equals", "expression": "document.title", "expected": "definitely-not-the-title"}],
    )
    assert not bad.success and bad.error_code == "OPERATION_FAILED"
    assert bad.data["checks"][0]["passed"] is False and "post-condition" in (bad.error_message or "")


# ── fixtures for the browser-mediated test (mirrors tests/test_program_tools.py) ──────────────────────

from tests.test_program_runtime import Rig, lab  # noqa: E402,F401  (the real-browser fixtures)


@pytest.fixture
async def rig(lab):  # noqa: F811
    r = Rig(lab)
    yield r
    from nervous.cdp_session import _GLOBAL_SESSIONS
    for s in list(_GLOBAL_SESSIONS.values()):
        try:
            await s.stop()
            await s.cdp.close()
        except Exception:
            pass
    _GLOBAL_SESSIONS.clear()
