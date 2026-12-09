"""The per-session spawn gate: one process on a session file at a time.

Concurrent pickups of a driver-less session coalesce into one spawn
(two respawns would put two processes on the same transcript and
orphan the loser). The gate is the release() shielded-shared-task
precedent, not a plain lock (a lock's second caller would close-and-
respawn the driver the first just started): waiters ride the in-flight
work task and re-check liveness after; a task that failed or ended
driver-less is re-taken and judged on the fresh row. Probe spawns ride
the same gate — a probe never runs beside a respawn (it reads through
the driver a respawn leaves behind). A release landing under an
in-flight spawn has the driver discarded and meets every caller with
the typed SessionNotResumable (409), never AttributeError → 500; a
release that wins in the stray scan's thread hop is refused before the
kill (the freed slot may already be another session's), and the kill
itself is pid-scoped — exactly the scanned pids, never a uid rescan
that could strike the session owning the slot in the grace window; a
discard unpublishes the Live a racing release's live read missed (its
mounts unmounted, the entry popped — a FREE row gets no second
release); a fatal spawn tears down its own driver (release() would
never see it — it is not on the Live) and still reaches the release; a
respawned process that dies before pickup surfaces as the process
failure it is, never the 409 "terminal" claim on a still-live row.

Root-free: real registry (sqlite in tmp_path) + real Lifecycle; the
process-shaped bits are faked, per the unit-suite pattern.
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.lifecycle as lcmod
from app.iso import mounts as M
from app.iso.layout import SessionMountPaths, state_paths
from app.lifecycle import (
    LIVE,
    FREE,
    DRAINING,
    Lifecycle,
    LifecycleConfig,
    Live,
    PiInstall,
    SessionNotResumable,
)
from app.registry import Registry
from app.rpc.session import SpawnFailure
from _grants import stage_config, CAPS

SLOT = "slot1"
SID = "s-gate"


# ---------------------------------------------------------------------- #
# fakes                                                                   #
# ---------------------------------------------------------------------- #


class FakePool:
    """Permissive pool: any slot name resolves."""

    def __init__(self, names=(SLOT,)):
        self.slots = {n: SimpleNamespace(name=n) for n in names}

    def get(self, name):
        return SimpleNamespace(name=name)


class GateDriver:
    """A spawn-shaped fake with class-level process accounting: a driver
    that has started and not been closed is a 'process on the session
    file'; ``peak`` is the high-water mark of simultaneous ones."""

    made: list["GateDriver"] = []
    peak = 0
    delay = 0.05

    @classmethod
    def reset(cls, delay: float | None = None) -> None:
        cls.made = []
        cls.peak = 0
        if delay is not None:
            cls.delay = delay

    @classmethod
    def alive(cls) -> int:
        return sum(1 for d in cls.made if d.close_calls == 0)

    def __init__(self, *a, **k):
        GateDriver.made.append(self)
        self.exited = False
        self.exit_code = None
        self.run_active = False
        self.close_calls = 0
        self.shutdown_calls = 0

    async def start(self):
        await asyncio.sleep(GateDriver.delay)
        GateDriver.peak = max(GateDriver.peak, GateDriver.alive())

    async def get_state(self):
        return {"sessionId": SID}

    async def prompt(self, text):
        return "handled"

    async def shutdown(self, **kw):
        self.shutdown_calls += 1
        self.exited = True
        return 0

    async def close(self):
        self.close_calls += 1


class ProbeDriver(GateDriver):
    """GateDriver plus the two probe reads."""

    async def get_messages(self):
        return ["m"]

    async def get_session_stats(self):
        return {"stats": True}


# ---------------------------------------------------------------------- #
# fixture                                                                   #
# ---------------------------------------------------------------------- #


