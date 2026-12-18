"""Content projection: what a subscriber did not ask for is not sent.

The per-session stream and the message snapshot default lean; a body rides
only for what ``?want=`` names — a category (``thinking``, ``tools``,
``compaction``), one ``tool:<toolCallId>`` whose bodies are on screen, or
one ``think:<entryId>`` whose reasoning is.
The tests hold three properties: a lean subscriber pays nothing (body-only
frames are dropped, mixed frames arrive with the body reduced to its size);
projection never touches position (the ring keeps full events, the cursor
advances over dropped frames, a verbose subscriber still gets the original
bytes); and the text of the conversation is never projected — that is the
chat.

Root-free: the hub and ``stream_events`` are driven directly; the routes
are wired against a fake lifecycle.
"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.api.app as app_mod
from app.api.app import build_app
from app.api.content import (
    CATS,
    CALL_PREFIX,
    CONTENT,
    Heavy,
    image_meters,
    image_rows,
    keeper,
    parse_want,
    project_message,
    project_messages,
    split_want,
)
from app.api.sse import PROJECTIONS_PER_EVENT, SseHub, stream_events
from app.api.transcript import entry_to_message
from app.lifecycle import Lifecycle

INDEX = "<html>index</html>\n"

THINKING_DELTA = {
    "type": "message_update",
    "usage": {"output": 3},
    "assistantMessageEvent": {
        "type": "thinking_delta", "contentIndex": 0, "delta": "pondering at length",
    },
}
THINKING_END = {
    "type": "message_update",
    "assistantMessageEvent": {
        "type": "thinking_end", "contentIndex": 0, "content": "pondered at length",
    },
}
TEXT_DELTA = {
    "type": "message_update",
    "assistantMessageEvent": {
        "type": "text_delta", "contentIndex": 1, "delta": "the answer",
    },
}
TOOLCALL_DELTA = {
    "type": "message_update",
    "assistantMessageEvent": {
        "type": "toolcall_delta", "contentIndex": 2, "delta": '{"path": "/x"}',
    },
}
TOOL_EXEC_END = {
    "type": "tool_execution_end", "toolCallId": "t1", "toolName": "read",
    "result": {"content": [{"type": "text", "text": "a very large file"}]},
    "isError": False, "durationMs": 7,
}
MESSAGE_END = {
    "type": "message_end",
    "message": {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "the thought", "thinkingSignature": "SIG"},
        {"type": "text", "text": "the answer"},
        {"type": "toolCall", "id": "t1", "name": "read",
         "arguments": {"path": "/x", "offset": 0}},
    ]},
}


def red(record, want):
    """``redact`` as the wire reads it: a want is a decision's input."""
    return CONTENT.redact(record, keeper(want))


def _publish_all(hub: SseHub) -> None:
    for rec in (
        THINKING_DELTA, TEXT_DELTA, TOOLCALL_DELTA, THINKING_END,
        TOOL_EXEC_END, MESSAGE_END,
    ):
        hub.publish(str(rec["type"]), rec)


async def _drain(hub: SseHub, want: frozenset[str]) -> list[tuple[str, dict, int]]:
    """Everything the ring holds, as this subscriber receives it."""
    sub, replay, gap = hub.subscribe(after_id=0)
    assert gap is False

    async def never() -> bool:
        return False

    gen = stream_events(
        hub, sub, 0, replay, gap, never, 15, None, want,
    )
    out = []
    try:
        while True:
            name, data, eid = await asyncio.wait_for(anext(gen), 1)
            out.append((name, json.loads(data), int(eid)))
    except asyncio.TimeoutError:
        pass  # the ring is exhausted; the generator is now waiting for more
    finally:
        await gen.aclose()
    return out


def _collect(hub: SseHub, want: frozenset[str]):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_drain(hub, want))
    finally:
        loop.close()


# ---- the stream ------------------------------------------------------ #


def test_lean_stream_sends_no_bodies_and_drops_delta_frames():
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    frames = _collect(hub, frozenset())
    names = [f[0] for f in frames]
    # the two delta frames (ids 1 and 3) whose whole payload was a body are
    # not on the wire at all; everything that also carries control content
    # arrives, redacted
    assert names == [
        "message_update", "message_update", "tool_execution_end", "message_end",
    ]
    lean_thinking_end = frames[1][1]["assistantMessageEvent"]
    assert lean_thinking_end["content"] == ""
    assert lean_thinking_end["content_chars"] == len("pondered at length")
    assert lean_thinking_end["content_omitted"] is True
    # the tool's status survives; its output is a size — the extracted
    # text's length (the same bytes the snapshot sizes), not the envelope's
    end = frames[2][1]
    assert end["isError"] is False and end["durationMs"] == 7
    assert end["result"] == {} and end["result_omitted"] is True
    assert end["result_chars"] == len("a very large file")


def test_text_always_arrives_intact():
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    frames = _collect(hub, frozenset())
    assert frames[0][1]["assistantMessageEvent"]["delta"] == "the answer"
    end = frames[-1][1]
    parts = end["message"]["content"]
    assert [p.get("text") for p in parts if p.get("type") == "text"] == [
        "the answer"
    ]


def test_lean_keeps_the_cursor_across_dropped_frames():
    """A dropped frame is consumed exactly like a delivered one: position
    counts every event, projected or not — or resume would land in the
    wrong place."""
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    lean = _collect(hub, frozenset())
    assert [f[2] for f in lean] == [2, 4, 5, 6]  # 1 and 3 were dropped


def test_verbose_subscriber_gets_every_byte_it_asked_for():
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    full = _collect(hub, frozenset({"thinking", "tools"}))
    published = [THINKING_DELTA, TEXT_DELTA, TOOLCALL_DELTA, THINKING_END,
                 TOOL_EXEC_END, MESSAGE_END]
    assert [f[1] for f in full] == published
    assert [f[2] for f in full] == [1, 2, 3, 4, 5, 6]


def test_one_hub_serves_a_lean_and_a_watching_subscriber():
    """Two projections, one ring: one subscriber's expand must not cost the
    other its bandwidth."""
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    lean = _collect(hub, frozenset())
    full = _collect(hub, frozenset({"thinking"}))
    assert [f[2] for f in lean] == [2, 4, 5, 6]
    # the thinking subscriber gets the reasoning frames; the tool bodies it
    # did not ask for are projected out of them
    assert [f[2] for f in full] == [1, 2, 4, 5, 6]
    assert full[0][1]["assistantMessageEvent"]["delta"] == "pondering at length"
    msg_end = full[-1][1]["message"]["content"]
    assert [p for p in msg_end if p["type"] == "toolCall"][0]["arguments"] == {}
    # the ring still holds the full event: projection happened at delivery,
    # not in the buffer
    both = _collect(hub, frozenset({"thinking", "tools"}))
    end = both[-1][1]["message"]["content"]
    assert [p for p in end if p["type"] == "thinking"][0]["thinking"] == "the thought"
    assert [p for p in end if p["type"] == "toolCall"][0]["arguments"] == {
        "path": "/x", "offset": 0,
    }


