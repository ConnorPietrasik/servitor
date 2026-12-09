"""Unit: the sweep that turns a session's staged facts into a review queue.

Pinned: a new fact is queued once and fires one badge event; re-reading the
same inode is not news; a session whose slot uid cannot be resolved is skipped
rather than read; release ingests before teardown; and the read is gated —
another session's file is not this session's facts.
"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

from app.delivery.service import Delivery
from app.iso.layout import state_paths
from app.learn import LEDGER_DIR, LEDGER_FILE, Learnings, entry_id
from app.lifecycle import EventFeed, LIVE, Lifecycle
from app.registry import Registry
from _grants import CAPS

SID = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

FACT = {
    "host": "careers.example.com",
    "board": "workday-cxs",
    "job": "acme-swe",
    "url": "https://careers.example.com/job/1",
    "seen": "2026-01-02",
    "title": "Experience picker commits on Enter",
    "verified": 'eval "() => window.__wdAddExperience(role, company)"',
    "because": "plain li.click() leaves the row empty; only Enter commits",
}


def fact(**over) -> dict:
    e = {**FACT, **over}
    e["id"] = entry_id(e["verified"], e["because"])
    return e


class SimpleCfg:
    """The LifecycleConfig fields the sweep touches."""

    def __init__(self, registry, state) -> None:
        self.registry = registry
        self.state = state
        # lc.hub mints the session's SseHub with this — without it the feed's
        # hub publish would raise (and be swallowed) instead of routing
        self.sse_ring_bytes: int | None = None


def _lc(tmp_path, *, uid: int | None = None, sids: tuple[str, ...] = (SID,)) -> Lifecycle:
    root = tmp_path / "state"
    state = state_paths(str(root))
    reg = Registry(root / "registry.db")
    for s in sids:
        reg.upsert_session(s, slot="slot1", state=LIVE, capabilities=CAPS)
        (root / "outbox" / s / LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleCfg(reg, state)
    lc.live, lc._hubs, lc._casts = {}, {}, {}
    lc.shutting_down = False
    lc.events = EventFeed(hub_getter=lc.hub)
    lc.usage = SimpleNamespace(invalidate=lambda: None)
    lc.learnings = Learnings(reg, state, Delivery(root), str(root / "config"))
    lc._slot_uid = lambda slot: uid  # type: ignore[method-assign]
    return lc


def _stage(lc: Lifecycle, sid: str, *entries: dict) -> str:
    d = lc.cfg.state.outbox_for(sid)
    path = f"{d}/{LEDGER_DIR}/{LEDGER_FILE}"
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return path


def _kinds(lc: Lifecycle) -> list[tuple[str, str, object]]:
    return [
        (e["kind"], e["session_id"], json.loads(e["detail"]))
        for e in lc.events._items
    ]


async def test_a_new_fact_is_queued_once(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    _stage(lc, SID, fact())
    assert await lc.learnings_tick() == [SID]
    assert _kinds(lc) == [
        ("learnings_staged", SID, {"new": 1, "pending": 1, "pending_total": 1})
    ]
    assert lc.cfg.registry.pending_learning_count(SID) == 1
    # the event really rides the session's stream, not just the feed
    assert lc.hub_if_present(SID) is not None
    # the same inode, re-swept: not news, no event, no second row
    assert await lc.learnings_tick() == []
    assert len(lc.events._items) == 1
    assert lc.cfg.registry.learning_counts()["pending"] == 1


async def test_an_unchanged_ledger_moves_no_row(tmp_path):
    """The sweep is gated on the file's version stamp: re-reading an unchanged
    ledger would re-stamp last_seen (churning the queue's ETag every sweep)
    and write the DB for nothing."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _stage(lc, SID, fact())
    assert await lc.learnings_tick() == [SID]
    first = lc.cfg.registry.learning_get(fact()["id"])
    time.sleep(0.01)
    assert await lc.learnings_tick() == []
    again = lc.cfg.registry.learning_get(fact()["id"])
    assert again["last_seen"] == first["last_seen"] and again["hits"] == first["hits"]
    # the ledger grows: the new fact is news; the OLD row keeps its stamp —
    # the same session re-reporting is not a new reporter
    with open(path, "a") as f:
        f.write(json.dumps(fact(verified="fill #postal-code 95131", because="type races")) + "\n")
    assert await lc.learnings_tick() == [SID]
    old = lc.cfg.registry.learning_get(fact()["id"])
    assert old["last_seen"] == first["last_seen"] and old["hits"] == 1
    assert lc.cfg.registry.learning_counts()["pending"] == 2


async def test_a_second_session_meeting_it_is_evidence_not_a_second_fact(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid(), sids=(SID, OTHER))
    _stage(lc, SID, fact())
    await lc.learnings_tick()
    _stage(lc, OTHER, fact())
    assert await lc.learnings_tick() == [OTHER]
    assert lc.cfg.registry.learning_counts() == {
        "pending": 1, "accepted": 0, "rejected": 0,
    }
    assert lc.cfg.registry.pending_learning_counts() == {OTHER: 1}
    assert _kinds(lc)[-1] == (
        "learnings_staged",
        OTHER,
        {"new": 0, "pending": 1, "pending_total": 1},
    )


async def test_no_slot_uid_means_no_read(tmp_path, caplog):
    # no slot uid: no gate, so no read and nothing queued
    lc = _lc(tmp_path, uid=None)
    _stage(lc, SID, fact())
    assert await lc.learnings_tick() == []
    assert lc.cfg.registry.learning_counts()["pending"] == 0
    assert lc.events._items == []
    # the release path still names the ledger it could not read: a quiet
    # mark-ingested would hide the facts for good
    assert await lc.sweep_learnings(SID, None) is False
    assert "slot uid cannot be resolved" in caplog.text


async def test_the_wrong_uid_reads_nothing(tmp_path, caplog):
    lc = _lc(tmp_path, uid=os.getuid() + 1)
    _stage(lc, SID, fact())
    assert await lc.learnings_tick() == []
    assert lc.cfg.registry.learning_counts()["pending"] == 0
    # a gate-refused ledger is a warning, never silence: the sweep marks the
    # version ingested either way, so a quiet skip would hide the facts
    # until the bytes move again
    assert "root-read gate refused" in caplog.text


async def test_release_catches_what_the_last_tick_missed(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    path = _stage(lc, SID, fact())
    assert await lc.sweep_learnings(SID, os.getuid()) is True
    # a file written after the sweep still lands before the teardown
    with open(path, "a") as f:
        f.write(json.dumps(fact(verified="fill #postal-code 95131", because="type races")) + "\n")
    assert await lc.sweep_learnings(SID, os.getuid()) is True
    assert lc.cfg.registry.learning_counts()["pending"] == 2
    # and an unchanged ledger at release is not re-read
    assert await lc.sweep_learnings(SID, os.getuid()) is False


async def test_a_torn_or_junk_line_is_skipped_not_fatal(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    path = _stage(lc, SID, fact())
    with open(path, "a") as f:
        f.write('{"host": "x", "title": "missing the command and the reason"}\n')
        f.write('{"broken": \n')
        f.write("\n")
    assert await lc.learnings_tick() == [SID]
    assert lc.cfg.registry.learning_counts()["pending"] == 1


async def test_the_ingest_stamp_dies_with_the_session(tmp_path):
    """The ingest map is keyed by sid and sids are never re-minted: a stamp
    kept past the release is a leak that only a restart clears."""
    lc = _lc(tmp_path, uid=os.getuid())
    _stage(lc, SID, fact())
    await lc.learnings_tick()
    assert lc.learnings.staged_due(SID) is None  # stamped: nothing due
    lc.learnings.forget_staged(SID)
    assert lc.learnings.staged_due(SID) is not None  # the stamp is gone
