"""The session namer — a fork of the agent, never the session itself.

A session's name is the human's whenever they give one; until then a
short-lived pi process minted from the transcript's opening names it.
The naming task rides no session: ``--no-session`` (nothing is ever
written to a transcript), no tools, no extensions — and
``--system-prompt`` carries the namer's OWN instruction, which replaces
the config's SYSTEM.md entirely, so the call is a model call and nothing
else: no Servitor persona, no paths, no env beyond what the launch
allowlist already permits. The namer can touch nothing but the excerpt
it is handed.

The namer runs in RPC mode and STAYS OPEN across corrective turns: a
reply that breaks the title contract (chatter around the name, a name
over the length limit, pure markup) is sent back with the complaint —
the model corrects itself inside the same conversation, its own rejected
reply still in context — instead of the app silently mangling it (a
truncated name, a discarded line). Bounded: ``NAMER_CORRECTIONS`` turns,
then the run fails.

The excerpt comes from the app, through the transcript's own authority
(the live process while it lives, the file when it is dead); the namer
never reads a session file itself. The prompt carries the opening of the
conversation and nothing else. A failed or timed-out naming is a log
line: a name is a convenience, never a gate.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable

from app.iso.spawn import SlotIdentity, spawn_setuid
from app.registry import normalize_name
from app.rpc.framer import LFFramer, encode_command
from app.rpc.launch import NAMER_MAX_WORDS, NAMER_TITLE_RULES, Launch

log = logging.getLogger(__name__)

#: The namer answers one prompt; this is process management (the
#: same class as the shutdown grace), not a capability cap. It bounds
#: the WHOLE conversation — the opening ask plus every corrective turn.
NAMER_TIMEOUT_SEC = 600.0

#: Corrective turns per naming run: a reply that breaks the title
#: contract is sent back with the complaint, and the model fixes it in
#: the SAME open process. Past this bound the run fails.
NAMER_CORRECTIONS = 2

#: Grace for pi's orderly exit on stdin EOF before the kill rung — the
#: session driver's shutdown ladder, one child.
NAMER_REAP_GRACE_SEC = 5.0

#: The longest a name may be — the registry stores what it is given; the
#: UI ellipses. One constant so the human path and the namer agree.
MAX_NAME_LEN = 80


def settled_name(name: str) -> str:
    """A name's final shape and size: the registry's ONE shape
    (normalize_name) plus the length gate. BOTH human paths settle through
    it — the rename and the create-time name — so neither can store a name
    the other would reject."""
    name = normalize_name(name)
    if not name:
        raise ValueError("the name is empty")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(
            f"the name is longer than {MAX_NAME_LEN} characters"
        )
    return name


#: How much of the opening the excerpt carries. The namer names a
#: conversation from its FIRST exchange; the truncation sizes the prompt,
#: it never bounds what the session may do.
_TURN_CHARS = 1200
_MAX_USER_TURNS = 3
_MAX_ASSISTANT_TURNS = 2

_TITLE_PREFIX = re.compile(r"^\s*(?:title|name)\s*[:\-]\s*", re.I)
#: matched wrapper pairs, longest first: a wrapper only comes off when it
#: WRAPS (both ends), so a legitimate leading character ("#1 fan fix")
#: survives — unlike a blind end-strip of every noise character.
_TITLE_WRAPPERS = (("**", "**"), ("__", "__"), ("*", "*"), ("_", "_"))
_TITLE_HEADING = re.compile(r"^#{1,6}\s+")
_TITLE_TRAIL_PUNCT = re.compile(r"[.,;:!?]+$")


def _text_of(msg: dict[str, Any]) -> str:
    t = msg.get("text")
    return t.strip() if isinstance(t, str) else ""


def build_excerpt(messages: list[dict[str, Any]]) -> str | None:
    """The conversation's opening as namer fodder: the first turns in the
    order the conversation happened — up to ``_MAX_USER_TURNS`` user turns
    interleaved with up to ``_MAX_ASSISTANT_TURNS`` assistant replies, each
    truncated (the truncation sizes the prompt, never reorders the exchange).
    None when there is nothing to name yet (no user text, or no assistant
    reply — the naming signal is the exchange itself)."""
    blocks: list[str] = []
    users = 0
    assistants = 0
    for m in messages:
        role = m.get("role")
        text = _text_of(m)
        if not text:
            continue
        if role == "user" and users < _MAX_USER_TURNS:
            blocks.append(f"<user>\n{text[:_TURN_CHARS]}")
            users += 1
        elif role == "assistant" and assistants < _MAX_ASSISTANT_TURNS:
            blocks.append(f"<assistant>\n{text[:_TURN_CHARS]}")
            assistants += 1
    if not users or not assistants:
        return None
    return "\n\n".join(blocks)


def build_prompt(excerpt: str) -> str:
    return (
        "You are naming a chat session for its owner. Below is the opening "
        "of one conversation.\n"
        # the title contract is NAMER_TITLE_RULES' — one statement, shared
        # with the system prompt, so the two can never disagree
        f"Reply with ONLY a short title for it: {NAMER_TITLE_RULES}. Reply "
        "with nothing else — no explanation, no markdown.\n"
        "\n--- conversation opening ---\n"
        f"{excerpt}\n"
        "--- end ---"
    )


def _clean_line(line: str) -> str:
    """One line of a reply, stripped of unambiguous noise: heading marker,
    matched quote/backtick pairs, matched emphasis wrappers, a title/name
    lead-in word, stray noise quotes (a trailing one always; a leading one
    only when it is the line's sole occurrence — an interior match later
    means the character is part of the name, '"Weird" Eyes' keeps its
    opening quote), trailing punctuation, collapsed whitespace. What is
    NOT done here is judgement: a multi-line reply or an over-long name is
    the model's to correct (judge_title), never the app's to mangle."""
    line = _TITLE_HEADING.sub("", line)
    # matched quote/backtick pairs, then matched emphasis wrappers
    while len(line) >= 2 and line[0] == line[-1] and line[0] in "\"'`":
        line = line[1:-1].strip()
    for opener, closer in _TITLE_WRAPPERS:
        while (
            len(line) >= len(opener) + len(closer)
            and line.startswith(opener)
            and line.endswith(closer)
        ):
            line = line[len(opener): len(line) - len(closer)].strip()
    line = _TITLE_PREFIX.sub("", line)
    for noise in "\"'`":
        while len(line) > 1 and line[-1] == noise:
            line = line[:-1].rstrip()
        if len(line) > 1 and line[0] == noise and line.count(noise) == 1:
            line = line[1:].lstrip()
    line = _TITLE_TRAIL_PUNCT.sub("", line).strip()
    return re.sub(r"\s+", " ", line)


def judge_title(raw: str) -> tuple[str | None, str | None]:
    """One reply against the title contract: ``(title, None)`` when the
    reply IS a usable name, else ``(None, complaint)`` — the complaint is
    the corrective turn's message (the model sees its own rejected reply
    in context and fixes it). Nothing is silently mangled: a name over
    the limit is sent back to be shortened, never truncated mid-word; a
    lead-in or an explanation after the name means the reply is not the
    contract, and it goes back for a single line."""
    lines = [c.strip() for c in raw.splitlines() if c.strip()]
    if not lines:
        return None, (
            "Your reply was empty. Reply with ONLY the session name, "
            "nothing else."
        )
    if len(lines) > 1:
        return None, (
            "Reply with ONLY the session name on a single line — no "
            "lead-in, no explanation, nothing else."
        )
    line = _clean_line(lines[0])
    if not line or not re.search(r"\w", line):
        return None, (
            "That reply carries no name. Reply with ONLY the session "
            "name, nothing else."
        )
    if len(line) > MAX_NAME_LEN:
        return None, (
            f"That name is {len(line)} characters, longer than the "
            f"{MAX_NAME_LEN}-character limit. Reply with ONLY a shorter "
            "session name, nothing else."
        )
    words = line.split()
    if len(words) > NAMER_MAX_WORDS:
        return None, (
            f"That name is {len(words)} words, longer than the "
            f"{NAMER_MAX_WORDS}-word limit. Reply with ONLY a shorter "
            "session name, nothing else."
        )
    return line, None


# ---------------------------------------------------------------------- #
# the RPC conversation                                                     #
# ---------------------------------------------------------------------- #


class _NamerError(RuntimeError):
    """The conversation broke: the process ended mid-run, a prompt was
    rejected, or the run ended aborted."""


def _assistant_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


class _EventStream:
    """The namer's RPC stdout: JSONL records in arrival order, with
    predicate waiters. A record may have arrived before anyone waits —
    the scan from ``since`` covers it, so there is no lost-wakeup."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self._framer = LFFramer(self._on_record)
        self._waiters: list[tuple[Callable[[dict[str, Any]], bool], asyncio.Future]] = []
        self._eof = asyncio.Event()

    def _on_record(self, rec: dict[str, Any]) -> None:
        self.records.append(rec)
        for pred, fut in list(self._waiters):
            if not fut.done() and pred(rec):
                fut.set_result(rec)

    def feed(self, chunk: bytes) -> None:
        self._framer.feed_bytes(chunk)

    def done(self) -> None:
        self._eof.set()

    async def wait(
        self, pred: Callable[[dict[str, Any]], bool], *, since: int = 0
    ) -> dict[str, Any]:
        for rec in self.records[since:]:
            if pred(rec):
                return rec
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        waiter = (pred, fut)
        self._waiters.append(waiter)
        eof_task = asyncio.ensure_future(self._eof.wait())
        try:
            done, _ = await asyncio.wait(
                {fut, eof_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if fut in done:
                return fut.result()
            raise _NamerError("the namer's process ended before the record arrived")
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            eof_task.cancel()


async def _pump_stdout(stdout: asyncio.StreamReader, stream: _EventStream) -> None:
    """Feed stdout through the framer until EOF (a client that stops
    reading can stall pi — the reader never stops)."""
    try:
        while True:
            chunk = await stdout.read(65536)
            if not chunk:
                break
            stream.feed(chunk)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass  # the waiter side sees EOF and fails the turn
    finally:
        stream.done()


async def _drain_stderr(stderr: asyncio.StreamReader, sink: bytearray) -> None:
    try:
        while True:
            chunk = await stderr.read(65536)
            if not chunk:
                break
            sink.extend(chunk)
    except Exception:
        pass


async def _turn(
    stream: _EventStream,
    proc: asyncio.subprocess.Process,
    message: str,
    req_id: str,
) -> str:
    """One RPC turn: prompt in, settled out; return the run's last
    assistant text (the final answer — any earlier assistant message of
    the run, e.g. a tool call the namer has no tools for, carries no
    text or is superseded)."""
    start = len(stream.records)
    proc.stdin.write(encode_command({"id": req_id, "type": "prompt", "message": message}))
    await proc.stdin.drain()
    res = await stream.wait(
        lambda r: r.get("type") == "response" and r.get("id") == req_id,
        since=start,
    )
    if not res.get("success"):
        raise _NamerError(f"prompt rejected: {res.get('error')}")
    settled = await stream.wait(
        lambda r: r.get("type") == "agent_settled", since=start
    )
    if settled.get("aborted"):
        raise _NamerError("the run ended aborted")
    text = ""
    for rec in stream.records[start:]:
        if rec.get("type") == "message_end":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = _assistant_text(msg) or text
    return text


async def _conversation(
    proc: asyncio.subprocess.Process, prompt: str, err_sink: bytearray
) -> str | None:
    """The whole naming conversation in ONE open process: the opening
    ask, then a bounded run of corrective turns while the reply breaks
    the title contract."""
    stream = _EventStream()
    reader = asyncio.ensure_future(_pump_stdout(proc.stdout, stream))
    drainer = asyncio.ensure_future(_drain_stderr(proc.stderr, err_sink))
    try:
        message = prompt
        for turn in range(1 + NAMER_CORRECTIONS):
            reply = await _turn(stream, proc, message, f"namer-{turn}")
            title, complaint = judge_title(reply)
            if title is not None:
                return title
            log.warning(
                "namer: reply rejected (turn %d): %r", turn, reply[:200]
            )
            message = complaint
        return None
    finally:
        reader.cancel()
        drainer.cancel()


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """The child's end, one ladder (the session driver's shape, one
    child): stdin EOF is pi's orderly shutdown rung; SIGKILL is the rung
    that guarantees the exit. A cancel landing mid-reap still kills —
    the child never outlives the intent."""
    if proc.returncode is not None:
        return
    try:
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        await asyncio.wait_for(proc.wait(), NAMER_REAP_GRACE_SEC)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            await proc.wait()
        except asyncio.CancelledError:
            pass  # a second cancel lands mid-reap: the kill already did
    except asyncio.CancelledError:
        proc.kill()
        try:
            await proc.wait()
        except asyncio.CancelledError:
            pass
        raise


async def run_namer(
    launch: Launch, prompt: str, *, ident: SlotIdentity, cwd: str
) -> str | None:
    """One naming conversation: the prompt in, a contract-checked title
    out — corrective turns while the reply breaks the contract, inside
    the SAME open process. None on any failure (a bad exit, a timeout,
    a reply the model cannot correct) — the caller logs and moves on."""
    proc = None
    err: bytearray = bytearray()
    try:
        proc = await spawn_setuid(
            launch.argv,
            slot=ident,
            cwd=cwd,
            env=launch.env_dict,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return await asyncio.wait_for(
            _conversation(proc, prompt, err), timeout=NAMER_TIMEOUT_SEC
        )
    except asyncio.TimeoutError:
        log.warning(
            "namer: timed out after %ss: %s",
            NAMER_TIMEOUT_SEC,
            (err or b"")[:400].decode("utf-8", "replace"),
        )
        return None
    except asyncio.CancelledError:
        raise  # the app/release is cancelling: the child dies in the finally
    except Exception:
        log.warning(
            "namer: run failed: %s", (err or b"")[:400].decode("utf-8", "replace")
        )
        log.debug("namer: failure detail", exc_info=True)
        return None
    finally:
        if proc is not None:
            await _reap(proc)
