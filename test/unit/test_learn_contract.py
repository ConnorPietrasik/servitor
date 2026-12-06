"""The ledger format is a contract between two languages: ``learn.mjs``
(Node, in the session) writes, :mod:`app.learn` (Python, root) reads.
Pinned: the entry id agrees in both engines, plus caps, one-line sanitising,
and the host key's shape. LOUD-SKIPPED without node.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.learn import MAX_FIELD, LEDGER_DIR, LEDGER_FILE, entry_id, make_entry, parse_ledger

#: the session's relative path; the app reads the same file at
#: ``<state>/outbox/<sid>/learnings/``
STAGED = ("outbox", LEDGER_DIR, LEDGER_FILE)

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "agent-config"
    / "skills"
    / "job-apply"
    / "scripts"
    / "learn.mjs"
)

# awkward on purpose: quotes and backslashes (JSON escaping), a tab and a newline
# (the one-line rule), unicode, a trailing-space host, an over-cap field, and
# a token that looks like markup
CASES = [
    {
        "host": "careers.example.com",
        "board": "workday-cxs",
        "job": "acme-swe",
        "url": "https://careers.example.com/j/1?x=2&y=3",
        "seen": "2026-01-02",
        "title": "Experience picker commits on Enter",
        "verified": 'eval "() => window.__wdAddExperience(role, company)"',
        "because": "plain li.click() leaves the row empty; only Enter commits",
    },
    {
        "host": "https://Jobs.Example.com/p/1",
        "board": "greenhouse",
        "job": "",
        "url": "",
        "seen": "2026-01-04",
        "title": "Resume drop is an iframe\there\tand there",
        "verified": "switch to frame 'upload'\nthen attach_file",
        "because": "attach_file on the page hits a hidden input\nand reports success",
    },
    {
        "host": "lever.co",
        "board": "lever",
        "job": " rôle ",
        "url": "https://lever.co/j/abc",
        "seen": "2026-01-03",
        "title": "Émile's field: café ☕ and <b>markup</b>",
        "verified": 'fill input[name="Résumé"] with "a\\b"\t',
        "because": "the selector with the accent is the real one; the ASCII twin 404s",
    },
]


def _node(tmp_path: Path, *args: str, env: dict | None = None):
    if shutil.which("node") is None:
        pytest.skip("node is not installed — the writer half of the ledger is untested")
    return subprocess.run(
        ["node", str(SCRIPT), *args],
        cwd=tmp_path,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _add(tmp_path: Path, case: dict):
    return _node(
        tmp_path,
        "add",
        f"--host={case['host']}",
        f"--title={case['title']}",
        f"--verified={case['verified']}",
        f"--because={case['because']}",
        f"--board={case['board']}",
        f"--job={case['job']}",
        f"--url={case['url']}",
        f"--seen={case['seen']}",
    )


def test_the_writers_and_the_reader_agree_on_the_id(tmp_path):
    """``entry_id`` computed by Node (in the line it wrote) equals the Python one."""
    rc = [_add(tmp_path, c) for c in CASES]
    assert all(r.returncode == 0 for r in rc), [r.stderr for r in rc]
    written = tmp_path.joinpath(*STAGED).read_text(encoding="utf-8")
    lines = parse_ledger(written)
    assert len(lines) == len(CASES)
    for raw, got in zip(CASES, lines):
        want = make_entry(raw)
        assert want is not None
        # the id the writer stamped is the id the reader derives from the content
        assert got["id"] == want["id"] == entry_id(want["verified"], want["because"])
        # and every field survived the round trip through the line
        assert got == want, raw["title"]


def test_a_field_stays_on_one_line(tmp_path):
    """Tabs and newlines inside a field would break one-fact-per-line; the
    writer collapses them."""
    _add(tmp_path, CASES[1])
    written = tmp_path.joinpath(*STAGED).read_text(encoding="utf-8")
    assert written.count("\n") == 1
    line = json.loads(written)
    for field in ("title", "verified", "because"):
        assert "\t" not in line[field] and "\n" not in line[field]
        assert line[field] == " ".join(line[field].split())


def test_an_absent_seen_is_stamped_with_the_day_it_was_seen(tmp_path):
    """The writer knows the observation date and stamps it; the reader does
    not invent a date for a line that has none."""
    case = {**CASES[0], "seen": ""}
    assert _add(tmp_path, case).returncode == 0
    got = parse_ledger(tmp_path.joinpath(*STAGED).read_text(encoding="utf-8"))[0]
    assert len(got["seen"]) == 10 and got["seen"][4] == "-" and got["seen"].replace("-", "").isdigit()
    assert make_entry({**case, "seen": ""})["seen"] == ""


def test_an_over_cap_field_is_refused_not_stored(tmp_path):
    """An over-cap field is refused outright (a longer observation belongs in
    the board notes, not in a ledger field)."""
    big = {**CASES[0], "verified": "x" * (MAX_FIELD + 1)}
    r = _add(tmp_path, big)
    assert r.returncode == 2
    assert not tmp_path.joinpath(*STAGED).exists()


def test_a_fact_needs_a_command_and_a_reason(tmp_path):
    for missing in ("verified", "because"):
        r = _add(tmp_path, {**CASES[0], missing: ""})
        assert r.returncode == 2, missing
        assert "required" in r.stderr, missing


def test_the_writer_refuses_a_repeat_and_offers_force(tmp_path):
    assert _add(tmp_path, CASES[0]).returncode == 0
    again = _add(tmp_path, {**CASES[0], "title": "re-typed, same fact"})
    assert again.returncode == 0 and "already recorded" in again.stdout
    text = tmp_path.joinpath(*STAGED).read_text(encoding="utf-8")
    assert len(parse_ledger(text)) == 1
    assert _node(tmp_path, "add", *[
        f"--host={CASES[0]['host']}",
        f"--title={CASES[0]['title']}",
        f"--verified={CASES[0]['verified']}",
        f"--because={CASES[0]['because']}",
        "--force",
    ]).returncode == 0
    # --force still cannot make a second copy of one id (the file dedupes on read)
    assert len(parse_ledger(tmp_path.joinpath(*STAGED).read_text())) == 1


def test_the_writer_reads_what_the_app_installed(tmp_path):
    """The agent reads the accepted store through its read-only ./lib bind; the
    Python side composes those bytes, so the reader must parse them."""
    from app.learn import render_ledger

    lib = tmp_path / "lib" / "jobs" / "apply" / "learnings"
    lib.mkdir(parents=True)
    entries = [make_entry(c) for c in CASES]
    assert all(entries)
    (lib / "careers.example.com.jsonl").write_text(
        render_ledger([e for e in entries if e["host"] == "careers.example.com"]).decode()
    )
    r = _node(tmp_path, "show", "careers.example.com", "--json")
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    ids = [e["id"] for e in got["installed"]["careers.example.com"]]
    assert ids == [e["id"] for e in entries if e["host"] == "careers.example.com"]
    assert got["staged"] == []


def test_the_writer_writes_where_the_app_reads(tmp_path):
    """The writer's target is the session's outbox (swept into the queue);
    the installed store it reads back lives under the library bind."""
    _add(tmp_path, CASES[0])
    assert tmp_path.joinpath(*STAGED).is_file()
    r = _node(tmp_path, "show", "--all")
    assert r.returncode == 0
    # the staged line is marked as this session's own, not as accepted fact
    assert "STAGED" in r.stdout


def test_an_installed_fact_is_a_refusal_even_with_force(tmp_path):
    """The id IS the content: a forced re-add of an installed fact stages
    nothing, because an accept of it could never install anything new — the
    way back is prune-from-Findings or a reworded (new-id) fact."""
    from app.learn import render_ledger

    lib = tmp_path / "lib" / "jobs" / "apply" / "learnings"
    lib.mkdir(parents=True)
    e = make_entry(CASES[0])
    assert e is not None
    (lib / "careers.example.com.jsonl").write_text(render_ledger([e]).decode())
    for extra in ([], ["--force"]):
        r = _node(
            tmp_path,
            "add",
            f"--host={CASES[0]['host']}",
            f"--title={CASES[0]['title']}",
            f"--verified={CASES[0]['verified']}",
            f"--because={CASES[0]['because']}",
            *extra,
        )
        assert r.returncode == 0, r.stderr
        assert "Nothing written" in r.stdout, extra
    # nothing was staged, with or without force
    assert not tmp_path.joinpath(*STAGED).exists()


def test_the_host_key_cleans_the_same_way_in_both_engines(tmp_path):
    """A leading dot would survive into the library FILENAME only to be
    stripped there — both engines drop it, so the staged host key is the one
    the installed file carries."""
    r = _node(
        tmp_path,
        "add",
        "--host=.careers.example.com",
        f"--title={CASES[0]['title']}",
        f"--verified={CASES[0]['verified']}",
        f"--because={CASES[0]['because']}",
    )
    assert r.returncode == 0, r.stderr
    got = parse_ledger(tmp_path.joinpath(*STAGED).read_text(encoding="utf8"))
    assert [e["host"] for e in got] == ["careers.example.com"]
    # and the reader agrees on the same raw host
    raw = {"host": ".careers.example.com", "title": CASES[0]["title"],
           "verified": CASES[0]["verified"], "because": CASES[0]["because"]}
    assert make_entry(raw) is not None
    assert make_entry(raw)["host"] == "careers.example.com"
