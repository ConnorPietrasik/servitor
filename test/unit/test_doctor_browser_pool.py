"""Unit: doctor's browser-pool check — it reports, and never crashes.

The doctor is the operator's only view of a chain the UI cannot see: binaries,
the seed's ownership, a slot's endpoints answering, the firewall pinning those
endpoints to the slot's uid. A row whose slot the browser pool cannot index —
the same off-pool shape ``check_off_pool_rows`` reports, on a slot user that
still resolves in passwd — has to reach the report as a FAIL line: raising out
of the check takes the whole doctor run down, and a doctor that crashes is a
doctor that stops being run. Root-free and guest-free: real registry, real port
derivation, the passwd and ``nft`` lookups stubbed, loopback connects answered
by port.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import app.doctor as doctor
import app.iso.spawn as spawn
from app.doctor import FAIL, PASS, SKIP, Report, check_browser_pool
from app.iso.layout import state_paths
from app.iso.spawn import SlotIdentity
from app.registry import LIVE, Registry
from _grants import BROWSER_CAPS

CDP1, VNC1 = 9301, 5901  # the pair slot1 derives on the .env.example bases


class _Answering:
    """``socket.create_connection`` by port: the listed ports accept, the rest
    refuse the way a loopback with nothing behind them does."""

    def __init__(self, *open_ports: int) -> None:
        self.open = set(open_ports)

    def __call__(self, addr, timeout=None):
        if addr[1] not in self.open:
            raise OSError("connection refused")
        return _Connected()


class _Connected:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def state(tmp_path):
    paths = state_paths(str(tmp_path / "state"))
    os.makedirs(paths.browser, exist_ok=True)
    return paths


@pytest.fixture()
def reg(tmp_path):
    return Registry(str(tmp_path / "registry.db"))


@pytest.fixture()
def args(state):
    return SimpleNamespace(state=str(state.root), slots=["slot1", "slot2"])


def _slot_users(monkeypatch):
    """Every slot name resolves to a user, so an unindexable name gets as far as
    the port rules — the way a restored or renamed slot user would."""
    monkeypatch.setattr(
        spawn, "slot_identity",
        lambda name: SlotIdentity(name=name, uid=9000, gid=9000, home=f"/home/{name}"),
    )


def _ruleset(monkeypatch, text: str) -> None:
    monkeypatch.setattr(doctor, "_sh", lambda argv, **kw: (0, text))


def _connects(monkeypatch, *ports: int) -> None:
    monkeypatch.setattr(doctor.socket, "create_connection", _Answering(*ports))


def test_a_browser_row_on_an_unindexable_slot_reports_instead_of_crashing(
    state, reg, args, monkeypatch
):
    reg.upsert_session("s0", slot="slot0", state=LIVE, capabilities=BROWSER_CAPS)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)

    rep = Report()
    check_browser_pool(rep, args, reg)  # must not raise

    results = {r.name: r for r in rep.results}
    bad = results["browser.slot0"]
    assert bad.status == FAIL and "slot0" in bad.detail
    assert results["browser.strays"].status == PASS, "the rest of the run happened"


def test_the_uid_pin_is_still_checked_for_a_slot_the_pool_can_index(
    state, reg, args, monkeypatch
):
    """The guard must not blunt the check it sits in: CDP answering, no uid rule
    in the ruleset is red, named by slot and port."""
    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { chain input { tcp dport 9999 accept } }")
    _connects(monkeypatch, CDP1, VNC1)

    rep = Report()
    check_browser_pool(rep, args, reg)

    results = {r.name: r for r in rep.results}
    assert results["browser.slot1"].status == PASS  # up, profile, viewer
    assert results["browser.firewall"].status == FAIL
    assert "slot1:9301" in results["browser.firewall"].detail


def test_the_pin_is_satisfied_by_the_rule_the_firewall_installs(
    state, reg, args, monkeypatch
):
    """And the same row is not red when the rule is the one
    deploy/guest/firewall-nftables.sh writes."""
    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch,
             "table inet servitor { chain input { tcp dport 9301 meta skuid != 9000 drop;"
             " tcp dport 5901 meta skuid != 9000 drop } }")
    _connects(monkeypatch, CDP1, VNC1)

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.firewall"] == PASS


def test_no_browser_rows_leaves_the_endpoints_unchecked(state, reg, args, monkeypatch):
    """A guest that never asked for a browser is not broken for lacking it."""
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)

    rep = Report()
    check_browser_pool(rep, args, reg)

    results = {r.name: r for r in rep.results}
    assert results["browser.strays"].status == PASS
    assert results["browser.binaries"].status in (SKIP, PASS, FAIL)
    assert not any(n.startswith("browser.slot") for n in results)


def test_a_settled_idle_session_is_quiet_not_red(state, reg, args, monkeypatch):
    """The idle kill reaps the process and its browser goes down with it — the
    row stays LIVE, nothing answers, and that is the documented steady state
    (the next pickup raises both). A doctor that calls it a failure blocks
    make update's preflight on a healthy system."""
    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)  # nothing answers
    monkeypatch.setattr(doctor, "_session_process_pid", lambda sid, sf: None)

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.slot1"] == PASS


