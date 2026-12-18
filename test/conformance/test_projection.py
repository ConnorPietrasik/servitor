"""Conformance: content projection against REAL pi event shapes.

The unit tests drive the hub with hand-crafted frames; this one runs a
mock-router turn — thinking, a tool call, the tool's output, the final
answer — through the real pi and checks the projection on what pi
actually emits:

- a lean subscriber (the DEFAULT) receives no thinking body, no tool
  arguments, and no tool output — and the chat (prompt + answer) intact;
- a verbose subscriber (every category wanted) receives every byte that
  was published — the projection withholds, it never rewrites;
- a subscriber that names ONE call receives that call's OUTPUT — asserted on
  the frame that carries it, not on a keyword search (the mock's marker is
  in the call's args too, so a search would pass on the args alone); naming
  a call the run never made buys nothing, and neither name buys the thinking
  (one call named and the rest of the run's outputs sized is pinned
  root-free in test/unit/test_content_projection.py);
- the ring replays the bodies to a later verbose subscriber: projecting
  at delivery left the full events in place.

Root is required like the rest of the suite (real pi + setuid spawn).
"""
from __future__ import annotations

import asyncio
import json

from app.api.content import CATS, CONTENT
from app.api.sse import SseHub, stream_events

# the mock router's default turn: thinking text on BOTH model responses,
# a bash call whose args AND output carry the tool marker
THINKING_MARKER = "Mock reasoning"
TOOL_MARKER = "servitor-mock-tool-ran"
PROMPT = "CODEWORD: projection-lean-check"
FINAL_TEXT = "DONE: tool output processed."  # the router's default


async def _drain(hub: SseHub, want: frozenset[str]) -> list[tuple[str, dict, int]]:
    """Everything the ring holds, as this subscriber receives it."""
    sub, replay, gap = hub.subscribe(after_id=0)
    assert gap is False

    async def never() -> bool:
        return False

    gen = stream_events(hub, sub, 0, replay, gap, never, 15, None, want)
    out = []
    try:
        while True:
            name, data, eid = await asyncio.wait_for(anext(gen), 1)
            out.append((name, json.loads(data), int(eid)))
    except asyncio.TimeoutError:
        pass  # the ring is exhausted; the generator now waits for more
    finally:
        await gen.aclose()
    return out


def _blob(frames: list[tuple[str, dict, int]]) -> str:
    return "\n".join(json.dumps(d, sort_keys=True) for _n, d, _i in frames)


async def test_projection_on_real_pi_events(harness):
    live = await harness.start_session()
    try:
        await harness.prompt_and_settle(live, PROMPT)
        assert live.events, "the run produced no events at all"

        # the app's own wiring: every driver record lands on a hub with the
        # content policy; the projection is delivery-only
        hub = SseHub(live.session_id, projection=CONTENT)
        for rec in live.events:
            hub.publish(str(rec.get("type", "event")), rec)

        lean = _blob(await _drain(hub, frozenset()))
        full = _blob(await _drain(hub, frozenset(CATS)))

        # control: the run really carried the bodies
        assert THINKING_MARKER in full, "no thinking body in the run at all"
        assert TOOL_MARKER in full, "no tool args/output in the run at all"
        # the lean default pays for neither body class — no leak through
        # any field the walk does not know
        assert THINKING_MARKER not in lean, "thinking body reached a lean subscriber"
        assert TOOL_MARKER not in lean, "tool args/output reached a lean subscriber"
        # the chat — the prompt and the answer — is never projected
        assert PROMPT in lean
        assert FINAL_TEXT in lean

        # one call, named: the granularity a human clicks. The OUTPUT is
        # the assertion — a keyword search over the whole blob would be
        # satisfied by the call's ARGS, which carry the same marker, and so
        # would pass even if per-call outputs were broken.
        call_ids = [
            rec["toolCallId"]
            for rec in live.events
            if rec.get("type") == "tool_execution_end" and rec.get("toolCallId")
        ]
        assert call_ids, "the run executed no tool call to name"
        mine = await _drain(hub, frozenset({f"tool:{call_ids[0]}"}))
        theirs = await _drain(hub, frozenset({"tool:not-a-call"}))
        named, stranger = _blob(mine), _blob(theirs)
        assert TOOL_MARKER in named, "the named call's args did not ride"
        assert TOOL_MARKER not in stranger, "an unnamed run leaked a tool body"
        assert THINKING_MARKER not in named, "naming a call bought the thinking"
        assert THINKING_MARKER not in stranger
        # and the frame that owns the OUTPUT says so field by field — the
        # args are not the proof
        ends = [f for f in mine if f[0] == "tool_execution_end"]
        assert ends, "the named run carried no tool_execution_end"
        assert TOOL_MARKER in _blob(ends), "the named call's OUTPUT did not ride"
        their_ends = [f for f in theirs if f[0] == "tool_execution_end"]
        assert their_ends, "the stranger's run carried no tool_execution_end"
        for _n, d, _i in their_ends:
            # withheld, not silently absent: the size is the claim
            assert d.get("result") == {} and d.get("result_omitted") is True, d
        # and the prompt/answer are the chat either way
        assert PROMPT in named and FINAL_TEXT in named
    finally:
        await harness.release(live)
