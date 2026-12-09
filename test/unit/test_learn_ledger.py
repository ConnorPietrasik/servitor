"""The learning ledger: the format, the queue, and the accept's write.

Pinned: the id is the fact and nothing else, one accept writes one file per
host through the store, and the installed store never takes on a duplicate or
a re-phrasing silently. The read gate is exercised by handing
:func:`owned_open` the uid the file does and does not have — no root needed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.delivery.service import Delivery
from app.delivery.store import DeliveryError
from app.iso.layout import state_paths
from app.learn import (
    LEDGER_DIR,
    LEDGER_FILE,
    LIB_DIR,
    MAX_FIELD,
    Learnings,
    clean_host,
    entry_id,
    installed_rel,
    make_entry,
    overlap_with,
    parse_ledger,
    render_ledger,
)
from app.registry import Registry
from _grants import CAPS

ATS_TEXT = (
    "Workday CXS: the experience row commits on Enter, never on click.\n"
    "The helper is window.__wdAddExperience(role, company).\n"
)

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
OTHER = {
    **FACT,
    "host": "jobs.other.example",
    "verified": "fill #postal-code 95131",
    "because": "type races the masked input",
}


def line(**over) -> str:
    e = {**FACT, **over}
    e["id"] = entry_id(e["verified"], e["because"])
    return json.dumps(e)


def write_ledger(out: Path, *lines: str) -> None:
    (out / LEDGER_FILE).write_text("".join(ln + "\n" for ln in lines))


# ---- the format ------------------------------------------------------- #


def test_id_is_the_fact_and_nothing_else():
    same = entry_id(FACT["verified"], FACT["because"])
    # provenance never enters the id: another URL, day, title, or host
    assert (
        entry_id(
            '  EVAL  "() => window.__wdAddExperience(role, company)" ',
            "plain li.click() leaves   the row empty; only Enter commits",
        )
        == same
    )
    assert entry_id(FACT["verified"], "a different failure entirely") != same


def test_make_entry_refuses_a_claim_that_is_not_a_fact():
    assert make_entry({}) is None
    assert make_entry("not a dict") is None
    for field in ("host", "title", "verified", "because"):
        assert make_entry({**FACT, field: ""}) is None, field
    # over-cap fields are truncated
    long = make_entry({**FACT, "verified": "x" * (MAX_FIELD + 50)})
    assert long is not None and len(long["verified"]) == MAX_FIELD


def test_make_entry_takes_its_fields_and_no_others():
    e = make_entry({**FACT, "sid": "not mine", "extra": "rides nowhere"})
    assert "sid" not in e and "extra" not in e
    assert set(e) == {
        "id", "host", "board", "job", "url", "seen", "title", "verified", "because",
    }


def test_host_key_is_one_shape():
    for raw in (
        "careers.example.com",
        "https://careers.Example.com/jobs/1?x=2",
        " careers.example.com:443 ",
        "user@careers.example.com/p",
    ):
        assert clean_host(raw) == "careers.example.com", raw
    assert clean_host("not a host!!") == "notahost"
    assert clean_host("///") == ""
    # leading dots go the way the library filename goes (the file's name is
    # the host key); an all-dots host cleans to nothing — a refusal, not a path
    assert clean_host(".careers.example.com") == "careers.example.com"
    assert clean_host("..") == ""
    assert clean_host("...") == ""


def test_entry_survives_the_line_it_was_written_as():
    e = make_entry(FACT)
    assert parse_ledger(json.dumps({**FACT, "id": e["id"]}) + "\n") == [e]


def test_parse_skips_junk_and_collapses_duplicates():
    text = "\n".join(
        [
            "",
            "not json at all",
            '{"host": "x"}',
            line(),
            line(title="same fact, re-typed title"),
            json.dumps({"verified": ["a list is not a fact"]}),
        ]
    )
    got = parse_ledger(text)
    assert len(got) == 1 and got[0]["title"] == FACT["title"]


def test_render_is_a_set_not_a_history():
    a, b = make_entry(FACT), make_entry({**FACT, "because": "another reason"})
    assert render_ledger([a, b]) == render_ledger([b, a, a, b])
    assert render_ledger([]) == b""
    assert json.loads(render_ledger([a]).decode())["id"] == a["id"]


def test_overlap_flags_a_fact_not_vocabulary():
    assert overlap_with(
        {"verified": "click #main-attachment"}, "ats.md", "upload needs #main-attachment visible"
    )
    # a token used everywhere in the notes is vocabulary, not a fact
    assert overlap_with({"verified": "read [role=listbox]"}, "ats.md", " ".join(["[role=listbox]"] * 9)) is None
    assert overlap_with({"verified": "no distinctive token"}, "ats.md", ATS_TEXT) is None


def test_installed_rel_is_a_library_ledger_and_refuses_traversal():
    assert installed_rel("careers.example.com") == f"{LIB_DIR}/careers.example.com.jsonl"
    with pytest.raises(DeliveryError):
        installed_rel("../etc/passwd")


# ---- the queue and the accept ---------------------------------------- #


def make_env(tmp_path):
    """A tmp state volume, a real registry, a real Delivery, and one session's
    staged ledger owned by the uid that reads it."""
    root = Path(tmp_path) / "state"
    state = state_paths(str(root))
    reg = Registry(root / "registry.db")
    delivery = Delivery(root)
    refs = root / "config" / "v1" / "skills" / "job-apply" / "references"
    refs.mkdir(parents=True)
    (refs / "ats.md").write_text(ATS_TEXT)
    (root / "config" / "active").symlink_to("v1")
    reg.upsert_session("s1", slot="slot1", state="live", capabilities=CAPS)
    out = Path(state.outbox_for("s1")) / LEDGER_DIR
    out.mkdir(parents=True)
    return state, reg, delivery, Learnings(reg, state, delivery, str(root / "config")), out


def test_read_is_gated_on_the_session_owning_the_file(tmp_path):
    _state, _reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    assert len(lc.read_staged("s1", os.getuid())) == 1
    # no uid: a root timer reads nothing (the background-sweep rule)
    assert lc.read_staged("s1", None) is None
    # some other uid: the file is not that session's, whatever its name says
    assert lc.read_staged("s1", os.getuid() + 1) is None
    # a symlink is not the file it names: the ledger path itself is not one
    (out / LEDGER_FILE).unlink()
    (out / LEDGER_FILE).symlink_to("/etc/hostname")
    assert lc.read_staged("s1", os.getuid()) is None


def test_read_takes_the_whole_file_and_skips_junk(tmp_path):
    _state, _reg, _del, lc, out = make_env(tmp_path)
    # a junk line between two facts: the read is whole-file (the gate bounds
    # it by ownership, not size), and only the junk line is lost
    (out / LEDGER_FILE).write_text(
        line() + "\n" + "x" * 4096 + "\n" + line(**OTHER) + "\n"
    )
    got = lc.read_staged("s1", os.getuid())
    assert [e["host"] for e in got] == [FACT["host"], OTHER["host"]]


def test_record_is_idempotent_and_counts_a_repeat_as_evidence(tmp_path):
    _state, reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    assert lc.record("s1", entries) == (1, 1)
    assert lc.record("s1", entries) == (0, 0)
    assert reg.learning_counts() == {"pending": 1, "accepted": 0, "rejected": 0}
    # a second session meeting the same quirk: one fact, more evidence
    assert lc.record("s2", entries) == (0, 1)
    row = reg.learning_get(entries[0]["id"])
    assert row["hits"] == 2 and row["sid"] == "s2"  # who reported it last
    # hits counts DISTINCT reporters: the first session meeting it again is
    # not a third reporter, however the sessions alternate
    assert lc.record("s1", entries) == (0, 0)
    assert reg.learning_get(entries[0]["id"])["hits"] == 2
    # sid tracks the LAST reporter; the badge follows it
    assert reg.pending_learning_counts() == {"s1": 1}
    assert reg.pending_learning_count("s1") == 1


async def test_accept_writes_one_ledger_per_host_through_the_store(tmp_path):
    state, reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line(), line(**OTHER))
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    got = await lc.accept([e["id"] for e in entries])
    assert sorted(f["entries"] for f in got["files"]) == [1, 1]
    for host in (FACT["host"], OTHER["host"]):
        path = Path(state.lib) / installed_rel(host)
        rows = parse_ledger(path.read_text())
        assert [r["host"] for r in rows] == [host]
        # the library entry is the store's inode: shareable, world-readable,
        # and a link (never a copy) of the bytes the accept composed
        assert path.stat().st_nlink >= 2 and path.stat().st_mode & 0o444
    assert reg.learning_counts()["accepted"] == 2
    # a re-accept of the same facts is answered with no second write
    again = await lc.accept([e["id"] for e in entries])
    assert again["files"] == [] and len(again["notes"]) == 2


async def test_accept_retargets_the_host_and_never_duplicates(tmp_path):
    _state, reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    await lc.accept([entries[0]["id"]], host="workday.example.com")
    installed = lc.installed()
    assert set(installed) == {"workday.example.com"}
    assert installed["workday.example.com"][0]["host"] == "workday.example.com"
    await lc.accept([entries[0]["id"]], host="workday.example.com")
    assert len(lc.installed()["workday.example.com"]) == 1
    # the queue row agrees with what was published
    assert reg.learning_get(entries[0]["id"])["host"] == "workday.example.com"


async def test_a_retarget_moves_an_installed_fact(tmp_path):
    """A retarget of a fact that is ALREADY installed must MOVE it: a copy
    left under the old host would be library knowledge no queue row claims
    any more — invisible to prune-from-queue and read by every session."""
    state, reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    await lc.accept([entries[0]["id"]])
    assert list(lc.installed()) == [FACT["host"]]
    lc.restore([entries[0]["id"]])
    got = await lc.accept([entries[0]["id"]], host="workday.example.com")
    # the fact lives under the new host only: the old host's ledger held its
    # one fact, so the file is gone with it
    assert set(lc.installed()) == {"workday.example.com"}
    assert not (Path(state.lib) / installed_rel(FACT["host"])).exists()
    assert any("moved out" in n for n in got["notes"])
    assert reg.learning_get(entries[0]["id"])["host"] == "workday.example.com"


async def test_a_retarget_of_a_fact_installed_elsewhere_writes_nothing_back(tmp_path):
    """Retargeting to a host that does not hold the fact leaves no trace of
    the old host's file when the fact was never installed there at all."""
    _state, _reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    got = await lc.accept([entries[0]["id"]], host="greenhouse.example")
    assert [f.get("moved_out") for f in got["files"] if "moved_out" in f] == []
    assert set(lc.installed()) == {"greenhouse.example"}


