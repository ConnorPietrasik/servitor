"""The teardown record that dies with the app.

Mounts outlive the process: a session's workdir can still be mounted long
after the process that mounted it is gone (a clean shutdown never
unmounts). The record is therefore the mount table itself — release()
reconstructs the session's ops from the table under scratch/<sid>, in
teardown order (parents before their children; the unmounters reverse),
so a mounted session always meets its teardown no matter which process
mounted it and whether any in-process record survived.

Root-free: the mount table is faked behind M.mounted_targets; only the
tmp_path scratch layout is real.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.iso.mounts as M
from app.iso.layout import SessionMountPaths, state_paths
from app.iso.slots import SlotPool
from app.iso.sweep import SweepResult


def _sp(tmp_path, session_id="s1") -> SessionMountPaths:
    state = state_paths(str(tmp_path / "state"))
    Path(state.root, "scratch").mkdir(parents=True, exist_ok=True)
    return SessionMountPaths.for_session(session_id, str(state.scratch))


# ---------------------------------------------------------------------- #
# session_mount_ops: the kernel is the record                             #
# ---------------------------------------------------------------------- #


def test_reconstruction_is_plan_order_and_prefix_scoped(tmp_path, monkeypatch):
    sp = _sp(tmp_path)
    # the plan's layout as it would sit on disk
    os.makedirs(f"{sp.workdir}/inbox", exist_ok=True)
    os.makedirs(f"{sp.workdir}/outbox", exist_ok=True)
    os.makedirs(f"{sp.workdir}/lib", exist_ok=True)
    os.makedirs(sp.agent_dir, exist_ok=True)
    models_json = f"{sp.agent_dir}/models.json"
    Path(models_json).write_text("")
    other = SessionMountPaths.for_session("someone-else", str(tmp_path / "state" / "scratch"))
    os.makedirs(other.workdir, exist_ok=True)

    table = {
        sp.workdir,
        sp.agent_dir,
        f"{sp.workdir}/inbox",
        f"{sp.workdir}/outbox",
        f"{sp.workdir}/lib",
        models_json,
        # NOT this session's: another session's area and a browser
        # profile must be structurally unreachable
        other.workdir,
        "/var/lib/servitor/browser/slot1",
    }
    monkeypatch.setattr(M, "mounted_targets", lambda: set(table))

    ops = M.session_mount_ops(sp)

    assert [op.target for op in ops] == [
        sp.agent_dir,              # the two sibling overlays first (ties by path)
        sp.workdir,
        models_json,               # the binds (depth +1), ties by path
        f"{sp.workdir}/inbox",
        f"{sp.workdir}/lib",
        f"{sp.workdir}/outbox",
    ]
    assert all(op.kind == "umount" and op.options == "" for op in ops)


def test_reconstruction_drops_a_target_whose_path_is_gone(tmp_path, monkeypatch, caplog):
    """A target the table shows but whose scratch path was deleted
    cannot be a live mount (a mounted dir cannot be deleted) — dropping
    it keeps release's rmtree clean. The drop is LOUD: a dropped target
    that WAS mounted (an escaped path, a moved scratch root) would
    leak, so it must be debuggable."""
    sp = _sp(tmp_path)
    os.makedirs(sp.workdir, exist_ok=True)
    monkeypatch.setattr(
        M, "mounted_targets",
        lambda: {sp.workdir, f"{sp.workdir}/inbox"},  # inbox: no dir on disk
    )

    with caplog.at_level("WARNING", logger="servitor.iso.mounts"):
        ops = M.session_mount_ops(sp)

    assert [op.target for op in ops] == [sp.workdir]
    assert any(f"{sp.workdir}/inbox" in r.getMessage() for r in caplog.records)


def test_reconstruction_is_empty_when_nothing_is_mounted(tmp_path, monkeypatch):
    sp = _sp(tmp_path)
    os.makedirs(sp.workdir, exist_ok=True)
    monkeypatch.setattr(M, "mounted_targets", lambda: set())

    assert M.session_mount_ops(sp) == []


def test_a_reconstructed_op_refuses_to_remount(tmp_path):
    """A reconstruction is a teardown record, not a plan: re-mounting it
    is a fresh plan's job, and the op must say no."""
    sp = _sp(tmp_path)
    op = M.MountOp(kind="umount", target=sp.workdir, options="")

    with pytest.raises(M.MountError):
        op.mount()


