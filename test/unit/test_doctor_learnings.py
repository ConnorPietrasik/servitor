"""Unit: the doctor's view of the learning loop.

The queue is a meter (never a failure); the gate is readability — a ledger a
session cannot read through its ``./lib`` bind is a silent failure the UI
would still report as accepted.
"""
from __future__ import annotations

import os
import stat as statmod
from pathlib import Path

from app.doctor import FAIL, PASS, Report, check_learnings
from app.learn import LIB_DIR, entry_id, render_ledger
from app.registry import Registry

FACT = {
    "host": "careers.example.com",
    "board": "",
    "job": "",
    "url": "",
    "seen": "",
    "title": "Enter commits the row",
    "verified": "press Enter in the experience picker",
    "because": "li.click() highlights the row and saves nothing",
}


def _env(tmp_path, *, ledger_dir=True):
    reg = Registry(Path(tmp_path) / "registry.db")
    lower = Path(tmp_path) / "lib" / LIB_DIR
    if ledger_dir:
        lower.mkdir(parents=True)
    return reg, lower


def _install(lower: Path, **over) -> str:
    e = {**FACT, **over}
    e["id"] = entry_id(e["verified"], e["because"])
    path = lower / f"{e['host']}.jsonl"
    prior = []
    if path.is_file():
        from app.learn import parse_ledger

        prior = parse_ledger(path.read_text())
    path.write_text(render_ledger(prior + [e]).decode())
    os.chmod(path, 0o644)
    return e["id"]


def test_nothing_installed_yet_is_green(tmp_path):
    # the app creates the directory on the first accept; its absence is not a fault
    reg, _lower = _env(tmp_path, ledger_dir=False)
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    got = {r.name: (r.status, r.detail) for r in rep.results}
    assert got["learnings.queue"] == ("PASS", "0 waiting, 0 accepted, 0 refused")
    assert got["learnings.readable"][0] == PASS
    assert "no installed learnings yet" in got["learnings.readable"][1]
    assert rep.fails == 0


def test_the_meter_reports_the_queue_and_the_store(tmp_path):
    reg, lower = _env(tmp_path)
    (lower / "empty-state").mkdir()  # an empty dir is not a ledger
    reg.record_learning("s1", {"id": "0" * 12, "host": "x.example", "title": "t",
                               "verified": "v", "because": "b", "board": "", "job": "",
                               "url": "", "seen": ""})
    _install(lower)
    _install(lower, host="other.example", verified="a different command",
             because="a different failure")
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    got = {r.name: (r.status, r.detail) for r in rep.results}
    assert got["learnings.queue"] == ("PASS", "1 waiting, 0 accepted, 0 refused")
    assert got["learnings.readable"][0] == PASS
    assert "2 host ledger(s), 2 installed fact(s)" in got["learnings.readable"][1]
    assert "empty-state" not in got["learnings.readable"][1]
    assert rep.fails == 0


def test_a_ledger_the_sessions_cannot_read_is_a_failure(tmp_path):
    reg, lower = _env(tmp_path)
    _install(lower)
    os.chmod(lower / f"{FACT['host']}.jsonl", 0o600)
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    assert rep.fails == 1
    assert "not readable by sessions" in next(r.detail for r in rep.results if r.status == FAIL)


def test_a_directory_not_world_readable_names_the_directory(tmp_path):
    reg, lower = _env(tmp_path)
    _install(lower)
    os.chmod(lower, 0o700)
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    detail = next(r.detail for r in rep.results if r.status == FAIL)
    assert f"lib/{LIB_DIR}/ (not traversable by sessions)" in detail


def test_a_directory_only_sessions_can_traverse_is_green(tmp_path):
    # the session reaches the ledgers as "other": the OTHER bits are the
    # contract, not the owner/group bits. A 0711 chain is traversable by
    # every slot even though group and other lack read on the dirs.
    reg, lower = _env(tmp_path)
    _install(lower)
    for d in (lower, lower.parent, lower.parent.parent):
        os.chmod(d, 0o711)
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    got = {r.name: r for r in rep.results if r.name == "learnings.readable"}
    assert got["learnings.readable"].status == PASS


def test_a_closed_ancestor_hides_the_whole_row(tmp_path):
    # a session reaches the ledgers through its ./lib bind: one closed door
    # above the ledger directory hides every host behind it
    reg, lower = _env(tmp_path)
    _install(lower)
    os.chmod(lower.parent.parent, 0o700)  # lib/jobs
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    assert rep.fails == 1
    assert "jobs/ (not traversable by sessions)" in next(
        r.detail for r in rep.results if r.status == FAIL
    )


def test_a_ledger_that_is_not_a_regular_file_is_a_failure(tmp_path):
    # the store's own files are plain links; anything else here means something
    # outside the app wrote into the library
    reg, lower = _env(tmp_path)
    victim = lower / "elsewhere.jsonl"
    victim.symlink_to(lower.parent.parent / "registry.db")
    rep = Report()
    check_learnings(rep, str(tmp_path), reg)
    assert rep.fails == 1
    assert "not a regular file" in next(r.detail for r in rep.results if r.status == FAIL)
    assert not statmod.S_ISREG(os.lstat(victim).st_mode)