async def test_a_retarget_moves_reports_what_the_old_ledger_gave_up(tmp_path):
    """``moved_out`` counts the entries the old host's ledger ACTUALLY held,
    not the ids asked to move: a retarget of a fact that was never installed
    under the old host moves nothing out of it."""
    _state, _reg, _del, lc, out = make_env(tmp_path)
    second = {**FACT, "verified": "fill #postal-code 95131", "because": "type races"}
    write_ledger(out, line(), line(**second))
    entries = lc.read_staged("s1", os.getuid())
    assert [e["host"] for e in entries] == [FACT["host"]] * 2
    lc.record("s1", entries)
    # only the first fact is installed under the old host; both are retargeted
    await lc.accept([entries[0]["id"]])
    got = await lc.accept([e["id"] for e in entries], host="workday.example.com")
    moved = [f for f in got["files"] if "moved_out" in f]
    assert [(f["path"], f["moved_out"]) for f in moved] == [
        (installed_rel(FACT["host"]), 1)
    ]
    assert len(lc.installed()["workday.example.com"]) == 2
    assert set(lc.installed()) == {"workday.example.com"}


async def test_a_repeat_publish_moves_no_version(tmp_path):
    state, _reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    await lc.accept([entries[0]["id"]])
    path = Path(state.lib) / installed_rel(FACT["host"])
    before = (path.stat().st_mtime_ns, path.stat().st_size, path.stat().st_ino)
    # the same set of facts, published again: same bytes, so no publish
    assert lc._write_installed(FACT["host"], lc.installed()[FACT["host"]])["wrote"] is False
    assert (path.stat().st_mtime_ns, path.stat().st_size, path.stat().st_ino) == before


