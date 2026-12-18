"""Content projection: a subscriber receives a content body only if it asked.

Thinking text, tool content, and the compaction summary are the bulk of a
run's bytes, and a collapsed panel renders none of them, so delivery
defaults lean: a body rides only for an ask that covers it, and the rest
arrives as its size. ``want`` is one QUERY PARAMETER PER ENTRY: a
category (``CATS``), one ``tool:<toolCallId>`` whose bodies are on screen,
or one ``think:<entryId>`` whose reasoning is.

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
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

__all__ = [
    "CATS",
    "CALL_PREFIX",
    "THINK_PREFIX",
    "Asked",
    "Heavy",
    "parse_want",
    "split_want",
    "keeper",
    "delivery",
    "CONTENT",
    "project_message",
    "project_messages",
    "image_meters",
    "image_rows",
]


class Heavy(NamedTuple):
    """Every heavy body a published record carries, as delivery reads it:
    one ``(category, owning call)`` pair per non-empty body present.

    Measured by the whole walk — a frame's own header does not account for
    what the frame carries.
    """

    #: the (category, owning call or None) of every non-empty body present
    bodies: frozenset[tuple[str, str | None]]
    #: a repeated frame a subscriber wanting none of its bodies is not sent
    #: at all (see ``_DROP_SUBTYPES`` / ``_DROP_WHOLE``)
    droppable: bool


# the content classes the API negotiates; a dropped body leaves an
# ``x_chars`` (its length) and an ``x_omitted`` marker behind
CATS = ("thinking", "tools", "compaction")

# a per-call want entry: ``tool:<toolCallId>`` buys THAT call's bodies and
# no other; the ``tools`` category buys every one. They coexist because a
# body can name no call at all — a streamed ``toolcall_delta`` gives pi's
# ``contentIndex`` and no id — and only the category can buy that.
CALL_PREFIX = "tool:"

# a per-MESSAGE thinking ask: ``think:<entryId>`` buys THAT message's
# reasoning and no other; the ``thinking`` category buys every one. The
# name is the transcript entry's own id — the only identity a reasoning
# part has, pi giving no id to a part.
#
# Only the SNAPSHOT can honor it: pi mints the entry id when it APPENDS
# the entry and no frame carries one, so a body a stream is still writing
# is the category's alone — the same gap ``tool:`` has for a
# ``toolcall_delta``.
THINK_PREFIX = "think:"

# the named axes: the prefix an entry carries and the word for what sits
# behind it. ``parse_want`` reads this, so a third axis is one row here.
_NAMED = ((CALL_PREFIX, "call"), (THINK_PREFIX, "message"))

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

# frames that are a streaming DELTA of a body, or a repeated partial of one:
# a subscriber wanting none of their bodies is sent nothing at all rather
# than a size-only copy of a frame superseded milliseconds later. The
# TERMINAL event of each block is deliberately absent (``thinking_end``,
# ``toolcall_end``, ``tool_execution_end``): that frame is where the
# ``*_chars`` marker rides, and dropping it would leave a lean view with no
# claim on the body at all.
#
# These name the FRAME'S KIND, never its payload. Whether the payload is
# nothing but the body is not delivery's question: what the subscriber is
# entitled to is decided per body, off ``Heavy.bodies``.
_DROP_SUBTYPES = frozenset({"thinking_delta", "toolcall_delta"})
_DROP_WHOLE = frozenset({"tool_execution_update"})


def parse_want(entries: Iterable[str]) -> frozenset[str]:
    """The ``?want=`` parameter — one QUERY PARAMETER PER ENTRY, so an entry
    is a whole call id and never has to survive a separator: the parameter is
    URL decoded before anything reads it, so a comma inside an id is an
    ordinary character and one unrepresentable id cannot fail the request.

    Every entry is therefore byte-exact — never trimmed, never split, and
    never two asks in one. An entry that is neither a category, a call, nor
    a message is a 400, not a silent drop: a client typo would otherwise
    read as withheld content. A blank entry asks for nothing.

    A tool body rides when its CATEGORY is wanted or when the CALL it
    belongs to is named (see CALL_PREFIX); a thinking body rides when its
    CATEGORY is wanted or when the MESSAGE carrying it is named (see
    THINK_PREFIX): one open panel should not buy every body of its kind in
    the run."""
    asked: set[str] = set()
    for entry in entries:
        if not entry:
            continue
        axis = _axis(entry)
        if axis is None:
            if entry in CATS:
                asked.add(entry)
                continue
            raise ValueError(
                f"unknown content category: {entry} — one ?want= per entry, "
                + " and ".join(f"a {word} is {prefix}<id>" for prefix, word in _NAMED)
            )
        prefix, word = axis
        # a bare prefix names nothing at all, and asking for everything is
        # not what a client that mistyped one meant
        if entry == prefix:
            raise ValueError(f"{prefix}<{word}> names nothing")
        asked.add(entry)
    return frozenset(asked)


def _axis(entry: str) -> tuple[str, str] | None:
    """The (prefix, word) a named entry carries, or None when it names no
    axis. A lookup only — deciding what a bare prefix means is the caller's
    call to make loudly."""
    for prefix, word in _NAMED:
        if entry.startswith(prefix):
            return prefix, word
    return None


class Asked(NamedTuple):
    """A parsed ``?want=`` as the projection reads it: the three kinds of
    ask, kept apart so a caller never has to remember which prefix means
    what (and never reads the wrong set because it is the second one)."""

    #: categories (``CATS``), the blunt ask
    cats: frozenset[str]
    #: the calls named ``tool:<toolCallId>``
    calls: frozenset[str]
    #: the messages named ``think:<entryId>`` — the snapshot's axis only
    msgs: frozenset[str]


def split_want(want: frozenset[str]) -> Asked:
    """A want as the projection reads it. Every entry is one ask, never two:
    the axes are disjoint, and a bare one never reaches here (it is a 400
    out of ``parse_want``)."""

    def behind(prefix: str) -> frozenset[str]:
        return frozenset(w[len(prefix) :] for w in want if w.startswith(prefix))

    return Asked(
        cats=frozenset(w for w in want if w in CATS),
        calls=behind(CALL_PREFIX),
        msgs=behind(THINK_PREFIX),
    )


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


def _owner(node: dict[str, Any], inherited: str | None) -> str | None:
    """The call this node's bodies belong to, if the node says which —
    field names again, not message shapes: a record that carries a
    ``toolCallId`` (a ``tool_execution_*`` frame, a ``toolResult`` message),
    or a tool call itself (an assistant message's part, ``toolcall_end``'s
    ``toolCall``).

    A node that names no call — or names an empty one — inherits the
    enclosing node's answer, so a body nested inside a call's own record is
    that call's. A record that names none anywhere answers None: a tool
    body then rides on the category alone, and so does a thinking body
    (see THINK_PREFIX — a frame names no message)."""
    tid = node.get("toolCallId")
    if isinstance(tid, str) and tid:
        return tid
    if node.get("type") == "toolCall" or (
        isinstance(node.get("id"), str) and isinstance(node.get("arguments"), dict)
    ):
        cid = node.get("id")
        if isinstance(cid, str) and cid:
            return cid
    return inherited


def _walk(
    node: Any,
    keeps: Callable[[str, str | None], bool] | None,
    drop: bool,
    call: str | None = None,
    pairs: set[tuple[str, str | None]] | None = None,
) -> tuple[Any, set[tuple[str, str | None]]]:
    """Collect the heavy bodies under ``node``; with ``drop`` also return the
    projected copy (a body ``keeps`` does not want becomes ``""``/``{}``
    plus its ``*_chars`` and ``*_omitted`` markers).

    ``keeps(category, owning call)`` decides per body, so one projection
    keeps the outputs of the calls a subscriber named and sizes the rest.
    The collection pass passes ``None`` — there is no want to ask, and a
    pass that withholds nothing has no decision to make.

    ``pairs``, when given, collects every ``(category, owning call)`` the
    walk meets — the collection pass is where that is measured, once, at
    publish. The walk is over the record's NODES, not its bytes.

    Input is never mutated: the ring's record is classified with
    ``drop=False`` and a projection is built fresh, so a full subscriber
    still gets the original bytes.
    """
    pairs: set[tuple[str, str | None]] = set() if pairs is None else pairs
    if isinstance(node, list):
        out: list[Any] = []
        for item in node:
            child, _sub = _walk(item, keeps, drop, call, pairs)
            out.append(child)
        return (out, pairs) if drop else (node, pairs)
    if not isinstance(node, dict):
        return (node, pairs)

    call = _owner(node, call)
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
            if value:
                pairs.add((cat, call))
                if keeps is not None and not keeps(cat, call):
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

        child, _sub = _walk(value, keeps, drop, call, pairs)
        if drop:
            out_d[key] = child
    return (out_d, pairs)


def keeper(want: frozenset[str]) -> Callable[[str, str | None], bool]:
    """A subscriber's want as a per-body decision, built once per
    subscription.

    A tool body rides on the CATEGORY or on the CALL it belongs to; a
    thinking body on its CATEGORY alone, because a frame names no message
    for ``think:`` to match — that axis is the snapshot's; every other
    category rides on its own name. A body with no call behind it rides on
    the category too.
    """
    asked = split_want(want)
    everything = "tools" in asked.cats

    def keeps(cat: str, call: str | None) -> bool:
        if cat != "tools":
            return cat in asked.cats
        return everything or (call is not None and call in asked.calls)

    return keeps


def delivery(
    bodies: frozenset[tuple[str, str | None]],
    keeps: Callable[[str, str | None], bool],
) -> frozenset[tuple[str, str | None]]:
    """The bodies of a record's ``bodies`` that a decision KEEPS — and,
    since ``redact`` decides per body, the key those bytes are cached
    under. The key is a function of the RECORD and the ask, never of the
    ask alone, so an event accumulates one entry per distinct answer
    about its own content rather than one per ask it has ever seen.
    """
    return frozenset(p for p in bodies if keeps(*p))


class ContentProjection:
    """The session hub's content policy (see ``app.api.sse.SseHub``)."""

    def heavy_of(self, record: Any) -> Heavy | None:
        """What a published record carries, or None when it carries no heavy
        body (the common case — keeps publish cheap).

        Always the whole walk, never a header shortcut: the record's account
        of itself has to be complete or delivery hands a subscriber content
        from a category it did not name (see Heavy).
        """
        if not isinstance(record, dict):
            return None
        rtype = record.get("type")
        if rtype not in _HEAVY_TYPES:
            return None
        pairs: set[tuple[str, str | None]] = set()
        _walk(record, None, False, None, pairs)
        if not pairs:
            return None
        # a frame that ALSO carries a whole message is never droppable: the
        # chat rides in it and the chat is never projected
        whole = any(k in record for k in ("message", "messages", "toolResults"))
        # the sub-event is only ever a message_update's, and only there is it
        # the frame's own kind
        sub = (
            record.get("assistantMessageEvent")
            if rtype == "message_update"
            else None
        )
        droppable = not whole and (
            rtype in _DROP_WHOLE
            or (isinstance(sub, dict) and sub.get("type") in _DROP_SUBTYPES)
        )
        return Heavy(frozenset(pairs), droppable)

    def redact(
        self, record: Any, keeps: Callable[[str, str | None], bool]
    ) -> dict[str, Any]:
        """The record as a subscriber behind this decision should receive it."""
        projected, _ = _walk(record, keeps, True)
        return projected  # type: ignore[return-value]


