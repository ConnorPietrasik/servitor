"""The eviction filters veto a RUN in flight, not process liveness.

The three automatic reclaim paths (idle GC, disk pressure, slot pressure)
once vetoed on "the session has a live process". With idle-kill not
running on its own, a process that had ever been prompted stayed alive
for the app's life, so every prompted session vetoed every reclaim path
forever: idle GC released nothing, disk pressure released nothing, and a
full pool of idle sessions refused new starts with NoFreeSlot although
nothing was running.

The veto is now driver.run_active (the API's busy predicate, as in
any_run_active()):
* a settled process is reclaimable — the next pickup respawns;
* a crashed process (exited) never vetoes, even with run_active
  stale-True (a mid-run crash leaves the flag set);
* the refusal that stays: nothing releasable (every non-stable session
  has a run in flight) ⇒ the start is refused.

And the HTTP front door must SCHEDULE idle_kill_tick: the stdio door
drives the tick by command, but a deployment has no operator at the
stdin.

Root-free: real registry (sqlite in tmp_path), real SlotPool keyset,
real Lifecycle; release_session's process/fs work is faked behind the
same await shape the real one has, and the driver is a process-shaped
fake with a run_active flag.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.iso.slots as slotsmod
import app.lifecycle as lcmod
from app.api.app import build_app
from app.iso.layout import SessionMountPaths, state_paths
from app.iso.slots import Slot, SlotPool
from app.lifecycle import (
    FREE,
    LIVE,
    Lifecycle,
    LifecycleConfig,
    Live,
    PiInstall,
)
from app.registry import Registry
from _grants import stage_config, CAPS

OLD = 30 * 86400  # gc_idle_days defaults to 14: 30 days back is always idle


# ---------------------------------------------------------------------- #
# fixtures / helpers                                                      #
# ---------------------------------------------------------------------- #


def _real_pool(monkeypatch, names) -> SlotPool:
    """The REAL SlotPool without passwd discovery: the fixture's slot
    users do not exist on the test host."""
    monkeypatch.setattr(
        slotsmod,
        "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    return SlotPool(tuple(names))


def _make_lc(tmp_path, monkeypatch, pool_names) -> Lifecycle:
    reg = Registry(str(tmp_path / "registry.db"))
    # TestClient runs the app in a worker thread; production touches the
    # registry from the loop thread only, so same-thread sqlite is fine
    # there — the lifespan-exit shutdown needs the cross-thread read.
    # The schema is already created (journal_mode=WAL persists in the
    # file), so the original same-thread connection is closed and
    # swapped, not leaked
    reg.db.close()
    reg.db = sqlite3.connect(reg.path, check_same_thread=False)
    reg.db.row_factory = sqlite3.Row
    cfg = LifecycleConfig(
        state=state_paths(str(tmp_path)),
        pool=_real_pool(monkeypatch, pool_names),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    )
    stage_config(cfg.state)  # a row resolves its grant against a version
    return Lifecycle(cfg)


class FakeDriver:
    """Process-shaped fake: the run_active flag the veto reads, plus the
    lifecycle methods release(), idle-kill and respawn touch."""

    def __init__(self, *, run_active=False, exited=False, session_id=None):
        self._run_active = run_active
        self.exited = exited
        self.exit_code = 0 if exited else None
        self._session_id = session_id
        self.shutdown_calls = 0
        self.close_calls = 0

    @property
    def run_active(self) -> bool:
        return self._run_active

    async def start(self):
        pass

    async def get_state(self):
        return {
            "sessionId": self._session_id,
            "isStreaming": self._run_active,
            "isCompacting": False,
            "pendingMessageCount": 0,
        }

    async def prompt(self, text):
        return "handled"

    async def shutdown(self, **kw):
        self.shutdown_calls += 1
        self.exited = True
        return 0

    async def close(self):
        self.close_calls += 1


def _add_row(lc: Lifecycle, sid: str, slot: str) -> None:
    lc.cfg.registry.upsert_session(sid, slot=slot, state=LIVE, capabilities=CAPS)
    lc.cfg.pool.allocate(sid)


def _attach(lc: Lifecycle, sid: str, *, run_active=False, exited=False) -> FakeDriver:
    """The in-memory live entry: what a prompted session looks like."""
    d = FakeDriver(run_active=run_active, exited=exited)
    lc.live[sid] = Live(
        session_id=sid, sp=SimpleNamespace(),
        driver=d, config_version="v1",
    )
    return d


def _backdate(reg: Registry, session_id: str, seconds: float) -> None:
    """last_activity only (updated_at stays fresh, so the orphan sweep's
    `updated_at > cutoff` skip holds and no fs work happens)."""
    reg.db.execute(
        "UPDATE sessions SET last_activity=? WHERE id=?",
        (time.time() - seconds, session_id),
    )
    reg.db.commit()


def _install_fake_release(monkeypatch, holder: SimpleNamespace) -> None:
    """release_session with the real step 1 and step 7 (pool state
    machine + hooks); no process/fs work."""

    async def fake_release_session(
        *, session_id, slot, state, pool, hooks,
        sp, driver=None, reason="",
    ):
        holder.calls.append((session_id, reason))
        pool.mark_cleaning(session_id)  # step 1: sync, before any await
        hooks.mark_draining(session_id, reason)
        await asyncio.sleep(0)          # the real first await shape
        pool.verify_free(session_id)    # step 7: sweep verified clean
        hooks.mark_released(session_id, quarantined=False, detail="done")
        return SimpleNamespace(released=True, quarantined=False, errors=[], config_pruned=[])

    monkeypatch.setattr(lcmod, "release_session", fake_release_session)


def _holder() -> SimpleNamespace:
    return SimpleNamespace(calls=[])


async def _sync_thread(f, *a, **k):
    """The to_thread seam as an awaitable running the fn on the loop:
    no thread pool, no leak. Only the respawn's structural hops hit it
    (plain sync fns) in this test."""
    return f(*a, **k)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------------------------------------------------------------------- #
# the predicate: a run in flight, not a live process                      #
# ---------------------------------------------------------------------- #


def test_run_in_flight_is_the_run_not_the_process(tmp_path, monkeypatch):
    """The veto matrix: no process ⇒ False, alive+settled ⇒ False,
    alive+in flight ⇒ True, dead process ⇒ False whatever the stale
    flag says."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    assert lc._run_in_flight("s1") is False  # never spawned
    d = _attach(lc, "s1")
    assert lc._run_in_flight("s1") is False  # alive, settled
    d._run_active = True
    assert lc._run_in_flight("s1") is True   # a run is in flight
    d.exited = True  # crashed mid-run: run_active is now stale
    assert lc._run_in_flight("s1") is False  # the exited check carries it