async def test_prune_removes_one_fact_and_the_file_with_the_last(tmp_path):
    _state, _reg, _del, lc, out = make_env(tmp_path)
    second = {**FACT, "verified": "fill #postal-code 95131", "because": "type races"}
    write_ledger(out, line(), line(**second))
    entries = lc.read_staged("s1", os.getuid())
    assert len(entries) == 2  # two facts, one host, one file
    lc.record("s1", entries)
    await lc.accept([e["id"] for e in entries])
    host = FACT["host"]
    first, last = entries[0]["id"], entries[1]["id"]
    await lc.prune_installed(host, first)
    assert [e["id"] for e in lc.installed()[host]] == [last]
    await lc.prune_installed(host, last)
    assert host not in lc.installed()  # an empty ledger is not a file
    with pytest.raises(KeyError):
        await lc.prune_installed(host, last)  # a prune of a gone fact is the 404 shape


async def test_decisions_stick_against_a_re_reading(tmp_path):
    _state, reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    lc.reject([entries[0]["id"]])
    # a decided row carries its decision timestamp
    assert reg.learning_get(entries[0]["id"])["decided_at"] is not None
    # the same file, re-swept: a refused fact does not come back as pending
    lc.record("s1", lc.read_staged("s1", os.getuid()))
    assert reg.learning_counts() == {"pending": 0, "accepted": 0, "rejected": 1}
    lc.restore([entries[0]["id"]])
    assert reg.learning_counts()["pending"] == 1
    # a row back in the queue carries NO decision timestamp: it claims no
    # answer it does not have
    assert reg.learning_get(entries[0]["id"])["decided_at"] is None
    # an accept is the async path (the store hop runs off the loop)
    await lc.accept([entries[0]["id"]])
    assert reg.learning_counts()["accepted"] == 1


