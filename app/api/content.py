"""Content projection: a subscriber receives a content body only if it asked.

Thinking text, tool content, and the compaction summary are the bulk of a
run's bytes, and a collapsed panel renders none of them, so delivery
defaults lean: a frame whose only payload is such a body is dropped; a
frame that also carries control content (ids, status) arrives with the
body replaced by its size. ``want`` names the categories asked for in
full (``CATS``).

Projection is delivery-only: the ring keeps full events, and the
transcript, ``get_entries``, and the probe path are untouched — nothing
here caps a session or hides content from a caller that asks
(DESIGN.md, "The UI pays for change, not for waiting").

The walk matches field names, not message shapes: a body is whatever sits
under a known content field name; an unknown field passes through. A
body's value is atomic — wanted, it passes through verbatim and its
contents are never re-classified (a nested key that shares another
category's body name is still this body's data, and the snapshot withholds
the same field whole, so stream and snapshot agree); unwanted and
non-empty, the whole value is reduced to its size.

A tool output can carry pictures (pi's ``read`` of an image returns a
base64 block): they are part of that body, so they ride with it and are
withheld with it. What survives the withholding is a meter per image —
mime and decoded size — the same kind of claim ``*_chars`` is, so a
collapsed panel says what it is not showing and the expand is what buys
the bytes.
"""
from __future__ import annotations

import json
from typing import Any

__all__ = [
    "CATS",
    "parse_want",
    "CONTENT",
    "project_message",
    "image_meters",
    "image_rows",
]

# the content classes the API negotiates; a dropped body leaves an
# ``x_chars`` (its length) and an ``x_omitted`` marker behind
CATS = ("thinking", "tools", "compaction")

# field names whose value is a thinking or tool body
_THINKING = ("thinking", "thinkingSignature")
_TOOL = ("result", "partialResult", "args", "arguments")

# the compaction summary's field (under compaction_end's ``result``)
_COMPACT = ("summary",)

# ``delta``/``content`` belong to whichever block a streaming sub-event is
# about — text is the chat itself and is never projected
_THINK_SUBTYPES = ("thinking_delta", "thinking_end")
_TOOL_SUBTYPES = ("toolcall_delta", "toolcall_end")

# the pi events that can carry a heavy body; anything else (files_changed,
# browser_frame, lifecycle kinds) is passed through without a walk
_HEAVY_TYPES = frozenset(
    {
        "message_start",
        "message_update",
        "message_end",
        "turn_end",
        "agent_end",
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
        "compaction_end",
    }
)

# frames whose entire payload is a body: dropped when the category is not
# wanted (the cursor still advances — see app.api.sse.stream_events)
_DROPPABLE = {
    "thinking_delta": "thinking",
    "toolcall_delta": "tools",
}
_DROP_WHOLE = {"tool_execution_update": "tools"}


def parse_want(raw: str | None) -> frozenset[str]:
    """The ``?want=`` parameter: a comma-separated category list, absent for
    lean. An unknown category is a 400, not a silent drop — a client typo
    would otherwise read as withheld content."""
    if not raw:
        return frozenset()
    asked = {k.strip() for k in raw.split(",") if k.strip()}
    unknown = asked - set(CATS)
    if unknown:
        raise ValueError(f"unknown content category: {', '.join(sorted(unknown))}")
    return frozenset(asked)


def _len(value: Any) -> int:
    """The size a dropped body is reported as: its length, or its serialized
    JSON length for a structured value."""
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


# keys whose value is a tool OUTPUT (a {content: [...]} envelope or a bare
# parts list): the UI renders the extracted text, and the snapshot sizes
# exactly that text (entry_to_message's `result`) — the stream must size
# the same bytes, or the same output shows two different numbers across a
# re-attach. Envelope overhead is transport, not output. An extraction that
# comes out empty withholds no text body (the snapshot leaves an empty
# result unmarked), so no ``*_chars`` is claimed for it — and the wire drops
# the envelope. But an image-only output still leaves its image meters
# behind: media the text cannot see is content all the same.
_RESULT_KEYS = ("result", "partialResult", "content")


