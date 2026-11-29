"""Update-pending gate (root-free unit tests).

- A doctor-only flag is cleared ONLY by a PASSED cert: a failed doctor
  keeps the flag (visible — doctor update.waiting warn — and retried by
  the SAME instance on its next tick). "File
  gone" is the fact sync's post-clear edge probe trusts: it must imply
  an instance's cert passed against a live port.
- A doctor-only flag DEFERS while a run is active — labeled deferred,
  never no_op: the flag survives, the doctor does not run, and no
  session is stamped (nothing is staged to restart).
- A staged restart DEFERS the same way — one deferred shape for both
  paths (the active sessions + the flag's reason) — and stamps its
  sessions ``update_waiting``.
- A pre-restart doctor FAIL must not hold the staged restart
  (provisioning: the restart IS the fix).
- A degenerate all-false flag is cleared (a lingering file would wedge
  sync's APPLIED gate and the doctor's warn forever).
- A FAILED cert-only cert arms a backoff on the flag (base, doubled per
  consecutive failure, capped): a persistently red doctor must not burn
  its live model call + web search on the tick interval. A fresh
  host-written flag (no armed backoff — fields 0 or absent) resets it;
  a passed cert clears it with the flag; a pre-restart failure never
  arms it.
- A RAISING cert is a red cert: cert-only it arms the same backoff;
  pre-restart it must not hold the staged restart.
- The backoff is armed against the flag AS FOUND under the lock: a host
  re-write landing mid-cert resets the sequence (fresh base) rather than
  inheriting a stale doubling.
- A host re-write mid-cert that STAGES A RESTART is never armed: that
  flag's cert is pre-restart, one-shot — the fresh deploy attempt is
  certified at once and the restart is never held, not even by a stale
  armed backoff on disk (consume_restart resets the fields: the new
  instance is a fresh state).
- A cert that goes red AFTER the flag vanished / lost its doctor bit
  mid-cert is moot: nothing kept, no retry scheduled (the return carries
  no ``retry_in_sec``).
- A shutting-down instance does not act on the flag at all.
- The HTTP stop path (lifespan-installed SIGTERM handler):
  shutting_down FIRST, then close every SSE stream, only then
  uvicorn's should_exit — the streams end before uvicorn's 'waiting
  for connections' phase.

Lifecycle is built with __new__ (no __init__ side effects); the
doctor/registry seams are real (sqlite + the real flag file with its
locking) and the doctor run itself is shadowed.
"""
from __future__ import annotations

import signal as signal_mod
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.iso.layout import state_paths
from app.lifecycle import Lifecycle
from app.registry import Registry
from app.update_pending import UpdatePending, load, save

SID = "s1"


def _lc(tmp_path, flag_path) -> Lifecycle:
    """Lifecycle with __init__ skipped: real registry (sqlite) + flag
    file; the doctor run and the run-active check are shadowed per
    test."""
    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleNamespace(
        registry=Registry(str(tmp_path / "registry.db")),
        state=state_paths(str(tmp_path)),
        update_pending_path=str(flag_path),
        restart_cmd=("true",),
        doctor_backoff_base_sec=60.0,
        doctor_backoff_cap_sec=21600.0,
    )
    lc.shutting_down = False
    lc.events = SimpleNamespace(add=lambda *a, **k: None)
    lc.any_run_active = lambda: []
    return lc


def _flag(tmp_path) -> "object":
    p = tmp_path / "update-pending.json"
    save(p, UpdatePending(reason="test", ts=time.time()))
    return p


# --- doctor-only flag: pass clears, fail keeps, active defers ---------- #


async def test_doctor_only_flag_cleared_on_pass(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": True, "rc": 0,
                                             "output": "GREEN"})
    out = await lc.update_tick()
    assert out["doctor_applied"] is True
    assert load(flag) is None, "a passed cert must clear the flag file"


async def test_doctor_only_flag_kept_on_failure(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": False, "rc": 1,
                                             "output": "FAIL ui.index"})
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    f = load(flag)
    assert f is not None and f.doctor is True and f.restart is False, (
        "a failed cert must NOT consume the flag: the next tick — the "
        "post-restart instance's — retries it"
    )


async def test_doctor_only_defers_while_a_run_is_active(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": True, "rc": 0,
                                             "output": "GREEN"})
    lc.any_run_active = lambda: [SID]
    stamped = []
    lc.cfg.registry = SimpleNamespace(
        set_update_waiting=lambda sid, v: stamped.append((sid, v)))
    out = await lc.update_tick()
    # a deferred cert is NOT a no_op: the label must not read "nothing
    # pending" (the degenerate all-false flag is the only no_op); the
    # shape matches the restart deferral (one shape for both)
    assert out == {"deferred": True, "active": [SID], "reason": "test"}
    assert lc._run_doctor.await_count == 0, \
        "the cert must not run while a run is active"
    f = load(flag)
    assert f is not None and f.doctor is True and f.restart is False, (
        "a deferred cert must survive: the next idle tick retries it")
    assert stamped == [], \
        "nothing is staged to restart: no update_waiting stamp"


