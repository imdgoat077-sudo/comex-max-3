"""
Visible browser tabs for multi-agent orchestrator workers.

Each worker gets a normal, visible Comex tab (it appears in the tab bar and the user can watch
the agent work in it). The backend asks the React UI's own WebContents, over CDP, to call
window.nexusNative.tabs.openAgentTab(); Electron's main process creates the tab, adds it to the
tab bar, and returns the tab's exact Chromium target id, which we resolve to its CDP WebSocket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.request
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

import websockets

logger = logging.getLogger("comex.services.tab_provisioning")

DISCOVERY_POLL_ATTEMPTS = 10
DISCOVERY_POLL_INTERVAL_S = 0.2
DEFAULT_START_URL = "https://www.google.com/"
AGENT_TAB_STATUSES = frozenset({"working", "completed", "failed", "cancelled", "blocked"})


def trusted_ui_hosts() -> tuple:
    """Where the Comex interface is served. COMEX_UI_ORIGIN (one exact host:port) adds an isolated test instance."""
    extra = os.getenv("COMEX_UI_ORIGIN", "").strip()
    return ("localhost:5173", "127.0.0.1:5173") + ((extra,) if re.fullmatch(r"(localhost|127\.0\.0\.1):\d{2,5}", extra) else ())


def is_trusted_ui_target_url(url: str) -> bool:
    """Strict origin/path validator for the Comex React UI CDP target (never loose substring matching)."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https"):
            return parsed.netloc in trusted_ui_hosts() and parsed.path in ("", "/", "/index.html")
        if parsed.scheme == "file":
            norm = os.path.normpath(parsed.path)
            return norm.endswith(os.path.join("dist", "index.html")) or (
                norm.endswith("index.html") and "dist" in norm.split(os.sep)
            )
    except Exception:
        return False
    return False


def _list_cdp_targets(cdp_base_url: str) -> list[dict]:
    with urllib.request.urlopen(f"{cdp_base_url}/json/list", timeout=3) as resp:
        return json.loads(resp.read().decode())


def _find_ui_target_ws(cdp_base_url: str) -> Optional[str]:
    for target in _list_cdp_targets(cdp_base_url):
        if target.get("type") == "page" and is_trusted_ui_target_url(target.get("url", "")):
            return target.get("webSocketDebuggerUrl")
    return None


async def _evaluate_in_ui(ui_ws_url: str, expression: str) -> Any:
    """Evaluate an expression in the React UI (awaiting promises) and return its value."""
    async with websockets.connect(ui_ws_url) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
        }))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                break
    result = msg.get("result", {})
    if "exceptionDetails" in result:
        details = result["exceptionDetails"]
        text = (details.get("exception") or {}).get("description") or details.get("text") or "unknown error"
        raise RuntimeError(f"UI evaluation failed: {text}")
    return (result.get("result") or {}).get("value")


async def open_agent_tab(tab_id: str, url: Optional[str], label: str, cdp_base_url: str,
                         group_id: Optional[str] = None) -> Tuple[str, str]:
    """
    Open a visible tab for a worker and return (canonical_target_id, websocket_debugger_url). With group_id the tab
    joins that tab group (the chat it works for) in the tab strip. Raises RuntimeError if the UI or the new tab's CDP
    target cannot be found.
    """
    ui_ws = _find_ui_target_ws(cdp_base_url)
    if not ui_ws:
        raise RuntimeError("Could not find the Comex UI's CDP target to open an agent tab.")

    expression = "window.nexusNative.tabs.openAgentTab({}, {}, {}, {})".format(
        json.dumps(tab_id), json.dumps(url or DEFAULT_START_URL), json.dumps(label or ""), json.dumps(group_id)
    )
    target_id = await _evaluate_in_ui(ui_ws, expression)
    if not target_id or not isinstance(target_id, str):
        raise RuntimeError(f"Electron did not return a target id for agent tab '{tab_id}'.")

    for _ in range(DISCOVERY_POLL_ATTEMPTS):
        for target in _list_cdp_targets(cdp_base_url):
            if target.get("id") == target_id and target.get("webSocketDebuggerUrl"):
                logger.info(f"Opened agent tab '{tab_id}' -> {target_id}")
                return target_id, target["webSocketDebuggerUrl"]
        await asyncio.sleep(DISCOVERY_POLL_INTERVAL_S)

    raise RuntimeError(f"Agent tab '{tab_id}' (target {target_id}) did not appear in the CDP target list.")