def test_thinking_only_projection_leaves_tool_content_projected():
    hub = SseHub("s1", projection=CONTENT)
    _publish_all(hub)
    frames = _collect(hub, frozenset({"thinking"}))
    parts = frames[-1][1]["message"]["content"]
    thinking = [p for p in parts if p.get("type") == "thinking"][0]
    call = [p for p in parts if p.get("type") == "toolCall"][0]
    assert thinking["thinking"] == "the thought"
    assert thinking["thinkingSignature"] == "SIG"
    assert call["arguments"] == {} and call["arguments_omitted"] is True
    assert call["arguments_chars"] == len(
        json.dumps({"path": "/x", "offset": 0}, separators=(",", ":"))
    )


def test_untouched_events_are_delivered_verbatim_under_any_projection():
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("files_changed", {"added": ["a.txt"]})
    hub.publish("agent_settled", {"aborted": False})
    for want in (frozenset(), frozenset({"tools"})):
        frames = _collect(hub, want)
        assert [f[1] for f in frames] == [
            {"added": ["a.txt"]}, {"aborted": False},
        ]


# ---- the snapshot ---------------------------------------------------- #


def test_project_message_marks_sizes_not_bodies():
    row = {
        "id": "e1", "role": "assistant", "text": "the answer",
        "thinking": "the thought", "thinking_signature": "SIG",
        "tool_calls": [{"id": "t1", "name": "read", "arguments": {"path": "/x"}}],
    }
    lean = project_message(row, frozenset())
    assert lean["text"] == "the answer"
    assert lean["thinking"] == "" and lean["thinking_signature"] == ""
    assert lean["thinking_chars"] == len("the thought")
    assert lean["thinking_omitted"] is True
    assert lean["tool_calls"][0]["arguments"] == {}
    assert lean["tool_calls"][0]["arguments_omitted"] is True
    assert project_message(row, frozenset({"thinking", "tools"})) == row
    # a lean tool_result row says how big the output was
    out = project_message(
        {"id": "e2", "role": "tool_result", "result": "x" * 90, "tool_calls": []},
        frozenset(),
    )
    assert out["result"] == "" and out["result_chars"] == 90


def test_the_branch_form_projects_every_row_by_one_read_of_the_ask():
    """The ask is read once per BRANCH, not once per row — the two forms must
    not disagree about a single row."""
    rows = [
        {"id": "e1", "role": "assistant", "text": "a", "thinking": "t" * 40,
         "thinking_signature": "SIG", "tool_calls": []},
        {"id": "e2", "role": "user", "text": "b", "thinking": "",
         "thinking_signature": "", "tool_calls": []},
    ]
    for want in (frozenset(), frozenset({"thinking"}), frozenset({"think:e1"})):
        assert project_messages(rows, want) == [
            project_message(r, want) for r in rows
        ]


def test_parse_want():
    assert parse_want([]) == frozenset()
    assert parse_want(["tools", "thinking"]) == frozenset({"thinking", "tools"})
    assert parse_want(["compaction"]) == frozenset({"compaction"})
    with pytest.raises(ValueError):
        parse_want(["reasoning"])
    # a blank entry asks for nothing — a client that renders `?want=${x}` with
    # an empty x degrades to lean instead of failing the request
    assert parse_want([""]) == frozenset()
    assert parse_want(["", "tools"]) == frozenset({"tools"})
    # one parameter per entry, so an entry is NEVER split or trimmed: a call
    # id carrying a comma is one entry, not two, and nothing else in the
    # request fails
    assert parse_want(["tool:a,b"]) == frozenset({"tool:a,b"})
    assert parse_want(["tool:a&b=c#d"]) == frozenset({"tool:a&b=c#d"})
    assert parse_want(["tool:t1 ", "tool: t2"]) == frozenset(
        {"tool:t1 ", "tool: t2"}
    )
    # a comma-joined list is two asks in one parameter, which no entry can be:
    # 400 whichever order they arrive in, never one side silently dropped
    with pytest.raises(ValueError):
        parse_want(["thinking,tools"])
    with pytest.raises(ValueError):
        parse_want(["tools,thinking"])


def test_mixed_frames_keep_the_chat_and_project_the_bodies():
    """turn_end / agent_end carry the whole run: a lean subscriber gets the
    chat (user prompt, assistant answer) byte-exact and only the thinking
    and tool bodies withheld — the walk matches field names, and chat text
    must never ride under one of them."""
    turn_end = {
        "type": "turn_end",
        "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "T" * 500,
             "thinkingSignature": "S"},
            {"type": "text", "text": "the answer"},
        ]},
        "toolResults": [{"role": "toolResult", "toolCallId": "t1",
                         "toolName": "bash", "isError": False,
                         "content": [{"type": "text", "text": "O" * 500}]}],
    }
    lean = red(turn_end, frozenset())
    parts = lean["message"]["content"]
    assert parts[0]["thinking"] == "" and parts[0]["thinking_chars"] == 500
    assert parts[0]["thinking_omitted"] is True
    assert parts[1]["text"] == "the answer"
    assert lean["toolResults"][0]["content"] == {}
    assert lean["toolResults"][0]["content_chars"] == 500

    user_end = {"type": "message_end",
                "message": {"role": "user", "content": "do the thing"}}
    assert (red(user_end, frozenset())["message"]["content"]
            == "do the thing")

    run = {"type": "agent_end", "willRetry": False, "messages": [
        {"role": "user", "content": "do the thing"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "T" * 100},
            {"type": "text", "text": "the answer"}]},
        {"role": "toolResult", "toolCallId": "t1", "toolName": "bash",
         "isError": False,
         "content": [{"type": "text", "text": "O" * 100}]}],
    }
    lean_run = red(run, frozenset())
    assert lean_run["messages"][0]["content"] == "do the thing"
    assert lean_run["messages"][1]["content"][1]["text"] == "the answer"
    assert lean_run["messages"][1]["content"][0]["thinking"] == ""
    assert lean_run["messages"][2]["content"] == {}


# ---- the snapshot: the REAL flat shape ------------------------------- #


def _entry(message: dict) -> dict:
    return {"id": "e1", "parentId": "e0", "type": "message", "message": message}


def test_snapshot_projection_withholds_the_duplicated_tool_output():
    """entry_to_message puts a toolResult's output in BOTH `text` and
    `result` — a lean snapshot must withhold it from both, or the
    reattach base still pays for every tool output in the branch."""
    for content in ("X" * 9000, [{"type": "text", "text": "Y" * 9000}]):
        flat = entry_to_message(_entry({
            "role": "toolResult", "toolCallId": "t1", "toolName": "bash",
            "isError": False, "content": content,
        }))
        assert flat["text"] and flat["result"]  # the duplication itself
        lean = project_message(flat, frozenset())
        assert lean["text"] == "" and lean["result"] == ""
        assert lean["result_chars"] == len(flat["result"])
        assert lean["result_omitted"] is True
        full = project_message(flat, frozenset(CATS))
        assert full["text"] == flat["text"] and full["result"] == flat["result"]