# --- restart bit: the pre-restart cert never holds it ------------------ #


async def test_restart_staged_defers_and_stamps_while_a_run_is_active(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=True, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": True, "rc": 0,
                                             "output": "GREEN"})
    lc.any_run_active = lambda: [SID]
    stamped = []
    lc.cfg.registry = SimpleNamespace(
        set_update_waiting=lambda sid, v: stamped.append((sid, v)))
    out = await lc.update_tick()
    # one deferred shape for both deferral paths: the active sessions
    # and the flag's reason
    assert out == {"deferred": True, "active": [SID], "reason": "test"}
    assert lc._run_doctor.await_count == 0
    f = load(flag)
    assert f is not None and f.doctor is True and f.restart is True, (
        "the staged restart must survive the deferral: the next idle "
        "tick applies it")
    assert stamped == [(SID, True)], \
        "a staged-restart deferral stamps its active sessions"


async def test_pre_restart_doctor_failure_does_not_hold_restart(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=True, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": False, "rc": 1,
                                             "output": "FAIL env"})
    out = await lc.update_tick()
    assert out.get("restarted") is True and out["rc"] == 0
    # consume_restart semantics: the doctor-only remainder stays for the
    # new instance
    f = load(flag)
    assert f is not None and f.doctor is True and f.restart is False


