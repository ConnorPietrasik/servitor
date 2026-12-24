"""Unit: the one-shot driving CDP client (``app/iso/cdp.py``).

The wire contract — that ``_call`` waits for *its* response and never
mistakes an interleaved event for an answer — and the window verbs'
verification: a set CDP accepted but ignored, or a resize whose
current state cannot be read, is a failure, not a success reporting
the old window. The pool tests cover the resize judgement above them.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.iso import cdp as cdp_mod

PLAN = SimpleNamespace(slot="slot1", cdp_url="http://loopback:9301")


class _FakeWs:
    """A websocket that replays canned frames and records what was sent."""

    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        if not self._frames:
            await asyncio.sleep(60)  # nothing more coming: the timeout's job
        return self._frames.pop(0)


def _patch_ws(monkeypatch, frames):
    ws = _FakeWs(frames)
    monkeypatch.setattr(
        cdp_mod, "_browser_ws_url", lambda plan: "ws://loopback/devtools/browser/fake"
    )
    monkeypatch.setattr(cdp_mod, "ws_connect", lambda *a, **k: ws)
    return ws


async def test_call_waits_for_its_own_response_past_events(monkeypatch):
    ws = _patch_ws(monkeypatch, [
        json.dumps({"method": "Target.targetCreated", "params": {}}),
        json.dumps({"id": 1, "result": {"windowId": 7}}),
    ])
    assert await cdp_mod._call(PLAN, "Browser.getWindowBounds", {"windowId": 3}) == {
        "windowId": 7
    }
    assert ws.sent == [
        {"id": 1, "method": "Browser.getWindowBounds", "params": {"windowId": 3}}
    ]


async def test_call_ignores_responses_for_other_ids(monkeypatch):
    _patch_ws(monkeypatch, [
        json.dumps({"id": 99, "result": {"stale": True}}),
        json.dumps({"id": 1, "result": {"fresh": True}}),
    ])
    assert await cdp_mod._call(PLAN, "Target.getTargets") == {"fresh": True}


async def test_call_raises_on_an_error_response(monkeypatch):
    _patch_ws(monkeypatch, [
        json.dumps({"id": 1, "error": {"code": -32601, "message": "nope"}})
    ])
    with pytest.raises(RuntimeError, match="Target.getTargets"):
        await cdp_mod._call(PLAN, "Target.getTargets")


async def test_call_times_out_when_only_events_arrive(monkeypatch):
    _patch_ws(monkeypatch, [
        json.dumps({"method": "Target.targetCreated", "params": {}})
    ])
    with pytest.raises(asyncio.TimeoutError):
        await cdp_mod._call(PLAN, "Target.getTargets", timeout=0.05)


def _scripted_call(monkeypatch, bounds):
    """A ``_call`` that answers getWindowBounds from ``bounds`` and
    records every call; the set itself always answers empty."""
    calls = []

    async def fake_call(plan, method, params=None, timeout=10.0):
        calls.append((method, params))
        if method == "Browser.getWindowBounds":
            return {"bounds": bounds}
        return {}

    monkeypatch.setattr(cdp_mod, "_window_id", lambda plan: asyncio.sleep(0, result=7))
    monkeypatch.setattr(cdp_mod, "_call", fake_call)
    return calls


async def test_set_window_bounds_rejects_a_set_the_readback_disagrees_with(monkeypatch):
    # CDP accepted the set but the window stayed at the guessed size:
    # that is a failure, not a success reporting 1050x1004 as 1920x1080.
    # A dimension mismatch is BoundsMismatch — the pool's resize reads
    # that type (and only that type) as display-too-small evidence.
    _scripted_call(monkeypatch, {"width": 1050, "height": 1004,
                                 "windowState": "maximized"})
    with pytest.raises(cdp_mod.BoundsMismatch, match="did not take") as ei:
        await cdp_mod.set_window_bounds(
            PLAN, {"left": 0, "top": 0, "width": 1920, "height": 1080})
    assert ei.value.got == {"width": 1050, "height": 1004,
                            "windowState": "maximized"}


async def test_set_window_bounds_rejects_an_ignored_state(monkeypatch):
    # A state mismatch is a plain RuntimeError, not BoundsMismatch:
    # an un-maximize the window manager would have kept is not
    # evidence the display is too small for a dimension set.
    _scripted_call(monkeypatch, {"width": 800, "height": 600,
                                 "windowState": "normal"})
    with pytest.raises(RuntimeError, match="did not take state") as ei:
        await cdp_mod.set_window_bounds(PLAN, {"windowState": "maximized"})
    assert not isinstance(ei.value, cdp_mod.BoundsMismatch)


async def test_set_window_bounds_returns_the_verified_bounds(monkeypatch):
    calls = _scripted_call(monkeypatch, {"width": 1920, "height": 1080,
                                         "windowState": "normal"})
    assert await cdp_mod.set_window_bounds(
        PLAN, {"left": 0, "top": 0, "width": 1920, "height": 1080}) == {
        "width": 1920, "height": 1080, "windowState": "normal"}
    assert calls[0] == ("Browser.setWindowBounds",
                        {"windowId": 7, "bounds": {"left": 0, "top": 0,
                                                   "width": 1920, "height": 1080}})


async def test_set_window_size_fails_when_the_current_bounds_are_unreadable(monkeypatch):
    # Proceeding without the pre-read would set dimensions on a possibly
    # maximized window and mistake the ignored set for a resize.
    sets = []

    async def fake_get(plan):
        return None

    async def fake_set(plan, bounds):
        sets.append(bounds)
        return bounds

    monkeypatch.setattr(cdp_mod, "get_window_bounds", fake_get)
    monkeypatch.setattr(cdp_mod, "set_window_bounds", fake_set)
    with pytest.raises(RuntimeError, match="unreadable before resize"):
        await cdp_mod.set_window_size(PLAN, 800, 600)
    assert sets == []


async def test_set_window_size_unmaximizes_first(monkeypatch):
    sets = []

    async def fake_get(plan):
        return {"width": 1050, "height": 1004, "windowState": "maximized"}

    async def fake_set(plan, bounds):
        sets.append(bounds)
        return {"width": bounds.get("width", 800),
                "height": bounds.get("height", 600),
                "windowState": bounds.get("windowState", "normal")}

    monkeypatch.setattr(cdp_mod, "get_window_bounds", fake_get)
    monkeypatch.setattr(cdp_mod, "set_window_bounds", fake_set)
    await cdp_mod.set_window_size(PLAN, 800, 600)
    assert sets == [{"windowState": "normal"},
                    {"left": 0, "top": 0, "width": 800, "height": 600}]