async def test_listing_flags_what_a_tap_should_be_informed_by(tmp_path):
    state, _reg, _del, lc, out = make_env(tmp_path)
    rephrase = {**FACT, "because": "Enter is the only thing that commits"}
    write_ledger(out, line(), line(**rephrase))
    entries = lc.read_staged("s1", os.getuid())
    assert len(entries) == 2
    lc.record("s1", entries)
    # the fact already lives in the hand-written board notes
    listed = {r["id"]: r for r in (await lc.listing())["learnings"]}
    assert "ats.md" in listed[entries[0]["id"]].get("known_from", "")
    assert listed[entries[0]["id"]]["session_live"] is True
    await lc.accept([entries[0]["id"]])
    listed = {r["id"]: r for r in (await lc.listing())["learnings"]}
    assert listed[entries[0]["id"]]["status"] == "accepted"
    # the same command with a different reason: the ledger cannot hold both
    assert listed[entries[1]["id"]].get("duplicate_of") == entries[0]["id"]
    # a fact the human installed by hand (a repo-pushed ledger, an imported
    # keep) is flagged rather than copied
    write_ledger(out, line(), line(**rephrase), line(**OTHER))
    fresh = [e for e in lc.read_staged("s1", os.getuid()) if e["id"] not in listed]
    assert [e["id"] for e in fresh] == [entry_id(OTHER["verified"], OTHER["because"])]
    lc.record("s1", fresh)
    (Path(state.lib) / LIB_DIR).mkdir(parents=True, exist_ok=True)
    (Path(state.lib) / installed_rel(OTHER["host"])).write_text(render_ledger(fresh).decode())
    listed = {r["id"]: r for r in (await lc.listing())["learnings"]}
    assert listed[fresh[0]["id"]].get("already") == OTHER["host"]
    # and the installed store rides in the same body: deciding needs it in view
    assert lc.installed()[FACT["host"]][0]["id"] == entries[0]["id"]


