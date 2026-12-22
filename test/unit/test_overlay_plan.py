"""The overlay options the plan emits.

``index``/``metacopy`` must be pinned off on both overlays: with the
guest kernel's defaults (both on), a first mount stamps the upper root
with the lower's file handle, and a remount of a surviving upper
against a replaced lower fails ESTALE. The pin is what lets an old
session's upper come back up after the image (and its root disk) is
swapped underneath it.
"""
from __future__ import annotations

from app.iso import mounts as M
from app.iso.layout import SessionMountPaths, state_paths


def _plan(tmp_path, **kw):
    state = state_paths(str(tmp_path / "state"))
    sp = SessionMountPaths.for_session("s1", str(state.scratch))
    return sp, M.plan_session_mounts(
        sp,
        str(tmp_path / "config" / "v1"),
        state,
        toolkit_dir=str(tmp_path / "toolkit"),
        **kw,
    )


def test_both_overlays_pin_index_and_metacopy_off(tmp_path):
    sp, ops = _plan(tmp_path)
    overlays = [op for op in ops if op.kind == "overlay"]
    assert [op.target for op in overlays] == [sp.workdir, sp.agent_dir]
    assert overlays[0].options == (
        f"lowerdir={tmp_path / 'toolkit'},upperdir={sp.upper},workdir={sp.work},"
        "index=off,metacopy=off"
    )
    assert overlays[1].options == (
        f"lowerdir={tmp_path / 'config' / 'v1'},upperdir={sp.agent_upper},"
        f"workdir={sp.agent_work},index=off,metacopy=off"
    )


def test_agent_dir_ro_keeps_the_pins(tmp_path):
    _, ops = _plan(tmp_path, agent_dir_ro=True)
    agent = next(op for op in ops if op.target.endswith("/agent-dir"))
    assert agent.options.endswith("index=off,metacopy=off,ro")