def test_snapshot_projection_leaves_chat_text_untouched():
    """The snapshot's other half of the same promise: thinking and tool
    args withheld, the answer byte-exact, and a full want reproduces the
    flat row verbatim."""
    flat = entry_to_message(_entry({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "T" * 100, "thinkingSignature": "S"},
        {"type": "text", "text": "the answer"},
        {"type": "toolCall", "id": "t1", "name": "read",
         "arguments": {"path": "/x"}},
    ]}))
    lean = project_message(flat, frozenset())
    assert lean["text"] == "the answer"
    assert lean["thinking"] == "" and lean["thinking_chars"] == 100
    assert lean["thinking_omitted"] is True
    assert lean["tool_calls"][0]["arguments"] == {}
    assert lean["tool_calls"][0]["arguments_omitted"] is True
    assert project_message(flat, frozenset(CATS)) == flat


def test_snapshot_projection_of_a_user_row_is_verbatim():
    flat = entry_to_message(_entry({"role": "user", "content": "do the thing"}))
    assert project_message(flat, frozenset()) == flat


def test_blocks_manifest_keeps_the_content_parts_order():
    """`blocks` is the order manifest: one entry per content part, in pi's
    part order; per-kind chars tile the accumulators exactly, and the
    projection never reorders or re-sizes it."""
    flat = entry_to_message(_entry({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "ponder", "thinkingSignature": "S"},
        {"type": "toolCall", "id": "t1", "name": "read",
         "arguments": {"path": "/x"}},
        {"type": "text", "text": "the answer"},
        {"type": "thinking", "thinking": "ponder more"},
    ]}))
    assert flat["blocks"] == [
        {"kind": "thinking", "chars": 6},
        {"kind": "tool"},
        {"kind": "text", "chars": 10},
        {"kind": "thinking", "chars": 11},
    ]
    # the coverage contract: per-kind chars tile the accumulators exactly
    assert sum(b["chars"] for b in flat["blocks"] if b["kind"] == "text") \
        == len(flat["text"])
    assert sum(b["chars"] for b in flat["blocks"] if b["kind"] == "thinking") \
        == len(flat["thinking"])
    assert sum(1 for b in flat["blocks"] if b["kind"] == "tool") \
        == len(flat["tool_calls"])
    for want in (frozenset(), frozenset(CATS)):
        assert project_message(flat, want)["blocks"] == flat["blocks"]


def test_only_assistant_rows_carry_the_blocks_manifest():
    """The manifest is an assistant message's render order — the only
    role whose parts interleave; other roles pay no ordering bytes."""
    user = entry_to_message(_entry({"role": "user", "content": "go"}))
    assert "blocks" not in user
    tool_res = entry_to_message(_entry({
        "role": "toolResult", "toolCallId": "t1", "toolName": "read",
        "content": [{"type": "text", "text": "the file"}],
    }))
    assert "blocks" not in tool_res
    # an assistant row with no content parts carries no manifest either
    empty = entry_to_message(_entry({"role": "assistant", "content": []}))
    assert "blocks" not in empty


# ---- the compaction summary ------------------------------------------ #


COMPACT_END = {
    "type": "compaction_end",
    "reason": "threshold",
    "result": {
        "summary": "The run inspected the repo, then fixed the test.",
        "firstKeptEntryId": "e3",
        "tokensBefore": 50000,
    },
    "aborted": False,
    "willRetry": False,
}


