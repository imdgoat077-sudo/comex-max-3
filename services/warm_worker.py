"""Resident tab-scoped Python worker for low-latency ``run_browser_harness`` turns.

Eliminates repeated ~400-800ms macOS Python cold starts + module imports while
maintaining fresh per-turn globals, LRU-capped ``_tab_state[target_id]``,
per-turn target/env rebinding, SystemExit survival, and dual-pipe sentinels.
"""

from __future__ import annotations

import collections
import io
import json
import os
import sys
import traceback
from typing import Any

WARM_READY_LINE = "__COMEX_WARM_READY__"
RUN_END_PREFIX = "__COMEX_RUN_END__:"
PRE_EXEC_TRANSPORT_TAG = "PRE_EXEC_TRANSPORT"
TAB_STATE_MAX = 32
_PER_RUN_ENV_KEYS = (
    "HARNESS_SCRATCHPAD_PATH",
    "HARNESS_SCRATCHPAD_MAX_BYTES",
    "HARNESS_EPHEMERAL_TARGETS_LOG",
    "HARNESS_DEADLINE_EPOCH",
    "HARNESS_REPO_ROOT",
    "HARNESS_TARGET_ID",
    "BU_CDP_URL",
    "BH_RUNTIME_DIR",
    "BH_TMP_DIR",
)


class _TrackingStream:
    """Thin stream proxy tracking whether a turn wrote output without a trailing newline."""

    def __init__(self, inner: io.TextIOBase) -> None:
        self._inner = inner
        self.wrote = False
        self.ends_newline = True

    def write(self, s: str) -> int:
        if s:
            self.wrote = True
            self.ends_newline = s.endswith("\n")
        return self._inner.write(s)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self._inner.flush()

    def isatty(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=False)
            except Exception:
                pass


def _ensure_repo_on_path() -> None:
    repo_root = os.environ.get("HARNESS_REPO_ROOT")
    if repo_root and repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def _init_browser_harness():
    """Import browser_harness once at startup; return (bh_helpers_mod, base_helpers_dict, ensure_daemon_fn)."""
    if os.environ.get("COMEX_WARM_SKIP_DAEMON_INIT") == "1":
        return None, {}, None
    try:
        from browser_harness import admin as _bh_admin
        from browser_harness import helpers as _bh_helpers
    except Exception:
        return None, {}, None

    def _ensure_daemon_ready() -> None:
        require_existing = os.environ.get("BH_REQUIRE_EXISTING_DAEMON") == "1"
        if require_existing:
            _bh_admin.require_existing_daemon()
        else:
            _bh_admin.ensure_daemon()

    try:
        _ensure_daemon_ready()
    except Exception as exc:
        sys.stderr.write(f"browser-harness daemon init warning: {exc}\n")
        sys.stderr.flush()

    base = {k: v for k, v in vars(_bh_helpers).items() if not k.startswith("_")}
    return _bh_helpers, base, _ensure_daemon_ready


def _get_tab_state(store: "collections.OrderedDict[str, dict]", target_id: str) -> dict:
    if target_id in store:
        store.move_to_end(target_id)
        return store[target_id]
    state: dict = {}
    store[target_id] = state
    while len(store) > TAB_STATE_MAX:
        store.popitem(last=False)
    return state


def _refresh_env(env_updates: dict[str, str]) -> None:
    for key in _PER_RUN_ENV_KEYS:
        if key in env_updates and env_updates[key] is not None:
            os.environ[key] = str(env_updates[key])
        elif key not in ("HARNESS_REPO_ROOT", "BH_RUNTIME_DIR", "BH_TMP_DIR", "BU_CDP_URL"):
            os.environ.pop(key, None)
    _ensure_repo_on_path()


class _PreExecTransportError(RuntimeError):
    """Raised when CDP/daemon transport fails inside _rebind_target before exec() starts."""


_TRANSPORT_MSG_MARKERS = (
    "no close frame",
    "connectionclosed",
    "connection closed",
    "broken pipe",
    "connection reset",
    "connection refused",
    "socket is closed",
    "closed socket",
    "unexpected eof",
    "not connected",
    "transport",
    "websocket",
)