def test_a_running_session_with_no_browser_is_red(state, reg, args, monkeypatch):
    """...but the process alive with a dead CDP port past the start grace is a
    raise failure the session has already noticed — that is what the check is
    for."""
    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)
    monkeypatch.setattr(doctor, "_session_process_pid", lambda sid, sf: 1234)
    monkeypatch.setattr(doctor, "_process_age", lambda pid: 99999.0)  # an old process

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.slot1"] == FAIL


def test_a_busy_session_cannot_hide_a_failed_raise(state, reg, args, monkeypatch):
    """The grace measures the PROCESS's age, never activity: a prompt bumps
    last_activity, not the raise, so a session whose browser failed to come up
    stays red no matter how busy the session stays — the doctor is the
    operator's view of a chain the UI cannot see, and a green here would
    certify a pool the session has already noticed is broken."""
    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    reg.touch("s1")  # last_activity is now: the session is as busy as it gets
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)  # nothing answers
    monkeypatch.setattr(doctor, "_session_process_pid", lambda sid, sf: 1234)
    monkeypatch.setattr(doctor, "_process_age", lambda pid: 3600.0)  # up an hour
    assert reg.get("s1").last_activity > 0  # the touch landed

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.slot1"] == FAIL


def test_a_young_process_gets_the_browser_start_grace(state, reg, args, monkeypatch):
    """The raise is a background task behind the LIVE transition, and a first
    profile start takes up to ~20 s: a dead port under the grace window is
    "coming up", not a failure (a doctor in that window would otherwise be red
    on every fresh session). The window is the process's own age — a process
    up 5 s gets it even with activity long past the grace, which the old
    activity-based measure got backwards on both sides."""
    import time as _time

    reg.upsert_session("s1", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
    reg.db.execute("UPDATE sessions SET last_activity=? WHERE id=?",
                   (_time.time() - 3600, "s1"))  # activity an hour old
    reg.db.commit()
    os.makedirs(state.browser_for("slot1") + "/profile", exist_ok=True)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)
    monkeypatch.setattr(doctor, "_session_process_pid", lambda sid, sf: 1234)
    monkeypatch.setattr(doctor, "_process_age", lambda pid: 5.0)  # up five seconds

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.slot1"] == PASS


def test_a_release_in_flight_is_not_a_stray(state, reg, args, monkeypatch):
    """A row mid-release drops out of the wanted set the moment mark_cleaning
    runs, but its browser only dies at step 3: an endpoint answering in that
    window is an in-flight release, not a failed kill."""
    from app.registry import CLEANING

    reg.upsert_session("s1", slot="slot1", state=CLEANING, capabilities=BROWSER_CAPS)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch, CDP1)  # the browser is still answering, dying at step 3

    rep = Report()
    check_browser_pool(rep, args, reg)

    assert {r.name: r.status for r in rep.results}["browser.strays"] == PASS