def _make_lc(tmp_path, monkeypatch) -> tuple[Lifecycle, Path]:
    """A full Lifecycle (real __init__, real registry) on a LIVE row with
    a transcript on disk; the process-shaped primitives are faked: the
    slot passwd, the mounts (workdir 'already up', no bind ops), and
    release_session (real hooks — the registry transitions — but no
    kill/unmount/sweep)."""
    state = state_paths(str(tmp_path))
    sfile = tmp_path / "sessions" / SID / "sess.jsonl"
    sfile.parent.mkdir(parents=True)
    sfile.write_text('{"type": "session"}\n')

    reg = Registry(str(tmp_path / "registry.db"))
    reg.upsert_session(SID, display_name="t", slot=SLOT, state=LIVE, capabilities=CAPS)
    reg.set_session_file(SID, str(sfile))

    monkeypatch.setattr(
        "app.iso.slots.pwd.getpwnam",
        lambda name: SimpleNamespace(
            pw_uid=9001, pw_gid=9001, pw_dir=f"/home/{name}"),
    )
    sp = SessionMountPaths.for_session(SID, str(state.scratch))
    monkeypatch.setattr(M, "mounted_targets", lambda: [sp.workdir])
    monkeypatch.setattr(M, "ensure_lib_bind", lambda sp_, st: [])

    async def fake_release_session(*, session_id, slot, state, pool, hooks,
                                   sp, driver=None, reason=""):
        hooks.mark_draining(session_id, reason)
        hooks.mark_released(session_id, quarantined=False, detail=f"reason={reason}")
        return SimpleNamespace(released=True, quarantined=False,
                               errors=[], config_pruned=[])

    monkeypatch.setattr(lcmod, "release_session", fake_release_session)
    cfg = LifecycleConfig(
        state=state,
        pool=FakePool(),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    )
    stage_config(cfg.state)  # a row resolves its grant against a version
    return Lifecycle(cfg), sfile


# ---------------------------------------------------------------------- #
# the gate: one process per session file at a time                        #
# ---------------------------------------------------------------------- #


async def test_concurrent_prompts_spawn_once_fresh_dict(tmp_path, monkeypatch):
    """The two-pickup race on a cold session: exactly one driver is
    built, both prompts ride it, nothing is orphaned."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.05)
    results = await asyncio.gather(
        lc.prompt(SID, "one"), lc.prompt(SID, "two"), return_exceptions=True)
    assert results == ["handled", "handled"]
    assert len(GateDriver.made) == 1  # one process, not two
    assert GateDriver.peak == 1
    assert lc.live[SID].driver is GateDriver.made[0]
    assert GateDriver.alive() == 1  # the tracked one; no orphan


async def test_concurrent_prompts_spawn_once_post_boot_live(tmp_path, monkeypatch):
    """A driver-less Live already in the map (the state a pickup leaves
    between spawns): every reconnection races on the shared
    Live(driver=None) and spawns exactly once."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.05)
    sp = SessionMountPaths.for_session(SID, str(lc.cfg.state.scratch))
    boot_live = Live(session_id=SID, sp=sp, driver=None,
                     config_version="v1")
    lc.live[SID] = boot_live
    results = await asyncio.gather(
        lc.prompt(SID, "one"), lc.prompt(SID, "two"), return_exceptions=True)
    assert results == ["handled", "handled"]
    assert len(GateDriver.made) == 1
    assert GateDriver.peak == 1
    assert lc.live[SID] is boot_live  # the boot entry is reused, not replaced
    assert lc.live[SID].driver is GateDriver.made[0]


