"""Unit: the agent's summon-a-human path, end to end over real files.

`outbox/HANDOFF.md` is how a session says "captcha, come over here" without
being handed an API credential it could use against every OTHER session, so it
is tested as a mechanism: a marker appears → one row flag + one app-wide event,
the note being the file's first line, not the agent's whole essay; the same
marker is not a second request (a sweep re-reads the same inode); a NEW marker
calls again; a human's "hand back" clears the flag and deletes the marker,
so clearing does not immediately re-fire; a session with no browser is
never watched, and a session whose slot uid cannot be resolved is skipped
rather than read (the sweep reads with root privileges).
"""
from __future__ import annotations

import asyncio
import os
from unittest import mock

import pytest

from app.iso.browser import delete_handoff_marker, handoff_marker
from app.iso.layout import state_paths
from app.lifecycle import EventFeed, Lifecycle
from app.registry import ALLOCATED, Registry
from _grants import BROWSER_CAPS, CAPS

SID = "11111111-2222-3333-4444-555555555555"


def _lc(tmp_path, browser: bool = True, uid: int | None = None) -> Lifecycle:
    reg = Registry(tmp_path / "registry.db")
    reg.upsert_session(SID, slot="slot1", state=ALLOCATED, capabilities=BROWSER_CAPS if browser else CAPS)
    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleReg(reg, state_paths(str(tmp_path / "state")))
    lc.live, lc._hubs, lc._casts = {}, {}, {}
    lc._handoff_seen = {}
    lc._frames_wanted, lc._cast_graveyard, lc._browser_raises = set(), set(), set()
    lc.shutting_down = False
    lc.events = EventFeed(hub_getter=lc.hub)
    lc.browser_stops: list[str] = []

    async def _stop(sid):
        lc.browser_stops.append(sid)
        return {"stopped": 1}

    lc.browser_stop = _stop  # type: ignore[method-assign]
    if uid is not None:
        lc._slot_uid = lambda slot: uid  # type: ignore[method-assign]
    return lc


class SimpleReg:
    """The config fields the handoff sweep touches."""

    def __init__(self, registry, state) -> None:
        self.registry = registry
        self.state = state
        self.sse_ring_bytes = None
        self.browser_ports = None


def _write(lc: Lifecycle, text: str) -> str:
    outbox = lc.cfg.state.outbox_for(SID)
    os.makedirs(outbox, exist_ok=True)
    path = f"{outbox}/HANDOFF.md"
    with open(path, "w") as f:
        f.write(text)
    return path


def test_a_marker_calls_the_human_once_and_only_once(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    seen: list[tuple[str, str]] = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]

    assert asyncio.run(lc.handoff_tick()) == []  # nothing there yet
    assert lc.cfg.registry.get(SID).browser_handoff is None

    _write(lc, "# captcha at the ATS login\nsecond line the human does not need\n")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    row = lc.cfg.registry.get(SID)
    assert row.browser_handoff == "captcha at the ATS login", "the headline, not the essay"
    assert seen == [("browser_handoff", "captcha at the ATS login")]

    # the same file is the same request: the sweep re-reads it every few seconds
    assert asyncio.run(lc.handoff_tick()) == []
    assert seen == [("browser_handoff", "captcha at the ATS login")]


