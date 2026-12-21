"""Unit: the agent's summon-a-human path, end to end over real files.

`outbox/HANDOFF.md` is how a session says "captcha, come over here" without
being handed an API credential it could use against every OTHER session, so it
is tested as a mechanism: a marker appears → one row flag + one app-wide event,
the note being the file's first line, not the agent's whole essay; the same
marker is not a second request (a sweep re-reads the same inode); a NEW marker
calls again; a human's "hand back" acknowledges the marker that is sitting
there, so clearing does not immediately re-fire; a session with no browser is
never watched, and a session whose slot uid cannot be resolved is skipped
rather than read (the sweep reads with root privileges).
"""
from __future__ import annotations

import asyncio
import os

import pytest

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


def test_a_human_clearing_the_flag_does_not_get_overruled_by_the_file(tmp_path):
    lc = _lc(tmp_path, uid=os.getuid())
    path = _write(lc, "take over at the 2FA prompt")
    assert asyncio.run(lc.handoff_tick()) == [SID]

    asyncio.run(lc.browser_handoff(SID, None))
    assert lc.cfg.registry.get(SID).browser_handoff is None
    assert asyncio.run(lc.handoff_tick()) == [], "the marker sitting there was acknowledged"

    # writing it again IS a new call
    _write(lc, "still stuck here, and it moved to a captcha")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    assert lc.cfg.registry.get(SID).browser_handoff.startswith("still stuck here")
    os.remove(path)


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


def test_a_restart_does_not_reannounce_a_cleared_marker(tmp_path):
    """A human's "done, hand back" clears the flag while the marker file stays
    (by design — only the human clears the badge, and they are not told to
    delete the file). The suppression signature is in-memory, so the restart's
    restore must record whatever marker is sitting in the outbox — flag or no
    flag — or the answered call re-fires on the first tick after boot."""
    lc = _lc(tmp_path, uid=os.getuid())
    _write(lc, "take over at the 2FA prompt")
    assert asyncio.run(lc.handoff_tick()) == [SID]
    asyncio.run(lc.browser_handoff(SID, None))  # the human answers; the file stays

    # the restart: the row (flag cleared) and the marker file survive, the
    # in-memory state does not
    lc2 = _lc(tmp_path, uid=os.getuid())
    assert lc2.cfg.registry.get(SID).browser_handoff is None
    seen: list[tuple[str, str]] = []
    lc2.events.add = lambda sid, kind, detail="": seen.append((kind, detail))  # type: ignore[method-assign]

    async def no_ensure(sid):
        return {"started": False, "already": True}
    lc2.browser_ensure = no_ensure  # type: ignore[method-assign]
    lc2.cfg.browser_ports = object()

    # settled and answered: the browser is NOT re-raised — it belongs to the
    # process, and the next pickup raises the stack with it. Nothing else
    # would ever stop a browser such a row re-held (the idle tick skips
    # process-less rows). The marker, though, IS recorded — which is what
    # keeps the answered call from firing below.
    assert asyncio.run(lc2.restore_browsers()) == []
    assert asyncio.run(lc2.handoff_tick()) == [], "an answered call is not a second call"
    assert seen == []

    # contrast: the same outbox WITHOUT the restore re-fires — that is the bug
    # the restore's recording closes
    lc3 = _lc(tmp_path, uid=os.getuid())
    assert asyncio.run(lc3.handoff_tick()) == [SID]
    asyncio.run(lc3.browser_handoff(SID, None))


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