def test_compaction_summary_is_projected():
    """The summary is a body like the others: withheld by default (with
    size), whole when asked; the event's control content always rides."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("compaction_end", COMPACT_END)
    lean = _collect(hub, frozenset())[0][1]
    assert lean["result"]["summary"] == ""
    assert lean["result"]["summary_chars"] == len(COMPACT_END["result"]["summary"])
    assert lean["result"]["summary_omitted"] is True
    # the marker and the control fields are never projected
    assert lean["result"]["firstKeptEntryId"] == "e3"
    assert lean["result"]["tokensBefore"] == 50000
    assert lean["aborted"] is False and lean["willRetry"] is False
    mid = _collect(hub, frozenset({"compaction"}))[0][1]
    assert mid["result"]["summary"] == COMPACT_END["result"]["summary"]
    assert "summary_chars" not in mid["result"]
    # a full want is byte-identical to the published record
    assert _collect(hub, frozenset(CATS))[0][1] == COMPACT_END


def test_compaction_row_rides_the_snapshot():
    """A compaction entry is a row on the reattach base: the marker always
    arrives (the transcript's position), the summary only when asked."""
    branch = [
        _entry({"role": "user", "content": "go"}),
        {
            "id": "c1", "parentId": "e1", "type": "compaction",
            "summary": "S" * 120, "firstKeptEntryId": "e1",
            "tokensBefore": 42000,
        },
        _entry({"role": "assistant", "content": "done"}),
    ]
    lean = Lifecycle._branch_messages(branch, frozenset())
    row = lean[1]
    assert row["role"] == "compaction" and row["id"] == "c1"
    assert row["summary"] == "" and row["summary_chars"] == 120
    assert row["summary_omitted"] is True and row["tokens_before"] == 42000
    # the neighbours are untouched
    assert lean[0]["text"] == "go" and lean[2]["text"] == "done"
    full = Lifecycle._branch_messages(branch, frozenset(CATS))
    assert full[1]["summary"] == "S" * 120
    assert "summary_chars" not in full[1] and "summary_omitted" not in full[1]


def test_stream_and_snapshot_size_the_same_output():
    """The same tool output reports the same size on the wire and on the
    reattach base — the UI shows the number next to the body it will load,
    and a re-attach swaps one source for the other. The stream sees the
    {content: [...]} envelope; the snapshot sees the extracted text."""
    text = "O" * 37
    rec = {
        "type": "tool_execution_end", "toolCallId": "t1", "toolName": "bash",
        "result": {"content": [{"type": "text", "text": text}], "details": {}},
        "isError": False,
    }
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", rec)
    wire = _collect(hub, frozenset())[0][1]
    flat = entry_to_message(_entry({
        "role": "toolResult", "toolCallId": "t1", "toolName": "bash",
        "isError": False, "content": [{"type": "text", "text": text}],
    }))
    snap = project_message(flat, frozenset())
    assert wire["result_chars"] == snap["result_chars"] == len(text)


# ---- atomic bodies: a kept body is never re-classified --------------- #


def test_nested_body_named_keys_in_a_kept_body_pass_through():
    """A body's value is atomic: with the category wanted, its contents are
    returned verbatim, NOT re-walked for other categories. A nested key that
    happens to share another category's body name (a `summary` inside tool
    `arguments`) is this body's data — the snapshot withholds the same field
    whole or keeps it whole, so a re-walk here would make the same tool call
    render different arguments across a re-attach."""
    msg = {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "T" * 50, "thinkingSignature": "S"},
        {"type": "text", "text": "the answer"},
        {"type": "toolCall", "id": "t1", "name": "summarize",
         "arguments": {"summary": "user-supplied value", "n": 1}},
    ]}
    rec = {"type": "message_end", "message": msg}
    # the classification is the surface fields only — the nested `summary`
    # is not a compaction category. The owning calls ride too: the thinking
    # names no call; the arguments belong to the one tool call the message
    # carries
    assert CONTENT.heavy_of(rec) == Heavy(
        frozenset({("thinking", None), ("tools", "t1")}), False
    )
    # wanting tools (not compaction, not thinking) keeps the arguments whole
    out = red(rec, frozenset({"tools"}))
    call = [p for p in out["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {"summary": "user-supplied value", "n": 1}
    assert "arguments_omitted" not in call
    # the un-wanted thinking body is still projected out of the same frame
    think = [p for p in out["message"]["content"] if p["type"] == "thinking"][0]
    assert think["thinking"] == "" and think["thinking_omitted"] is True
    # the snapshot keeps the same field whole: both sides agree byte-for-byte
    flat = entry_to_message(_entry(msg))
    snap = project_message(flat, frozenset({"tools"}))
    assert snap["tool_calls"][0]["arguments"] == call["arguments"]


def test_hub_delivery_keeps_a_wanted_body_verbatim():
    """Through the real delivery path: a `want=tools` subscriber gets the
    full arguments (nested `summary` intact), a lean one the size marker.
    The ring keeps the full event either way."""
    msg = {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "T" * 50, "thinkingSignature": "S"},
        {"type": "text", "text": "the answer"},
        {"type": "toolCall", "id": "t1", "name": "summarize",
         "arguments": {"summary": "user-supplied value", "n": 1}},
    ]}
    rec = {"type": "message_end", "message": msg}
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_end", rec)

    tools = _collect(hub, frozenset({"tools"}))[0][1]
    call = [p for p in tools["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {"summary": "user-supplied value", "n": 1}

    lean = _collect(hub, frozenset())[0][1]
    call = [p for p in lean["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {} and call["arguments_omitted"] is True

    # the ring kept the full event: a full subscriber gets it back intact
    full = _collect(hub, frozenset(CATS))[0][1]
    call = [p for p in full["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {"summary": "user-supplied value", "n": 1}


# ---- an empty-text extraction is not an omission --------------------- #


def test_empty_text_output_drops_envelope_without_an_omission():
    """A tool output whose UI-visible text is empty withholds no TEXT body:
    the snapshot leaves an empty `result` unmarked, so the wire must drop the
    envelope WITHOUT claiming an omission — else the same output would flip
    from 'not streamed' to 'empty' across a re-attach. Its media is a
    different claim: the image meters ride (see the image tests below)."""
    parts = [{"type": "text", "text": ""}]
    rec = {
        "type": "tool_execution_end", "toolCallId": "t1", "toolName": "imgtool",
        "result": {"content": parts, "details": {}}, "isError": False,
    }
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", rec)
    lean = _collect(hub, frozenset())[0][1]
    # the envelope (and its details) is dropped...
    assert lean["result"] == {}
    # ...but no body is claimed: no size, no omission marker
    assert "result_chars" not in lean and "result_omitted" not in lean
    assert "images" not in lean  # nothing to measure, so nothing to say
    # the snapshot says the same: empty result, no marker
    flat = entry_to_message(_entry({
        "role": "toolResult", "toolCallId": "t1", "toolName": "imgtool",
        "isError": False, "content": parts,
    }))
    snap = project_message(flat, frozenset())
    assert snap["result"] == ""
    assert "result_chars" not in snap and "result_omitted" not in snap
    assert "images" not in snap
    # a non-empty extraction still reports size + omission on the wire
    rec2 = {
        "type": "tool_execution_end", "toolCallId": "t2", "toolName": "imgtool",
        "result": {"content": [{"type": "text", "text": "O" * 37}], "details": {}},
        "isError": False,
    }
    hub2 = SseHub("s2", projection=CONTENT)
    hub2.publish("tool_execution_end", rec2)
    wire = _collect(hub2, frozenset())[0][1]
    assert wire["result"] == {} and wire["result_chars"] == 37
    assert wire["result_omitted"] is True


# ---- the pictures a tool output carries ------------------------------ #

# pi's `read` of an image: a text note plus the base64 block, in that
# order. A decodable string, like pi's Buffer.toString("base64") output:
# the meter below is its true decoded size — a fixture that would not
# decode would test the formula on input pi can never emit
PIC = "/9j/4AAQSkZJRgABAQAAAQABAAD" + "A" * 1003 + "B="
PIC_BYTES = len(base64.b64decode(PIC, validate=True))
READ_IMAGE_PARTS = [
    {"type": "text", "text": "Read image file [image/jpeg]"},
    {"type": "image", "data": PIC, "mimeType": "image/jpeg"},
]
READ_IMAGE_END = {
    "type": "tool_execution_end", "toolCallId": "t1", "toolName": "read",
    "result": {"content": READ_IMAGE_PARTS, "details": {}},
    "isError": False, "durationMs": 41,
}


def _read_image_entry() -> dict:
    return _entry({
        "role": "toolResult", "toolCallId": "t1", "toolName": "read",
        "isError": False, "content": READ_IMAGE_PARTS,
    })


def test_lean_wire_withholds_image_bytes_but_keeps_the_meter():
    """The bytes of an image a tool read are part of its body, so they ride
    only for a subscriber that asked for tool bodies. A lean one gets mime +
    decoded size — enough for the row to say what it is not showing."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", READ_IMAGE_END)
    lean = _collect(hub, frozenset())[0][1]
    assert lean["images"] == [{"mime": "image/jpeg", "bytes": PIC_BYTES}]
    assert lean["images_omitted"] is True
    # the text body is claimed separately: both sizes are on the row
    assert lean["result"] == {} and lean["result_chars"] == 28
    assert PIC not in json.dumps(lean)


def test_want_tools_delivers_the_image_verbatim_and_the_ring_keeps_it():
    """A kept body is atomic: the wanted frame is the published record,
    byte for byte, and projecting for a lean subscriber left the ring whole
    — so expanding (a resubscribe) is what buys the bytes."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", READ_IMAGE_END)
    _collect(hub, frozenset())  # the lean projection is the cached one
    full = _collect(hub, frozenset({"tools"}))[0][1]
    assert full == READ_IMAGE_END
    assert full["result"]["content"][1]["data"] == PIC


def test_snapshot_carries_the_image_and_lean_reduces_it_to_the_meter():
    """The reattach base says the same thing as the stream: the row built
    from a toolResult entry holds the bytes for a subscriber that wants tool
    bodies, and only mime + size for one that does not — with the same size
    either source reports."""
    flat = entry_to_message(_read_image_entry())
    assert flat["images"] == [
        {"mime": "image/jpeg", "bytes": PIC_BYTES, "data": PIC}
    ]
    lean = project_message(flat, frozenset())
    assert lean["images"] == [{"mime": "image/jpeg", "bytes": PIC_BYTES}]
    assert lean["images_omitted"] is True
    assert PIC not in json.dumps(lean, default=str)
    assert project_message(flat, frozenset(CATS)) == flat

    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", READ_IMAGE_END)
    wire = _collect(hub, frozenset())[0][1]
    assert wire["images"] == lean["images"]  # one size, both sources


def test_image_meters_survive_a_textless_output_and_a_bare_block():
    """A media-only output has no text body to size, yet its picture is
    still content: the meter rides and the envelope's bytes do not. A bare
    image block (pi's programmatic read output) counts too."""
    media = {
        "type": "tool_execution_end", "toolCallId": "t1", "toolName": "shot",
        "result": {"content": [
            {"type": "image", "data": "AAAA" * 6, "mimeType": "image/png"},
        ]},
        "isError": False,
    }
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", media)
    lean = _collect(hub, frozenset())[0][1]
    assert lean["images"] == [{"mime": "image/png", "bytes": 18}]
    assert lean["images_omitted"] is True
    assert "result_chars" not in lean and "result_omitted" not in lean
    bare = {"content": {"type": "image", "data": "AAAA", "mimeType": "image/png"}}
    assert image_meters(bare) == [{"mime": "image/png", "bytes": 3}]
    # an image with no bytes is no image to render and nothing to measure
    assert image_meters({"content": [{"type": "image", "data": ""}]}) == []
    assert image_rows({"content": [{"type": "image", "mimeType": "image/png"}]}) == []


def test_image_meter_counts_padding_the_way_base64_decodes():
    """The meter is the true decoded size, counted without decoding. The
    vectors are the canonical table the client's b64Bytes (Chat.tsx)
    mirrors: a drift in either formula would weigh the same picture
    differently as bytes than as a withheld size."""
    for data, size in (
        ("QUJD", 3),        # no pad
        ("QUJDRAAA", 6),    # no pad
        ("QUJDRAA=", 5),    # one pad
        ("QUJDRA==", 4),    # two pads
    ):
        # the vectors are real base64: the meter is pinned to what
        # actually decodes, not to the formula's own arithmetic
        assert len(base64.b64decode(data, validate=True)) == size
        assert image_meters({"content": [
            {"type": "image", "data": data, "mimeType": "image/png"}
        ]}) == [{"mime": "image/png", "bytes": size}]


def test_media_in_a_frame_whose_whole_payload_is_a_body_is_still_dropped():
    """A `tool_execution_update` partial is droppable whole: a lean
    subscriber loses the frame entirely, images and all — the meter is the
    end event's job (the cursor still advanced, as the hub tests cover)."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish(
        "tool_execution_update",
        {"type": "tool_execution_update", "toolCallId": "t1",
         "partialResult": {"content": [
             {"type": "image", "data": PIC, "mimeType": "image/jpeg"}]}},
    )
    assert _collect(hub, frozenset()) == []
    frames = _collect(hub, frozenset({"tools"}))
    assert frames[0][1]["partialResult"]["content"][0]["data"] == PIC


def test_result_text_extraction_matches_the_snapshot_on_odd_parts():
    """A malformed part (a non-str `text`) must not crash either side, and
    both must extract the same bytes — the str-only filter entry_to_message
    and _result_text share."""
    parts = [{"type": "text", "text": "ok"}, {"type": "text", "text": 42},
             {"type": "text"}]
    rec = {
        "type": "tool_execution_end", "toolCallId": "t1", "toolName": "x",
        "result": {"content": parts, "details": {}}, "isError": False,
    }
    lean = red(rec, frozenset())  # would TypeError pre-fix
    assert lean["result_chars"] == 2  # only the str part counts
    flat = entry_to_message(_entry({
        "role": "toolResult", "toolCallId": "t1", "toolName": "x",
        "isError": False, "content": parts,
    }))
    assert flat["result"] == "ok"  # the snapshot extracts the same bytes


# ---- the routes ------------------------------------------------------ #


def _state(hub: SseHub, snapshots: list) -> SimpleNamespace:
    async def fetch_messages(sid: str, want=frozenset()):
        snapshots.append(want)
        return {"leaf_id": None, "cursor": 0, "messages": [], "model": None}

    return SimpleNamespace(
        registry=SimpleNamespace(
            get=lambda sid: SimpleNamespace(state="live")
            if sid == "s1"
            else None,
            list_sessions=lambda include_released: [],
        ),
        lc=SimpleNamespace(
            shutting_down=False, hub=lambda sid: hub,
            fetch_messages=fetch_messages,
        ),
        boot_report=[],
    )


def _client(tmp_path, monkeypatch, hub: SseHub, snapshots: list) -> TestClient:
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(INDEX)
    monkeypatch.setattr(app_mod, "_ui_dist", lambda: dist)
    return TestClient(build_app(_state(hub, snapshots), SimpleNamespace(
        browser_origin=None, edge_key=None, heartbeat_secs=15,
    )))


def test_messages_default_lean_and_pass_the_projection(tmp_path, monkeypatch):
    hub = SseHub("s1", projection=CONTENT)
    seen: list = []
    c = _client(tmp_path, monkeypatch, hub, seen)
    assert c.get("/api/v1/sessions/s1/messages").status_code == 200
    assert seen == [frozenset()]
    c.get("/api/v1/sessions/s1/messages?want=thinking&want=tools")
    c.get("/api/v1/sessions/s1/messages?want=tools")
    c.get("/api/v1/sessions/s1/messages?want=compaction")
    c.get("/api/v1/sessions/s1/messages?want=think%3Ae20")
    assert seen[-4:] == [
        frozenset({"thinking", "tools"}),
        frozenset({"tools"}),
        frozenset({"compaction"}),
        frozenset({"think:e20"}),
    ]
    assert c.get("/api/v1/sessions/s1/messages?want=reasoning").status_code == 400
    # a bare prefix names nothing, on either axis
    assert c.get("/api/v1/sessions/s1/messages?want=think:").status_code == 400
    # the row is checked before the parameter: a bad category on a missing
    # session is a 404, not a 400 — the same order as the events route
    assert c.get("/api/v1/sessions/nope/messages?want=bogus").status_code == 404
    assert c.get("/api/v1/sessions/nope/messages").status_code == 404


def test_events_route_parses_want_before_streaming(tmp_path, monkeypatch):
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("agent_settled", {"aborted": False})
    c = _client(tmp_path, monkeypatch, hub, [])
    assert c.get("/api/v1/sessions/s1/events?want=bogus").status_code == 400

    with c.stream(
        "GET", "/api/v1/sessions/s1/events?want=thinking"
    ) as r:
        assert r.status_code == 200
        assert first_frame(r.iter_lines())[0] == "agent_settled"
    # the default (lean) stream delivers the same frame the hub published
    with c.stream("GET", "/api/v1/sessions/s1/events") as r:
        assert first_frame(r.iter_lines())[0] == "agent_settled"


def test_events_route_refuses_an_ask_a_frame_cannot_honor(tmp_path, monkeypatch):
    """A frame names no message, so ``think:`` on the stream is a 400 rather
    than an ask that silently buys nothing — the same loudness rule a
    mistyped category is held to."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("agent_settled", {"aborted": False})
    c = _client(tmp_path, monkeypatch, hub, [])
    got = c.get("/api/v1/sessions/s1/events?want=think%3Ae20")
    assert got.status_code == 400
    assert "e20" not in got.json()["detail"]
    # the snapshot is where a message is named, and it takes the same entry
    assert c.get("/api/v1/sessions/s1/messages?want=think%3Ae20").status_code == 200


def test_events_route_delivers_the_projection_over_http(tmp_path, monkeypatch):
    """The body that reaches the WIRE is the projected one: lean gets the
    size marker, want=thinking gets the body, and the frame's position
    (id) is unaffected either way."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_update", THINKING_END)
    c = _client(tmp_path, monkeypatch, hub, [])

    with c.stream("GET", "/api/v1/sessions/s1/events") as r:
        name, (data, eid) = first_frame(r.iter_lines())
    assert name == "message_update" and eid == 1
    ev = data["assistantMessageEvent"]
    assert ev["content"] == "" and ev["content_omitted"] is True
    assert ev["content_chars"] == len("pondered at length")

    with c.stream(
        "GET", "/api/v1/sessions/s1/events?want=thinking"
    ) as r:
        _name, (data, eid) = first_frame(r.iter_lines())
    assert eid == 1  # same position: projection never moves the cursor
    assert data["assistantMessageEvent"]["content"] == "pondered at length"


# ---- per-call wants -------------------------------------------------- #
# ``tools`` buys every tool body of the session (the "expand tools" default);
# ``tool:<id>`` buys the bodies of ONE call, so opening a panel is not a
# purchase of the run's other forty outputs.


TOOL_EXEC_UPDATE = {
    "type": "tool_execution_update", "toolCallId": "t1", "toolName": "read",
    "args": {"path": "/x"},
    "partialResult": {"content": [{"type": "text", "text": "P" * 400}]},
}

TOOL_RESULT_ROW = {
    "id": "e7", "parent_id": "e6", "timestamp": "2026-01-01T00:00:00Z",
    "role": "tool_result", "text": "a very large file", "thinking": "",
    "thinking_signature": "", "tool_calls": [],
    "tool_call_id": "t1", "tool_name": "read", "is_error": False,
    "result": "a very large file",
}

TWO_CALLS_ROW = {
    "id": "e5", "parent_id": "e4", "timestamp": "2026-01-01T00:00:00Z",
    "role": "assistant", "text": "", "thinking": "", "thinking_signature": "",
    "tool_calls": [
        {"id": "t1", "name": "read", "arguments": {"path": "/x"}},
        {"id": "t2", "name": "bash", "arguments": {"command": "ls -la"}},
    ],
}


def test_parse_want_reads_call_entries():
    assert parse_want(["tools", "tool:t1"]) == frozenset({"tools", "tool:t1"})
    # a call entry is an id, byte-exact: whitespace around one is not an id
    # any more — it is a 400
    with pytest.raises(ValueError):
        parse_want([" tool:t1"])
    asked = split_want(parse_want(["thinking", "tool:t1"]))
    assert (asked.cats, asked.calls, asked.msgs) == (
        frozenset({"thinking"}),
        frozenset({"t1"}),
        frozenset(),
    )
    assert f"{CALL_PREFIX}t1" in parse_want(["tool:t1"])
    # a typo is a 400, not a silent omission: the same rule as a category
    with pytest.raises(ValueError):
        parse_want(["tool:"])
    with pytest.raises(ValueError):
        parse_want(["tools", "t3"])


def test_a_named_call_gets_its_body_and_the_rest_stays_sized():
    """One projection, two subscribers: the call being looked at rides, the
    other's output is a size. Same event, same ring, different want."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", TOOL_EXEC_END)

    named = _collect(hub, frozenset({"tool:t1"}))[0][1]
    assert named["result"] == {"content": [{"type": "text", "text": "a very large file"}]}

    other = _collect(hub, frozenset({"tool:t2"}))[0][1]
    assert other["result"] == {}
    assert other["result_chars"] == len("a very large file")
    assert other["result_omitted"] is True


def test_a_body_only_frame_rides_only_for_the_call_it_names():
    """A running tool's partial is the biggest thing on the wire and its
    frame is nothing but the body, so the droppable-whole rule applies per
    call: it is not sent at all to a subscriber that named another call."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_update", TOOL_EXEC_UPDATE)

    assert _collect(hub, frozenset({"tool:t1"}))[0][1]["partialResult"][
        "content"
    ][0]["text"] == "P" * 400
    assert _collect(hub, frozenset({"tool:t2"})) == []  # dropped, not sized
    assert _collect(hub, frozenset(CATS))[0][1]["toolCallId"] == "t1"


def test_a_streamed_args_delta_names_no_call_and_only_the_category_buys_it():
    """pi's ``toolcall_delta`` carries the part's POSITION, never its id, so
    no per-call want can attribute it — the reason ``tools`` still exists
    beside ``tool:<id>``. Naming a call does not quietly buy it."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_update", TOOLCALL_DELTA)
    assert _collect(hub, frozenset({"tool:t1"})) == []
    assert _collect(hub, frozenset({"tools"})) != []


# A synthetic frame — a record whose bodies exceed what its kind names.
# pi's RPC wire strips the cumulative message from message_update
# sub-events, but the classification is the whole walk and does not lean
# on that.
PI_TOOLCALL_DELTA = {
    "type": "message_update",
    "assistantMessageEvent": {
        "type": "toolcall_delta",
        "contentIndex": 1,
        "delta": '{"path": "/x"}',
        "partial": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "HIDDEN" * 20,
                 "thinkingSignature": "SIG"},
                {"type": "toolCall", "id": "t1", "name": "read",
                 "arguments": {"path": "/x"}},
            ],
        },
    },
}


def test_a_delta_frame_is_classified_by_everything_it_carries():
    """A frame answered from its own header reports less than it carries —
    the classification is the whole walk, so a ``tools`` subscriber is
    never handed a body from another category riding in the same frame.
    """
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_update", PI_TOOLCALL_DELTA)
    ev = hub._ring[-1]

    assert ev.heavy is not None
    assert ("thinking", None) in ev.heavy.bodies
    assert ("tools", "t1") in ev.heavy.bodies, "the partial's call went unseen"

    # the category that does NOT buy thinking cannot carry it out
    tools = _collect(hub, frozenset({"tools"}))[0][1]
    assert "HIDDEN" not in json.dumps(tools)
    # the call it DOES name keeps its own arguments
    named = _collect(hub, frozenset({"tool:t1"}))[0][1]
    call = named["assistantMessageEvent"]["partial"]["content"][1]
    assert call["arguments"] == {"path": "/x"}
    assert "HIDDEN" not in json.dumps(named)
    # a thinking subscriber gets the thinking, and not the tool bodies
    thought = _collect(hub, frozenset({"thinking"}))[0][1]
    assert "HIDDEN" in json.dumps(thought)
    # and the lean subscriber is still sent nothing at all
    assert _collect(hub, frozenset()) == []


def test_a_delta_frame_that_carries_no_body_is_never_dropped():
    """``droppable`` is a claim about a BODY, so a frame of a droppable kind
    that carries none has nothing to withhold: what is left in it is control
    content, and control content is never withheld."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_update", {"type": "message_update",
                                   "assistantMessageEvent": {
                                       "type": "toolcall_delta",
                                       "contentIndex": 0, "delta": ""}})
    assert hub._ring[-1].heavy is None
    for want in (frozenset(), frozenset(CATS)):
        got = _collect(hub, want)
        assert len(got) == 1 and got[0][1]["assistantMessageEvent"]["delta"] == ""


def test_the_snapshot_fills_in_the_call_being_shown():
    """The re-attach base projects by the same rule: the named call's row
    arrives whole, the branch's other outputs stay sizes."""
    other = {**TOOL_RESULT_ROW, "id": "e9", "tool_call_id": "t2",
             "result": "other output", "text": "other output"}
    for row, want, want_result in (
        (TOOL_RESULT_ROW, frozenset({"tool:t1"}), "a very large file"),
        (TOOL_RESULT_ROW, frozenset({"tool:t2"}), ""),
        (TOOL_RESULT_ROW, frozenset(), ""),
        (other, frozenset({"tool:t1"}), ""),
    ):
        out = project_message(row, want)
        assert out["result"] == want_result, (row["tool_call_id"], want)
        if not want_result:
            assert out["result_chars"] == len(row["result"])
    assert project_message(TOOL_RESULT_ROW, frozenset(CATS))["result"] == (
        "a very large file"
    )


def test_the_calls_of_one_message_are_each_their_own():
    """An assistant row carries several calls: naming one must not unlock
    the arguments of its siblings."""
    one = project_message(TWO_CALLS_ROW, frozenset({"tool:t1"}))
    by_id = {tc["id"]: tc for tc in one["tool_calls"]}
    assert by_id["t1"]["arguments"] == {"path": "/x"}
    assert by_id["t2"]["arguments"] == {}
    assert by_id["t2"]["arguments_chars"] == len(
        json.dumps({"command": "ls -la"}, separators=(",", ":"))
    )
    both = project_message(TWO_CALLS_ROW, frozenset({"tool:t1", "tool:t2"}))
    assert [tc["arguments"] for tc in both["tool_calls"]] == [
        {"path": "/x"}, {"command": "ls -la"},
    ]


# ---- the thinking axis ---------------------------------------------- #

THINK_ROW = {
    "id": "e20", "parent_id": "e19", "timestamp": "2026-01-01T00:00:00Z",
    "role": "assistant", "text": "the answer",
    "thinking": "ponder" * 40, "thinking_signature": "SIG",
    "tool_calls": [{"id": "t1", "name": "read", "arguments": {"path": "/x"}}],
}
OTHER_THINK_ROW = {**THINK_ROW, "id": "e21", "thinking": "wonder" * 40}


def test_parse_want_reads_message_entries():
    assert parse_want(["think:e20"]) == frozenset({"think:e20"})
    asked = split_want(parse_want(["think:e20", "tool:t1", "tools"]))
    assert (asked.cats, asked.calls, asked.msgs) == (
        frozenset({"tools"}),
        frozenset({"t1"}),
        frozenset({"e20"}),
    )
    # the three kinds of ask stay apart: a named message is not a call and
    # not a category, whatever the projection is asked to do with it
    assert asked.msgs.isdisjoint(asked.calls | asked.cats)
    # an entry is byte-exact, the rule a call id is held to
    assert parse_want(["think:e20 ", "think: e21"]) == frozenset(
        {"think:e20 ", "think: e21"}
    )
    with pytest.raises(ValueError):
        parse_want(["think:"])


def test_the_snapshot_fills_in_the_reasoning_being_shown():
    """One projection, two rows: the named message's reasoning arrives whole,
    the branch's other reasoning stays a size. The accumulator is the
    MESSAGE's, so that is the granularity a client can be given — a
    per-part ask would renumber every slice behind the one it kept
    (ui/src/blocks.ts)."""
    named = project_message(THINK_ROW, frozenset({"think:e20"}))
    assert named["thinking"] == THINK_ROW["thinking"]
    assert named["thinking_signature"] == "SIG"
    assert "thinking_omitted" not in named
    other = project_message(OTHER_THINK_ROW, frozenset({"think:e20"}))
    assert other["thinking"] == "" and other["thinking_signature"] == ""
    assert other["thinking_chars"] == len(OTHER_THINK_ROW["thinking"])
    assert other["thinking_omitted"] is True
    # and the category still buys all of it
    assert (
        project_message(OTHER_THINK_ROW, frozenset({"thinking"}))["thinking"]
        == OTHER_THINK_ROW["thinking"]
    )


def test_a_named_message_buys_nothing_but_its_reasoning():
    """The two axes are independent: naming a message is not a tool ask and
    naming a call is not a thinking one."""
    out = project_message(THINK_ROW, frozenset({"think:e20"}))
    assert out["tool_calls"][0]["arguments"] == {}
    assert out["tool_calls"][0]["arguments_omitted"] is True
    # and the other way round: naming the call leaves the reasoning a size
    call = project_message(THINK_ROW, frozenset({"tool:t1"}))
    assert call["thinking"] == ""
    assert call["thinking_omitted"] is True


def test_a_stream_frame_names_no_message_so_only_the_category_buys_it():
    """pi mints the entry id when it APPENDS the entry and no frame carries
    one, so a ``think:`` entry cannot cover a body a stream is still
    writing — the checkbox's category is the only ask that does."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_update", THINKING_DELTA)
    hub.publish("message_end", MESSAGE_END)

    # the delta frame is nothing but the body: not sent at all
    got = _collect(hub, frozenset({"think:e20"}))
    assert [name for name, _body, _id in got] == ["message_end"]
    lean = got[0][1]
    part = [p for p in lean["message"]["content"] if p.get("type") == "thinking"][0]
    assert part["thinking"] == "" and part["thinking_omitted"] is True
    assert "the thought" not in json.dumps(lean)
    # the category buys the same frames whole, deltas included
    full = dict((name, body) for name, body, _id in _collect(hub, frozenset({"thinking"})))
    assert full["message_update"]["assistantMessageEvent"]["delta"] == (
        "pondering at length"
    )
    assert [p["type"] for p in full["message_end"]["message"]["content"]] == [
        "thinking", "text", "toolCall",
    ]


def test_the_three_shapes_that_carry_a_call_bodies_attribute_it():
    """pi names its calls three ways and all three must attribute: the
    finalized call on ``toolcall_end``, an assistant message's ``toolCall``
    part, and a ``toolResult`` message. Naming the call buys its bodies and
    its ARGS; the thinking in the same message stays withheld."""
    toolcall_end = {
        "type": "message_update",
        "assistantMessageEvent": {
            "type": "toolcall_end", "contentIndex": 2,
            "toolCall": {"id": "t1", "name": "read", "arguments": {"path": "/x"}},
        },
    }
    named = frozenset({"tool:t1"})
    for rec, marker in (
        (toolcall_end, "path"),
        (MESSAGE_END, "path"),
        (
            {"type": "message_end", "message": {
                "role": "toolResult", "toolCallId": "t1", "toolName": "read",
                "isError": False,
                "content": [{"type": "text", "text": "OUT" * 30}]}},
            "OUT",
        ),
    ):
        assert marker in json.dumps(red(rec, named)), rec["type"]
        assert marker not in json.dumps(
            red(rec, frozenset({"tool:other"}))
        ), rec["type"]
    # the assistant message's thinking is not the call's, and naming the
    # call does not unlock it
    thought = red(MESSAGE_END, named)["message"]["content"][0]
    assert thought["thinking"] == "" and thought["thinking_chars"]


def test_a_frame_naming_nothing_the_subscriber_asked_for_shares_the_lean_entry():
    """The cache key is the set of BODIES a want kept out of this frame, not
    the want: a frame whose bodies belong to no call the subscriber named
    keeps the empty set, which is what a lean subscriber's projection is keyed
    under — so the ring serves it from the entry the lean subscribers already
    paid for instead of minting one nobody can reuse.
    """
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_end", MESSAGE_END)  # thinking + the t1 call's args

    _collect(hub, frozenset())  # a lean subscriber pays for the projection
    mine = _collect(hub, frozenset({"tool:t2"}))  # a panel on ANOTHER call

    assert list(hub._ring[-1].lean) == [frozenset()], "a per-call entry was minted"
    assert mine[0][1] == json.loads(hub._ring[-1].lean[frozenset()])


def test_the_cache_key_is_the_frame_not_the_want():
    """Two asks that agree about one frame share its entry, so an ask that
    names calls this frame has never heard of mints nothing.
    """
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_end", MESSAGE_END)
    one_entry = frozenset({("tools", "t1")})

    # same kept bodies, three different asks — including one that also names
    # a call this frame has never heard of, which changes nothing
    for ask in (
        frozenset({"tool:t1", "tool:t2"}),
        frozenset({"tool:t1", "compaction"}),
        frozenset({"tool:t1", "tool:zzz"}),
        frozenset({f"tool:t{i}" for i in range(100)}),
    ):
        _collect(hub, ask)
    assert list(hub._ring[-1].lean) == [one_entry]

    # a want that keeps nothing of it shares the lean entry instead
    _collect(hub, frozenset({"tool:nobody"}))
    assert list(hub._ring[-1].lean) == [one_entry, frozenset()]


def test_one_frame_caches_at_most_its_budget_of_projections():
    """The cache is memory the ring cap does not count, so an event bounds it:
    past the budget the projection is still DELIVERED, it is just recomputed —
    the budget bounds memory, never what a caller may ask for.
    """
    calls = [f"c{i}" for i in range(PROJECTIONS_PER_EVENT * 2)]
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_end", {"type": "message_end", "message": {
        "role": "assistant",
        "content": [{"type": "toolCall", "id": c, "name": "read",
                     "arguments": {"path": f"/{c}"}} for c in calls]}})

    for i, c in enumerate(calls):
        parts = _collect(hub, frozenset({f"tool:{c}"}))[0][1]["message"]["content"]
        assert parts[i]["arguments"] == {"path": f"/{c}"}
        assert "arguments_omitted" in parts[(i + 1) % len(calls)]

    assert len(hub._ring[-1].lean) == PROJECTIONS_PER_EVENT
    # and a caller past the budget is still served, from a recompute
    assert len(_collect(hub, frozenset({"tool:c0"}))) == 1
    assert len(hub._ring[-1].lean) == PROJECTIONS_PER_EVENT


def test_a_frame_carrying_the_named_call_gets_its_own_projection():
    """The other half: naming a call DOES change this frame, so it gets an
    entry of its own — and it is not the lean one."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("message_end", MESSAGE_END)

    lean = _collect(hub, frozenset())[0][1]
    mine = _collect(hub, frozenset({"tool:t1"}))[0][1]

    assert set(hub._ring[-1].lean) == {
        frozenset(),
        frozenset({("tools", "t1")}),
    }
    assert mine != lean
    call = [p for p in mine["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {"path": "/x", "offset": 0}


def test_projection_never_moves_the_cursor_per_call_either():
    """A dropped frame is consumed exactly like a delivered one, and a
    redacted one keeps its position: a per-call want changes bytes, never
    the numbering a resume depends on."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_update", TOOL_EXEC_UPDATE)  # dropped for t2
    hub.publish("tool_execution_end", TOOL_EXEC_END)  # redacted for t2
    got = _collect(hub, frozenset({"tool:t2"}))
    # only the frame that still carries content is on the wire ...
    assert [name for name, _, _ in got] == ["tool_execution_end"]
    # ... and it is at its own position, not the first one
    assert [eid for _, _, eid in got] == [2]


def test_events_route_delivers_one_calls_bodies_over_http(tmp_path, monkeypatch):
    """The wire form end to end: ``?want=tool:t1`` delivers that call's
    output and leaves the position alone."""
    hub = SseHub("s1", projection=CONTENT)
    hub.publish("tool_execution_end", TOOL_EXEC_END)
    c = _client(tmp_path, monkeypatch, hub, [])

    with c.stream("GET", "/api/v1/sessions/s1/events?want=tool:t1") as r:
        name, (data, eid) = first_frame(r.iter_lines())
    assert name == "tool_execution_end" and eid == 1
    assert data["result"] == {"content": [{"type": "text", "text": "a very large file"}]}

    with c.stream("GET", "/api/v1/sessions/s1/events?want=tool:t2") as r:
        _name, (data, eid) = first_frame(r.iter_lines())
    assert eid == 1
    assert data["result"] == {} and data["result_chars"] == len("a very large file")

    # a malformed call entry is a 400, not a silent lean
    r = c.get("/api/v1/sessions/s1/events?want=tool:")
    assert r.status_code == 400

    # the UI percent-encodes each entry (a provider's call id is not a bare
    # word): the framework decodes it before the projection reads it
    with c.stream("GET", "/api/v1/sessions/s1/events?want=tool%3At1") as r:
        _name, (data, _eid) = first_frame(r.iter_lines())
    assert data["result"] == {"content": [{"type": "text", "text": "a very large file"}]}


def first_frame(lines) -> tuple[str, tuple[dict, int]]:
    """The first event frame as (name, (data, id)); stop before the
    stream would sit on the heartbeat and this loop would live forever.
    The frame's shape (``id: N`` / ``event:`` / ``data:``, ``_sse_frame``)
    is parsed, not re-invented."""
    name, eid, data_lines = None, None, []
    for line in lines:
        if line.startswith("id:"):
            eid = int(line.split(":", 1)[1].strip())
        elif line.startswith("event:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
        elif line == "" and name is not None:
            return name, (json.loads("\n".join(data_lines)), eid)
    raise AssertionError("the stream ended before its first frame")
