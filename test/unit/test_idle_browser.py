"""A browser belongs to its session's process: it comes back with the process
and it goes with the process.

``start_session`` raises the browser after the process is live, and the idle
kill stops it: an idle session must not hold a headed chromium (plus Xvfb and
a VNC port) for nobody. The respawn that follows raises the stack again. What
must NOT be reaped: a session the agent called a human to (the handoff flag):
no timer closes the door a person was summoned to. A viewer watching is already
excluded — the tick skips a session whose stream has a subscriber.

Root-free: real registry, real pool keyset, real Lifecycle. The uid work is the
one fake (``browser_pool.stop``), because the test host has no slot users.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace

import app.iso.slots as slotsmod
import app.lifecycle as lcmod
from app.iso.browser import BrowserPorts
from app.iso.layout import SessionMountPaths, state_paths
from app.iso.slots import Slot, SlotPool
from app.lifecycle import (
    LIVE,
    Lifecycle,
    LifecycleConfig,
    Live,
    PiInstall,
)
from app.registry import DRAINING, FREE, Registry
from _grants import stage_config, BROWSER_CAPS, CAPS

IDLE = 2 * 3600  # idle_kill_sec defaults to 1 h: 2 h back is always idle


def _make_lc(tmp_path, monkeypatch, pool_names=("slot1",)):
    reg = Registry(str(tmp_path / "registry.db"))
    reg.db.close()
    reg.db = sqlite3.connect(reg.path, check_same_thread=False)
    reg.db.row_factory = sqlite3.Row
    monkeypatch.setattr(
        slotsmod, "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    cfg = LifecycleConfig(
        state=state_paths(str(tmp_path)),
        pool=SlotPool(tuple(pool_names)),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
        browser_ports=BrowserPorts(cdp_base=9300, vnc_base=5900),
    )
    stage_config(cfg.state)  # a row resolves its grant against a version
    return Lifecycle(cfg)


class FakeDriver:
    def __init__(self, *, session_id=None, exited=False):
        self.exited = exited
        self.exit_code = 0 if exited else None
        self._session_id = session_id
        self.shutdown_calls = 0
        self.close_calls = 0

    async def start(self):
        pass

    async def get_state(self):
        return {"sessionId": self._session_id, "isStreaming": False,
                "isCompacting": False, "pendingMessageCount": 0}

    async def prompt(self, text):
        return "handled"

    async def shutdown(self, **kw):
        self.shutdown_calls += 1
        self.exited = True
        return 0

    async def close(self):
        self.close_calls += 1


class _SlotUser:
    uid, gid, home = 9001, 9001, "/home/slot1"


def _identity(monkeypatch):
    """browser_plan resolves the slot's uid from passwd; this host has no slot
    users, so the identity is the fixture's."""
    monkeypatch.setattr(
        lcmod, "slot_identity",
        lambda name: SimpleNamespace(name=name, uid=9001, gid=9001, home=f"/home/{name}"),
    )


def _stopper(monkeypatch):
    """The uid kill, recorded instead of run (no slot processes here). Patches
    both stop() and stop_locked() — the orphan path holds the slot's start
    lock and uses the un-locked core, the other paths take the lock themselves."""
    calls: list[str] = []

    async def fake_stop(p):
        calls.append(p.slot)
        return 3

    monkeypatch.setattr(lcmod.browser_pool, "stop", fake_stop)
    monkeypatch.setattr(lcmod.browser_pool, "stop_locked", fake_stop)
    return calls


def _add_browser_row(lc, sid="s1", slot="slot1", *, browser=True, handoff=None):
    lc.cfg.registry.upsert_session(sid, slot=slot, state=LIVE, capabilities=BROWSER_CAPS if browser else CAPS)
    lc.cfg.pool.allocate(sid)
    if handoff:
        lc.cfg.registry.set_browser_handoff(sid, handoff)


def _settled(lc, sid="s1", driver=None):
    d = driver or FakeDriver(session_id=sid)
    sp = SessionMountPaths.for_session(sid, str(lc.cfg.state.scratch))
    live = Live(session_id=sid, sp=sp, driver=d, config_version="v1")
    live.last_settled = time.time() - IDLE
    lc.live[sid] = live
    return d


# ---------------------------------------------------------------------- #
# the idle kill reaps the browser it leaves behind                        #
# ---------------------------------------------------------------------- #


