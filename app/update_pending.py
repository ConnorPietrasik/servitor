"""The update-pending flag.

Host-side ``sync.sh`` / ``update.sh`` write this file when a deployed
shape change (config / extension / keys / image) needs a service restart
and/or a doctor run. The app's in-process tick consumes it: a run active
-> defer (the flag survives, the tick retries; a staged restart
additionally stamps its sessions ``update_waiting``); no run active ->
apply the restart (the doctor runs on the new instance's first idle tick,
or inline for a doctor-only flag). A
doctor-only flag is cleared ONLY when the doctor passes: "file gone" is
the fact sync's post-clear edge probe trusts.

Doctor-cert retry backoff: a persistently red cert must not burn its
live model call + web search on the tick interval, so a FAILED cert-only
certification arms a backoff ON the flag (``doctor_backoff_sec`` /
``doctor_attempt_ts``, app-managed fields). Host writes arm nothing —
the fields serialize as 0, and skewed old-code writes lack them
entirely (``_read`` defaults both) — so a fresh deploy attempt is
certified at once; a passed cert clears the flag and the backoff with
it. The delay doubles per consecutive failure, capped — computed in
``arm_doctor_backoff`` under the flag lock against the flag AS FOUND, so
a host re-write landing during the in-flight cert resets the sequence
instead of inheriting a stale doubling. A flag carrying a staged restart
bit is never armed (its cert is pre-restart, one-shot — it never holds
the restart), and ``consume_restart`` resets the fields (the new
instance is a fresh state, certified at once).

Crash safety: the restart bit is cleared BEFORE the restart is issued
(consume_restart), so a crash between clear and restart can never
double-restart; a crash mid-restart leaves a doctor-only flag for the new
instance.
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from pathlib import Path

__all__ = ["UpdatePending", "load", "save", "clear", "consume_restart",
           "arm_doctor_backoff"]


@dataclass
class UpdatePending:
    reason: str
    restart: bool = False
    doctor: bool = False
    ts: float = 0.0
    # App-managed cert-retry backoff (0 = not backing off). Host writes
    # arm nothing (fields serialize as 0; skewed old-code writes lack
    # them — _read defaults 0), which is what resets it: a fresh sync is
    # a fresh deploy attempt and is certified at once.
    doctor_backoff_sec: float = 0.0
    doctor_attempt_ts: float = 0.0  # when the last cert ran against this flag

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def _lock_file(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextmanager
def _locked(path: Path):
    """fcntl LOCK_EX around the whole read-modify-write."""
    lock = _lock_file(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield fh
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _read(path: Path) -> UpdatePending | None:
    try:
        raw = path.read_text()
        d = json.loads(raw)
        return UpdatePending(
            reason=str(d.get("reason", "")),
            restart=bool(d.get("restart", False)),
            doctor=bool(d.get("doctor", False)),
            ts=float(d.get("ts", 0.0)),
            doctor_backoff_sec=float(d.get("doctor_backoff_sec", 0.0)),
            doctor_attempt_ts=float(d.get("doctor_attempt_ts", 0.0)),
        )
    except (OSError, ValueError):
        return None


def _write(path: Path, flag: UpdatePending | None) -> None:
    if flag is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".update-pending-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(flag.to_json())
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(path: str | Path) -> UpdatePending | None:
    p = Path(path)
    with _locked(p):
        return _read(p)


def save(path: str | Path, flag: UpdatePending) -> None:
    p = Path(path)
    flag.ts = time.time()  # the flag's time is the write's time
    with _locked(p):
        _write(p, flag)


def clear(path: str | Path) -> None:
    p = Path(path)
    with _locked(p):
        _write(p, None)


def consume_restart(path: str | Path) -> UpdatePending | None:
    """Clear the restart bit (crash-safe: before the restart is issued).

    Returns the flag with restart=False (the doctor bit kept), or None if
    there was nothing to consume. The cert-retry backoff is reset with it:
    the new instance is a fresh state, certified at once — a delay armed
    before the restart reflected the old state."""
    p = Path(path)
    with _locked(p):
        flag = _read(p)
        if flag is None:
            return None
        if not flag.restart:
            return flag
        flag.restart = False
        flag.doctor_backoff_sec = 0.0
        flag.doctor_attempt_ts = 0.0
        _write(p, flag)
        return flag


def arm_doctor_backoff(path: str | Path, base_sec: float,
                       cap_sec: float) -> UpdatePending | None:
    """Record a failed cert, against the flag AS FOUND under the lock:
    double the already-armed delay, else start from ``base_sec``,
    capped at ``cap_sec``. The doubling is computed here (not by the
    caller, on a flag loaded at tick start) so a host re-write landing
    during the in-flight cert resets the sequence. A flag that carries a
    (re)staged restart bit is returned un-armed: its cert is pre-restart,
    one-shot — it never holds the restart, and it runs on the next tick.
    Only the backoff fields are touched. Returns the armed flag
    (``doctor_backoff_sec`` is the new delay), or the flag as found
    (unchanged, possibly None) when there is no armable doctor bit."""
    p = Path(path)
    with _locked(p):
        flag = _read(p)
        if flag is None or not flag.doctor or flag.restart:
            return flag
        if flag.doctor_backoff_sec > 0:
            delay = flag.doctor_backoff_sec * 2.0
        else:
            delay = max(0.0, float(base_sec))
        flag.doctor_backoff_sec = min(delay, float(cap_sec))
        flag.doctor_attempt_ts = time.time()
        _write(p, flag)
        return flag