CONTENT = ContentProjection()


def project_messages(
    msgs: Iterable[dict[str, Any]], want: frozenset[str]
) -> list[dict[str, Any]]:
    """A whole branch by ONE read of the ask: the projection is the same per
    row, so the split belongs to the branch and not to each row."""
    asked = split_want(want)
    return [_project(asked, m) for m in msgs]


def project_message(msg: dict[str, Any], want: frozenset[str]) -> dict[str, Any]:
    """One snapshot row (see ``project_messages`` for the branch form)."""
    return _project(split_want(want), msg)


def _project(asked: Asked, msg: dict[str, Any]) -> dict[str, Any]:
    """Project one snapshot message (the flat ``entry_to_message`` shape,
    not pi's content parts) by the same rule the stream projects by: a tool
    body rides on the category or on the call it belongs to, and a thinking
    body on the category or on the MESSAGE that carries it — the row's own
    entry id, which only the snapshot has.

    A named row's reasoning arrives whole: the blocks manifest slices each
    part out of one accumulator (ui/src/blocks.ts), so a per-PART ask would
    have to renumber every slice behind the one it kept."""
    out = dict(msg)
    if out.get("role") == "compaction":
        # the summary is withheld like a thinking body; the row (its
        # position in the branch) is control content and always arrives
        if "compaction" not in asked.cats and out.get("summary"):
            out["summary_chars"] = len(out["summary"])
            out["summary"] = ""
            out["summary_omitted"] = True
        return out
    named_msg = isinstance(out.get("id"), str) and out["id"] in asked.msgs
    if "thinking" not in asked.cats and not named_msg and out.get("thinking"):
        out["thinking_chars"] = len(out["thinking"])
        out["thinking"] = ""
        out["thinking_omitted"] = True
        out["thinking_signature"] = ""
    # a tool_result row answers exactly one call: its own
    own = out.get("tool_call_id")
    keep_result = "tools" in asked.cats or (
        isinstance(own, str) and own in asked.calls
    )
    if not keep_result:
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
    if "tools" not in asked.cats:
        listed = out.get("tool_calls")
        if isinstance(listed, list):
            kept = []
            for tc in listed:
                # an assistant row's calls are each their own: the named
                # ones keep their arguments, the rest keep their size
                named = (
                    isinstance(tc, dict)
                    and isinstance(tc.get("id"), str)
                    and tc["id"] in asked.calls
                )
                if isinstance(tc, dict) and tc.get("arguments") and not named:
                    tc = dict(tc)
                    tc["arguments_chars"] = _len(tc["arguments"])
                    tc["arguments"] = {}
                    tc["arguments_omitted"] = True
                kept.append(tc)
            out["tool_calls"] = kept
    return out
