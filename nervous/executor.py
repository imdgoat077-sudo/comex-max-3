"""
Comex Browser Nervous System — Stage C: Selector-to-Physical-Click Executor.

Translates an authorized TargetBinding into physical CDP mouse events
via the bound backend_node_id, with multi-stage pre/post-scroll re-validation.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Optional, Protocol

from .target_binding import BindingFailureReason, TargetBinding, validate_binding_integrity
from .world_state import BrowserState

logger = logging.getLogger("comex.nervous.executor")


class CDPConnection(Protocol):
    """Protocol for sending asynchronous CDP commands."""
    async def send(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]: ...


class SelectorClickExecutor:
    """
    Authoritative click executor.
    Acts exclusively on the bound backend_node_id from TargetBinding.
    Never re-queries the selector.
    """

    def __init__(
        self,
        cdp: CDPConnection,
        state: BrowserState,
        tab_id: str,
        target_id: str,
        visual_cursor_hook: Optional[Callable[[float, float, str, str], None]] = None,
    ) -> None:
        self._cdp = cdp
        self._state = state
        self._tab_id = tab_id
        self._target_id = target_id
        self._visual_cursor_hook = visual_cursor_hook

    def set_visual_cursor_hook(self, hook: Optional[Callable[[float, float, str, str], None]]) -> None:
        self._visual_cursor_hook = hook

    async def _require_on_screen(self, x: float, y: float) -> None:
        """
        A mouse event outside the visible page lands on nothing yet is accepted, so the click would be reported as
        done. That happens with accessibility-only elements that pages park far off-screen (left: -10000px):
        scrolling cannot reach them. Refuse with a message that tells the agent what to do instead.
        If the viewport cannot be measured the click goes ahead, as before.
        """
        try:
            metrics = await self._cdp.send("Page.getLayoutMetrics", {})
        except Exception:
            return
        view = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
        width, height = view.get("clientWidth"), view.get("clientHeight")
        if not width or not height or (0 <= x <= width and 0 <= y <= height):
            return
        raise RuntimeError(
            f"That element is outside the visible page (at x={x:.0f}, y={y:.0f}; the page shows {width:.0f}x{height:.0f}) "
            "and scrolling did not bring it into view. It is probably a hidden accessibility label, not the real control. "
            "Look for the visible one with browser_find or browser_inspect."
        )

    async def execute(self, action: str, binding: TargetBinding, **kwargs: Any) -> Dict[str, Any]:
        """
        Execute logical click on the bound target.
        Emits mousePressed and mouseReleased as a single logical action.
        """
        if action not in ("click", "type", "scroll"):
            raise ValueError(f"SelectorClickExecutor only handles ('click', 'type', 'scroll'), received '{action}'")

        # ── Step 1: Pre-scroll verification ────────────────────────────
        fail_reason = validate_binding_integrity(
            binding, self._state, current_tab_id=self._tab_id, current_target_id=self._target_id
        )
        if fail_reason:
            logger.warning("Pre-scroll validation failed: %s", fail_reason.value)
            raise RuntimeError(f"Pre-scroll validation failed: {fail_reason.value}")

        # ── Step 2: Actuator scroll ────────────────────────────────────
        send_kw: Dict[str, Any] = {"session_id": binding.session_id} if binding.session_id else {}
        try:
            await self._cdp.send(
                "DOM.scrollIntoViewIfNeeded",
                {"backendNodeId": binding.backend_node_id},
                **send_kw,
            )
        except Exception as e:
            logger.warning("DOM.scrollIntoViewIfNeeded failed: %s", e)
            raise RuntimeError(f"Actuator scroll failed: {e}") from e

        # ── Step 3: Post-scroll re-validation ──────────────────────────
        fail_reason = validate_binding_integrity(
            binding, self._state, current_tab_id=self._tab_id, current_target_id=self._target_id
        )
        if fail_reason:
            logger.warning("Post-scroll validation failed: %s", fail_reason.value)
            raise RuntimeError(f"Post-scroll validation failed: {fail_reason.value}")

        # ── Step 4: Box model resolution via bound backendNodeId ───────
        try:
            box_res = await self._cdp.send(
                "DOM.getBoxModel",
                {"backendNodeId": binding.backend_node_id},
                **send_kw,
            )
        except Exception as e:
            logger.warning("DOM.getBoxModel failed: %s", e)
            raise RuntimeError(f"Box model resolution failed: {e}") from e

        model = box_res.get("model", {})
        border_quad = model.get("border") or model.get("content")
        if not border_quad or len(border_quad) < 8:
            raise RuntimeError(f"Invalid box model returned for backendNodeId {binding.backend_node_id}")

        # Quad points: [x1, y1, x2, y2, x3, y3, x4, y4]
        xs = [border_quad[0], border_quad[2], border_quad[4], border_quad[6]]
        ys = [border_quad[1], border_quad[3], border_quad[5], border_quad[7]]
        if binding.session_id and binding.bounding_box and binding.bounding_box.get("width", 0) > 0:
            target_x = float(binding.bounding_box["x"]) + float(binding.bounding_box["width"]) / 2.0
            target_y = float(binding.bounding_box["y"]) + float(binding.bounding_box["height"]) / 2.0
        else:
            target_x = sum(xs) / 4.0
            target_y = sum(ys) / 4.0

        await self._require_on_screen(target_x, target_y)

        # ── Step 5: Immediate pre-input re-validation ──────────────────
        fail_reason = validate_binding_integrity(
            binding, self._state, current_tab_id=self._tab_id, current_target_id=self._target_id
        )
        if fail_reason:
            logger.warning("Pre-input validation failed: %s", fail_reason.value)
            raise RuntimeError(f"Pre-input validation failed: {fail_reason.value}")

        # Calculate Segment B: authoritative validation complete → physical dispatch
        t_dispatch_mono = time.monotonic()
        val_to_dispatch_ns = int(max(0.0, t_dispatch_mono - binding.resolved_at_mono) * 1e9)

        # ── Step 6: Physical dispatch based on action ──
        if action == "click":
            button = kwargs.get("button", "left")
            clicks = kwargs.get("clicks", 1)
            buttons_mask = 1 if button == "left" else (2 if button == "right" else 4)

            if self._visual_cursor_hook:
                try:
                    self._visual_cursor_hook(target_x, target_y, button, self._tab_id)
                except Exception:
                    pass

            await self._cdp.send("Input.dispatchMouseEvent", {
                "type": "mousePressed",
                "x": target_x,
                "y": target_y,
                "button": button,
                "buttons": buttons_mask,
                "clickCount": clicks,
            })
            await self._cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased",
                "x": target_x,
                "y": target_y,
                "button": button,
                "buttons": 0,
                "clickCount": clicks,
            })

            return {
                "clicked": True,
                "x": target_x,
                "y": target_y,
                "backend_node_id": binding.backend_node_id,
                "validation_to_dispatch_ns": val_to_dispatch_ns,
            }

        elif action == "type":
            text = kwargs.get("text", "")
            clear_first = kwargs.get("clear_first", True)

            # Focus the target element
            try:
                await self._cdp.send("DOM.focus", {"backendNodeId": binding.backend_node_id}, **send_kw)
            except Exception:
                pass

            # Click to establish focus and cursor position
            await self._cdp.send("Input.dispatchMouseEvent", {
                "type": "mousePressed",
                "x": target_x,
                "y": target_y,
                "button": "left",
                "buttons": 1,
                "clickCount": 1,
            })
            await self._cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased",
                "x": target_x,
                "y": target_y,
                "button": "left",
                "buttons": 0,
                "clickCount": 1,
            })

            # Optional clear: select-all and backspace.
            # The "selectAll" editing command selects everything on every platform; Ctrl+A alone only
            # moves the caret on macOS, which made typing append to pre-filled fields.
            if clear_first:
                try:
                    await self._cdp.send("Input.dispatchKeyEvent", {
                        "type": "keyDown",
                        "windowsVirtualKeyCode": 65,
                        "modifiers": 2, # Ctrl/Cmd
                        "text": "a",
                        "unmodifiedText": "a",
                        "commands": ["selectAll"],
                    })
                    await self._cdp.send("Input.dispatchKeyEvent", {
                        "type": "keyUp",
                        "windowsVirtualKeyCode": 65,
                        "modifiers": 2,
                    })
                    await self._cdp.send("Input.dispatchKeyEvent", {
                        "type": "keyDown",
                        "windowsVirtualKeyCode": 8, # Backspace
                        "key": "Backspace",
                    })
                    await self._cdp.send("Input.dispatchKeyEvent", {
                        "type": "keyUp",
                        "windowsVirtualKeyCode": 8,
                        "key": "Backspace",
                    })
                except Exception as ce:
                    logger.warning("Error clearing input before type: %s", ce)

            # Dispatch typed text
            if text:
                await self._cdp.send("Input.insertText", {"text": text})

            # Optional submit: press Enter (search boxes, single-field forms) in the same action
            submitted = bool(kwargs.get("press_enter", False))
            if submitted:
                for key_type in ("keyDown", "keyUp"):
                    await self._cdp.send("Input.dispatchKeyEvent", {
                        "type": key_type,
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                        **({"text": "\r", "unmodifiedText": "\r"} if key_type == "keyDown" else {}),
                    })

            return {
                "typed": True,
                "submitted": submitted,
                "text": text,
                "x": target_x,
                "y": target_y,
                "backend_node_id": binding.backend_node_id,
                "validation_to_dispatch_ns": val_to_dispatch_ns,
            }

        elif action == "scroll":
            delta_x = float(kwargs.get("delta_x", 0.0))
            delta_y = float(kwargs.get("delta_y", 300.0))

            await self._cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel",
                "x": target_x,
                "y": target_y,
                "deltaX": delta_x,
                "deltaY": delta_y,
            })

            return {
                "scrolled": True,
                "delta_x": delta_x,
                "delta_y": delta_y,
                "x": target_x,
                "y": target_y,
                "backend_node_id": binding.backend_node_id,
                "validation_to_dispatch_ns": val_to_dispatch_ns,
            }

        else:
            raise ValueError(f"SelectorClickExecutor only handles ('click', 'type', 'scroll'), received '{action}'")