async def test_a_row_whose_session_is_gone_says_so(tmp_path):
    # the queue outlives the session; a link to a gone session would 404,
    # so the row carries the fact instead
    _state, reg, _del, lc, _out = make_env(tmp_path)
    reg.record_learning("gone-sid", make_entry(FACT))
    rows = {r["id"]: r for r in (await lc.listing())["learnings"]}
    assert rows[entry_id(FACT["verified"], FACT["because"])]["session_live"] is False


async def test_a_suffixed_file_is_not_a_host(tmp_path):
    """The library's additive push moves a link aside (``x.1.jsonl``) when a
    repo file needs the path back. That ``.<n>`` shape is never a host key,
    so it is not read as a board: reading it would show the same facts twice.
    """
    state, _reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    await lc.accept([e["id"] for e in entries])
    lower = Path(state.lib) / LIB_DIR
    (lower / f"{FACT['host']}.1.jsonl").write_text((lower / f"{FACT['host']}.jsonl").read_text())
    assert list(lc.installed()) == [FACT["host"]]


def test_a_host_key_that_ends_in_digits_is_a_host(tmp_path):
    """The artifact rule needs the BASE file to exist: without it, a ``.<n>``
    tail is the host (an address-shaped key), not a collision artifact."""
    state, _reg, _del, lc, _out = make_env(tmp_path)
    lower = Path(state.lib) / LIB_DIR
    lower.mkdir(parents=True)
    e = make_entry({**FACT, "host": "192.0.2.1"})
    (lower / "192.0.2.1.jsonl").write_text(render_ledger([e]).decode())
    assert list(lc.installed()) == ["192.0.2.1"]


def test_two_files_one_host_key_is_surfaced_not_silent(tmp_path, caplog):
    """``foo_bar`` and ``foobar`` clean to the same key: reading both would
    show one host twice and a write would orphan the other — the app says so."""
    state, _reg, _del, lc, _out = make_env(tmp_path)
    lower = Path(state.lib) / LIB_DIR
    lower.mkdir(parents=True)
    for name in ("foo_bar.jsonl", "foobar.jsonl"):
        (lower / name).write_text(render_ledger([make_entry(FACT)]).decode())
    with caplog.at_level("WARNING", logger="servitor.learn"):
        got = lc.installed()
    assert list(got) == ["foobar"]  # the first file wins, deterministically
    assert "cleans to host key" in caplog.text


async def test_a_ledger_deleted_from_the_library_stops_reporting_facts(tmp_path):
    """A human deleting the file from the library listing is a real edit to the
    installed store: the queue must agree with the bytes, not with a cache."""
    state, _reg, _del, lc, out = make_env(tmp_path)
    write_ledger(out, line())
    entries = lc.read_staged("s1", os.getuid())
    lc.record("s1", entries)
    await lc.accept([e["id"] for e in entries])
    path = Path(state.lib) / installed_rel(FACT["host"])
    assert path.is_file()
    path.unlink()
    assert lc.installed() == {}
    # and the queue stops claiming the fact is installed anywhere
    assert not (await lc.listing())["learnings"][0].get("already")


def test_board_notes_are_cached_per_version(tmp_path):
    _state, _reg, _del, lc, _out = make_env(tmp_path)
    assert "commits on Enter" in lc.board_notes()
    assert lc.board_notes() == lc.board_notes()  # the cached read
    (Path(tmp_path) / "state/config/v1/skills/job-apply/references/ats.md").write_text(
        "changed notes"
    )
    assert lc.board_notes() == "changed notes"  # a new version is a new read