async def test_probe_pair_serializes_on_the_session_file(tmp_path, monkeypatch):
    """probe?which=messages + probe?which=stats at once: the per-key
    coalescing misses across `which`, so the gate serializes them — two
    short-lived processes in sequence, never two at once."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    GateDriver.reset(0.03)
    monkeypatch.setattr(lcmod, "PiSession", ProbeDriver)
    results = await asyncio.gather(
        lc.probe(SID, "messages"), lc.probe(SID, "stats"),
        return_exceptions=True)
    assert results == [["m"], {"stats": True}]
    assert len(GateDriver.made) == 2  # one short-lived process each
    assert GateDriver.peak == 1       # ... never two at once
    assert GateDriver.alive() == 0    # both closed again


async def test_probe_rides_a_respawn(tmp_path, monkeypatch):
    """probe + prompt racing on a dead session: the respawn wins the
    gate; the probe rides it out and reads through the driver it leaves
    behind — the probe's own PiSession is never constructed."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    GateDriver.reset(0.05)

    class RidingProbeDriver(ProbeDriver):
        async def get_messages(self):
            return ["via-live-driver"]

    class NoSpawn:
        def __init__(self, *a, **k):
            raise AssertionError("the probe must ride the respawn, not spawn")

    monkeypatch.setattr(lcmod, "PiSession", NoSpawn)
    lc._make_driver = lambda sid, sf, live: RidingProbeDriver()
    prompt_res, probe_res = await asyncio.gather(
        lc.prompt(SID, "x"), lc.probe(SID, "messages"),
        return_exceptions=True)
    assert prompt_res == "handled"
    assert probe_res == ["via-live-driver"]
    assert len(GateDriver.made) == 1
    assert GateDriver.peak == 1


async def test_second_pickup_keeps_a_live_run(tmp_path, monkeypatch):
    """The lock trap: a pickup that finds a live driver must NOT close
    and respawn it (a plain lock's second caller would kill the run the
    first caller just started)."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    GateDriver.reset(0.05)
    driver = GateDriver()
    sp = SessionMountPaths.for_session(SID, str(lc.cfg.state.scratch))
    lc.live[SID] = Live(session_id=SID, sp=sp, driver=driver,
                        config_version="v1")
    await lc._respawn(SID)
    assert driver.close_calls == 0  # the live run is kept
    assert len(GateDriver.made) == 1  # no second driver


# ---------------------------------------------------------------------- #
# release racing the gate: typed 409, no orphan                           #
# ---------------------------------------------------------------------- #


async def test_release_winning_the_respawn_race_is_typed(tmp_path, monkeypatch):
    """A release that lands under an in-flight spawn: the spawned driver
    is discarded (shutdown + close — not orphaned), the row goes
    terminal, and EVERY caller gets the typed SessionNotResumable (409)
    — never the AttributeError → 500 of the driver-less Live."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.08)

    async def release_after():
        # the release lands under the in-flight spawn: it starts once the
        # Live is published (the window's open) — never on a wall-clock
        # guess, which a GC pause can beat (a >30 ms collection lands the
        # release before the spawn and the driver is never made)
        for _ in range(1000):
            if SID in lc.live:
                break
            await asyncio.sleep(0.001)
        await lc.release(SID, reason="race test")

    results = await asyncio.gather(
        lc.prompt(SID, "one"),
        release_after(),
        lc.prompt(SID, "two"),
        return_exceptions=True,
    )
    assert results[1] is None
    assert isinstance(results[0], SessionNotResumable)
    assert isinstance(results[2], SessionNotResumable)
    d = GateDriver.made[0]
    assert d.shutdown_calls >= 1 and d.close_calls >= 1  # discarded
    assert GateDriver.peak <= 1
    assert GateDriver.alive() == 0
    assert lc.cfg.registry.get(SID).state == FREE
    assert SID not in lc.live


