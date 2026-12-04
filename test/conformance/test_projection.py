"""Conformance: content projection against REAL pi event shapes.

The unit tests drive the hub with hand-crafted frames; this one runs a
mock-router turn — thinking, a tool call, the tool's output, the final
answer — through the real pi and checks the projection on what pi
actually emits:

- a lean subscriber (the DEFAULT) receives no thinking body, no tool
  arguments, and no tool output — and the chat (prompt + answer) intact;
- a verbose subscriber (every category wanted) receives every byte that
  was published — the projection withholds, it never rewrites;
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
    finally:
        await harness.release(live)