# ---------------------------------------------------------------------- #
# idle GC (gc_tick): the settled process goes, the in-flight one stays    #
# ---------------------------------------------------------------------- #


def test_idle_gc_releases_a_settled_process(tmp_path, monkeypatch):
    """THE regression: the process is ALIVE but the run settled — the
    idle pass must release it. Under the process-liveness veto this
    tick released nothing a session had ever prompted."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    _backdate(lc.cfg.registry, "s1", OLD)
    d = _attach(lc, "s1")  # live process, run settled
    monkeypatch.setattr(lc, "_disk_near_full", lambda: False)
    holder = _holder()
    _install_fake_release(monkeypatch, holder)

    released = _run(lc.gc_tick())

    assert released == ["s1"]
    assert holder.calls == [("s1", "idle GC")]
    assert lc.cfg.registry.get("s1").state == FREE
    assert d.close_calls == 1


def test_idle_gc_never_releases_a_run_in_flight(tmp_path, monkeypatch):
    """The veto that must SURVIVE the predicate swap: a session with a
    run in flight (any age) is never an idle-GC candidate."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    _backdate(lc.cfg.registry, "s1", OLD)
    d = _attach(lc, "s1", run_active=True)
    monkeypatch.setattr(lc, "_disk_near_full", lambda: False)
    holder = _holder()
    _install_fake_release(monkeypatch, holder)

    assert _run(lc.gc_tick()) == []
    assert holder.calls == []
    assert lc.cfg.registry.get("s1").state == LIVE
    assert d.shutdown_calls == 0 and d.close_calls == 0


# ---------------------------------------------------------------------- #
# respawn: the fresh process settles nothing yet                         #
# ---------------------------------------------------------------------- #


