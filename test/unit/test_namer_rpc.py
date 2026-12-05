"""Unit: the namer's RPC conversation (naming.run_namer).

The namer STAYS OPEN across corrective turns: a reply that breaks the
title contract goes back with the complaint instead of being mangled.
These tests pin the conversation mechanics against a scripted fake
process — one JSONL batch per prompt written — so the correction loop,
the rejection paths, and the early-exit path are deterministic. The
real-pi shape (flags accepted, setuid, the router) is the conformance
suite's job.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import naming
from app.rpc.launch import build_namer_launch


def _record(**kw) -> bytes:
    return json.dumps(kw).encode("utf-8") + b"\n"


def _response(req_id: str, *, success: bool = True, error=None) -> bytes:
    rec = {"id": req_id, "type": "response", "command": "prompt", "success": success}
    if error is not None:
        rec["error"] = error
    return _record(**rec)


def _assistant(text: str) -> bytes:
    return _record(
        type="message_end",
        message={"role": "assistant", "content": [{"type": "text", "text": text}]},
    )


def _settled(aborted: bool = False) -> bytes:
    return _record(type="agent_settled", aborted=aborted)


class _FakeStdin:
    """Captures every prompt; feeding the scripted batch for that prompt
    happens HERE — the records exist by the time the turn waits, and a
    turn's records never precede its prompt (the shape a real pi has)."""

    def __init__(self, batches: list[bytes]):
        self._batches = batches
        self.written: list[bytes] = []
        self._closed = False
        self.stdout: asyncio.StreamReader | None = None

    def write(self, data: bytes) -> None:
        self.written.append(data)
        idx = len(self.written) - 1
        if self.stdout is not None and idx < len(self._batches):
            self.stdout.feed_data(self._batches[idx])

    async def drain(self) -> None:
        pass

    def is_closing(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True


class _FakeProc:
    """A pi that speaks scripted JSONL: one batch per prompt written.
    Built INSIDE the running loop (StreamReader binds one)."""

    def __init__(self, batches: list[bytes], *, exit_eof: bool = False, running: bool = False):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.stdin = _FakeStdin(batches)
        self.stdin.stdout = self.stdout
        # running=True: pi has NOT exited (the reap ladder has work to do)
        self.returncode: int | None = None if running else 0
        if exit_eof:
            self.stdout.feed_eof()

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def _launch() -> object:
    return build_namer_launch(
        node_bin="/usr/bin/node",
        cli_js="/opt/pi/cli.js",
        home="/home/slot1",
        user="slot1",
        agent_dir="/x/agent-dir",
        omnissiah_api_key="k",
    )


def _run_script(monkeypatch, batches: list[bytes], *, exit_eof: bool = False, running: bool = False):
    """One scripted conversation: (title-or-None, the fake proc)."""

    async def main():
        proc = _FakeProc(batches, exit_eof=exit_eof, running=running)

        async def fake_spawn(argv, *, slot, cwd, env, stdin, stdout, stderr):
            return proc

        monkeypatch.setattr(naming, "spawn_setuid", fake_spawn)
        title = await naming.run_namer(
            _launch(), "name this",
            ident=SimpleNamespace(name="slot1"), cwd="/home/slot1",
        )
        return title, proc

    return asyncio.run(main())


def test_one_turn_happy_path(monkeypatch):
    title, proc = _run_script(
        monkeypatch,
        [_response("namer-0") + _assistant("Flaky Test Fix") + _settled()],
    )
    assert title == "Flaky Test Fix"
    assert len(proc.stdin.written) == 1  # no correction needed: ONE turn
    # the prompt rode the RPC command on stdin, not argv
    cmd = json.loads(proc.stdin.written[0])
    assert cmd["type"] == "prompt" and cmd["message"] == "name this"


def test_over_long_reply_comes_back_instead_of_being_truncated(monkeypatch):
    long = "x" * (naming.MAX_NAME_LEN + 30)
    title, proc = _run_script(
        monkeypatch,
        [
            _response("namer-0") + _assistant(long) + _settled(),
            _response("namer-1") + _assistant("Short Fix") + _settled(),
        ],
    )
    assert title == "Short Fix"
    assert len(proc.stdin.written) == 2
    # the corrective turn is the complaint: the length, the limit, and
    # the contract — sent in the SAME open process (one spawn)
    complaint = json.loads(proc.stdin.written[1])["message"]
    assert str(naming.MAX_NAME_LEN) in complaint
    assert "ONLY" in complaint


def test_chatter_comes_back_as_a_single_line_ask(monkeypatch):
    title, proc = _run_script(
        monkeypatch,
        [
            _response("namer-0") + _assistant("Sure:\nFlaky Test Fix") + _settled(),
            _response("namer-1") + _assistant("Flaky Test Fix") + _settled(),
        ],
    )
    assert title == "Flaky Test Fix"
    complaint = json.loads(proc.stdin.written[1])["message"]
    assert "single line" in complaint.lower()


def test_corrections_are_bounded_then_the_run_fails(monkeypatch):
    long = "x" * (naming.MAX_NAME_LEN + 5)
    title, proc = _run_script(
        monkeypatch,
        [
            _response(f"namer-{i}") + _assistant(long) + _settled()
            for i in range(1 + naming.NAMER_CORRECTIONS)
        ],
    )
    # the model never corrects: the run fails (the pump's retry bound
    # decides whether to ask again) — no mangled name is ever returned
    assert title is None
    assert len(proc.stdin.written) == 1 + naming.NAMER_CORRECTIONS


def test_rejected_prompt_is_a_failure(monkeypatch):
    title, _ = _run_script(monkeypatch, [_response("namer-0", success=False, error="no model")])
    assert title is None


def test_process_ending_mid_run_is_a_failure(monkeypatch):
    # the response arrives, then pi dies before the run settles
    title, _ = _run_script(monkeypatch, [_response("namer-0")], exit_eof=True)
    assert title is None


def test_aborted_run_is_a_failure(monkeypatch):
    title, _ = _run_script(
        monkeypatch, [_response("namer-0") + _assistant("x") + _settled(aborted=True)]
    )
    assert title is None


def test_the_process_is_reaped_on_every_path(monkeypatch):
    # happy path: the RPC process is STILL RUNNING when the answer lands
    # (RPC pi lives until told to stop) — stdin EOF (pi's orderly shutdown
    # rung) ends it; the namer never outlives the answer
    title, proc = _run_script(
        monkeypatch,
        [_response("namer-0") + _assistant("Ok") + _settled()],
        running=True,
    )
    assert title == "Ok"
    assert proc.stdin.is_closing()  # stdin EOF was rung 1

    # failure path: the child is still running — the reap ladder ends it
    # (stdin EOF rung), never left outlive the failed conversation
    title, dead = _run_script(
        monkeypatch,
        [_response("namer-0", success=False, error="x")],
        running=True,
    )
    assert title is None
    assert dead.returncode is not None


@pytest.mark.parametrize("bad", ["", "   ", "\n"])
def test_empty_reply_gets_a_corrective_turn(monkeypatch, bad):
    title, _ = _run_script(
        monkeypatch,
        [
            _response("namer-0") + _assistant(bad) + _settled(),
            _response("namer-1") + _assistant("Recovered") + _settled(),
        ],
    )
    assert title == "Recovered"