def _result_text(value: Any) -> str | None:
    """The UI-visible text of a tool output, or None for a value with no
    extractable text (falls back to the serialized size). Counts str text
    parts only — the same filter entry_to_message applies, so both sides
    extract the same bytes (and neither chokes on a malformed part)."""
    content = value.get("content") if isinstance(value, dict) else value
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p["text"]
            for p in content
            if isinstance(p, dict)
            and p.get("type") == "text"
            and isinstance(p.get("text"), str)
        )
    return None


# --- tool images ------------------------------------------------------- #
# pi's image tool output is {type: "image", data: <base64>, mimeType}; the
# flat snapshot row is {mime, bytes, data?}. Both are a tool body's content,
# so both are negotiated with it.


def _b64_bytes(data: str) -> int:
    """The decoded size of a base64 string, without decoding it: '=' is
    padding and padding is the only correction a valid string needs. A meter
    for a human to read, never a bound."""
    return max(0, (len(data) // 4) * 3 - data.count("="))


def _images(value: Any) -> list[tuple[str, str]]:
    """``(mime, base64)`` for every image inside a tool-output value — an
    envelope, a bare parts list, or a bare image block. A part with no bytes
    is no image to render and nothing to measure."""
    nodes = value.get("content") if isinstance(value, dict) else value
    if isinstance(nodes, dict):
        nodes = [nodes]
    if not isinstance(nodes, list):
        return []
    out: list[tuple[str, str]] = []
    for p in nodes:
        if (
            isinstance(p, dict)
            and p.get("type") == "image"
            and isinstance(p.get("data"), str)
            and p["data"]
        ):
            mime = str(p.get("mimeType") or "application/octet-stream")
            out.append((mime, p["data"]))
    return out


def image_meters(value: Any) -> list[dict[str, Any]]:
    """What a withheld image leaves on the wire: mime and decoded size,
    never the bytes."""
    return [{"mime": m, "bytes": _b64_bytes(d)} for m, d in _images(value)]


def image_rows(value: Any) -> list[dict[str, Any]]:
    """An image the subscriber asked for: the meter plus its bytes. The UI
    renders those as a data URI — seeing what the agent read never costs a
    second request."""
    return [
        {"mime": m, "bytes": _b64_bytes(d), "data": d} for m, d in _images(value)
    ]


def _flat_meters(rows: Any) -> list[dict[str, Any]]:
    """The meters of already-flat image rows (what entry_to_message built):
    bytes out, the size it recorded stays."""
    return [
        {
            "mime": str(r.get("mime") or "application/octet-stream"),
            "bytes": int(r.get("bytes") or 0),
        }
        for r in rows
        if isinstance(r, dict)
    ]


def _size(key: str, value: Any) -> int:
    if key in _RESULT_KEYS:
        text = _result_text(value)
        if text is not None:
            return len(text)
    return _len(value)


def _walk(node: Any, keep: frozenset[str], drop: bool) -> tuple[Any, set[str]]:
    """Collect the heavy categories under ``node``; with ``drop`` also return
    the projected copy (an unkept body becomes ``""``/``{}`` plus its
    ``*_chars`` and ``*_omitted`` markers).

    Input is never mutated: the ring's record is classified with
    ``drop=False`` and a projection is built fresh, so a full subscriber
    still gets the original bytes.
    """
    cats: set[str] = set()
    if isinstance(node, list):
        out: list[Any] = []
        for item in node:
            child, sub = _walk(item, keep, drop)
            cats |= sub
            out.append(child)
        return (out, cats) if drop else (node, cats)
    if not isinstance(node, dict):
        return (node, cats)

    stype = node.get("type")
    role = node.get("role")
    out_d: dict[str, Any] = {} if drop else node
    for key, value in node.items():
        cat: str | None = None
        if key in _THINKING:
            cat = "thinking"
        elif key in _TOOL:
            # compaction_end's `result` is a CONTAINER (the summary plus
            # firstKeptEntryId/tokensBefore) — descend into it, do not cat
            # the whole thing as a tool output
            cat = (
                None
                if key == "result" and stype == "compaction_end"
                else "tools"
            )
        elif key in ("delta", "content") and isinstance(stype, str):
            if stype in _THINK_SUBTYPES:
                cat = "thinking"
            elif stype in _TOOL_SUBTYPES:
                cat = "tools"
        elif key == "content" and role == "toolResult":
            # a tool result message's content IS the tool output
            cat = "tools"
        elif key in _COMPACT:
            cat = "compaction"

        if cat is not None:
            # a body is atomic: wanted, the value passes through verbatim
            # (its contents are never re-classified); unwanted and
            # non-empty, the whole value is reduced to its size. Keeping
            # kept bodies whole also keeps redact a pure function of
            # heavy_of's surface classification and want
            if value and cat not in keep:
                cats.add(cat)
                if drop:
                    if key == "thinkingSignature":
                        out_d[key] = ""  # opaque, never rendered — no size to report
                        continue
                    out_d[key] = "" if isinstance(value, str) else {}
                    if cat == "tools":
                        imgs = image_meters(value)
                        if imgs:
                            out_d["images"] = imgs
                            out_d["images_omitted"] = True
                    if key in _RESULT_KEYS and not _result_text(value):
                        continue  # no extractable text: not an omission (see _RESULT_KEYS)
                    out_d[f"{key}_chars"] = _size(key, value)
                    out_d[f"{key}_omitted"] = True
                    continue
            if drop:
                out_d[key] = value
            continue

        child, sub = _walk(value, keep, drop)
        cats |= sub
        if drop:
            out_d[key] = child
    return (out_d, cats)


class ContentProjection:
    """The session hub's content policy (see ``app.api.sse.SseHub``)."""

    def heavy_of(self, record: Any) -> tuple[frozenset[str], bool] | None:
        """``(categories, droppable_whole)`` for a published record, or None
        when it carries no heavy body (the common case — keeps publish
        cheap)."""
        if not isinstance(record, dict):
            return None
        rtype = record.get("type")
        if rtype not in _HEAVY_TYPES:
            return None
        if rtype == "message_update":
            ev = record.get("assistantMessageEvent")
            sub = ev.get("type") if isinstance(ev, dict) else None
            if sub in _DROPPABLE and not any(
                k in record for k in ("message", "messages", "toolResults")
            ):
                return frozenset({_DROPPABLE[sub]}), True
        elif rtype in _DROP_WHOLE and not any(
            k in record for k in ("message", "messages", "toolResults")
        ):
            return frozenset({_DROP_WHOLE[rtype]}), True
        _, cats = _walk(record, frozenset(), False)
        return (frozenset(cats), False) if cats else None

    def redact(self, record: Any, want: frozenset[str]) -> dict[str, Any]:
        """The record as a subscriber with this ``want`` should receive it."""
        projected, _ = _walk(record, want, True)
        return projected  # type: ignore[return-value]


CONTENT = ContentProjection()


def project_message(msg: dict[str, Any], want: frozenset[str]) -> dict[str, Any]:
    """Project one snapshot message (the flat ``entry_to_message`` shape,
    not pi's content parts) for a subscriber that wants ``want``."""
    out = dict(msg)
    if out.get("role") == "compaction":
        # the summary is withheld like a thinking body; the row (its
        # position in the branch) is control content and always arrives
        if "compaction" not in want and out.get("summary"):
            out["summary_chars"] = len(out["summary"])
            out["summary"] = ""
            out["summary_omitted"] = True
        return out
    if "thinking" not in want and out.get("thinking"):
        out["thinking_chars"] = len(out["thinking"])
        out["thinking"] = ""
        out["thinking_omitted"] = True
        out["thinking_signature"] = ""
    if "tools" not in want:
        if out.get("result"):
            out["result_chars"] = len(out["result"])
            out["result"] = ""
            out["result_omitted"] = True
        # the flat row duplicates a toolResult's output into `text` as
        # well (entry_to_message): withheld there too, or the lean
        # reattach base still pays for every tool output in the branch
        if out.get("role") == "tool_result" and out.get("text"):
            out["text"] = ""
        # the pictures of a tool output ride with it: a lean row keeps the
        # meters, never the base64
        if out.get("images"):
            out["images"] = _flat_meters(out["images"])
            out["images_omitted"] = True
        calls = out.get("tool_calls")
        if isinstance(calls, list):
            kept = []
            for tc in calls:
                if isinstance(tc, dict) and tc.get("arguments"):
                    tc = dict(tc)
                    tc["arguments_chars"] = _len(tc["arguments"])
                    tc["arguments"] = {}
                    tc["arguments_omitted"] = True
                kept.append(tc)
            out["tool_calls"] = kept
    return out