async def test_release_winning_in_the_scan_window_does_not_kill_stale_uid(tmp_path, monkeypatch):
    """A release that wins while the stray scan runs in its thread
    frees the slot: the pre-kill row re-check refuses with the typed
    SessionNotResumable (409) and the kill never runs — the uid may
    already be another session's, and release's own stray kill covers
    it anyway."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.0)
    killed: list[tuple[int, list[int]]] = []
    scanning: list[int] = []

    def fake_pids(uid):
        # widen the scan's window so the release lands in it
        scanning.append(1)
        time.sleep(0.05)
        return [4242]

    monkeypatch.setattr(Lifecycle, "_pids_of_uid", staticmethod(fake_pids))
    monkeypatch.setattr(
        lcmod, "kill_pids_of_uid",
        lambda uid, pids: killed.append((uid, list(pids))))

    async def release_after():
        # the release wins in the scan's window: it starts once the scan
        # is RUNNING in its thread (recorded) — never on a wall-clock
        # guess, which a GC pause can beat
        for _ in range(1000):
            if scanning:
                break
            await asyncio.sleep(0.001)
        await lc.release(SID, reason="race test")

    prompt_res, release_res = await asyncio.gather(
        lc.prompt(SID, "hi"), release_after(), return_exceptions=True)
    assert release_res is None
    assert isinstance(prompt_res, SessionNotResumable)
    assert killed == []  # the stale uid is never killed
    assert len(GateDriver.made) == 0  # no process on a freed slot
    assert lc.cfg.registry.get(SID).state == FREE


async def test_stray_kill_is_pid_scoped_and_spawn_proceeds(tmp_path, monkeypatch):
    """A stray on the slot uid with the row still ours: the kill strikes
    exactly the scanned pids (a uid rescan would outlive the re-check)
    and the respawn proceeds on the same slot."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.0)
    killed: list[tuple[int, list[int]]] = []

    monkeypatch.setattr(
        Lifecycle, "_pids_of_uid", staticmethod(lambda uid: [4242]))
    monkeypatch.setattr(
        lcmod, "kill_pids_of_uid",
        lambda uid, pids: killed.append((uid, list(pids))))

    assert await lc.prompt(SID, "hi") == "handled"
    assert killed == [(9001, [4242])]  # exactly the scan's pids, our uid
    assert len(GateDriver.made) == 1
    assert lc.cfg.registry.get(SID).state == LIVE


async def test_release_winning_in_the_kill_window_drops_the_publish(tmp_path, monkeypatch):
    """A release that wins while the kill runs in its thread lands in a
    window the re-check cannot see: the kill still strikes only the
    scanned pids (never a uid rescan), and the discard unpublishes the
    Live the release's live read missed — its mounts unmounted, the
    entry popped (a FREE row gets no second release)."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    lc._make_driver = lambda sid, sf, live: GateDriver()
    GateDriver.reset(0.0)
    sp = SessionMountPaths.for_session(SID, str(lc.cfg.state.scratch))
    # the workdir is NOT up: the respawn must mount it, so the publish
    # carries ops the racing release never owed
    lc.cfg.registry.set_config_version(SID, "v1")
    (tmp_path / "config" / "v1").mkdir(parents=True, exist_ok=True)
    mounted: set[str] = set()
    monkeypatch.setattr(M, "mounted_targets", lambda: set(mounted))
    monkeypatch.setattr(M, "ensure_session_dirs", lambda sp_, st: None)

    def fake_mount(sp_, lower, st, uid, gid, toolkit, boot=False, lib=True):
        # a mounted target exists on disk (the reconstruction in
        # _drop_live_entry filters the table to real paths)
        os.makedirs(sp_.workdir, exist_ok=True)
        mounted.add(sp_.workdir)
        return [M.MountOp("overlay", sp_.workdir, "lowerdir=/x")]

    monkeypatch.setattr(M, "mount_session", fake_mount)
    unmounted: list[str] = []

    def fake_unmount(ops):
        unmounted.extend(op.target for op in ops)
        return []

    monkeypatch.setattr(M, "aunmount_all_safe", fake_unmount)
    killed: list[tuple[int, list[int]]] = []

    def slow_kill(uid, pids):
        killed.append((uid, list(pids)))
        time.sleep(0.05)  # widen the kill's window so the release lands in it

    monkeypatch.setattr(
        Lifecycle, "_pids_of_uid", staticmethod(lambda uid: [4242]))
    monkeypatch.setattr(lcmod, "kill_pids_of_uid", slow_kill)

    async def release_after():
        # the release wins in the kill's window: it starts once the kill
        # has RUN (recorded) — never on a wall-clock guess, which a GC
        # pause can beat (a >10 ms collection lands the release before
        # the prompt's re-check and the kill never runs)
        for _ in range(1000):
            if killed:
                break
            await asyncio.sleep(0.001)
        await lc.release(SID, reason="race test")

    prompt_res, release_res = await asyncio.gather(
        lc.prompt(SID, "hi"), release_after(), return_exceptions=True)
    assert release_res is None
    assert isinstance(prompt_res, SessionNotResumable)
    assert killed == [(9001, [4242])]  # the scanned pids only, once
    d = GateDriver.made[0]
    assert d.shutdown_calls >= 1 and d.close_calls >= 1  # discarded
    assert unmounted == [sp.workdir]  # the racing release never owed it
    assert SID not in lc.live
    assert lc.cfg.registry.get(SID).state == FREE


async def test_double_crash_is_process_failure_not_terminal_409(tmp_path, monkeypatch):
    """The respawned process dies the instant it starts, twice: the row
    is still LIVE and resumable — the caller gets the process failure,
    NOT the 409 'state live is terminal' claim, which would tell the
    client to stop retrying a retry that wins."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    GateDriver.reset(0.0)

    class Crasher(GateDriver):
        async def start(self):
            self.exited = True  # the process dies the instant it starts

    lc._make_driver = lambda sid, sf, live: Crasher()
    with pytest.raises(RuntimeError, match="exited before pickup"):
        await lc.prompt(SID, "hi")
    assert lc.cfg.registry.get(SID).state == LIVE  # still resumable