def test_a_new_marker_calls_again(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    _write(lc, "login expired")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    _write(lc, "the form wants a cover letter I cannot see")  # different bytes
    assert asyncio.run(lc.handoff_tick()) == [SID]
    assert lc.cfg.registry.get(SID).browser_handoff == "the form wants a cover letter I cannot see"


def test_a_human_clearing_the_flag_deletes_the_marker(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "take over at the 2FA prompt")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    asyncio.run(lc.browser_handoff(SID, None))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert not os.path.exists(path), "clearing ends the call: no clutter left behind"
    assert asyncio.run(lc.handoff_tick()) == []

    # writing it again IS a new call
    _write(lc, "still stuck here, and it moved to a captcha")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    assert lc.cfg.registry.get(SID).browser_handoff.startswith("still stuck here")


def test_a_session_with_no_browser_is_never_watched(tmp_path):
    lc = _lc(tmp_path, browser=False, uid=os.getuid())
    _write(lc, "a marker from a session that has no browser means nothing")
    assert asyncio.run(lc.handoff_tick()) == []
    assert lc.cfg.registry.get(SID).browser_handoff is None


def test_an_unresolvable_slot_is_skipped_never_read(tmp_path):
    """slot1 does not exist on a dev box: the sweep reads with root privileges and
    has no uid to bind the read to, so it skips (the same rule as the file sweep's
    ``_sfiles_for``) rather than read whatever a session put there."""
    lc = _lc(tmp_path, uid=None)  # the real _slot_uid: passwd lookup, no such user
    _write(lc, "nobody home to read this")
    assert asyncio.run(lc.handoff_tick()) == []


def test_a_marker_the_session_does_not_own_is_not_a_call(tmp_path):
    """Ownership is the gate: a file the slot uid does not own is not this
    session's request (the timer must never read another owner's bytes)."""
    lc = _lc(tmp_path, uid=os.getuid() + 1)
    _write(lc, "written by someone else")
    assert asyncio.run(lc.handoff_tick()) == []


def test_a_cleared_marker_stays_cleared_across_a_restart(tmp_path):
    """Clearing deletes the marker, so a restart has nothing to re-announce:
    the row flag and the file both end with the human's "done"."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "take over at the 2FA prompt")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    asyncio.run(lc.browser_handoff(SID, None))
    assert not os.path.exists(path)

    lc2 = _lc(tmp_path, uid=os.getuid())
    assert lc2.cfg.registry.get(SID).browser_handoff is None
    seen: list[tuple[str, str]] = []
    lc2.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]

    async def no_ensure(sid):
        return {"started": False, "already": True}
    lc2.browser_ensure = no_ensure  # type: ignore[method-assign]
    lc2.cfg.browser_ports = object()

    assert asyncio.run(lc2.restore_browsers()) == []
    assert asyncio.run(lc2.handoff_tick()) == []
    assert seen == []


def test_a_pending_marker_is_not_reannounced_after_a_restart(tmp_path):
    """A call still pending at restart: the suppression record is in-memory,
    so restore must record the standing marker or the first tick after boot
    announces the same call a second time."""
    lc = _lc(tmp_path, uid=os.getuid())
    _write(lc, "take over at the 2FA prompt")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    lc2 = _lc(tmp_path, uid=os.getuid())
    seen: list[tuple[str, str]] = []
    lc2.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]

    async def no_ensure(sid):
        return {"started": False, "already": True}
    lc2.browser_ensure = no_ensure  # type: ignore[method-assign]
    lc2.cfg.browser_ports = object()

    assert asyncio.run(lc2.restore_browsers()) == [
        {"session": SID, "slot": "slot1", "started": False, "already": True}]
    assert asyncio.run(lc2.handoff_tick()) == []
    assert seen == []


def test_a_restart_re_raises_only_a_handoff_browser(tmp_path):
    """The one browser a restart re-raises without a process is the handoff's:
    no timer — and no restart — closes the door a human was called to. Every
    other settled row stays quiet: the first pickup (the first respawn after
    a reboot included) raises the stack with the process."""
    def with_ensure(lc):
        ensured: list[str] = []

        async def rec_ensure(sid):
            ensured.append(sid)
            return {"started": False, "already": True}

        lc.browser_ensure = rec_ensure  # type: ignore[method-assign]
        lc.cfg.browser_ports = object()
        return ensured

    # handoff pending (the process may have been reaped under the badge):
    # the door stays open — a pending handoff has its marker standing
    lc = _lc(tmp_path, uid=os.getuid())
    ensured = with_ensure(lc)
    _write(lc, "captcha at the login")
    lc.cfg.registry.set_browser_handoff(SID, "captcha at the login")
    assert asyncio.run(lc.restore_browsers()) == [
        {"session": SID, "slot": "slot1", "started": False, "already": True}]
    assert ensured == [SID]

    # no handoff: quiet (the flag is a row write in the shared db — clear it)
    lc.cfg.registry.set_browser_handoff(SID, None)
    lc2 = _lc(tmp_path, uid=os.getuid())
    ensured2 = with_ensure(lc2)
    assert asyncio.run(lc2.restore_browsers()) == []
    assert ensured2 == []


def test_a_restart_with_a_flag_but_no_marker_retires_instead_of_re_raising(tmp_path):
    """The marker was withdrawn before the restart and the tick has not run
    yet: restore must retire the stale flag, not re-raise a browser for a
    call nobody is making."""
    lc = _lc(tmp_path, uid=os.getuid())
    ensured: list[str] = []

    async def rec_ensure(sid):
        ensured.append(sid)
        return {"started": False, "already": True}

    lc.browser_ensure = rec_ensure  # type: ignore[method-assign]
    lc.cfg.browser_ports = object()
    lc.cfg.registry.set_browser_handoff(SID, "captcha at the login")
    assert asyncio.run(lc.restore_browsers()) == []
    assert ensured == []
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc.browser_stops == [SID], "no process: the stale exemption ends"


def test_a_restart_with_a_present_but_unreadable_marker_still_re_raises(tmp_path):
    """Absence withdraws a call; unreadability does not. A marker that is
    standing but not the slot's to read still keeps the door open."""
    lc = _lc(tmp_path, uid=os.getuid() + 1)  # the marker is not this slot's
    ensured: list[str] = []

    async def rec_ensure(sid):
        ensured.append(sid)
        return {"started": False, "already": True}

    lc.browser_ensure = rec_ensure  # type: ignore[method-assign]
    lc.cfg.browser_ports = object()
    _write(lc, "captcha at the login")
    lc.cfg.registry.set_browser_handoff(SID, "captcha at the login")
    assert asyncio.run(lc.restore_browsers()) == [
        {"session": SID, "slot": "slot1", "started": False, "already": True}]
    assert ensured == [SID]
    assert lc.cfg.registry.get(SID).browser_handoff == "captcha at the login"
    assert lc.browser_stops == []


def test_done_stops_the_browser_only_when_the_process_is_gone(tmp_path):
    """The handoff badge is the one exemption that keeps a browser up without
    a process (the idle kill reaps the process, the door stays open for the
    human). The human's "done" ends the exemption: with no process left the
    browser goes too, through the same stop() — nothing else would ever stop
    it (the idle tick skips process-less rows). A running process keeps it:
    the agent takes the browser back and works on."""
    from app.lifecycle import Live

    class _Proc:
        def __init__(self, exited: bool):
            self.exited = exited
            self.exit_code = 0 if exited else None

    # process reaped while the badge was up: done stops the browser
    lc = _lc(tmp_path, uid=os.getuid())
    lc.live[SID] = Live(session_id=SID, sp=None,
                        driver=_Proc(exited=True), config_version="")
    asyncio.run(lc.browser_handoff(SID, None))
    assert lc.browser_stops == [SID], "no process left: the browser has nowhere to belong"

    # process running: the agent keeps the browser
    lc2 = _lc(tmp_path, uid=os.getuid())
    lc2.live[SID] = Live(session_id=SID, sp=None,
                        driver=_Proc(exited=False), config_version="")
    asyncio.run(lc2.browser_handoff(SID, None))
    assert lc2.browser_stops == [], "a running process keeps its browser"

    # no Live entry at all (settled, nothing in-process): done stops it too
    lc3 = _lc(tmp_path, uid=os.getuid())
    asyncio.run(lc3.browser_handoff(SID, None))
    assert lc3.browser_stops == [SID]


def test_handoff_needs_a_browser_row(tmp_path):
    lc = _lc(tmp_path, browser=False, uid=os.getuid())
    from app.iso.browser import BrowserError

    with pytest.raises(BrowserError):
        asyncio.run(lc.browser_handoff(SID, "captcha"))


def test_deleting_the_marker_retires_the_flag_and_the_processless_browser(tmp_path):
    """Deleting HANDOFF.md through the file menu (not the clear button)
    withdraws the call: the sweep must retire the flag it raised and stop
    a process-less browser, or the next pickup kills the stack crudely
    instead of through stop()."""
    lc = _lc(tmp_path, uid=os.getuid())
    seen: list[tuple[str, str]] = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    os.remove(path)  # the file menu, not the clear path
    assert asyncio.run(lc.handoff_tick()) == []
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert seen[-1] == ("browser_handoff", "cleared")
    assert lc.browser_stops == [SID], "no process: the browser has nowhere to belong"


def test_deleting_the_marker_with_a_live_process_keeps_the_browser(tmp_path):
    from app.lifecycle import Live

    class _Proc:
        exited = False
        exit_code = None

    lc = _lc(tmp_path, uid=os.getuid())
    lc.live[SID] = Live(session_id=SID, sp=None, driver=_Proc(), config_version="")
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    os.remove(path)
    assert asyncio.run(lc.handoff_tick()) == []
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc.browser_stops == [], "a running process keeps its browser"


def test_a_marker_that_is_present_but_unreadable_is_not_a_withdrawal(tmp_path):
    """read_handoff returning None for a file that still exists (wrong
    owner, unresolvable slot) must not retire a live call: only absence
    withdraws it."""
    lc = _lc(tmp_path, uid=os.getuid() + 1)  # the marker is not this slot's
    _write(lc, "captcha at the login")
    lc.cfg.registry.set_browser_handoff(SID, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == []
    assert lc.cfg.registry.get(SID).browser_handoff == "captcha at the login"
    assert lc.browser_stops == []


def test_handoff_marker_gone_without_a_flag_is_a_noop(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    asyncio.run(lc.handoff_marker_gone(SID))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc.browser_stops == []


def test_handoff_marker_gone_with_the_marker_still_present_is_a_noop(tmp_path):
    """Absence is verified, not taken on the caller's word: a rename to
    itself (a no-op) or a marker recreated after the unlink must not retire
    a call that is still standing at its summoning path."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    asyncio.run(lc.handoff_marker_gone(SID))  # the file is still there
    assert lc.cfg.registry.get(SID).browser_handoff == "captcha at the login"
    assert lc.browser_stops == []
    os.remove(path)
    asyncio.run(lc.handoff_marker_gone(SID))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc.browser_stops == [SID]


def test_handoff_marker_gone_for_a_non_browser_row_is_a_noop(tmp_path):
    lc = _lc(tmp_path, browser=False, uid=os.getuid())
    lc.cfg.registry.set_browser_handoff(SID, "captcha at the login")
    asyncio.run(lc.handoff_marker_gone(SID))
    assert lc.cfg.registry.get(SID).browser_handoff == "captcha at the login"
    assert lc.browser_stops == []


def test_handoff_marker_gone_for_an_unknown_session_is_a_noop(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    asyncio.run(lc.handoff_marker_gone("00000000-1111-2222-3333-444444444444"))
    assert lc.browser_stops == []


def test_restore_does_not_suppress_a_flagless_marker(tmp_path):
    """A marker written before a restart but never announced (no flag) is
    a fresh call: restore must not record it, or the tick would suppress
    it forever. Only flagged, already-announced calls are recorded."""
    lc = _lc(tmp_path, uid=os.getuid())
    _write(lc, "take over at the 2FA prompt")
    lc.cfg.browser_ports = object()
    ensured: list[str] = []

    async def rec_ensure(sid):
        ensured.append(sid)
        return {"started": False, "already": True}

    lc.browser_ensure = rec_ensure  # type: ignore[method-assign]
    assert asyncio.run(lc.restore_browsers()) == []
    assert ensured == []
    assert asyncio.run(lc.handoff_tick()) == [SID]
    assert lc.cfg.registry.get(SID).browser_handoff == "take over at the 2FA prompt"


def test_clear_retires_once_even_if_the_tick_runs_during_the_stop(tmp_path):
    """The flag is written before the stop's await, so a tick interleaved
    in that await sees a cleared flag and a gone marker — it must not
    retire the same clear a second time."""
    lc = _lc(tmp_path, uid=os.getuid())
    seen: list[tuple[str, str]] = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    async def stop_during_tick(sid):
        await lc.handoff_tick()  # the files loop, mid-clear
        lc.browser_stops.append(sid)
        return {"stopped": 1}

    lc.browser_stop = stop_during_tick  # type: ignore[method-assign]
    asyncio.run(lc.browser_handoff(SID, None))
    assert not os.path.exists(path)
    assert lc.browser_stops == [SID]
    assert seen == [("browser_handoff", "captcha at the login"),
                    ("browser_handoff", "cleared")]


def test_clear_resets_the_suppression_record_when_the_marker_vanishes(tmp_path):
    """If the marker disappears between verification and removal, the
    suppression record still resets — a recreated marker is a new call."""
    lc = _lc(tmp_path, uid=os.getuid())
    _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    assert lc._handoff_seen[SID] is not None
    with mock.patch("os.rename", side_effect=FileNotFoundError("gone")):
        asyncio.run(lc.browser_handoff(SID, None))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc._handoff_seen[SID] is None


def test_clear_keeps_a_marker_the_session_does_not_own(tmp_path):
    """Clearing never deletes a marker that was not verified as this
    session's own — an unowned file at the summoning path survives."""
    lc = _lc(tmp_path, uid=os.getuid() + 1)
    path = _write(lc, "written by someone else")
    asyncio.run(lc.browser_handoff(SID, None))
    assert os.path.exists(path)
    assert lc.cfg.registry.get(SID).browser_handoff is None


def test_clear_suppresses_the_marker_when_removal_fails(tmp_path):
    """A removal that raises falls back to suppressing the verified
    marker: the flag clears, the file stays, and the tick does not
    re-announce it."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    sig = handoff_marker(path, os.getuid())
    assert sig is not None
    with mock.patch("os.rename", side_effect=PermissionError("denied")):
        asyncio.run(lc.browser_handoff(SID, None))
    assert os.path.exists(path)
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc._handoff_seen[SID] == sig[:2]
    assert asyncio.run(lc.handoff_tick()) == []


def test_clear_swallows_a_browser_stop_failure(tmp_path):
    """The flag is retired before the stop's await; a failed stop is
    logged, not raised, and the clear still stands."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    async def boom(sid):
        raise RuntimeError("stack unreachable")

    lc.browser_stop = boom  # type: ignore[method-assign]
    asyncio.run(lc.browser_handoff(SID, None))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert not os.path.exists(path)


def test_delete_handoff_marker_deletes_the_verified_file(tmp_path):
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    st = path.stat()
    outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "deleted" and sig == (st.st_mtime, st.st_size, os.getuid())
    assert not path.exists()
    assert list(tmp_path.iterdir()) == [], "no rename residue left behind"


def test_delete_handoff_marker_leaves_unowned_and_linked_files(tmp_path):
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    assert delete_handoff_marker(str(path), os.getuid() + 1) == ("absent", None)
    assert path.exists()
    # a hardlinked marker is a shared inode: not the session's alone
    os.link(path, tmp_path / "other.md")
    assert delete_handoff_marker(str(path), os.getuid()) == ("absent", None)
    assert path.exists() and (tmp_path / "other.md").exists()
    # a symlink at the path is not the marker at all
    os.unlink(tmp_path / "other.md")
    os.unlink(path)
    target = tmp_path / "target.md"
    target.write_text("captcha at the login")
    os.symlink(target, path)
    assert delete_handoff_marker(str(path), os.getuid()) == ("absent", None)
    assert os.path.islink(path) and target.exists()


def test_delete_handoff_marker_reports_a_failed_removal(tmp_path):
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    with mock.patch("os.rename", side_effect=PermissionError("denied")):
        outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "failed" and sig is not None
    assert path.exists()


def test_delete_handoff_marker_preserves_a_marker_written_after_the_rename(tmp_path):
    """The agent writes a new marker while the old one is parked under
    its private name: only the parked copy is unlinked."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("the old call")
    real_rename = os.rename

    def rename_then_new_marker(src, dst, **kw):
        result = real_rename(src, dst, **kw)
        path.write_text("a newer call, written mid-clear")
        return result

    with mock.patch("os.rename", side_effect=rename_then_new_marker):
        outcome, _sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "deleted"
    assert path.read_text() == "a newer call, written mid-clear"
    assert [p.name for p in tmp_path.iterdir()] == ["HANDOFF.md"]


def test_delete_handoff_marker_deletes_a_rewrite_captured_at_the_rename(tmp_path):
    """A rewrite landing before the rename is the marker at handler time:
    it is captured and deleted, not preserved."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    real_rename = os.rename

    captured: dict[str, tuple[float, int, int]] = {}

    def rewrite_then_rename(src, dst, **kw):
        fd = os.open(src, os.O_WRONLY | os.O_TRUNC, dir_fd=kw["src_dir_fd"])
        with os.fdopen(fd, "w") as f:
            f.write("rewritten in place, a longer and newer call")
        st = os.stat(src, dir_fd=kw["src_dir_fd"], follow_symlinks=False)
        captured["sig"] = (st.st_mtime, st.st_size, st.st_uid)
        return real_rename(src, dst, **kw)

    with mock.patch("os.rename", side_effect=rewrite_then_rename):
        outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "deleted"
    assert sig == captured["sig"], "sig must describe the captured rewrite, not the gate's file"
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_delete_handoff_marker_deletes_a_replacement_captured_at_the_rename(tmp_path):
    """The entry at the path is swapped for a new inode between the gate
    and the rename: the replacement is the marker at handler time, so it
    is captured and deleted like any other verified-owned entry."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("the old call")
    real_rename = os.rename

    captured: dict[str, tuple[float, int, int]] = {}

    def replace_then_rename(src, dst, **kw):
        os.unlink(src, dir_fd=kw["src_dir_fd"])
        fd = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=kw["src_dir_fd"])
        with os.fdopen(fd, "w") as f:
            f.write("a replacement call")
        st = os.stat(src, dir_fd=kw["src_dir_fd"], follow_symlinks=False)
        captured["sig"] = (st.st_mtime, st.st_size, st.st_uid)
        return real_rename(src, dst, **kw)

    with mock.patch("os.rename", side_effect=replace_then_rename):
        outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "deleted"
    assert sig == captured["sig"], "sig must describe the captured replacement, not the gate's file"
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_delete_handoff_marker_reports_a_failed_unlink_and_restores(tmp_path):
    """The final unlink raising puts the verified marker back and
    reports ``failed`` — with no private-name residue left behind."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    real_unlink = os.unlink
    calls = {"n": 0}

    def unlink_once_failing(target, *args, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("denied")
        return real_unlink(target, *args, **kw)

    with mock.patch("os.unlink", side_effect=unlink_once_failing):
        outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "failed" and sig is not None
    assert path.read_text() == "captcha at the login"
    assert [p.name for p in tmp_path.iterdir()] == ["HANDOFF.md"]


def test_delete_handoff_marker_reports_the_captured_signature_when_unlink_fails(tmp_path):
    """A replacement captured at the rename, restored because the final
    unlink raised: ``failed`` must carry the replacement's signature,
    so the caller's suppression silences the restored marker, not the
    pre-rename file the gate saw."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("the old call")
    real_rename, real_unlink = os.rename, os.unlink
    captured: dict[str, tuple[float, int, int]] = {}

    def replace_then_rename(src, dst, **kw):
        os.unlink(src, dir_fd=kw["src_dir_fd"])
        fd = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=kw["src_dir_fd"])
        with os.fdopen(fd, "w") as f:
            f.write("a replacement call, different size")
        st = os.stat(src, dir_fd=kw["src_dir_fd"], follow_symlinks=False)
        captured["sig"] = (st.st_mtime, st.st_size, st.st_uid)
        return real_rename(src, dst, **kw)

    def fail_private_unlink_once(target, *args, **kw):
        if isinstance(target, str) and ".deleting-" in target and not getattr(fail_private_unlink_once, "done", False):
            fail_private_unlink_once.done = True
            raise PermissionError("denied")
        return real_unlink(target, *args, **kw)

    with mock.patch("os.rename", side_effect=replace_then_rename), \
            mock.patch("os.unlink", side_effect=fail_private_unlink_once):
        outcome, sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "failed"
    assert sig == captured["sig"], "sig must be the restored replacement's, not the gate's"
    assert path.read_text() == "a replacement call, different size"
    assert [p.name for p in tmp_path.iterdir()] == ["HANDOFF.md"]


def test_clear_suppresses_a_replacement_restored_by_a_failed_unlink(tmp_path):
    """End to end: the replacement captured at the rename is restored
    when the unlink fails, and the suppression recorded on ``failed``
    must match it — or the tick re-fires the call just cleared."""
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "captcha at the login")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    real_rename, real_unlink = os.rename, os.unlink
    captured: dict[str, tuple[float, int, int]] = {}

    def replace_then_rename(src, dst, **kw):
        os.unlink(src, dir_fd=kw["src_dir_fd"])
        fd = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=kw["src_dir_fd"])
        with os.fdopen(fd, "w") as f:
            f.write("a replacement call, different size")
        st = os.stat(src, dir_fd=kw["src_dir_fd"], follow_symlinks=False)
        captured["sig"] = (st.st_mtime, st.st_size, st.st_uid)
        return real_rename(src, dst, **kw)

    def fail_private_unlink_once(target, *args, **kw):
        if isinstance(target, str) and ".deleting-" in target and not getattr(fail_private_unlink_once, "done", False):
            fail_private_unlink_once.done = True
            raise PermissionError("denied")
        return real_unlink(target, *args, **kw)

    with mock.patch("os.rename", side_effect=replace_then_rename), \
            mock.patch("os.unlink", side_effect=fail_private_unlink_once):
        asyncio.run(lc.browser_handoff(SID, None))
    with open(path) as f:
        assert f.read() == "a replacement call, different size"
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert lc._handoff_seen[SID] == captured["sig"][:2]
    assert asyncio.run(lc.handoff_tick()) == []


def test_delete_handoff_marker_reports_failed_when_the_private_name_cannot_be_dropped(tmp_path):
    """A restore whose private-name drop fails leaves the marker
    dual-linked under both names: report ``failed``, not a clean put-back."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    with mock.patch("os.unlink", side_effect=PermissionError("denied")):
        outcome, _sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "failed"
    assert path.read_text() == "captcha at the login"
    assert path.stat().st_nlink == 2, "the private name was never dropped"
    assert len(list(tmp_path.iterdir())) == 2


def test_delete_handoff_marker_reports_failed_when_a_put_back_cannot_link(tmp_path):
    """A captured entry that fails verification (hard-linked before the
    rename, so ``nlink > 1``) and cannot be linked back stays parked
    under its private name: report ``failed``."""
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    real_rename, real_link = os.rename, os.link

    def link_then_rename(src, dst, **kw):
        real_link(src, "other.md", src_dir_fd=kw["src_dir_fd"], dst_dir_fd=kw["src_dir_fd"])
        return real_rename(src, dst, **kw)

    with mock.patch("os.rename", side_effect=link_then_rename), \
            mock.patch("os.link", side_effect=PermissionError("denied")):
        outcome, _sig = delete_handoff_marker(str(path), os.getuid())
    assert outcome == "failed"
    assert not path.exists()
    entries = [p for p in tmp_path.iterdir() if p.name.startswith(".HANDOFF.md.deleting-")]
    assert len(entries) == 1
    assert entries[0].read_text() == "captcha at the login"


def test_delete_handoff_marker_with_no_resolvable_uid_is_absent(tmp_path):
    path = tmp_path / "HANDOFF.md"
    path.write_text("captcha at the login")
    assert delete_handoff_marker(str(path), None) == ("absent", None)
    assert path.exists()
