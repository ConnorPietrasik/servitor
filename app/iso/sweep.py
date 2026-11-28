"""Sweep by owner.

``find / -user slotN`` catches what a session dropped *outside*
``scratch/`` (``/tmp``, ``/var/tmp``, ``/dev/shm``, ``/``) and makes
slot release a clean handover — with a distinct slot uid, "everything
this session touched" is one command.

The sweep is a REQUIRED step of release: a slot's uid is never handed to
another session before it is verified clean. A slot that fails its sweep
is quarantined — visible in the panel, retryable, never reused.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field

#: pseudo-filesystems the owner walk never descends into.
# /dev is deliberately NOT pruned: /dev/shm is a world-writable tmpfs a
# slot can litter, and the walk must see it (the device nodes under /dev
# are root-owned and match nothing).
PSEUDO_FS = ("/proc", "/sys", "/run", "/boot/efi")


@dataclass
class SweepResult:
    uid: int
    deleted: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    verified_clean: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and self.verified_clean


def find_owner_paths(uid: int, exclude_prefixes: tuple[str, ...] = ()) -> list[str]:
    """Every path on / owned by uid, excluding the given prefixes (and the
    pseudo-filesystems). Called twice by the sweep: before (what to delete)
    and after (verification — must be empty)."""
    return _find(uid, exclude_prefixes)


def _find(uid: int, exclude_prefixes: tuple[str, ...]) -> list[str]:
    args = ["find", "/"]
    # NOTE: -path matches the WHOLE path against a glob — a bare prefix
    # prunes nothing (a child's path is a longer string). Each excluded
    # area must be excluded as itself AND its subtree ("P/*").
    patterns: list[str] = []
    for p in tuple(PSEUDO_FS) + tuple(exclude_prefixes):
        p = p.rstrip("/")
        patterns.append(p)
        patterns.append(p + "/*")
    if patterns:
        args += ["("]
        for i, pat in enumerate(patterns):
            if i:
                args.append("-o")
            args += ["-path", pat]
        args += [")", "-prune", "-o"]
    args += ["-user", str(uid), "-print"]
    out = subprocess.run(args, capture_output=True, text=True)
    # find exits non-zero on permission errors etc.; we run as root, so
    # stderr is diagnostic only — the stdout list is authoritative
    return [line for line in out.stdout.splitlines() if line]


def sweep_by_owner(
    uid: int,
    exclude_prefixes: tuple[str, ...] = (),
    *,
    keep_dir: str | None = None,
) -> SweepResult:
    """Delete everything the uid owns outside the excluded prefixes, then
    verify the walk is empty.

    ``exclude_prefixes`` are the areas release deletes WHOLESALE in its
    next step (scratch/<s>/, inbox/<s>/, sessions/<s>/) — pruned from the
    walk entirely.

    ``keep_dir`` (the slot's HOME): its CONTENTS are swept, but the 0700
    home dir itself is never deleted (the passwd entry's home must exist
    for the next session) and never fails the verification.
    """
    result = SweepResult(uid=uid)
    paths = find_owner_paths(uid, exclude_prefixes)
    # deepest first: a child must die before its parent dir is rmtree'd
    paths.sort(key=lambda p: (p.count("/"), p), reverse=True)
    mounted = _mounted_targets()
    for path in paths:
        if keep_dir is not None and path.rstrip("/") == keep_dir.rstrip("/"):
            continue  # the home dir itself: kept, contents are swept
        if path in mounted:
            # a mountpoint owned by the uid: from THIS session (should be
            # unmounted by release already) or a STALE mount left by a dead
            # run. A stale mount must not quarantine the slot forever —
            # force-unmount and let the directory be swept like any other.
            try:
                import subprocess
                subprocess.run(["umount", "-l", path], capture_output=True, timeout=10)
            except Exception:
                pass
            if path in _mounted_targets():
                result.errors.append((path, "is a mountpoint (unmount first)"))
                continue
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)  # fifo/socket/device the session dropped
            result.deleted.append(path)
        except FileNotFoundError:
            # vanished between the find and the unlink: already gone —
            # exactly the outcome the sweep wants. The verification pass
            # below is the real gate.
            continue
        except OSError as exc:
            result.errors.append((path, str(exc)))
    # verification pass: the uid must own nothing outside excludes
    # (the kept home dir itself is tolerated)
    leftovers = find_owner_paths(uid, exclude_prefixes)
    if keep_dir is not None:
        leftovers = [p for p in leftovers if p.rstrip("/") != keep_dir.rstrip("/")]
    result.verified_clean = not leftovers
    if leftovers:
        result.errors.append(
            ("(verification)", f"{len(leftovers)} paths still owned by uid {uid}: " + ", ".join(leftovers[:5]))
        )
    return result


def _mounted_targets() -> set[str]:
    out: set[str] = set()
    try:
        with open("/proc/mounts", "r", encoding="ascii") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    out.add(parts[1])
    except OSError:
        pass
    return out


def kill_strays_by_uid(uid: int, *, term_grace: float = 2.0) -> list[int]:
    """Kill every live process of the uid (crash-orphans included). TERM
    first, KILL after grace. Returns the pids killed."""
    import os as _os
    import signal
    import time

    pids = _pids_of_uid(uid)
    for pid in pids:
        try:
            _os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if pids:
        deadline = time.monotonic() + term_grace
        while time.monotonic() < deadline and _pids_of_uid(uid):
            time.sleep(0.05)
    survivors = _pids_of_uid(uid)
    for pid in survivors:
        try:
            _os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(0.02)
    return pids + survivors


def _pid_alive_of_uid(pid: int, uid: int) -> bool:
    """pid is alive AND real-uid-owned by uid — a liveness test that
    tolerates pid reuse: a recycled pid under another uid is settled."""
    try:
        with open(f"/proc/{pid}/status", "rb") as f:
            for line in f:
                if line.startswith(b"Uid:"):
                    return int(line.split()[1]) == uid
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
        return False
    return False


def kill_pids_of_uid(uid: int, pids: list[int], *, term_grace: float = 2.0) -> list[int]:
    """Kill exactly ``pids`` — the caller's scan of ``uid`` — TERM first,
    KILL after grace. No uid rescan: the caller's ownership of the uid
    can end while the grace runs (a release frees the slot in the scan's
    window), and a rescan would strike the session that owns it now.
    A pid that is gone, or recycled to another uid, is settled; reuse to
    the same uid is still this slot's. Returns the pids signalled."""
    import os as _os
    import signal
    import time

    live = [p for p in pids if _pid_alive_of_uid(p, uid)]
    for pid in live:
        try:
            _os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if live:
        deadline = time.monotonic() + term_grace
        while time.monotonic() < deadline and any(_pid_alive_of_uid(p, uid) for p in live):
            time.sleep(0.05)
    survivors = [p for p in live if _pid_alive_of_uid(p, uid)]
    for pid in survivors:
        try:
            _os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(0.02)
    return live


def _pids_of_uid(uid: int) -> list[int]:
    out: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/status", "rb") as f:
                for line in f:
                    if line.startswith(b"Uid:"):
                        if int(line.split()[1]) == uid:
                            out.append(int(entry))
                        break
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            continue
    return out