async def test_failed_spawn_tears_down_its_driver_then_releases(tmp_path, monkeypatch):
    """A respawn whose start() raises SpawnFailure: the failed driver is
    not on the Live, so release() would never close it — the respawn
    tears it down itself (shutdown + close), and still reaches the
    release (the only cleanup path): the row ends FREE."""
    lc, _ = _make_lc(tmp_path, monkeypatch)

    class Fatal(GateDriver):
        async def start(self):
            raise SpawnFailure("boom")

    lc._make_driver = lambda sid, sf, live: Fatal()
    GateDriver.reset(0.0)
    with pytest.raises(SpawnFailure):
        await lc.prompt(SID, "hi")
    d = GateDriver.made[0]
    assert d.shutdown_calls >= 1 and d.close_calls >= 1  # torn down, not orphaned
    assert lc.cfg.registry.get(SID).state == FREE
    assert SID not in lc.live


async def test_probe_discarded_when_release_wins_under_the_spawn(tmp_path, monkeypatch):
    """A release that lands between the probe's row read and its process
    start: the spawned probe process is discarded (shutdown + close),
    not left to outlive the release's clean sweep, and the caller gets
    the typed SessionNotResumable (409)."""
    lc, _ = _make_lc(tmp_path, monkeypatch)

    class ReleasingProbe(ProbeDriver):
        async def start(self):
            # the release wins under the spawn
            lc.cfg.registry.set_state(SID, DRAINING, cause="test release")
            await asyncio.sleep(0.01)

    GateDriver.reset(0.0)
    monkeypatch.setattr(lcmod, "PiSession", ReleasingProbe)
    with pytest.raises(SessionNotResumable):
        await lc.probe(SID, "messages")
    d = GateDriver.made[0]
    assert d.shutdown_calls >= 1 and d.close_calls >= 1
    assert GateDriver.alive() == 0


async def test_release_of_freed_row_is_idempotent_noop(tmp_path, monkeypatch):
    """A release that lands after the row is already FREE (a late racer,
    or the fatal-spawn release behind a completed release) is an
    idempotent no-op — not an InvalidTransition on the terminal row,
    which would mask the caller's own error."""
    lc, _ = _make_lc(tmp_path, monkeypatch)
    first = await lc.release(SID, reason="first")
    assert first.released
    second = await lc.release(SID, reason="late racer")
    assert second.released is False  # nothing to release, no error
    assert lc.cfg.registry.get(SID).state == FREE