# ---------------------------------------------------------------------- #
# release step 4: the mount table IS the teardown record                  #
# ---------------------------------------------------------------------- #


def _release_fixture(tmp_path, monkeypatch):
    """A hermetic release_session: real steps (areas, slot state
    machine), faked process/fs primitives (no root, no / sweep)."""
    from app.iso import release as release_mod

    monkeypatch.setattr(
        "app.iso.slots.pwd.getpwnam",
        lambda name: SimpleNamespace(
            pw_uid=9001, pw_gid=9001, pw_dir=f"/home/{name}"),
    )
    state = state_paths(str(tmp_path / "state"))
    Path(state.root, "config").mkdir(parents=True, exist_ok=True)
    for area in ("lib", "inbox", "outbox", "staging", "scratch", "sessions",
                 "blobs", "keep"):
        Path(state.root, area).mkdir(parents=True, exist_ok=True)

    pool = SlotPool(("slot1",))
    slot = pool.allocate("s1")

    class Hooks:
        def mark_draining(self, session_id: str, reason: str) -> None:
            pass

        def mark_released(self, session_id: str, *, quarantined: bool,
                          detail: str) -> None:
            pass

        def pinned_config_versions(self) -> set[str]:
            return set()

    monkeypatch.setattr(release_mod, "kill_strays_by_uid", lambda uid: [])
    monkeypatch.setattr(
        release_mod, "sweep_by_owner",
        lambda uid, excludes=(), **k: SweepResult(uid=uid, verified_clean=True),
    )
    return release_mod, state, pool, slot, Hooks()


async def test_release_unmounts_the_reconstructed_ops(tmp_path, monkeypatch):
    """The record died with the app (a restart between mount and release):
    release() unmounts everything the table shows under scratch/<sid> —
    there is no in-process record to lean on — and the slot is freed."""
    release_mod, state, pool, slot, hooks = _release_fixture(tmp_path, monkeypatch)
    sp = SessionMountPaths.for_session("s1", str(state.scratch))
    targets = [sp.workdir, f"{sp.workdir}/inbox", f"{sp.workdir}/lib"]  # teardown order
    monkeypatch.setattr(
        M, "session_mount_ops",
        lambda sp_, mounted=None: [M.MountOp(kind="umount", target=t, options="")
                                   for t in targets],
    )
    calls: list[list[str]] = []

    async def fake_aunmount_all(ops):
        calls.append([op.target for op in ops])
        return [op.target for op in ops]

    monkeypatch.setattr(M, "aunmount_all", fake_aunmount_all)

    outcome = await release_mod.release_session(
        session_id="s1", slot=slot, state=state, pool=pool, hooks=hooks,
        sp=sp, driver=None, reason="test",
    )

    assert calls == [targets]  # the reconstruction, teardown order
    assert outcome.unmounted == targets
    assert outcome.released is True and not outcome.quarantined
    assert pool.get("slot1").state == "free"


async def test_release_drops_a_reconstructed_target_whose_path_is_gone(
        tmp_path, monkeypatch, caplog):
    """A target the table names but whose path is gone cannot be a live
    mount (a mounted dir cannot be deleted): the reconstruction drops it
    LOUDLY, and release never attempts the impossible unmount — it would
    raise and abort the reverse pass ahead of the live mounts."""
    release_mod, state, pool, slot, hooks = _release_fixture(tmp_path, monkeypatch)
    sp = SessionMountPaths.for_session("s1", str(state.scratch))
    os.makedirs(sp.workdir, exist_ok=True)  # the lib target: no dir on disk
    monkeypatch.setattr(
        M, "mounted_targets",
        lambda: {sp.workdir, f"{sp.workdir}/lib"},
    )
    calls: list[list[str]] = []

    async def fake_aunmount_all(ops):
        calls.append([op.target for op in ops])
        return [op.target for op in ops]

    monkeypatch.setattr(M, "aunmount_all", fake_aunmount_all)

    with caplog.at_level("WARNING", logger="servitor.iso.mounts"):
        outcome = await release_mod.release_session(
            session_id="s1", slot=slot, state=state, pool=pool, hooks=hooks,
            sp=sp, driver=None, reason="test",
        )

    assert calls == [[sp.workdir]]  # the dropped target is never attempted
    assert any(f"{sp.workdir}/lib" in r.getMessage() for r in caplog.records)
    assert outcome.released is True