async def set_agent_tab_status(tab_id: str, status: str, cdp_base_url: str) -> None:
    """Update the tab bar's agent indicator for a worker tab. Best-effort; never raises."""
    if status not in AGENT_TAB_STATUSES:
        return
    try:
        ui_ws = _find_ui_target_ws(cdp_base_url)
        if not ui_ws:
            return
        expression = "window.nexusNative.tabs.setAgentStatus({}, {})".format(json.dumps(tab_id), json.dumps(status))
        await _evaluate_in_ui(ui_ws, expression)
    except Exception as e:
        logger.warning(f"Could not update agent status for tab '{tab_id}': {e}")


async def describe_tab(tab_id: str, cdp_base_url: str) -> Optional[dict]:
    """{tabId, targetId, url, title} of a visible tab, from Electron; None if it does not exist."""
    ui_ws = _find_ui_target_ws(cdp_base_url)
    if not ui_ws:
        return None
    info = await _evaluate_in_ui(ui_ws, "window.nexusNative.tabs.getTabInfo({})".format(json.dumps(tab_id)))
    return info if isinstance(info, dict) and info.get("targetId") else None


def target_ws_url(target_id: str, cdp_base_url: str) -> Optional[str]:
    for target in _list_cdp_targets(cdp_base_url):
        if target.get("id") == target_id:
            return target.get("webSocketDebuggerUrl")
    return None


async def bring_tab_to_front(tab_id: str, cdp_base_url: str) -> None:
    """Ask the interface to show a tab (the agent moved to it). Best-effort; never raises."""
    try:
        ui_ws = _find_ui_target_ws(cdp_base_url)
        if ui_ws:
            await _evaluate_in_ui(ui_ws, "window.nexusNative.tabs.requestActivate({})".format(json.dumps(tab_id)))
    except Exception as e:
        logger.warning(f"Could not bring tab '{tab_id}' to the front: {e}")


def _browser_ws_url(cdp_base_url: str) -> Optional[str]:
    try:
        with urllib.request.urlopen(f"{cdp_base_url}/json/version", timeout=3) as resp:
            info = json.loads(resp.read().decode())
        ws_url = info.get("webSocketDebuggerUrl")
        return str(ws_url) if ws_url else None
    except Exception:
        return None


async def close_agent_tab(
    tab_id: str,
    target_id: Optional[str] = None,
    cdp_base_url: str = "http://127.0.0.1:9222",
) -> bool:
    """Close an agent tab cleanly in both Electron's tab_manager and CDP. Best-effort; never raises."""
    if not tab_id:
        return False
    closed = False
    resolved_target = target_id
    try:
        ui_ws = _find_ui_target_ws(cdp_base_url)
        if ui_ws:
            if not resolved_target:
                try:
                    info = await _evaluate_in_ui(
                        ui_ws,
                        "window.nexusNative.tabs.getTabInfo({})".format(json.dumps(tab_id)),
                    )
                    if isinstance(info, dict) and info.get("targetId"):
                        resolved_target = str(info["targetId"])
                except Exception:
                    pass
            try:
                res = await _evaluate_in_ui(
                    ui_ws,
                    "window.nexusNative.browser.command({})".format(
                        json.dumps({"type": "close-tab", "tabId": tab_id})
                    ),
                )
                if res is not False:
                    closed = True
            except Exception as e:
                logger.warning(f"Could not close tab '{tab_id}' via Electron UI: {e}")
    except Exception as e:
        logger.warning(f"close_agent_tab UI lookup failed for '{tab_id}': {e}")

    if resolved_target:
        try:
            still_present = any(t.get("id") == resolved_target for t in _list_cdp_targets(cdp_base_url))
            if still_present:
                bws = _browser_ws_url(cdp_base_url)
                if bws:
                    async with websockets.connect(bws, open_timeout=1.5, close_timeout=1.0) as bsock:
                        await bsock.send(json.dumps({
                            "id": 1,
                            "method": "Target.closeTarget",
                            "params": {"targetId": resolved_target},
                        }))
                        await asyncio.wait_for(bsock.recv(), timeout=1.5)
                    closed = True
        except Exception as e:
            logger.warning(f"CDP Target.closeTarget fallback failed for '{resolved_target}': {e}")
    return closed