def test_idle_kill_stops_the_browser_of_the_session_it_idles(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _settled(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def scenario():
        assert await lc.idle_kill_tick() == ["s1"]
        return [e["kind"] for e in lc.events.items() if e["session_id"] == "s1"]

    kinds = asyncio.run(scenario())
    assert stopped == ["slot1"], "the stack belongs to the process: it went with it"
    assert "idle_killed" in kinds and "browser_down" in kinds, kinds


def test_idle_kill_keeps_the_browser_a_human_was_called_to(tmp_path, monkeypatch):
    """The one veto that matters: the agent wrote HANDOFF.md, and a timer must
    not shut the browser a person was summoned to."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc, handoff="captcha at the 2FA step")
    _settled(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def scenario():
        assert await lc.idle_kill_tick() == ["s1"]  # the process is still idle-killed

    asyncio.run(scenario())
    assert stopped == [], "a called-for human must find the browser still open"


def test_idle_kill_touches_no_browser_of_a_plain_session(tmp_path, monkeypatch):
    """No browser, nothing to stop — and no bogus browser_down event."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc, browser=False)
    _settled(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def scenario():
        assert await lc.idle_kill_tick() == ["s1"]
        return [e["kind"] for e in lc.events.items() if e["session_id"] == "s1"]

    kinds = asyncio.run(scenario())
    assert stopped == []
    assert "browser_down" not in kinds


def test_idle_kill_leaves_a_watched_session_entirely(tmp_path, monkeypatch):
    """A viewer connected is not idle: no kill, so no browser question at all."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _settled(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)
    lc._hubs["s1"] = SimpleNamespace(closed=False, consumer_count=1)

    async def scenario():
        assert await lc.idle_kill_tick() == []

    asyncio.run(scenario())
    assert stopped == []


# ---------------------------------------------------------------------- #
# the respawn raises it again                                            #
# ---------------------------------------------------------------------- #


def test_respawn_raises_the_browser_with_the_new_process(tmp_path, monkeypatch):
    """The wiring, not just the helper: pickup respawns the process, and the
    browser comes back with it — fire-and-forget, so the prompt never waits on
    chromium's first start."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    lc.cfg.registry.set_session_file("s1", str(tmp_path / "t.jsonl"))
    sp = SessionMountPaths.for_session("s1", str(lc.cfg.state.scratch))
    old = FakeDriver(session_id="s1", exited=True)
    lc.live["s1"] = Live(session_id="s1", sp=sp, driver=old,
                         config_version="v1")
    monkeypatch.setattr(lcmod, "slot_identity",
                        lambda name: _SlotUser())
    monkeypatch.setattr(Lifecycle, "_pids_of_uid", staticmethod(lambda uid: []))
    monkeypatch.setattr("app.iso.mounts.mounted_targets", lambda: [sp.workdir])
    monkeypatch.setattr("app.iso.mounts.ensure_lib_bind", lambda sp_, st: [])

    async def _sync_thread(fn, *a, **kw):
        return fn(*a, **kw)

    monkeypatch.setattr("asyncio.to_thread", _sync_thread)

    def _factory(sid, session_file, live_):
        return FakeDriver(session_id=sid)

    monkeypatch.setattr(lc, "_make_driver", _factory)
    ensured: list[str] = []

    async def fake_ensure(sid):
        ensured.append(sid)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        assert await lc.prompt("s1", "next") == "handled"
        for _ in range(5):
            await asyncio.sleep(0)  # the raise is a task: let it run
        assert ensured == ["s1"], "the browser came back with its process"
        assert lc._browser_raises == set(), "a finished raise is not left referenced"

    asyncio.run(scenario())


def test_a_failed_browser_raise_is_a_log_line_not_a_failure(tmp_path, monkeypatch):
    """A browser is a session's tool, never a launch requirement: the raise
    swallows everything (the status route and the agent's preflight are how
    anybody learns it is down)."""
    lc = _make_lc(tmp_path, monkeypatch)

    async def boom(sid):
        raise RuntimeError("chromium exited")

    monkeypatch.setattr(lc, "browser_ensure", boom)

    async def scenario():
        lc._raise_browser("s1")
        await asyncio.gather(*list(lc._browser_raises))  # must not raise out

    asyncio.run(scenario())


def test_a_raise_that_outraces_a_release_stops_its_own_browser(tmp_path, monkeypatch):
    """start_session no longer waits for chromium, so a release can land mid-
    raise: it killed the uid BEFORE this task's stack came up, making it an
    orphan. The raise notices the slot has no owner and stops what it spawned.
    The doctor would also catch one, but it runs on its own cadence — this is
    the same-tick cleanup."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def fake_ensure(sid):
        # the release lands while chromium is still coming up
        lc.cfg.registry.upsert_session("s1", slot="slot1", state=FREE, capabilities=BROWSER_CAPS)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        lc._raise_browser("s1")
        await asyncio.gather(*list(lc._browser_raises))

    asyncio.run(scenario())
    assert stopped == ["slot1"], "a browser raised after the uid was killed is an orphan"


def test_a_raise_outraced_by_a_realloc_keeps_the_browser(tmp_path, monkeypatch):
    """The same race, but the slot was re-allocated before the raise finished:
    the successor on the SAME slot keeps the browser — same profile, same
    ports, it IS the successor's browser. Stopping it would kill the new
    session's screen."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def fake_ensure(sid):
        lc.cfg.registry.upsert_session("s1", slot="slot1", state=FREE, capabilities=BROWSER_CAPS)
        lc.cfg.registry.upsert_session("s2", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        lc._raise_browser("s1")
        await asyncio.gather(*list(lc._browser_raises))

    asyncio.run(scenario())
    assert stopped == [], "the successor on the same slot is the same browser"


def test_an_orphan_stop_decides_under_the_slot_lock(tmp_path, monkeypatch):
    """The release lands mid-raise, and a successor is allocated while the
    raise is still deciding what to do with the browser it just started. The
    decision (and the kill) run under the slot's start lock: a successor's
    browser can only come up while holding it, and its row lands before its
    spawn, so a successor that exists by the time the decision runs is seen —
    and the browser is not stopped. Outside the lock, the check-then-kill
    could SIGTERM a successor that came up in the gap: the kill matches by uid
    plus profile, and a successor on the same slot shares both."""
    import app.iso.browser as browser_mod

    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def fake_ensure(sid):
        lc.cfg.registry.upsert_session("s1", slot="slot1", state=FREE, capabilities=BROWSER_CAPS)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        lock = browser_mod.start_lock("slot1")
        async with lock:
            lc._raise_browser("s1")
            # let the raise run to the lock: ensure returned, the orphan
            # decision is parked on it
            await asyncio.sleep(0.05)
            # the successor lands in the gap — its row first, as always
            lc.cfg.registry.upsert_session("s2", slot="slot1", state=LIVE, capabilities=BROWSER_CAPS)
        await asyncio.gather(*list(lc._browser_raises))

    asyncio.run(scenario())
    assert stopped == [], "the successor was already there when the decision ran"


def test_a_raise_outraced_by_a_plain_successor_stops_its_own_browser(tmp_path, monkeypatch):
    """The same race, but the slot was handed to a session created *without*
    a browser: nothing would ever raise this stack or stop it through the API,
    so the raise stops what it started. Keeping it would leave a headed
    chromium, an Xvfb and a VNC port on a slot whose owner has no browser and
    no stop button — until that owner is released."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def fake_ensure(sid):
        lc.cfg.registry.upsert_session("s1", slot="slot1", state=FREE, capabilities=BROWSER_CAPS)
        lc.cfg.registry.upsert_session("s2", slot="slot1", state=LIVE, capabilities=CAPS)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        lc._raise_browser("s1")
        await asyncio.gather(*list(lc._browser_raises))

    asyncio.run(scenario())
    assert stopped == ["slot1"], "a plain successor has no browser to keep this one"


def test_a_raise_outraced_by_a_releasing_successor_stops_its_own_browser(tmp_path, monkeypatch):
    """The successor exists but is already leaving: a release reaches the uid
    kill before it frees the slot, so a stack that comes up after the
    successor's kill outlives it — and that successor will never raise or stop
    a browser either. The raise stops what it started."""
    lc = _make_lc(tmp_path, monkeypatch)
    _add_browser_row(lc)
    _identity(monkeypatch)
    stopped = _stopper(monkeypatch)

    async def fake_ensure(sid):
        lc.cfg.registry.upsert_session("s1", slot="slot1", state=FREE, capabilities=BROWSER_CAPS)
        lc.cfg.registry.upsert_session("s2", slot="slot1", state=DRAINING, capabilities=BROWSER_CAPS)
        return {"started": True}

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)

    async def scenario():
        lc._raise_browser("s1")
        await asyncio.gather(*list(lc._browser_raises))

    asyncio.run(scenario())
    assert stopped == ["slot1"], "a releasing successor's kill already ran"


def test_no_browser_raise_during_shutdown(tmp_path, monkeypatch):
    """A shutdown must not spawn a chromium it has no way to reap."""
    lc = _make_lc(tmp_path, monkeypatch)
    lc.shutting_down = True
    ensured: list[str] = []

    async def fake_ensure(sid):
        ensured.append(sid)

    monkeypatch.setattr(lc, "browser_ensure", fake_ensure)
    lc._raise_browser("s1")
    assert lc._browser_raises == set() and ensured == []
