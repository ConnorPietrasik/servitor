"""Content projection: what a subscriber did not ask for is not sent.

The per-session stream and the message snapshot default lean; bodies ride
only for a subscriber that names the category (``?want=``). The tests hold
three properties: a lean subscriber pays nothing (body-only frames are
dropped, mixed frames arrive with the body reduced to its size);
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
    CONTENT,
    image_meters,
    image_rows,
    parse_want,
    project_message,
)
from app.api.sse import SseHub, stream_events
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


def test_parse_want():
    assert parse_want(None) == frozenset()
    assert parse_want("") == frozenset()
    assert parse_want("tools,thinking") == frozenset({"thinking", "tools"})
    assert parse_want("compaction") == frozenset({"compaction"})
    with pytest.raises(ValueError):
        parse_want("reasoning")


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
    lean = CONTENT.redact(turn_end, frozenset())
    parts = lean["message"]["content"]
    assert parts[0]["thinking"] == "" and parts[0]["thinking_chars"] == 500
    assert parts[0]["thinking_omitted"] is True
    assert parts[1]["text"] == "the answer"
    assert lean["toolResults"][0]["content"] == {}
    assert lean["toolResults"][0]["content_chars"] == 500

    user_end = {"type": "message_end",
                "message": {"role": "user", "content": "do the thing"}}
    assert (CONTENT.redact(user_end, frozenset())["message"]["content"]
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
    lean_run = CONTENT.redact(run, frozenset())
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
    # is not a compaction category
    assert CONTENT.heavy_of(rec) == (frozenset({"thinking", "tools"}), False)
    # wanting tools (not compaction, not thinking) keeps the arguments whole
    red = CONTENT.redact(rec, frozenset({"tools"}))
    call = [p for p in red["message"]["content"] if p["type"] == "toolCall"][0]
    assert call["arguments"] == {"summary": "user-supplied value", "n": 1}
    assert "arguments_omitted" not in call
    # the un-wanted thinking body is still projected out of the same frame
    think = [p for p in red["message"]["content"] if p["type"] == "thinking"][0]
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
    lean = CONTENT.redact(rec, frozenset())  # would TypeError pre-fix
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
    c.get("/api/v1/sessions/s1/messages?want=thinking,tools")
    c.get("/api/v1/sessions/s1/messages?want=tools")
    c.get("/api/v1/sessions/s1/messages?want=compaction")
    assert seen[-3:] == [
        frozenset({"thinking", "tools"}),
        frozenset({"tools"}),
        frozenset({"compaction"}),
    ]
    assert c.get("/api/v1/sessions/s1/messages?want=reasoning").status_code == 400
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