def test_the_process_scan_matches_the_launch_line(tmp_path, monkeypatch):
    """--session-id (first spawn) and --session <file> (respawn) are the two
    shapes the launch line carries; --session-dir is neither, and a non-node
    process naming the session is not the session's process."""
    sid = "s-1"
    sf = "/sessions/s-1.jsonl"

    def scan(args_list):
        monkeypatch.setattr(doctor, "_proc_cmdlines", lambda: args_list)
        return doctor._session_process_pid(sid, sf)

    line = ["/usr/sbin/node", "/x/cli.js", "--mode", "rpc"]
    assert scan([(77, line + ["--session-id", sid])]) == 77
    assert scan([(77, line + ["--session", sf])]) == 77
    assert scan([(77, line + ["--session-dir", str(tmp_path)])]) is None
    assert scan([(77, ["/bin/bash", "-c", f"echo {sid}"])]) is None
    assert scan([]) is None


PKG = "/opt/playwright-cli/node_modules/@playwright/cli/package.json"


def _install_cli(monkeypatch, version: str = "0.1.25") -> None:
    """Pretend the guest's CLI install exists, so the installed-branch of the
    check runs without root (the path is a literal in the check; subclassing
    Path keeps every other Path call in it real)."""
    import pathlib

    class _Pkg(pathlib.Path):
        def is_file(self):
            return str(self) == PKG or super().is_file()

        def read_text(self, *a, **kw):
            return ('{"version": "' + version + '"}'
                    if str(self) == PKG else super().read_text(*a, **kw))

    monkeypatch.setattr(doctor, "Path", _Pkg)


def test_an_installed_cli_with_no_registry_is_pass_not_fail(state, args, monkeypatch):
    """The stamp is a registry fact. A run with no registry (a dev box, a
    human-installed CLI) cannot check it — that is not a mismatch, and the env
    comparison still runs."""
    _install_cli(monkeypatch)
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)
    monkeypatch.setenv("SERVITOR_PLAYWRIGHT_CLI_VERSION", "0.1.25")

    rep = Report()
    check_browser_pool(rep, args, None)

    result = {r.name: r for r in rep.results}["browser.cli"]
    assert result.status == PASS
    assert "stamp unchecked" in result.detail


def test_an_installed_cli_without_a_registry_still_checks_env(state, args, monkeypatch):
    """No registry does not switch the other half of the check off: the .env
    selection still has to name what is installed."""
    _install_cli(monkeypatch, version="0.1.25")
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)
    monkeypatch.setenv("SERVITOR_PLAYWRIGHT_CLI_VERSION", "9.9.9")

    rep = Report()
    check_browser_pool(rep, args, None)

    result = {r.name: r for r in rep.results}["browser.cli"]
    assert result.status == FAIL and ".env" in result.detail


def test_the_registry_stamp_still_must_match_the_installed_cli(
    state, reg, args, monkeypatch
):
    """With a registry, the stamp check is back on: a hand-upgrade that never
    went through sync (installed 0.1.25, stamp 0.1.24) is red, and a match is
    quiet."""
    _install_cli(monkeypatch, version="0.1.25")
    _slot_users(monkeypatch)
    _ruleset(monkeypatch, "table inet servitor { }")
    _connects(monkeypatch)
    monkeypatch.setenv("SERVITOR_PLAYWRIGHT_CLI_VERSION", "0.1.25")
    reg.set_version("playwright_cli", "0.1.24")

    rep = Report()
    check_browser_pool(rep, args, reg)
    mismatch = {r.name: r for r in rep.results}["browser.cli"]
    assert mismatch.status == FAIL and "registry stamp" in mismatch.detail

    reg.set_version("playwright_cli", "0.1.25")
    rep = Report()
    check_browser_pool(rep, args, reg)
    match = {r.name: r for r in rep.results}["browser.cli"]
    assert match.status == PASS and "stamp unchecked" not in match.detail