async def test_restart_with_passed_pre_doctor_still_restarts(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=True, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(return_value={"ok": True, "rc": 0,
                                             "output": "GREEN"})
    out = await lc.update_tick()
    assert out.get("restarted") is True and out["rc"] == 0
    f = load(flag)
    assert f is not None and f.doctor is True and f.restart is False


# --- doctor-cert retry backoff ---------------------------------------- #


def _fail_doctor():
    return AsyncMock(return_value={"ok": False, "rc": 1,
                                   "output": "FAIL env"})


async def test_failed_cert_arms_backoff_and_next_tick_defers(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = _fail_doctor()
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    assert out["retry_in_sec"] == 60
    f = load(flag)
    assert f.doctor_backoff_sec == 60.0, \
        "a failed cert arms the base backoff on the flag"
    assert f.doctor_attempt_ts > 0
    # the next tick (seconds later) must NOT re-run the live cert
    out2 = await lc.update_tick()
    assert out2["doctor_backoff"] is True
    assert 0 < out2["retry_in_sec"] <= 60
    assert lc._run_doctor.await_count == 1, \
        "a red cert is deferred by the backoff, not re-burned every tick"
    assert load(flag).doctor_backoff_sec == 60.0, \
        "a skipped tick must not re-arm or shrink the backoff"


async def test_backoff_doubles_per_consecutive_failure_and_caps(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = _fail_doctor()
    for expected in (60.0, 120.0, 240.0, 480.0, 960.0, 1920.0,
                     3840.0, 7680.0, 15360.0, 21600.0, 21600.0):
        # advance the clock past the armed delay (a host re-write is the
        # other reset path — see the fresh-flag test below)
        f = load(flag)
        f.doctor_attempt_ts = time.time() - f.doctor_backoff_sec - 1
        save(flag, f)
        out = await lc.update_tick()
        assert out["doctor_failed"] is True
        f = load(flag)
        assert f.doctor_backoff_sec == expected, \
            f"the backoff must double per failure and cap, got {f.doctor_backoff_sec}"


async def test_fresh_host_flag_resets_the_backoff(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = _fail_doctor()
    await lc.update_tick()
    # mid-backoff: the host re-writes the flag (a fresh sync). Its write
    # carries no armed backoff — the new deploy attempt is certified at
    # once, no inherited delay.
    save(flag, UpdatePending(reason="sync 2", restart=False, doctor=True,
                             ts=time.time()))
    out = await lc.update_tick()
    assert out["doctor_failed"] is True, \
        "a fresh host flag must be certified immediately (backoff reset)"
    assert lc._run_doctor.await_count == 2


async def test_passed_cert_clears_the_backoff_state(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(side_effect=[
        {"ok": False, "rc": 1, "output": "FAIL env"},
        {"ok": True, "rc": 0, "output": "GREEN"},
    ])
    await lc.update_tick()
    assert load(flag).doctor_backoff_sec == 60.0
    # the next attempt (past the backoff) passes: the flag — and the
    # backoff state with it — is gone; the next staged cert starts fresh
    f = load(flag)
    f.doctor_attempt_ts = time.time() - f.doctor_backoff_sec - 1
    save(flag, f)
    out = await lc.update_tick()
    assert out["doctor_applied"] is True
    assert load(flag) is None


async def test_pre_restart_failure_does_not_arm_backoff(tmp_path):
    # the pre-restart cert is one-shot (the restart IS the fix): its
    # failure must not arm a backoff that would delay the post-restart
    # cert on the new instance (a fresh state, certified at once)
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=True, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = _fail_doctor()
    out = await lc.update_tick()
    assert out.get("restarted") is True and out["rc"] == 0
    f = load(flag)
    assert f.doctor is True and f.restart is False
    assert f.doctor_backoff_sec == 0.0, \
        "the post-restart cert must run at once (no inherited backoff)"


async def test_raising_cert_arms_backoff(tmp_path):
    # a cert that RAISES (not just returns red) must not re-burn on the
    # tick interval either
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(side_effect=RuntimeError("doctor blew up"))
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    f = load(flag)
    assert f.doctor_backoff_sec == 60.0
    out2 = await lc.update_tick()
    assert out2["doctor_backoff"] is True
    assert lc._run_doctor.await_count == 1


async def test_raising_pre_restart_cert_does_not_hold_restart(tmp_path):
    # same asymmetry as a red pre-restart cert: the staged restart must
    # not be held by a cert that raises
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=True, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock(side_effect=RuntimeError("doctor blew up"))
    out = await lc.update_tick()
    assert out.get("restarted") is True and out["rc"] == 0
    f = load(flag)
    assert f.doctor is True and f.restart is False
    assert f.doctor_backoff_sec == 0.0


async def test_host_rewrite_mid_cert_resets_the_sequence(tmp_path):
    # the doubling is computed against the flag AS FOUND under the lock:
    # a fresh host write landing during the in-flight cert resets the
    # sequence (fresh base), it does not inherit a stale doubling
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    # an already-armed, EXPIRED sequence on the flag the tick loads (the
    # clock advanced past the delay, as it does in the doubling test)
    f = load(flag)
    f.doctor_backoff_sec = 15360.0
    f.doctor_attempt_ts = time.time() - f.doctor_backoff_sec - 1
    save(flag, f)

    async def slow_doctor():
        save(flag, UpdatePending(reason="sync 2", restart=False,
                                 doctor=True, ts=time.time()))
        return {"ok": False, "rc": 1, "output": "FAIL env"}

    lc._run_doctor = slow_doctor
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    f2 = load(flag)
    assert f2.reason == "sync 2"
    assert f2.doctor_backoff_sec == 60.0, \
        "a mid-cert host re-write resets the sequence (fresh base)"


async def test_host_restart_rewrite_mid_cert_arms_no_backoff(tmp_path):
    # a host re-write mid-cert that STAGES A RESTART must not inherit the
    # cert-only backoff: its cert is pre-restart, one-shot — the fresh
    # deploy attempt is certified at once, the restart is never held
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="sync 1", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)

    async def red_doctor():
        # a fresh deploy attempt lands while the old flag's cert is in
        # flight
        save(flag, UpdatePending(reason="sync 2", restart=True,
                                 doctor=True, ts=time.time()))
        return {"ok": False, "rc": 1, "output": "FAIL env (sync 1)"}

    lc._run_doctor = red_doctor
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    assert out.get("restart_staged") is True, \
        "the failure is pre-restart: no backoff, the next tick restarts"
    assert "retry_in_sec" not in out
    f = load(flag)
    assert f.doctor is True and f.restart is True
    assert f.doctor_backoff_sec == 0.0, \
        "a restart-staged flag must not inherit the cert-only backoff"
    # the next tick (seconds later) certs and restarts — no deferral
    lc._run_doctor = _fail_doctor()
    out2 = await lc.update_tick()
    assert out2.get("restarted") is True and out2["rc"] == 0
    f2 = load(flag)
    assert f2.doctor is True and f2.restart is False


async def test_stale_backoff_on_restart_staged_flag_never_holds(tmp_path):
    # an armed backoff on a restart-staged flag (a stale on-disk artifact
    # of an older build) must not hold the staged restart: the pre-restart
    # cert is one-shot, never held — and the post-restart cert runs at once
    # (consume_restart resets the fields)
    flag = _flag(tmp_path)
    f = UpdatePending(reason="test", restart=True, doctor=True,
                      ts=time.time())
    f.doctor_backoff_sec = 21600.0
    f.doctor_attempt_ts = time.time()
    save(flag, f)
    lc = _lc(tmp_path, flag)
    lc._run_doctor = _fail_doctor()
    out = await lc.update_tick()
    assert out.get("restarted") is True and out["rc"] == 0, \
        "the staged restart must not wait out a stale backoff"
    f2 = load(flag)
    assert f2.doctor is True and f2.restart is False
    assert f2.doctor_backoff_sec == 0.0, \
        "the post-restart cert must run at once (no inherited backoff)"


async def test_flag_vanished_mid_cert_schedules_no_retry(tmp_path):
    # the flag vanished mid-cert: this cert no longer concerns it — nothing
    # kept, no retry scheduled, no "flag kept" return
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)

    async def red_doctor():
        from app.update_pending import clear
        clear(flag)
        return {"ok": False, "rc": 1, "output": "FAIL env"}

    lc._run_doctor = red_doctor
    out = await lc.update_tick()
    assert out == {"doctor_failed": True, "rc": 1}, \
        "no retry_in_sec: nothing was kept"
    assert load(flag) is None
    assert await lc.update_tick() is None, \
        "steady state: no flag, no retry"


async def test_non_doctor_rewrite_mid_cert_schedules_no_retry(tmp_path):
    # a host re-write mid-cert without a doctor bit (restart-only): the red
    # cert is moot — no backoff, no retry; the next tick applies the staged
    # restart, then the degenerate remainder is cleared
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)

    async def red_doctor():
        save(flag, UpdatePending(reason="sync 2", restart=True,
                                 doctor=False, ts=time.time()))
        return {"ok": False, "rc": 1, "output": "FAIL env"}

    lc._run_doctor = red_doctor
    out = await lc.update_tick()
    assert out["doctor_failed"] is True
    assert "retry_in_sec" not in out
    f = load(flag)
    assert f.restart is True and f.doctor is False
    assert f.doctor_backoff_sec == 0.0
    out2 = await lc.update_tick()
    assert out2.get("restarted") is True and out2["rc"] == 0
    out3 = await lc.update_tick()
    assert out3["no_op"] is True
    assert load(flag) is None


# --- degenerate / absent / dying states --------------------------------- #


async def test_all_false_flag_is_cleared(tmp_path):
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=False,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc._run_doctor = AsyncMock()
    out = await lc.update_tick()
    assert out["no_op"] is True
    lc._run_doctor.assert_not_awaited()
    assert load(flag) is None, "an all-false flag must not wedge the gates"


async def test_absent_flag_is_noop(tmp_path):
    lc = _lc(tmp_path, tmp_path / "update-pending.json")
    lc._run_doctor = AsyncMock()
    assert await lc.update_tick() is None
    lc._run_doctor.assert_not_awaited()


async def test_shutting_down_instance_does_not_act_on_the_flag(tmp_path):
    # the stop-draining OLD instance's tick must be inert — it must neither
    # re-run the doctor nor touch the flag that belongs to the NEW instance
    flag = _flag(tmp_path)
    save(flag, UpdatePending(reason="test", restart=False, doctor=True,
                             ts=time.time()))
    lc = _lc(tmp_path, flag)
    lc.shutting_down = True
    lc._run_doctor = AsyncMock()
    assert await lc.update_tick() is None
    assert load(flag) is not None
    lc._run_doctor.assert_not_awaited()


# --- the HTTP stop path (lifespan-installed SIGTERM handler) ------------ #


def test_http_stop_handler_wiring():
    from app.api.app import _install_http_stop_handler

    closed = []
    lc = SimpleNamespace(shutting_down=False,
                         close_streams=lambda: closed.append(1))
    server = SimpleNamespace(should_exit=False)
    app_state = SimpleNamespace(lc=lc, http_server=server)
    prev = signal_mod.getsignal(signal_mod.SIGTERM)
    try:
        _install_http_stop_handler(app_state)
        handler = signal_mod.getsignal(signal_mod.SIGTERM)
        assert callable(handler)
        handler(signal_mod.SIGTERM, None)
        assert lc.shutting_down is True, \
            "the tick/GC/prompt paths must stop acting first"
        assert closed == [1], \
            "every stream must end before uvicorn starts waiting"
        assert server.should_exit is True
    finally:
        signal_mod.signal(signal_mod.SIGTERM, prev)


def test_http_stop_handler_without_server_is_noop():
    # stdio front door: no uvicorn server, nothing to override
    from app.api.app import _install_http_stop_handler

    app_state = SimpleNamespace(lc=SimpleNamespace(), http_server=None)
    prev = signal_mod.getsignal(signal_mod.SIGTERM)
    _install_http_stop_handler(app_state)
    assert signal_mod.getsignal(signal_mod.SIGTERM) is prev