def test_idle_kill_never_kills_a_freshly_respawned_process(tmp_path, monkeypatch):
    """A respawn reuses the Live, so the fresh process would inherit its
    predecessor's settle time — and a stale stamp past the threshold
    makes the next tick kill it before it settles anything of its own
    (panel start and fork respawn without a run). The respawn resets
    the clock: a process with no settled history is never eligible."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    lc.cfg.registry.set_session_file("s1", str(tmp_path / "t.jsonl"))
    sp = SessionMountPaths.for_session("s1", str(lc.cfg.state.scratch))
    old = FakeDriver(exited=True)  # the predecessor, idle-killed
    live = Live(session_id="s1", sp=sp, driver=old,
                config_version="v1")
    live.last_settled = time.time() - 2 * 3600  # past the 1 h threshold
    lc.live["s1"] = live

    monkeypatch.setattr("app.iso.spawn.pwd.getpwnam",
                        lambda name: SimpleNamespace(pw_uid=9001, pw_gid=9001,
                                                     pw_dir=f"/home/{name}"))
    # uid 9001 does not exist on the test host: the stray scan is empty
    # (and skipped) — stub it out instead of walking /proc
    monkeypatch.setattr(Lifecycle, "_pids_of_uid", staticmethod(lambda uid: []))
    # respawn's structural thread hops run on the loop, not the default
    # thread pool: this test needs no threads and must leave none behind
    monkeypatch.setattr("asyncio.to_thread", _sync_thread)
    # mounts survive the process: the workdir is still up, only the
    # missing lib bind is re-added
    monkeypatch.setattr("app.iso.mounts.mounted_targets", lambda: [sp.workdir])
    monkeypatch.setattr("app.iso.mounts.ensure_lib_bind", lambda sp_, st: [])
    made = []

    def _factory(sid, session_file, live_):
        d = FakeDriver(session_id=sid)
        made.append(d)
        return d

    monkeypatch.setattr(lc, "_make_driver", _factory)

    async def scenario():
        assert await lc.prompt("s1", "next") == "handled"
        fresh = made[0]
        assert lc.live["s1"].driver is fresh and old.close_calls == 1
        assert lc.live["s1"].last_settled is None  # no inherited settle history
        assert await lc.idle_kill_tick() == []  # the stale 2 h stamp is gone
        assert fresh.shutdown_calls == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------- #
# slot pressure (_release_oldest_for_pressure): the NoFreeSlot wedge      #
# ---------------------------------------------------------------------- #


def test_slot_pressure_releases_the_oldest_settled_process(tmp_path, monkeypatch):
    """THE regression (NoFreeSlot wedge): pool full, every occupant a
    live but SETTLED process — the start must succeed by releasing the
    oldest. Under the process-liveness veto this returned False and
    start_session raised NoFreeSlot with every slot idle."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1", "slot2"))
    _add_row(lc, "s1", "slot1")
    _add_row(lc, "s2", "slot2")
    _backdate(lc.cfg.registry, "s1", OLD)  # s1 is the older occupant
    _backdate(lc.cfg.registry, "s2", 3600)
    _attach(lc, "s1")      # both idle
    _attach(lc, "s2")
    holder = _holder()
    _install_fake_release(monkeypatch, holder)

    assert _run(lc._release_oldest_for_pressure()) is True
    assert holder.calls == [("s1", "slot pressure")]  # the OLDER idle one
    assert lc.cfg.registry.get("s1").state == FREE
    assert lc.cfg.registry.get("s2").state == LIVE


def test_slot_pressure_refused_only_when_nothing_is_releasable(tmp_path, monkeypatch):
    """The refusal that stays: every non-stable session has a run in
    flight ⇒ False (the start is refused — correctly, this time)."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    _attach(lc, "s1", run_active=True)
    holder = _holder()
    _install_fake_release(monkeypatch, holder)

    assert _run(lc._release_oldest_for_pressure()) is False
    assert holder.calls == []
    assert lc.cfg.registry.get("s1").state == LIVE


def test_crashed_driver_does_not_veto_slot_pressure(tmp_path, monkeypatch):
    """A mid-run crash leaves run_active stale-True on a dead process:
    the session is reclaimable, not a permanent veto."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    _add_row(lc, "s1", "slot1")
    _attach(lc, "s1", run_active=True, exited=True)
    holder = _holder()
    _install_fake_release(monkeypatch, holder)

    assert _run(lc._release_oldest_for_pressure()) is True
    assert holder.calls == [("s1", "slot pressure")]
    assert lc.cfg.registry.get("s1").state == FREE


# ---------------------------------------------------------------------- #
# the HTTP door schedules the tick (the stdio door drives it by command)  #
# ---------------------------------------------------------------------- #


def test_http_lifespan_starts_the_idle_kill_loop(tmp_path, monkeypatch):
    """THE regression (unscheduled tick): the HTTP front door must
    schedule idle_kill_tick — without the loop, a settled process is
    only reclaimable by full release, never by the cheap kill-keep-
    mounts path, and its process sits in the host's memory for the app's
    life. The lifespan exit runs shutdown(): the task is cancelled and
    the handle cleared."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    app = build_app(
        SimpleNamespace(registry=lc.cfg.registry, lc=lc, boot_report=[]),
        SimpleNamespace(browser_origin=None, heartbeat_secs=15,
                        edge_key="unit-test-edge-key"),
    )
    with TestClient(app):
        assert lc._idle_kill_task is not None
    assert lc._idle_kill_task is None


def test_idle_kill_loop_runs_the_tick_and_start_is_idempotent(tmp_path, monkeypatch):
    """The loop the lifespan starts: it fires idle_kill_tick on its
    cadence (the cadence asks the question; the threshold is inside the
    tick), and start_idle_kill never mints a second task."""
    lc = _make_lc(tmp_path, monkeypatch, ("slot1",))
    monkeypatch.setattr(lcmod, "IDLE_KILL_TICK_SEC", 0.01)
    calls = []

    async def rec():
        calls.append(1)
        return []

    monkeypatch.setattr(lc, "idle_kill_tick", rec)

    async def scenario():
        lc.start_idle_kill()
        first = lc._idle_kill_task
        lc.start_idle_kill()  # idempotent
        assert lc._idle_kill_task is first
        await asyncio.sleep(0.05)
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass

    _run(scenario())
    assert calls  # the loop fired the tick within the window
