"""Unit: the naming queue (lifecycle's pump).

The pump is the naming queue's ONE worker: asks queue instead of being
dropped when the namer is busy, a failed run is re-queued, and a run that
finds nothing to name yet is left to the next ask. The namer process
itself is stubbed: these tests pin the queueing and retry contract, not
the pi call.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import naming
from app.lifecycle import Lifecycle
from app.registry import CLEANING, DRAINING, Registry
from _grants import CAPS

SID_A = "aaaaaaaa-1111-2222-3333-444444444444"
SID_B = "bbbbbbbb-5555-6666-7777-888888888888"

MESSAGES = [
    {"role": "user", "text": "fix the flaky test"},
    {"role": "assistant", "text": "on it — the race is in the setup"},
]


def _lc(tmp_path) -> Lifecycle:
    """Lifecycle with __init__ skipped: real registry (sqlite); the naming
    run's seams (transcript read, config lower, uid lookup, namer process)
    are per-test stubs."""
    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleNamespace(
        registry=Registry(str(tmp_path / "registry.db")),
        state=SimpleNamespace(
            scratch=str(tmp_path / "scratch"), config=str(tmp_path / "config")
        ),
        pi=SimpleNamespace(node_bin="/usr/bin/node", cli_js="/opt/pi/cli.js"),
        api_key="k",
    )
    lc.live = {}
    lc.events = SimpleNamespace(add=lambda *a, **k: None)
    lc.shutting_down = False
    lc._namer = None
    lc._namer_attempt = None
    lc._namer_sid = None
    lc._namer_queue = {}
    return lc


def _stub_run(monkeypatch, run_namer):
    """Wire the namer process + uid lookup to stubs (the transcript read is
    _stub_messages)."""
    monkeypatch.setattr(naming, "run_namer", run_namer)
    monkeypatch.setattr(
        "app.lifecycle.slot_identity", lambda name: SimpleNamespace(name=name)
    )


def _stub_messages(lc, monkeypatch, messages):
    async def fake_fetch(session_id, want=frozenset()):
        return {"messages": messages}

    lc.fetch_messages = fake_fetch  # type: ignore[method-assign]


def test_shutdown_refuses_the_ask(tmp_path, monkeypatch):
    """A shut-down app refuses the ask instead of answering 'scheduled'
    for work its pump would drop on its own guard."""
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, MESSAGES)
    _stub_run(monkeypatch, _ok_namer)
    lc.shutting_down = True

    async def main():
        with pytest.raises(RuntimeError):
            await lc.request_autoname(SID_A)
        assert lc._namer_queue == {}
        assert lc._namer is None

    asyncio.run(main())


async def _ok_namer(launch, prompt, *, ident, cwd):
    return "Flaky Test Fix"


def test_busy_namer_queues_instead_of_dropping(tmp_path, monkeypatch):
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    reg.upsert_session(SID_B, slot="slot2", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, MESSAGES)
    prompts: list[str] = []

    async def counting(launch, prompt, *, ident, cwd):
        prompts.append(prompt)
        return "Some Title"

    _stub_run(monkeypatch, counting)

    async def main():
        assert await lc.request_autoname(SID_A) == {"scheduled": True, "named": False}
        # the namer is busy with A: B's ask QUEUES (the old code dropped it)
        assert await lc.request_autoname(SID_B) == {"scheduled": True, "named": False}
        # a repeat ask for a queued/running session is deduped
        assert await lc.request_autoname(SID_A) == {"scheduled": False, "named": False}
        await lc._namer  # the pump drains the queue
        assert reg.get(SID_A).display_name == "Some Title"
        assert reg.get(SID_A).named is True
        assert reg.get(SID_B).display_name == "Some Title"
        assert reg.get(SID_B).named is True
        assert len(prompts) == 2

    asyncio.run(main())


def test_failed_run_is_retried(tmp_path, monkeypatch):
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, MESSAGES)
    attempts: list[int] = []

    async def flaky(launch, prompt, *, ident, cwd):
        attempts.append(1)
        return None if len(attempts) == 1 else "Recovered Title"

    _stub_run(monkeypatch, flaky)

    async def main():
        await lc.request_autoname(SID_A)
        await lc._namer
        assert len(attempts) == 2  # the failure did not lose the ask
        assert reg.get(SID_A).display_name == "Recovered Title"

    asyncio.run(main())


def test_persistent_failure_keeps_retrying(tmp_path, monkeypatch):
    """A failed run is re-queued without a bound: the model is local, so a
    failure is treated as transient and the ask survives until it lands."""
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, MESSAGES)
    attempts: list[int] = []

    async def flaky(launch, prompt, *, ident, cwd):
        attempts.append(1)
        return None if len(attempts) < 4 else "Recovered Title"

    _stub_run(monkeypatch, flaky)

    async def main():
        await lc.request_autoname(SID_A)
        await lc._namer
        assert len(attempts) == 4  # three failures did not lose the ask
        assert reg.get(SID_A).display_name == "Recovered Title"

    asyncio.run(main())


def test_no_exchange_yet_is_not_a_failure(tmp_path, monkeypatch):
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, [])  # nothing to name yet
    calls: list[int] = []

    async def never(launch, prompt, *, ident, cwd):
        calls.append(1)
        return "Never"

    _stub_run(monkeypatch, never)

    async def main():
        await lc.request_autoname(SID_A)
        await lc._namer
        # no exchange is not a failure: no namer process, no retry — the
        # NEXT ask (the user leaves again) is what retries
        assert calls == []
        assert reg.get(SID_A).named is False
        assert lc._namer_queue == {}

    asyncio.run(main())


def test_human_naming_mid_run_settles_it(tmp_path, monkeypatch):
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    _stub_messages(lc, monkeypatch, MESSAGES)

    async def late_human(launch, prompt, *, ident, cwd):
        reg.set_display_name(SID_A, "Mine", user=True)  # named while the model answered
        return "Theirs"

    _stub_run(monkeypatch, late_human)

    async def main():
        await lc.request_autoname(SID_A)
        await lc._namer
        assert reg.get(SID_A).display_name == "Mine"
        assert lc._namer_queue == {}  # settled: no retry

    asyncio.run(main())


def test_named_and_released_rows_are_not_queued(tmp_path, monkeypatch):
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    reg.upsert_session(SID_B, slot="slot2", capabilities=CAPS)
    reg.set_display_name(SID_A, "Already mine", user=True)
    reg.set_state(SID_B, DRAINING)
    reg.set_state(SID_B, CLEANING)
    _stub_messages(lc, monkeypatch, MESSAGES)
    _stub_run(monkeypatch, _ok_namer)

    async def main():
        assert await lc.request_autoname(SID_A) == {"scheduled": False, "named": True}
        with pytest.raises(KeyError):
            await lc.request_autoname(SID_B)  # past LIVE: on its way out
        assert lc._namer_queue == {}

    asyncio.run(main())


def test_pump_side_fault_keeps_the_queue(tmp_path, monkeypatch):
    """A fault the attempt was not supposed to produce (a pump-side bug, a
    dead loop) counts as that run's failure — the ask is re-queued, never
    lost — and the pump SURVIVES it: the other sessions' asks still run."""
    lc = _lc(tmp_path)
    reg = lc.cfg.registry
    reg.upsert_session(SID_A, slot="slot1", capabilities=CAPS)
    reg.upsert_session(SID_B, slot="slot2", capabilities=CAPS)

    calls: list[str] = []

    async def fault_on_a(session_id):  # replaces the attempt wholesale
        calls.append(session_id)
        if session_id == SID_A and len(calls) == 1:
            raise RuntimeError("pump-side fault")
        # the real attempt settles the row itself and returns an outcome
        return "named" if reg.set_display_name(session_id, "Named", user=False) else "skipped"

    lc._autoname_attempt = fault_on_a  # type: ignore[method-assign]

    async def main():
        await lc.request_autoname(SID_A)
        await lc.request_autoname(SID_B)
        await lc._namer  # the pump drains the queue through the fault
        # B was never dropped: the queue outlived the pump-side fault, and
        # the faulted ask came back for its retry
        assert calls == [SID_A, SID_B, SID_A]
        assert reg.get(SID_A).display_name == "Named"
        assert reg.get(SID_A).named is True
        assert reg.get(SID_B).display_name == "Named"
        assert reg.get(SID_B).named is True
        assert lc._namer_queue == {}

    asyncio.run(main())