def _is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionRefusedError, EOFError, OSError)):
        return True
    cls_name = type(exc).__name__.lower()
    if any(tok in cls_name for tok in ("connectionclosed", "websocket", "brokenpipe", "eoferror")):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSPORT_MSG_MARKERS)


def _rebind_target(bh_helpers, base_helpers: dict, ensure_daemon_fn, target_id: str) -> None:
    if not bh_helpers or "cdp" not in base_helpers or not target_id:
        return
    try:
        sid = base_helpers["cdp"]("Target.attachToTarget", targetId=target_id, flatten=True)["sessionId"]
        bh_helpers._send({"meta": "set_session", "session_id": sid, "target_id": target_id})
    except BaseException as exc:
        if _is_transport_error(exc):
            raise _PreExecTransportError(f"{type(exc).__name__}: {exc}") from exc
        raise


def main() -> None:
    _configure_stdio()
    _ensure_repo_on_path()
    bh_helpers, base_helpers, ensure_daemon_fn = _init_browser_harness()
    # Pre-warm services.harness_helpers once so turns skip import latency.
    try:
        import services.harness_helpers  # noqa: F401
    except Exception:
        pass

    tab_states: "collections.OrderedDict[str, dict]" = collections.OrderedDict()
    raw_out = sys.stdout
    raw_err = sys.stderr

    raw_out.write(f"{WARM_READY_LINE}\n")
    raw_out.flush()

    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            raw_err.write(f"Invalid warm worker request: {exc}\n")
            raw_err.flush()
            continue

        run_id = str(req.get("run_id") or "")
        target_id = str(req.get("target_id") or "")
        code = str(req.get("code") or "")
        helpers_preamble = str(req.get("helpers_preamble") or "")
        env_updates = req.get("env") if isinstance(req.get("env"), dict) else {}

        _refresh_env(env_updates)
        os.environ["HARNESS_TARGET_ID"] = target_id

        tracked_out = _TrackingStream(raw_out)
        tracked_err = _TrackingStream(raw_err)
        sys.stdout = tracked_out  # type: ignore[assignment]
        sys.stderr = tracked_err  # type: ignore[assignment]
        rc = 0
        end_tag = "0"
        pre_exec = True
        try:
            _rebind_target(bh_helpers, base_helpers, ensure_daemon_fn, target_id)
            pre_exec = False
            run_ns: dict[str, Any] = {
                "__name__": "__main__",
                "_t": target_id,
                "_tab_state": _get_tab_state(tab_states, target_id),
            }
            if base_helpers:
                run_ns.update(base_helpers)
                run_ns["_h"] = bh_helpers
            if helpers_preamble:
                exec(compile(helpers_preamble, "<helpers>", "exec"), run_ns)
            exec(compile(code, "<harness>", "exec"), run_ns)
        except _PreExecTransportError as exc:
            tracked_err.write(f"Pre-exec transport error: {exc}\n")
            rc = 1
            end_tag = PRE_EXEC_TRANSPORT_TAG if pre_exec else "1"
        except SystemExit as exc:
            if exc.code is None:
                rc = 0
            elif isinstance(exc.code, int):
                rc = int(exc.code)
            else:
                tracked_err.write(f"{exc.code}\n")
                rc = 1
            end_tag = str(rc)
        except BaseException:
            traceback.print_exc(file=tracked_err)
            rc = 1
            end_tag = str(rc)
        finally:
            sys.stdout = raw_out
            sys.stderr = raw_err
            if tracked_out.wrote and not tracked_out.ends_newline:
                raw_out.write("\n")
            raw_out.write(f"{RUN_END_PREFIX}{run_id}:{end_tag}\n")
            raw_out.flush()
            if tracked_err.wrote and not tracked_err.ends_newline:
                raw_err.write("\n")
            raw_err.write(f"{RUN_END_PREFIX}{run_id}\n")
            raw_err.flush()


if __name__ == "__main__":
    main()
