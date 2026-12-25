"""One-shot browser-level CDP calls for the human's resize acts.

Design contract
---------------
- **Driving, not watching.** This is the opposite pole from
  ``app/iso/screencast.py``: that client observes and never sends input;
  this one moves the window, at the human's explicit request. Keep them
  apart — a resize must never ride the watcher's connection, and the
  watcher must never gain a verb.
- **One call, one connection.** A resize is an explicit act, not a stream:
  open the browser-level DevTools socket, make the call(s), verify, close.
  No state is kept between calls, so a failed call leaves nothing behind
  and a dead browser is just a failed connect.
- **The endpoint is never caller-supplied.** The websocket URL is
  resolved through ``app/iso/devtools.py`` (shared with the watcher)
  and checked against the plan's host and port before use — a resize
  must not be pointed at another slot's browser by the very endpoint
  it is asking to be driven.
- **Window bounds only.** ``Browser.setWindowBounds`` moves the OS
  window; nothing here emulates a viewport, injects input, or navigates.
"""
from __future__ import annotations

import asyncio
import json
import logging

from websockets.asyncio.client import connect as ws_connect

from app.iso.browser import BrowserPlan
from app.iso.devtools import browser_ws_url as _browser_ws_url

log = logging.getLogger("servitor.cdp")


class BoundsMismatch(RuntimeError):
    """CDP accepted a dimension set but the read-back disagrees with it.

    Distinct from a transport/CDP error and from a ``windowState``
    mismatch: the set landed and the window still did not take the
    size. ``got`` is the bounds the window actually reported.

    Not a ceiling detector. On the WM-less Xvfb this stack runs on,
    Chromium neither clamps a set to the display nor reports a clamp (it
    assumes the request goes through — upstream ``X11Window``), so an
    off-screen window reads back at the size that was asked for and this
    never raises. The pool therefore judges a resize against the
    framebuffer, and uses this type only as the fallback for a stack whose
    geometry cannot be resolved at all — and only when a dimension was
    clamped *down* (``got`` smaller than the request), the one shape that
    argues the display is smaller than asked. A read-back larger than the
    request is a floor (Chromium's minimum window size), not display
    evidence, so it is refused like every other failure: the stack and its
    tabs stay up."""

    def __init__(self, message: str, *, got: dict):
        super().__init__(message)
        self.got = got


async def _call(plan: BrowserPlan, method: str, params: dict | None = None,
                timeout: float = 10.0) -> dict:
    """One browser-level CDP round trip over a fresh connection.

    Read until *our* response (``id`` 1): CDP interleaves unsolicited
    events (``method``, no ``id``) on the same socket, so the first frame
    is not guaranteed to be the answer — an event mistaken for a result
    would read as an empty success."""
    ws_url = await asyncio.to_thread(_browser_ws_url, plan)
    async with ws_connect(ws_url, open_timeout=5, ping_interval=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": method, **({"params": params} if params else {})}))

        async def _await_response() -> dict:
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    return msg

        msg = await asyncio.wait_for(_await_response(), timeout)
    if msg.get("error"):
        raise RuntimeError(f"{method}: {msg['error']}")
    return msg.get("result") or {}


async def _window_id(plan: BrowserPlan) -> int:
    """The window holding this browser's first page tab."""
    doc = await _call(plan, "Target.getTargets")
    pages = [t for t in (doc or {}).get("targetInfos", []) if t.get("type") == "page"]
    if not pages:
        raise RuntimeError(f"{plan.slot}: no page tab to resize")
    info = await _call(
        plan, "Browser.getWindowForTarget", {"targetId": str(pages[0]["targetId"])}
    )
    window_id = (info or {}).get("windowId")
    if window_id is None:
        raise RuntimeError(f"{plan.slot}: DevTools reported no window for the page tab")
    return int(window_id)


def _bounds_dict(raw: dict | None) -> dict | None:
    if not raw:
        return None
    try:
        return {
            "width": int(raw["width"]),
            "height": int(raw["height"]),
            "windowState": str(raw.get("windowState") or "normal"),
        }
    except (KeyError, TypeError, ValueError):
        return None


async def get_window_bounds(plan: BrowserPlan) -> dict | None:
    """The main window's live bounds, or None when CDP does not answer.

    A meter, not a gate: a status fetch must not fail because the browser
    would not answer one more call."""
    try:
        window_id = await _window_id(plan)
        raw = await _call(plan, "Browser.getWindowBounds", {"windowId": window_id})
    except Exception as e:
        log.debug("window bounds on %s failed: %s", plan.slot, e)
        return None
    return _bounds_dict((raw or {}).get("bounds"))


async def set_window_bounds(plan: BrowserPlan, bounds: dict) -> dict:
    """Apply bounds (``windowState`` alone, or dimensions alone — CDP
    forbids combining them) and return the verified bounds.

    Verified means the read-back agrees with what was asked: a set
    CDP accepted but ignored (dimensions on a maximized window, a
    state a window manager would have kept) reads back as the old
    window, and that is a failure, not a success with the wrong size
    dressed up as the requested one. A dimension mismatch raises
    :class:`BoundsMismatch`; a state mismatch or an unreadable
    read-back raises a plain ``RuntimeError``."""
    window_id = await _window_id(plan)
    await _call(plan, "Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds})
    got = await get_window_bounds(plan)
    if got is None:
        raise RuntimeError(f"{plan.slot}: window bounds unreadable after resize")
    if "width" in bounds and got["width"] != bounds["width"]:
        raise BoundsMismatch(
            f"{plan.slot}: window did not take width {bounds['width']} "
            f"(reported {got['width']}x{got['height']} {got['windowState']})",
            got=got,
        )
    if "height" in bounds and got["height"] != bounds["height"]:
        raise BoundsMismatch(
            f"{plan.slot}: window did not take height {bounds['height']} "
            f"(reported {got['width']}x{got['height']} {got['windowState']})",
            got=got,
        )
    if "windowState" in bounds and got["windowState"] != bounds["windowState"]:
        raise RuntimeError(
            f"{plan.slot}: window did not take state {bounds['windowState']} "
            f"(reported {got['width']}x{got['height']} {got['windowState']})"
        )
    return got


async def set_window_size(plan: BrowserPlan, width: int, height: int) -> dict:
    """Resize the main window to width×height, un-maximizing first if
    needed (a maximized window ignores dimensions).

    The pre-read is a gate here, not a meter: an unreadable current
    state must fail the call, because proceeding without it would set
    dimensions on a possibly maximized window and mistake the ignored
    set for a resize (or, above, for evidence the display is too
    small). A dimension mismatch on the final set raises
    :class:`BoundsMismatch`; the un-maximize step's state mismatch
    stays a plain ``RuntimeError``."""
    current = await get_window_bounds(plan)
    if current is None:
        raise RuntimeError(f"{plan.slot}: window bounds unreadable before resize")
    if current["windowState"] in ("maximized", "fullscreen", "minimized"):
        await set_window_bounds(plan, {"windowState": "normal"})
    return await set_window_bounds(
        plan, {"left": 0, "top": 0, "width": int(width), "height": int(height)}
    )


async def maximize_window(plan: BrowserPlan) -> dict:
    """Restore the main window to fill its display."""
    return await set_window_bounds(plan, {"windowState": "maximized"})
