"""servitorctl doctor — the deploy gate.

Certifies the guest, read-only with respect to the deployed artifacts
(config, image, env file), with a pass/fail report. Runs as root on the
guest, invoked from the host by ``deploy/doctor.sh`` and in-process by
the app's update tick:

    .venv/bin/python -m app.doctor --state ROOT [--config-src DIR]
        [--pi-node BIN --pi-cli JS --pi-ext DIR --pi-write-prose DIR] [--toolkit DIR]
        [--slots slot1,...] [--skip-spawn]

Env-derived values (keys, subnets) come from the 0600 env file; keys
ride env only and are never written to the report. The stateful checks
(no-prompt spawn, then one live run) spawn a standalone probe (its own
scratch tree, no registry row, no lifecycle) and tear it down by path:
the live run certifies a REAL model call leaving the VM (VM -> edge ->
router -> model) and, with EXA_API_KEY, public egress + the search
extension (one prompt, both jobs). LLM-key-gated; the search leg is
EXA-key-gated.

Exit: 0 = green (warnings allowed), 1 = at least one FAIL.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

from app.env import ConfigError, deployment_env, deployment_ints, optional_env
from app import caps
from app.iso import mounts as M
from app.iso.layout import (
    CONTEXT_FILE_NAMES,
    PROJECT_DIR_NAME,
    STATE_AREAS,
    SYSTEM_PROMPT_NAMES,
    SessionMountPaths,
    StatePaths,
    state_paths,
)
from app.registry import ALLOCATED, LIVE
from app.iso.models import CatalogError, PINNED_DEFAULT, read_catalog
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotation-only forward reference (no runtime import)
    from app.rpc.session import PiSession

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""


@dataclass
class Report:
    results: list[CheckResult] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.results.append(CheckResult(name, status, detail))
        mark = {"PASS": "PASS", "FAIL": "FAIL", "WARN": "WARN", "SKIP": "SKIP"}[status]
        print(f"{mark:4}  {name}" + (f"  — {detail}" if detail else ""))

    @property
    def fails(self) -> int:
        return sum(1 for r in self.results if r.status == FAIL)

    @property
    def warns(self) -> int:
        return sum(1 for r in self.results if r.status == WARN)


def _sh(cmd: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _msg_text(m: dict[str, Any]) -> str:
    """Flatten a raw pi message (driver.get_messages() shape) to its text."""
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(
            p.get("text", "")
            for p in c
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


# ---------------------------------------------------------------------- #
# static checks (no session)                                             #
# ---------------------------------------------------------------------- #


def check_env(rep: Report, args: argparse.Namespace) -> None:
    key = os.environ.get(args.api_key_env, "")
    if key:
        rep.add("env.llm_key", PASS, f"{args.api_key_env} present (value never reported)")
    else:
        rep.add("env.llm_key", FAIL, f"{args.api_key_env} is empty — no live spawn possible")
    exa = os.environ.get(args.exa_key_env, "")
    if exa:
        rep.add("env.exa_key", PASS, "EXA_API_KEY present")
    else:
        rep.add("env.exa_key", WARN, "EXA_API_KEY absent — live search disabled")
    if (getattr(args, "gen_base_url", None) or "").strip():
        rep.add("env.gen_base_url", PASS, "SERVITOR_GEN_BASE_URL present (media gen relayed to the sessions)")
    else:
        rep.add("env.gen_base_url", WARN, "SERVITOR_GEN_BASE_URL absent — media gen disabled")


def check_gen_surface(rep: Report, args: argparse.Namespace) -> None:
    """The live probe of the machine gen surface. WARN, never FAIL: a panel
    blip on the host must not gate a guest deploy — the gen CLI fails closed
    per call and the agent sees the error. 401 is the key-drift signature
    (the machine door key IS the LLM router key). A probe error is a report
    line, never an exception: the doctor is the gate, and an uncaught error
    in a check skips every later check and misreads the run as a FAIL."""
    # the probe hits {base}/jobs — the first route every gen CLI call takes
    # — and normalizes a trailing slash the same way the CLI does, or a
    # mis-set URL would 404 here and on every CLI call alike
    base = (getattr(args, "gen_base_url", None) or "").strip().rstrip("/")
    if not base:
        rep.add("gen.surface", SKIP, "SERVITOR_GEN_BASE_URL unset — media gen disabled")
        return
    if not base.startswith(("http://", "https://")):
        rep.add(
            "gen.surface", WARN,
            f"SERVITOR_GEN_BASE_URL is not an absolute http(s) URL ({base!r}) — "
            "the gen CLI would fail every call",
        )
        return
    key = os.environ.get(args.api_key_env, "")
    if not key:
        rep.add("gen.surface", WARN, "no LLM key in env — cannot probe the gen surface")
        return
    req = urllib.request.Request(base + "/jobs", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read(2048)
            rep.add(
                "gen.surface", PASS,
                f"machine surface answered {resp.status} "
                f"(queue listing, {len(body)} bytes)",
            )
    except urllib.error.HTTPError as e:
        if e.code == 401:
            rep.add(
                "gen.surface", WARN,
                "the machine door rejected the key (401) — the LLM key does not "
                "match the panel's machine-door key",
            )
        else:
            rep.add("gen.surface", WARN, f"the machine surface answered {e.code}")
    except Exception as e:  # transport failure / mis-set URL: report, don't crash the gate
        rep.add(
            "gen.surface", WARN,
            f"probe failed ({type(e).__name__}: {e}) — the panel-api may be down",
        )


_HEX2 = re.compile(r"^[0-9a-f]{2}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def check_state_fs(rep: Report, root: str) -> None:
    """The state volume must not be overlayfs: the per-session scratch
    overlays use it for upperdir/workdir, and overlayfs refuses an
    upper on overlayfs. The fs TYPE otherwise does not matter (ext4 is
    what the install creates, but xfs/btrfs are equally fine) — so this
    check FAILs on overlay, WARNs on volatile tmpfs (state lost on
    reboot) and on an untested type, and passes nothing else."""
    code, out = _sh(["stat", "-f", "-c", "%T", root])
    fstype = out.strip().splitlines()[0] if code == 0 and out.strip() else "?"
    # stat(1) names the SUPERBLOCK MAGIC, and ext2/ext3/ext4 share one: an
    # ext4 state volume reports "ext2/ext3". The name is only what the
    # operator reads, so when the root IS a mount ask findmnt for the real
    # type; the unmounted dev fallback has no findmnt row and keeps stat's.
    label = fstype
    if fstype == "ext2/ext3":
        code, out = _sh(["findmnt", "-no", "FSTYPE", "--mountpoint", root])
        label = out.strip().splitlines()[0] if code == 0 and out.strip() else fstype
    if fstype in ("overlay", "overlayfs"):
        rep.add(
            "state.fs", FAIL,
            f"{root} is overlayfs — the per-session scratch overlays cannot "
            "use it as upperdir/workdir (attach the state disk)",
        )
    elif fstype in ("ext2/ext3", "ext4", "xfs", "btrfs"):
        rep.add("state.fs", PASS, f"{root} is {label} (local, overlay-safe)")
    elif fstype == "tmpfs":
        rep.add(
            "state.fs", WARN,
            f"{root} is tmpfs (RAM-backed, volatile) — all state is lost on "
            "reboot; fine for throwaway dev, never for the real state volume",
        )
    else:
        rep.add(
            "state.fs", WARN,
            f"{root} is {fstype} — untested backing fs for the session "
            "overlays (ext4/xfs/btrfs are the known-good set)",
        )


def check_state_mount(rep: Report, root: str) -> None:
    # The state volume contract is a separate LOCAL DISK. The fstype check
    # alone cannot catch a MISSING disk: the unmounted fallback dir is on
    # the 24G root disk, which is also ext4. findmnt --mountpoint (exact
    # match), NOT -T. WARN, not FAIL: unprivileged dev uses a plain dir by
    # design; on the guest it signals INSTALL.md step 5 was skipped.
    code, out = _sh(["findmnt", "--mountpoint", root, "-n", "-o", "SOURCE"])
    src = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    if src:
        rep.add("state.mount", PASS, f"state root is a separate mount ({src})")
    else:
        rep.add(
            "state.mount",
            WARN,
            "state root is NOT a separate mount point — unprivileged dev is fine with "
            "this; on the guest it means the state disk is missing and all state "
            "silently lives on the 24G root disk (create + attach it, reboot)",
        )


def check_machine_id(rep: Report, path: str = "/etc/machine-id") -> None:
    # logind refuses to start without a valid id, and systemd-firstboot
    # prompts on an empty one. The image build writes the id directly:
    # 32 lowercase hex chars, nothing else. No dev-mode shape is tolerated —
    # every booted Linux box carries a valid machine-id, so a red here is a
    # broken guest, full stop.
    try:
        v = Path(path).read_text().strip()
    except OSError as e:
        rep.add("os.machine_id", FAIL, f"machine-id unreadable ({e})")
        return
    if re.fullmatch(r"[0-9a-f]{32}", v):
        rep.add("os.machine_id", PASS, "valid 128-bit id")
    else:
        rep.add(
            "os.machine_id", FAIL,
            f"machine-id is not a valid id ({v!r}) — logind cannot start and "
            "firstboot would prompt; repair: write 32 random hex chars, reboot",
        )


def check_toolkit_gen(rep: Report, toolkit: str) -> None:
    """The toolkit carries the gen CLI (baked, the RO lower of every
    workdir): media generation is that script — its absence is a broken
    image, not a degraded mode (the gen CLI would fail closed per call,
    but the deploy must not certify a toolkit without it)."""
    gen = os.path.join(toolkit, "bin", "gen")
    if os.path.isfile(gen) and os.access(gen, os.X_OK):
        rep.add("toolkit.gen", PASS, f"{gen} present and executable")
    else:
        rep.add(
            "toolkit.gen", FAIL,
            f"{gen} missing or not executable — the image build must install "
            "the toolkit gen CLI (deploy/guest/toolkit/gen.py)",
        )


def check_ancestors(rep: Report, root: str, toolkit: str) -> None:
    bad: list[str] = []
    checked = 0
    names = CONTEXT_FILE_NAMES + SYSTEM_PROMPT_NAMES
    for base in (root, toolkit):
        p = Path(base).resolve()
        while True:
            checked += 1
            for name in names:
                if (p / name).exists():
                    bad.append(str(p / name))
            if (p / PROJECT_DIR_NAME).is_dir():
                bad.append(str(p / PROJECT_DIR_NAME))
            if p.parent == p:
                break
            p = p.parent
    if bad:
        rep.add("ancestors.context_free", FAIL, f"context files found: {bad[:5]}")
    else:
        rep.add("ancestors.context_free", PASS, f"{checked} ancestor levels clean (state + toolkit)")


def check_config_version(rep: Report, config_root: str) -> None:
    from app.iso.configswap import active_dir, active_version, version_dirs

    v = active_version(config_root)
    if v is None:
        rep.add("config.active", FAIL, f"no active pointer at {config_root}/active")
        return
    d = active_dir(config_root)
    if d and Path(d).is_dir():
        rep.add("config.active", PASS, f"active pointer -> {v} (dir exists)")
    else:
        rep.add("config.active", FAIL, f"active pointer -> {v} but {d} missing")
        return  # the dir is gone; the per-file checks would be noise
    rep.add(
        "config.versions",
        PASS,
        f"{len(version_dirs(config_root))} version dir(s) under config/ "
        "(active + rollback target + live-session lowers are kept; "
        "unreferenced versions are pruned by release/GC)",
    )
    for name in ("SYSTEM.md", "models.json", "settings.json", caps.CATALOGUE_NAME):
        if not (Path(d) / name).exists():
            rep.add(f"config.file.{name}", FAIL, f"{d}/{name} missing from the active config")
            return
    rep.add(
        "config.files",
        PASS,
        "SYSTEM.md + models.json + settings.json + capabilities.json present",
    )
    try:
        catalogue = caps.load(d)
    except caps.CapabilityError as e:
        rep.add("config.capabilities", FAIL, str(e))
    else:
        rep.add(
            "config.capabilities", PASS,
            f"{len(catalogue.capabilities)} capabilities, "
            f"{len(catalogue.presets)} preset(s) (sha {catalogue.sha})",
        )
        absent = [
            f"{p.id}: prompt {p.prompt}"
            for p in catalogue.presets.values()
            if p.prompt and not (Path(d) / p.prompt).is_file()
        ] + [
            f"{a.id}: skill {s}"
            for a in catalogue.capabilities.values()
            for s in a.skills
            if not (Path(d) / caps.SKILLS_DIR / s).is_dir()
        ]
        if absent:
            rep.add(
                "config.capability_files", FAIL,
                f"a preset names what this version does not carry: {absent}",
            )
        else:
            rep.add(
                "config.capability_files", PASS,
                "every preset's prompt and skill ships in this version",
            )
    # JSON validity: a truncated artifact must fail HERE with a named
    # check, not inside the spawn check's models parse
    bad_json: list[str] = []
    for name in ("models.json", "settings.json"):
        try:
            json.loads((Path(d) / name).read_text())
        except (ValueError, OSError) as e:
            bad_json.append(name)
            rep.add(f"config.json.{name}", FAIL, f"{d}/{name} is not valid JSON: {e}")
    if not bad_json:
        rep.add("config.json", PASS, "models.json + settings.json parse")
        # the app's own reader: check_contract gates the repo copy, this
        # certifies the copy that shipped
        try:
            catalog = read_catalog(d, v)
        except CatalogError as e:
            rep.add("config.model", FAIL, str(e))
        else:
            want = "%s/%s" % PINNED_DEFAULT
            got = catalog.default.key if catalog.default else None
            if catalog.default is None:
                rep.add(
                    "config.model", FAIL,
                    "settings.json pins no default — pi starts the first "
                    "available model (pin defaultProvider/defaultModel)",
                )
            elif got != want:
                rep.add("config.model", FAIL, f"default is {got}, not {want}")
            else:
                rep.add(
                    "config.model", PASS,
                    f"default {want}; {len(catalog.models)} model(s) declared "
                    f"in {v}",
                )


def check_slots(rep: Report, slot_names: list[str]) -> None:
    if not slot_names:
        rep.add("slots.pool", SKIP, "no slots given")
        return
    import pwd

    missing = []
    for s in slot_names:
        try:
            pwd.getpwnam(s)
        except KeyError:
            missing.append(s)
    if missing:
        rep.add("slots.users", FAIL, f"missing slot users: {missing}")
        return
    rep.add("slots.users", PASS, f"{len(slot_names)} slot users present")
    # no root-owned files inside slot-owned trees
    code, out = _sh([
        "find", "/home",
        "-maxdepth", "1", "-type", "d", "-name", "slot*", "-user", "root",
        "-exec", "find", "{}", "-user", "root", "-print", ";",
    ])
    root_owned = [l for l in out.strip().splitlines() if l.strip()]
    if root_owned:
        rep.add("slots.no_root_files", FAIL, f"root-owned under slot homes: {root_owned[:5]}")
    else:
        rep.add("slots.no_root_files", PASS, "no root-owned files under slot homes")
    # homes are 0700
    bad_mode = []
    for s in slot_names:
        try:
            mode = Path(f"/home/{s}").stat().st_mode & 0o777
            if mode != 0o700:
                bad_mode.append(f"{s}:{oct(mode)}")
        except OSError:
            bad_mode.append(f"{s}:unreadable")
    if bad_mode:
        rep.add("slots.home_mode", FAIL, f"not 0700: {bad_mode[:5]}")
    else:
        rep.add("slots.home_mode", PASS, "all slot homes 0700")


def check_quarantined_slots(rep: Report, args: argparse.Namespace, registry) -> None:
    """Quarantine is fail-closed by design: a slot whose release sweep
    failed is never handed out again until a human clears the blocker and
    re-runs release — each one shrinks the pool's capacity. This check is
    the GATE-level view: a stuck release is a DRAINING/CLEANING row on a
    pool slot (a successful release flips to FREE within seconds; a
    release interrupted by an app crash keeps its row across restarts,
    so the shrink persists until the retry). WARN, not FAIL: the system
    works with fewer slots and the deploy is not at fault — but it must
    be visible in the gate report, not only in the panel. (A release in
    flight during the doctor's read looks identical for a few seconds; a
    spurious WARN then clears on the next run.)"""
    from app.registry import CLEANING, DRAINING

    stuck = []
    for name in args.slots:
        row = registry.session_for_slot(name)
        if row is not None and row.state in (DRAINING, CLEANING):
            stuck.append(f"{name} (row {row.id[:8]}, state {row.state})")
    if stuck:
        rep.add(
            "slots.quarantined",
            WARN,
            f"stuck release(s) — quarantined slot(s), pool shrunk: {stuck} — "
            "clear the blocker and re-run release for the session",
        )
    else:
        rep.add("slots.quarantined", PASS, "no quarantined slots")


def check_off_pool_rows(rep: Report, args: argparse.Namespace, registry) -> None:
    """The pool's keyset is the --slots flag; the registry's rows are what
    survived. Shrink or rename --slots and an old ACTIVE row can point at
    a slot name the pool no longer holds: every release path resolves the
    row's slot through the pool (lifecycle._release), so the row is
    UNRELEASEABLE — idle GC skips it, and the operator's POST /release /
    panel release 409s. This check is the registry-side view of
    check_quarantined_slots (which walks pool -> rows; this one walks
    rows -> pool). WARN, not FAIL: the app runs fine without the row
    (nothing respawns it, the process is gone) — but it is stuck until an
    operator restores the slot name or edits the registry, and it must be
    visible in the gate report, not only in the release 409."""
    pool_names = set(args.slots)
    stuck = [
        f"{row.slot} (row {row.id[:8]}, state {row.state})"
        for row in registry.list_sessions()
        if row.is_running_or_awaiting_release() and row.slot not in pool_names
    ]
    if stuck:
        rep.add(
            "slots.off_pool_rows",
            WARN,
            f"row(s) on slot(s) outside --slots: {stuck} — unreleaseable "
            "via API/panel (release is refused); restore the slot name(s) "
            "in --slots or hand-edit the registry",
        )
    else:
        rep.add("slots.off_pool_rows", PASS, "no rows on slots outside --slots")


def check_versions(rep: Report, args: argparse.Namespace, registry) -> None:
    # installed pi version == the env selection
    env_pi = optional_env("SERVITOR_PI_VERSION") or ""
    cli = Path(args.pi_cli or "")
    pkg = None
    p = cli
    while p and not (p / "package.json").exists():
        p = p.parent if p != p.parent else None
    if p:
        try:
            pkg = json.loads((p / "package.json").read_text()).get("version")
        except (OSError, ValueError):
            pkg = None
    if pkg:
        if env_pi and pkg != env_pi:
            rep.add("versions.pi", FAIL, f"installed pi {pkg} != .env selection {env_pi}")
        else:
            rep.add("versions.pi", PASS, f"installed pi {pkg}")
    else:
        rep.add("versions.pi", FAIL, "could not read the installed pi package.json")
    # installed extension == registry stamp == (exact) env selection
    env_ext = optional_env("SERVITOR_PI_WEB_ACCESS_VERSION") or ""
    ext_dir = Path(args.pi_ext or "")
    ext_ver = None
    if ext_dir.is_dir():
        try:
            ext_ver = json.loads((ext_dir / "package.json").read_text()).get("version")
        except (OSError, ValueError):
            ext_ver = None
    stamp = registry.get_version("pi_web_access") if registry else None
    if ext_ver is None:
        rep.add("versions.extension", FAIL, "no installed pi-web-access (the sync owns /opt/pi-ext)")
    elif stamp != ext_ver:
        rep.add("versions.extension", FAIL, f"registry stamp {stamp!r} != installed {ext_ver}")
    else:
        detail = f"installed pi-web-access {ext_ver} (stamp matches)"
        if env_ext and env_ext.count(".") > 0 and env_ext != ext_ver:
            rep.add("versions.extension", FAIL, detail + f" != .env selection {env_ext}")
        elif env_ext:
            rep.add("versions.extension", PASS, detail + f" == .env {env_ext}")
        else:
            rep.add("versions.extension", PASS, detail)
    # installed write-prose extension == registry stamp == (exact) env selection
    env_wp = optional_env("SERVITOR_PI_WRITE_PROSE_VERSION") or ""
    wp_dir = Path(args.pi_write_prose or "")
    wp_ver = None
    if wp_dir.is_dir():
        try:
            wp_ver = json.loads((wp_dir / "package.json").read_text()).get("version")
        except (OSError, ValueError):
            wp_ver = None
    wp_stamp = registry.get_version("pi_write_prose") if registry else None
    if wp_ver is None:
        rep.add("versions.write_prose", FAIL, "no installed pi-write-prose (the sync owns /opt/pi-ext)")
    elif wp_stamp != wp_ver:
        rep.add("versions.write_prose", FAIL, f"registry stamp {wp_stamp!r} != installed {wp_ver}")
    else:
        detail = f"installed pi-write-prose {wp_ver} (stamp matches)"
        if env_wp and env_wp.count(".") > 0 and env_wp != wp_ver:
            rep.add("versions.write_prose", FAIL, detail + f" != .env selection {env_wp}")
        elif env_wp:
            rep.add("versions.write_prose", PASS, detail + f" == .env {env_wp}")
        else:
            rep.add("versions.write_prose", PASS, detail)


def check_firewall_rules(rep: Report) -> None:
    port = optional_env("SERVITOR_PORT") or ""
    edge = optional_env("SERVITOR_EDGE_SUBNET") or ""
    code, out = _sh(["nft", "list", "ruleset"])
    if code != 0:
        rep.add("firewall.ruleset", FAIL, f"nft list ruleset failed: {out[:200]}")
        return
    if "table inet servitor" not in out:
        rep.add("firewall.ruleset", FAIL, "the servitor nftables table is not loaded")
        return
    rep.add("firewall.ruleset", PASS, "servitor table loaded (live probes run host-side)")
    if port and edge:
        if f"tcp dport {port}" in out and edge in out and "policy drop" in out:
            rep.add("firewall.port", PASS, f"port {port} admitted from {edge} only, policy drop")
        else:
            rep.add("firewall.port", FAIL, f"ruleset lacks port {port}/{edge}/policy-drop")


def _proc_cmdlines() -> list[tuple[int, list[str]]]:
    """(pid, argv) of every running process (a /proc scan, like the sweep's
    kills). A separate function so a test can stand in for /proc."""
    out: list[tuple[int, list[str]]] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a for a in raw.decode("utf-8", "replace").split("\0") if a]
        if args:
            out.append((int(entry), args))
    return out


def _session_process_pid(session_id: str, session_file: str | None) -> int | None:
    """The pid of this session's pi process, or None (not running).

    The launch line carries the session (app/rpc/launch.py): ``--session-id``
    on the first spawn, ``--session <file>`` on every respawn. A browser row
    whose process is NOT running is not "the browser died": it is the settled
    state the idle kill leaves — the browser went down with the process, and
    the next pickup raises both. That is quiet, not a failure.
    """
    want_file = session_file or ""
    for pid, args in _proc_cmdlines():
        if os.path.basename(args[0]) != "node":
            continue
        for i, a in enumerate(args):
            if a == "--session-id" and i + 1 < len(args) and args[i + 1] == session_id:
                return pid
            if want_file and a == want_file and i > 0 and args[i - 1] == "--session":
                return pid
    return None


def _process_age(pid: int) -> float | None:
    """How long the process has been up, in seconds (None: unreadable).

    The browser raise is a background task off the process's own spawn, so
    the start grace measures the PROCESS's age — never last_activity, which
    every prompt bumps: a raise that failed on a busy session is a failure
    the doctor must say, no matter how fresh the session's activity is.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read().decode("utf-8", "replace")
        # comm (field 2) may carry spaces or parens: count from after it —
        # starttime is field 22, index 19 of the fields after the state
        starttime = int(raw.rsplit(")", 1)[1].split()[19])
        with open("/proc/stat") as f:
            btime = next(float(l.split()[1]) for l in f if l.startswith("btime "))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return time.time() - (btime + starttime / os.sysconf("SC_CLK_TCK"))


#: A process that (re)started within this window may still be bringing its
#: browser up: the raise is a background task, and a first profile start takes
#: up to ~20 s. Past it, a dead CDP port is a raise failure the session has
#: already noticed.
BROWSER_START_GRACE_SEC = 120.0


def check_browser_pool(rep: Report, args: argparse.Namespace, registry) -> None:
    """The browser pool, certified only as far as it is used. A guest never
    asked for a browser is not broken for lacking chromium — but the moment a
    live row owns one, the whole chain must be there: binaries, the seed's
    ownership, the slot's durable profile, its endpoints answering, the
    firewall pinning those endpoints to its uid. Red exactly when a session
    would notice: a settled, idle session (process reaped, browser down with
    it) is not red — the next pickup raises both.
    """
    from app.iso.browser import (CLONE_EXCLUDE, GOLDEN_USER, LOOPBACK,
                                 BrowserPorts, plan, slot_index)
    from app.iso.spawn import slot_identity
    import pwd

    state = state_paths(args.state)
    rows = [r for r in (registry.list_sessions(include_released=False) if registry else [])
            if getattr(r, "browser", False)]
    wanted = [r for r in rows if r.state in (ALLOCATED, LIVE)]
    pkg = Path("/opt/playwright-cli/node_modules/@playwright/cli/package.json")
    in_use = bool(rows) or pkg.is_file()

    missing = [b for b in ("chromium", "Xvfb", "x11vnc") if shutil.which(b) is None]
    if missing:
        rep.add("browser.binaries", FAIL if in_use else SKIP,
                f"not installed: {', '.join(missing)}"
                + ("" if in_use else " — browser pool unused (an image predating it)"))
    else:
        rep.add("browser.binaries", PASS, "chromium, Xvfb, x11vnc")

    env_cli = optional_env("SERVITOR_PLAYWRIGHT_CLI_VERSION") or ""
    stamp = registry.get_version("playwright_cli") if registry else None
    ver = None
    if pkg.is_file():
        try:
            ver = json.loads(pkg.read_text()).get("version")
        except (OSError, ValueError):
            ver = None
    if ver is None:
        rep.add("browser.cli", FAIL if rows else SKIP,
                "no installed @playwright/cli (make sync installs it)"
                + ("" if rows else " — browser pool unused"))
    # the stamp is a registry fact: with no registry (a dev run) it cannot be
    # checked, and "cannot check" is not a mismatch
    elif registry is not None and stamp != ver:
        rep.add("browser.cli", FAIL, f"registry stamp {stamp!r} != installed {ver}")
    elif env_cli and env_cli != ver:
        rep.add("browser.cli", FAIL, f"installed {ver} != .env selection {env_cli}")
    else:
        rep.add("browser.cli", PASS, f"installed @playwright/cli {ver} (on PATH)"
                + (f" == .env {env_cli}" if env_cli else "")
                + ("" if registry is not None else " — stamp unchecked (no registry)"))

    golden = Path(state.browser_golden)
    if not golden.is_dir():
        rep.add("browser.golden", SKIP,
                f"{golden} absent: an optional seed only — every slot keeps its "
                "own durable profile, so a slot logged in through the viewer "
                "stays warm whether or not a seed exists")
    else:
        st = golden.stat()
        mode, owner = st.st_mode & 0o777, st.st_uid
        try:
            owner_name = pwd.getpwuid(owner).pw_name
        except KeyError:
            owner_name = str(owner)
        try:
            want_uid: int | None = pwd.getpwnam(GOLDEN_USER).pw_uid
        except KeyError:
            want_uid = None
        if want_uid is None and (mode != 0o700 or owner != 0):
            # a host with no unprivileged owner for the seed: the ownership rule
            # is unenforceable here (the image that creates the user is the fix).
            # A guest always has the user, so a guest never lands here.
            rep.add("browser.golden", WARN,
                    f"{golden} is {oct(mode)} owned by {owner_name} and this host has "
                    f"no {GOLDEN_USER!r} user — a dev box only: no agent may read "
                    "the template (chown it once the user exists)")
        elif mode != 0o700:
            rep.add("browser.golden", FAIL,
                    f"{golden} mode {oct(mode)}, must be 0700 — it holds live logins")
        elif want_uid is not None and owner != want_uid:
            rep.add("browser.golden", FAIL,
                    f"{golden} is owned by {owner_name}, must be {GOLDEN_USER!r} "
                    "(no agent uid may read the template)")
        else:
            rep.add("browser.golden", PASS, f"{golden} {oct(mode)} {owner_name}")

    try:
        ints = deployment_ints()
    except (ConfigError, ValueError) as exc:
        rep.add("browser.ports", FAIL, f"bad port base: {exc}")
        return
    # the same validated pair the app builds (one parser): a base that
    # overflows the 16-bit range is refused here exactly as the app refuses it
    ports = BrowserPorts(
        cdp_base=ints["SERVITOR_BROWSER_CDP_PORT_BASE"],
        vnc_base=ints["SERVITOR_BROWSER_VNC_PORT_BASE"],
    )

    def answering(port: int) -> bool:
        try:
            with socket.create_connection((LOOPBACK, port), timeout=0.5):
                return True
        except OSError:
            return False

    for row in wanted:
        try:
            p = plan(session_id=row.id, slot=slot_identity(row.slot), state=state, ports=ports)
        except Exception as exc:
            rep.add(f"browser.{row.slot}", FAIL, str(exc))
            continue
        cdp_up = answering(p.cdp_port)
        if not cdp_up:
            pid = _session_process_pid(row.id, row.session_file)
            if pid is None:
                # the idle state: the process was reaped and its browser went
                # down with it; the next pickup raises both. Not a fault.
                rep.add(f"browser.{row.slot}", PASS,
                        f"{row.id[:8]} is settled (no process, no browser) — the "
                        "next pickup raises both")
            else:
                age = _process_age(pid)
                if age is not None and age < BROWSER_START_GRACE_SEC:
                    # the process just (re)came up and the raise is running in
                    # the background: a first profile start takes up to ~20 s,
                    # so a dead port this young is not yet a failure. The
                    # measure is the process's age: a prompt bumps
                    # last_activity, not the raise, so activity must never
                    # extend the grace
                    rep.add(f"browser.{row.slot}", PASS,
                            f"{row.id[:8]}'s browser is coming up (its process "
                            f"has been up {age:.0f} s, grace {BROWSER_START_GRACE_SEC:.0f} s)")
                elif age is None and time.time() - row.last_activity < BROWSER_START_GRACE_SEC:
                    # the process's age is unreadable (no /proc stat to trust):
                    # the activity window is the fallback, so an exotic host
                    # does not red a healthy young session forever
                    rep.add(f"browser.{row.slot}", PASS,
                            f"{row.id[:8]}'s browser is coming up (process active "
                            f"< {BROWSER_START_GRACE_SEC:.0f} s ago)")
                else:
                    rep.add(f"browser.{row.slot}", FAIL,
                            f"{row.id[:8]} is running with no browser: nothing "
                            f"answers on {p.cdp_url} (POST "
                            f"/api/v1/sessions/{row.id}/browser starts it)")
            continue
        prof = Path(p.profile)
        if not prof.is_dir():
            rep.add(f"browser.{row.slot}", FAIL, f"chromium is up with no profile dir: {prof}")
        elif answering(p.vnc_port):
            age = f"{(time.time() - prof.stat().st_mtime) / 86400:.0f} d"
            rep.add(f"browser.{row.slot}", PASS,
                    f"display :{p.display}, cdp {p.cdp_port}, viewer {p.vnc_port}, "
                    f"durable profile {prof} ({age} old)")
        else:
            rep.add(f"browser.{row.slot}", FAIL,
                    f"chromium is up but no viewer on {p.vnc_port} — a human cannot "
                    f"take over (see {p.log_path})")

    # an endpoint answering for a slot no session owns is a browser that
    # outlived its session: release's uid kill should make that impossible, so
    # it is a failed kill that must be heard about. "No session owns it" means
    # NO row at all, not "no live row": a row mid-release (DRAINING/CLEANING)
    # drops out of `wanted` the moment mark_cleaning runs, but its browser only
    # dies at step 3 — a doctor in that window must not call an in-flight
    # release a stray
    held = {r.slot for r in rows}
    stray = []
    for name in (args.slots or []):
        if name in held:
            continue
        try:
            i = slot_index(name)
        except Exception:
            continue
        if answering(ports.cdp_base + i) or answering(ports.vnc_base + i):
            stray.append(name)
    if stray:
        rep.add("browser.strays", FAIL,
                f"browser endpoints answering for idle slots {', '.join(stray)} — "
                "a release left a browser running (the uid kill / owner sweep failed)")
    else:
        rep.add("browser.strays", PASS, "no browser answering on an idle slot")

    code, out = _sh(["nft", "list", "ruleset"])
    if code != 0:
        rep.add("browser.firewall", WARN, "nft list ruleset failed — loopback pinning unchecked")
    else:
        missing_rules = []
        for row in wanted:
            try:
                index = slot_index(row.slot)
                uid = slot_identity(row.slot).uid
            except Exception:
                continue  # no index, no port: plan() already reported the slot
            for port in (ports.cdp_base + index, ports.vnc_base + index):
                if f"tcp dport {port} meta skuid != {uid}" not in out:
                    missing_rules.append(f"{row.slot}:{port}")
        if missing_rules:
            rep.add("browser.firewall", FAIL,
                    "loopback not pinned for " + ", ".join(missing_rules)
                    + " — another slot could drive this browser (rerun the firewall unit)")
        elif "meta skuid" not in out:
            rep.add("browser.firewall", WARN if in_use else SKIP,
                    "no loopback uid rules at all — every slot can reach every "
                    "browser's CDP (the firewall script predates them)")
        else:
            rep.add("browser.firewall", PASS,
                    "browser endpoints pinned to their slot uid on loopback")

    # the clone excludes are the profile's size contract: if Chrome moves a
    # cache somewhere new, the seed grows and a slot that has never had one pays
    if in_use and golden.is_dir():
        clone = _dir_size(golden)
        rep.add("browser.clone", PASS if clone < 400 * 1024 * 1024 else WARN,
                f"golden seed {clone // (1024 * 1024)} MB copied into a slot that "
                f"has never had a profile "
                f"(caches excluded: {len(CLONE_EXCLUDE)} names)")


def _dir_size(root: Path) -> int:
    total = 0
    for base, _dirs, names in os.walk(root, followlinks=False):
        for n in names:
            try:
                total += os.lstat(os.path.join(base, n)).st_size
            except OSError:
                continue
    return total


def check_ui(rep: Report) -> None:
    """The chat UI is served by the app itself (static, same port): GET /
    on the app's bind address must answer 200. If ui/dist is missing
    from the deployed tree, / is a bare FastAPI 404 while the API stays
    healthy — only this check sees it. With SERVITOR_EDGE_KEY set the app
    key-gates every route; this doctor runs with the guest env file
    sourced, so the probe presents the same value the app verifies
    (keyless = gate off, bare GET is right). A 403 means the guest env's
    key drifted from what the app holds — deploy/sync.sh re-injects it."""
    bind = optional_env("SERVITOR_BIND") or ""
    port = optional_env("SERVITOR_PORT") or ""
    if not bind or not port:
        rep.add("ui.index", FAIL,
                "SERVITOR_BIND/SERVITOR_PORT unset — cannot probe the UI")
        return
    import urllib.request

    url = f"http://{bind}:{port}/"
    req = urllib.request.Request(url)
    edge_key = optional_env("SERVITOR_EDGE_KEY")
    if edge_key:
        req.add_header("X-Servitor-Edge-Key", edge_key)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status, ctype = r.status, r.headers.get("Content-Type", "")
    except Exception as e:  # transport failure — report, don't crash the doctor
        rep.add("ui.index", FAIL, f"GET {url} failed ({type(e).__name__}: {e})")
        return
    if status == 200 and "text/html" in ctype:
        rep.add("ui.index", PASS, "GET / -> 200 text/html (SPA served by the app)")
    else:
        rep.add(
            "ui.index",
            FAIL,
            f"GET / -> {status} {ctype or '(no content-type)'} — want 200 text/html "
            "(ui/dist missing from the deployed tree?)",
        )


def check_disk(rep: Report, root: str) -> None:
    # every state area, so an operator sees WHERE the volume went; du counts
    # a hardlinked blob once per tree it appears in, so blobs plus
    # near-zero links elsewhere is the expected shape
    sizes = {}
    for sub in STATE_AREAS:
        code, out = _sh(["du", "-sk", f"{root}/{sub}"])
        if code == 0 and out.strip():
            sizes[sub] = int(out.strip().split()[0]) * 1024
    detail = ", ".join(f"{k}={v // (1024 * 1024)}MB" for k, v in sizes.items()) or "empty"
    code, out = _sh(["df", "-B1", "--output=avail", root])
    avail = int(out.strip().splitlines()[1]) if code == 0 and len(out.strip().splitlines()) > 1 else 0
    if avail < 1 * 1024 * 1024 * 1024:
        rep.add("disk.headroom", FAIL, f"only {avail // (1024 * 1024)}MB free on the state volume")
    else:
        rep.add("disk.headroom", PASS, f"{avail // (1024 * 1024)}MB free; {detail}")


def check_delivery(rep: Report, root: str) -> None:
    """The blob store, the kept shelf, and the durability of each.

    Three facts only the filesystem can answer:

    - a blob's NAME is its content address: a blob sitting in the wrong bucket
      or named for something other than its own sha256 can never be found
      again (an upload that "vanished" while its bytes sit unreclaimable);
    - a blob nothing links to is reclaimable, and a pile of them that keeps
      growing past the GC's grace window means the reclaim tick is not running;
    - ``keep/`` is the one area with no expiry and no session attached, so it
      must live on the state volume itself — a keep on the overlay or on a
      tmpfs is a keep that disappears on the next boot.
    """
    state = state_paths(root)
    misfiled: list[str] = []
    blob_bytes = files = orphan_bytes = 0
    stale_orphans = 0
    now = time.time()
    from app.lifecycle import BLOB_GRACE_SEC  # the same grace the reclaim uses

    try:
        prefixes = sorted(os.listdir(state.blobs))
    except OSError:
        prefixes = []
    for prefix in prefixes:
        # the in-flight/crash temp shape of ``adopt_hashed`` (``.adopt-*``
        # under the blobs root, not in a bucket): a live keep is copying a
        # multi-GB artifact right now, or the last process died mid-copy —
        # the boot sweep takes it. It is not a blob, so it is not a misfile.
        if prefix.startswith(".adopt-"):
            continue
        if not _HEX2.fullmatch(prefix):
            misfiled.append(f"blobs/{prefix} (bucket is not 2 hex chars)")
            continue
        pdir = os.path.join(state.blobs, prefix)
        if not os.path.isdir(pdir):
            misfiled.append(f"blobs/{prefix} (not a directory)")
            continue
        for name in os.listdir(pdir):
            files += 1
            if not _HEX64.fullmatch(name) or not name.startswith(prefix):
                misfiled.append(f"blobs/{prefix}/{name}")
                continue
            try:
                st = os.lstat(os.path.join(pdir, name))
            except OSError:
                continue
            blob_bytes += st.st_size
            if st.st_nlink <= 1:
                orphan_bytes += st.st_size
                # young and unlinked is normal (just adopted, or just released:
                # the grace window keeps a race from deleting bytes a keep is
                # about to link). Old and unlinked means the reclaim tick has
                # not run. The clock is the GC's own (max of mtime and ctime):
                # link churn bumps ctime without touching mtime, and the GC
                # holds such a blob.
                if now - max(st.st_mtime, st.st_ctime) > BLOB_GRACE_SEC * 4:
                    stale_orphans += 1
    detail = f"{files} blob(s), {blob_bytes // (1024 * 1024)}MB; "
    if orphan_bytes:
        detail += f"{orphan_bytes // (1024 * 1024)}MB unlinked"
        if stale_orphans:
            detail += (
                f", {stale_orphans} past the grace window — the reclaim tick is not "
                "running (is the service up?)"
            )
        else:
            detail += " inside the grace window, reclaimable at the next GC tick"
    else:
        detail += "every blob linked by a session or a keep"
    if misfiled:
        rep.add(
            "delivery.blobs", FAIL,
            "blob store entries that are not their own address (unfindable, "
            f"unreclaimable): {', '.join(misfiled[:5])}"
            + (f" (+{len(misfiled) - 5} more)" if len(misfiled) > 5 else ""),
        )
    elif stale_orphans:
        # WARN rather than PASS: the pile says the reclaim tick is not
        # running. Not FAIL — the service may legitimately be down while
        # doctor runs.
        rep.add("delivery.blobs", WARN, detail)
    else:
        rep.add("delivery.blobs", PASS, detail)

    # the kept shelf: durable, and on the same device as the state root
    try:
        keep_dev = os.stat(state.keep).st_dev
        root_dev = os.stat(root).st_dev
    except FileNotFoundError:
        rep.add(
            "delivery.keep", WARN,
            f"{state.keep} does not exist yet — the service creates it at boot; on a "
            "volume that has run, this means the state areas are not where they should be",
        )
        return
    except OSError as e:
        rep.add("delivery.keep", FAIL, f"{state.keep} unreadable: {e}")
        return
    if not os.path.isdir(state.keep):
        rep.add(
            "delivery.keep", FAIL,
            f"{state.keep} is not a directory — the shelf cannot hold anything "
            "(restore the area; kept files are the one thing with no other copy here)",
        )
        return
    if keep_dev != root_dev:
        rep.add(
            "delivery.keep", FAIL,
            f"{state.keep} is on a different device than {root} — a kept file is the "
            "one thing that must outlive everything, and this one lives on whatever "
            "is mounted there instead (fix the mount, do not move the files by hand)",
        )
        return
    kept = kbytes = 0
    for dirpath, _dirs, names in os.walk(state.keep):
        for name in names:
            try:
                kept += 1
                kbytes += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    rep.add(
        "delivery.keep", PASS,
        f"{kept} kept file(s), {kbytes // (1024 * 1024)}MB on the state volume"
        " (no expiry; deleted only by an explicit delete)",
    )


def check_session_mounts(rep: Report, root: str, registry) -> None:
    """Every LIVE session's workdir must have its session binds up.

    The outbox is the agent's handoff directory, a bind of
    ``<state>/outbox/<sid>`` into the workdir overlay. If the overlay is
    mounted and the bind is not, the agent writes into the overlay upper:
    the app never sees the artifacts, and they die with the scratch
    instead of waiting for a keep. The lib bind is the same failure in
    the other direction: mounted workdir, missing ``lib/`` — but ONLY
    for a session whose grant carries the library; a session granted
    without it has no lib bind by design, and that is not a failure.
    Both are a broken mount plan — so they FAIL when a session is mounted
    without what its plan owes, and say nothing when the session is
    simply not mounted.
    """
    outbox_missing: list[str] = []
    lib_missing: list[str] = []
    for row in registry.list_sessions():
        if row.state != LIVE or not row.slot:
            continue
        m = SessionMountPaths.for_session(row.id, f"{root.rstrip('/')}/scratch")
        if not os.path.isdir(m.workdir) or not os.path.ismount(m.workdir):
            continue  # not mounted at all: nothing to say
        if not os.path.ismount(f"{m.workdir}/outbox"):
            outbox_missing.append(row.id)
        if row.capabilities.lib and not os.path.ismount(f"{m.workdir}/lib"):
            lib_missing.append(row.id)
    for name, gone, why in (
        ("outbox", outbox_missing,
         "artifacts would land in the overlay and be lost at release"),
        ("lib", lib_missing,
         "the shared library its grant carries is missing from the workdir"),
    ):
        if gone:
            rep.add(
                f"mounts.{name}", FAIL,
                f"live session(s) mounted WITHOUT the {name} bind — {why}: "
                + ", ".join(gone[:5])
                + (f" (+{len(gone) - 5} more)" if len(gone) > 5 else ""),
            )
        else:
            rep.add(
                f"mounts.{name}", PASS, f"every mounted session has its {name} bind"
            )


def check_usage_meters(rep: Report, root: str) -> None:
    """What the app's own byte meters say (the numbers the UI shows).

    A second walk after ``disk.headroom``'s ``du`` is worth it: ``du`` counts
    a hardlinked blob once per tree it appears in, and these meters count it
    once in the store — the difference IS the dedup.
    """
    from app.delivery.usage import UsageMeter

    snap = UsageMeter(root).report()
    if snap.get("error"):
        rep.add("delivery.meters", FAIL, f"state volume unreadable: {snap['error']}")
        return
    areas = snap["areas"]
    total = sum(a["bytes"] for a in areas.values())
    files = sum(a["files"] for a in areas.values())
    busiest = ", ".join(
        f"{name}={areas[name]['bytes'] // (1024 * 1024)}MB/{areas[name]['files']}f"
        for name in sorted(areas, key=lambda n: -areas[n]["bytes"])
        if areas[name]["files"]
    ) or "empty"
    rep.add(
        "delivery.meters", PASS,
        f"{files} file(s), {total // (1024 * 1024)}MB counted once, "
        f"{snap['shared_bytes'] // (1024 * 1024)}MB saved by hardlink; {busiest}",
    )


def check_learnings(rep: Report, root: str, registry) -> None:
    """The queue counts are reported, not judged; the check is readability —
    a ledger no session can read through its ``./lib`` bind is invisible to
    every agent.
    """
    from app.learn import LIB_DIR, parse_ledger

    counts = registry.learning_counts()
    rep.add(
        "learnings.queue",
        PASS,
        f"{counts['pending']} waiting, {counts['accepted']} accepted, "
        f"{counts['rejected']} refused",
    )
    lib_root = state_paths(root).lib
    lower = f"{lib_root}/{LIB_DIR}"
    try:
        names = sorted(os.listdir(lower))
    except OSError:
        rep.add("learnings.readable", PASS, "no installed learnings yet")
        return
    unreadable: list[str] = []
    # every directory from the library root down to the ledgers must carry
    # the OTHER-execute bit: a session reaches them through its ./lib bind
    # as "other", and one closed door hides the whole row behind it. The
    # owner/group bits are nobody's business here — root writes these.
    d = lib_root
    shown = os.path.basename(lib_root) or lib_root
    chain = [(d, shown)]
    for part in LIB_DIR.split("/"):
        d = os.path.join(d, part)
        shown = f"{shown}/{part}"
        chain.append((d, shown))
    for d, shown in chain:
        try:
            st = os.stat(d)
        except OSError:
            unreadable.append(f"{shown}/ (gone between listing and stat)")
            continue
        if not stat.S_ISDIR(st.st_mode) or not st.st_mode & 0o001:
            unreadable.append(f"{shown}/ (not traversable by sessions)")
    ledgers = facts = 0
    largest = 0
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        ledgers += 1
        p = os.path.join(lower, name)
        try:
            st = os.lstat(p)
        except OSError:
            unreadable.append(f"{name} (gone between listing and stat)")
            continue
        if not stat.S_ISREG(st.st_mode):
            unreadable.append(f"{name} (not a regular file)")
            continue
        if not st.st_mode & 0o004:
            unreadable.append(f"{name} (not readable by sessions)")
            continue
        facts += len(parse_ledger(_read_text(p)))
        largest = max(largest, st.st_size)
    if unreadable:
        rep.add(
            "learnings.readable", FAIL, f"sessions cannot read: {'; '.join(unreadable[:4])}"
        )
    else:
        rep.add(
            "learnings.readable",
            PASS,
            f"{ledgers} host ledger(s), {facts} installed fact(s), largest "
            f"{largest // 1024}KB",
        )


def _read_text(path: str) -> str:
    """A file the doctor only counts."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def check_keys_absent(rep: Report, args: argparse.Namespace, root: str) -> None:
    needles: list[str] = []
    for var in (args.api_key_env, args.exa_key_env):
        v = os.environ.get(var, "")
        if v:
            needles.append(v)
    if not needles:
        rep.add("keys.absent", WARN, "no key values in env — sweep skipped")
        return
    # sweep roots: the synced tree, session files, the app log dir.
    # Key values must be nowhere.
    roots = [f"{root}/config", f"{root}/lib", f"{root}/sessions"]
    log_dir = "/var/log/servitor"
    if os.path.isdir(log_dir):
        roots.append(log_dir)
    found: list[str] = []
    for r in roots:
        if not os.path.isdir(r):
            continue
        for needle in needles:
            # one needle PER grep: multiple would make grep take the second
            # as a FILE argument, and the error line echoes the key value
            # into the report
            code, out = _sh(["grep", "-rIl", "-e", needle, "--", r])
            if code != 0:  # 1 = no match, 2 = error: never a hit
                continue
            for line in out.strip().splitlines():
                if line and needle not in line:
                    found.append(line)
    if found:
        rep.add("keys.absent", FAIL, f"key material found in: {found[:5]}")
    else:
        rep.add("keys.absent", PASS, "key values absent from config/lib/sessions/logs")
    # auth.json / models-store.json: only per-session scratch uppers
    # the ( ) grouping is load-bearing: unparenthesized, find parses the
    # -print as part of the models-store branch only, and a stored
    # auth.json outside the scratch uppers passes silently
    code, out = _sh(["find", root, "(", "-name", "auth.json", "-o", "-name", "models-store.json", ")", "-print"])
    bad = []
    for line in out.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        if f"{root}/scratch/" not in line:
            bad.append(line)
    if bad:
        rep.add("keys.no_stores", FAIL, f"auth/model stores outside scratch uppers: {bad[:5]}")
    else:
        rep.add("keys.no_stores", PASS, "auth.json/models-store.json only in per-session scratch")
    # web-search.json: nowhere
    code, out = _sh(["find", root, "/opt", "/etc", "/home", "-name", "web-search.json", "-print"])
    hits = [l for l in out.strip().splitlines() if l.strip()]
    if hits:
        rep.add("keys.no_web_search", FAIL, f"web-search.json exists: {hits[:5]}")
    else:
        rep.add("keys.no_web_search", PASS, "no web-search.json anywhere")


# ---------------------------------------------------------------------- #
# the no-prompt spawn check (stateful: spawns + cleans one probe)        #
# ---------------------------------------------------------------------- #

#: the probe's per-run session-id prefix; its scratch/inbox/sessions
#: trees are reaped by this prefix (the probe keeps no registry row)
PROBE_SID_PREFIX = "doctor-probe-"

#: before a probe child/tree is an orphan of a DEAD doctor. A live probe
#: finishes far inside this (spawn ~2 s + a 300 s settle cap; the tick
#: doctor's whole subprocess budget is 600 s) — a concurrent live probe
#: can never be reaped.
PROBE_ORPHAN_GRACE_SEC = 600.0


def _uptime_sec() -> float:
    with open("/proc/uptime", "r", encoding="ascii") as f:
        return float(f.read().split()[0])


def _proc_age_sec(pid: int) -> float | None:
    """A process's age in seconds (None if unreadable — treat as young)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            raw = f.read().decode("ascii", "replace")
        # field 22 (starttime, clock ticks since boot); the comm field
        # (field 2) is parenthesized and may contain spaces/parens
        starttime = int(raw.rsplit(")", 1)[1].split()[19])
        hz = os.sysconf("SC_CLK_TCK")
        return (_uptime_sec() * hz - starttime) / hz
    except (OSError, ValueError, IndexError, OverflowError):
        return None


def _proc_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _live_pids() -> list[int]:
    return [int(e) for e in os.listdir("/proc") if e.isdigit()]


async def _kill_pid(pid: int, *, term_grace: float = 2.0) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + term_grace
    while time.monotonic() < deadline and os.path.exists(f"/proc/{pid}"):
        await asyncio.sleep(0.05)
    if os.path.exists(f"/proc/{pid}"):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


async def reap_stale_probes(state: StatePaths, probe_uid: int) -> list[tuple[str, str]]:
    """Reap the debris of a previous doctor that died mid-probe.

    PATH-SCOPED (the probe keeps no registry row): (1) kill probe-uid
    children older than the grace (a live concurrent probe's child is
    always younger than the grace); (2) unmount + delete stale per-probe
    trees — older than the grace AND holding no live process (a concurrent
    probe's tree is never touched). Returns (kind, detail) report items
    (kind: "tree" | "kill").
    """
    from app.iso.sweep import _pids_of_uid

    items: list[tuple[str, str]] = []
    killed = [
        pid
        for pid in _pids_of_uid(probe_uid)
        if (age := _proc_age_sec(pid)) is not None and age > PROBE_ORPHAN_GRACE_SEC
    ]
    for pid in killed:
        await _kill_pid(pid)
    if killed:
        items.append(("kill", f"wedged probe orphan(s) killed (older than grace): {killed}"))
    scratch_root = Path(state.scratch)
    now = time.time()  # wall clock: st_mtime is an epoch timestamp
    for d in sorted(scratch_root.glob(f"{PROBE_SID_PREFIX}*")):
        if not d.is_dir():
            continue
        try:
            age = now - d.stat().st_mtime
        except OSError:
            continue
        if age < PROBE_ORPHAN_GRACE_SEC:
            continue
        # never touch a tree a live process sits in (a concurrent probe;
        # cwd == the tree or anything under it)
        dstr = f"{d}"
        if any(
            (cwd := _proc_cwd(p)) is not None
            and (cwd == dstr or cwd.startswith(dstr + os.sep))
            for p in _live_pids()
        ):
            continue
        sp = SessionMountPaths.for_session(d.name, str(scratch_root))
        mounted = M.mounted_targets()
        for target in (sp.workdir, sp.agent_dir):
            if target in mounted:
                subprocess.run(["umount", "-l", target], capture_output=True, timeout=10)
        for area in (
            str(d),
            state.inbox_for(d.name),
            state.outbox_for(d.name),
            state.sessions_for(d.name),
        ):
            if os.path.lexists(area):
                shutil.rmtree(area, ignore_errors=True)
        items.append(("tree", f"stale probe tree {d.name} removed (previous doctor died mid-probe)"))
    return items


async def _probe_cleanup(
    driver: "PiSession | None",
    sp: SessionMountPaths,
    ops: list[M.MountOp],
    state: StatePaths,
) -> list[str]:
    """PID/path-scoped probe teardown: ladder the probe's OWN child,
    unmount its own overlays (lazy fallback), delete its own trees. No
    uid sweep, no registry — every path is this run's (unique per run),
    so concurrent probes can never tear each other down."""
    errors: list[str] = []
    if driver is not None:
        try:
            await driver.shutdown()
        except Exception as e:
            errors.append(f"probe child shutdown: {e}")
        try:
            await driver.close()
        except Exception:
            pass
    if ops:
        unmounted: list[str] = []
        try:
            unmounted = await M.aunmount_all(ops)
        except M.MountError as e:
            errors.append(f"probe unmount: {e}")
        for op in reversed(ops):
            if op.target not in unmounted:
                try:
                    subprocess.run(["umount", "-l", op.target], capture_output=True, timeout=10)
                    unmounted.append(op.target)
                except Exception:
                    pass
        still = [op.target for op in ops if op.target in M.mounted_targets()]
        if still:
            errors.append(f"probe mounts still up: {still}")
    for area in (
        sp.scratch,
        state.inbox_for(sp.session_id),
        state.outbox_for(sp.session_id),
        state.sessions_for(sp.session_id),
    ):
        if os.path.lexists(area):
            try:
                shutil.rmtree(area)
            except OSError as e:
                errors.append(f"probe rmtree {area}: {e}")
    return errors


async def check_no_prompt_spawn(rep: Report, args: argparse.Namespace) -> None:
    """The no-prompt spawn probe — STANDALONE by design: it builds the
    launch line, mounts the session and spawns setuid directly, with no
    Lifecycle and no registry row. Consequences:

    - teardown is PID/path-scoped (ladder the probe's own child, unmount
      its own overlays, rmtree its own trees) — no uid sweep, so
      concurrent doctors cannot sweep each other's files: no lock;
    - the probe uid must still be OUTSIDE the app's pool (an app session
      on the same uid would hit the probe through the app's uid-gated
      kills and owner sweep);
    - a previous doctor that died mid-probe leaves only paths (no row):
      reap_stale_probes reaps them, age- and cwd-gated, no state machine.
    """
    from app.iso.configswap import require_active_dir
    from app.iso.spawn import slot_identity
    from app.rpc.launch import build_launch
    from app.rpc.session import PiSession

    import pwd as _pwd

    # the probe slot is outside the app's pool by contract: a probe on an
    # app slot would race the service's uid-gated kills, and its owner
    # sweep would delete the probe's files
    if args.probe_slot in args.slots:
        rep.add(
            "spawn.probe_slot",
            FAIL,
            f"probe slot {args.probe_slot} is in the app slot list — the probe "
            "must use a slot the app never allocates",
        )
        return
    try:
        _pw = _pwd.getpwnam(args.probe_slot)
    except KeyError:
        rep.add(
            "spawn.probe_slot",
            FAIL,
            f"probe slot user {args.probe_slot!r} missing from passwd "
            "(the image build must create it — uid 9000)",
        )
        return

    state = state_paths(args.state)
    # stale probe debris from a previous doctor that died mid-probe: ONLY
    # the doctor can clean it (the app's pool does not include the probe
    # slot); path-scoped, no registry row to find
    try:
        for kind, detail in await reap_stale_probes(state, _pw.pw_uid):
            rep.add("spawn.stale_probe", PASS if kind == "tree" else WARN, detail)
    except Exception as e:
        rep.add("spawn.stale_probe", WARN, f"stale probe reap failed: {e}")

    ident = slot_identity(args.probe_slot)
    api_key = os.environ.get(args.api_key_env, "")
    exa_key = os.environ.get(args.exa_key_env) or None
    baseline = tuple(
        args.baseline_ext or [Path(p).name for p in (args.pi_ext, args.pi_write_prose) if p]
    )

    # unique per run: the tree is reaped by prefix, and concurrent probes
    # never share a path (or a HOME — the per-probe home below)
    probe_sid = f"{PROBE_SID_PREFIX}{uuid.uuid4().hex[:12]}"
    sp = SessionMountPaths.for_session(probe_sid, state.scratch)
    ops: list[M.MountOp] = []
    driver: PiSession | None = None
    t0 = time.monotonic()
    try:
        # the spawn uses the ACTIVE config pointer (require_active_dir);
        # check_config_version already certifies it exists + parses
        lower = require_active_dir(state.config)
        await asyncio.to_thread(M.ensure_session_dirs, sp, state)
        # per-probe HOME inside the probe's own scratch tree: teardown is
        # then purely path-scoped and concurrent probes cannot interleave
        # in a shared home. The passwd home stays on disk (0700 — check_slots).
        home = f"{sp.scratch}/home"
        os.makedirs(home, exist_ok=True)
        os.chown(home, ident.uid, ident.gid)
        # the probe runs the widest shipped preset (it has no browser pool)
        try:
            cat = caps.load(lower)
        except caps.CapabilityError as e:
            rep.add("spawn.plan", FAIL, str(e))
            return
        probe_preset = caps.widest_preset(cat)
        if probe_preset is None:
            rep.add("spawn.plan", FAIL,
                    f"{caps.CATALOGUE_NAME} ships no preset the probe can run")
            return
        probe_plan = caps.materialize(
            caps.Grant.of(cat, preset=probe_preset),
            lower=lower,
            extension_paths={
                "web-access": args.pi_ext or None,
                "write-prose": args.pi_write_prose or None,
            },
        )
        ops = await asyncio.to_thread(
            M.mount_session, sp, lower, state, ident.uid, ident.gid, args.toolkit,
            False, probe_plan.lib,
        )
        launch = build_launch(
            node_bin=args.pi_node,
            cli_js=args.pi_cli,
            session_dir=state.sessions_for(probe_sid),
            session_id=probe_sid,
            plan=probe_plan,
            home=home,
            user=args.probe_slot,
            agent_dir=sp.agent_dir,
            omnissiah_api_key=api_key,
            exa_api_key=exa_key,
            web_cache_root=sp.web_cache,
            gen_base_url=args.gen_base_url or None,
        )
        driver = PiSession(launch, ident, cwd=sp.workdir)
        await driver.start()
        await driver.get_state()  # the protocol is up (and bounds the timing)
        spawn_sec = time.monotonic() - t0
        # launch line: executed argv == the golden constant; key off argv
        argv = list(driver.launched_argv)
        if argv != list(driver.launch.argv):
            rep.add("spawn.launch_line", FAIL, "executed argv drifted from the constant")
        else:
            rep.add(
                "spawn.launch_line",
                PASS,
                f"argv == constant ({len(argv)} parts; --no-approve, no --api-key, "
                f"key absent from argv)",
            )
        if api_key and any(api_key in a for a in argv):
            rep.add("spawn.key_off_argv", FAIL, "the key appears on argv")
        elif api_key:
            rep.add("spawn.key_off_argv", PASS, "key rode env only")
        # no model call, ever: get_available_models is a control command
        try:
            models = await driver.get_available_models()
        except Exception as e:
            rep.add("spawn.models", FAIL, f"get_available_models failed: {e}")
            return
        blob = json.dumps(models)
        # every provider + baseUrl of the active models.json must be
        # listed: with several providers, this is the only proof the full
        # catalog reached the guest
        mj = json.loads(Path(args.config_src, "models.json").read_text())
        providers = mj.get("providers", {})
        missing = [
            f"{pname} ({prov.get('baseUrl', '')})"
            for pname, prov in providers.items()
            if pname not in blob or str(prov.get("baseUrl", "")) not in blob
        ]
        if not missing:
            rep.add(
                "spawn.models",
                PASS,
                f"all {len(providers)} provider(s) + baseUrls listed",
            )
        else:
            rep.add("spawn.models", FAIL, f"not listed: {missing}; {blob[:300]}")
        # a fresh session must boot the pinned default — certified against a
        # real spawn. No context-window pin: the live prompt below proves the
        # router serves it.
        try:
            model = await driver.assert_model_usable()
        except Exception as e:
            rep.add("spawn.model_usable", FAIL, f"no usable model: {e}")
        else:
            got = f"{model.get('provider')}/{model.get('id')}"
            want = "%s/%s" % PINNED_DEFAULT
            if got != want:
                rep.add(
                    "spawn.model_usable", FAIL,
                    f"a fresh session boots {got}, not {want} — the config "
                    "pins the wrong model (or nothing)",
                )
            else:
                rep.add(
                    "spawn.model_usable",
                    PASS,
                    f"fresh session boots {want}, ctx={model.get('contextWindow', '?')} "
                    "(usability + the pinned default; no context pin)",
                )
        # spawn timing (informational: ~1.5 s expected; slow = WARN)
        if spawn_sec <= 5.0:
            rep.add("spawn.timing", PASS, f"no-prompt spawn in {spawn_sec:.2f}s (no model call)")
        else:
            rep.add("spawn.timing", WARN, f"no-prompt spawn slow: {spawn_sec:.2f}s")
        # RO bind: the agent-dir models.json is a read-only bind
        cand = Path(sp.agent_dir) / "models.json"
        agent_models = cand if cand.exists() else None
        if agent_models is None:
            rep.add("spawn.ro_bind", WARN, "could not locate the bound models.json — check skipped")
        else:
            try:
                with open(agent_models, "ab"):
                    pass
                rep.add("spawn.ro_bind", FAIL, "WRITE to the RO-bound models.json succeeded")
            except OSError as e:
                if e.errno == 30:  # EROFS
                    rep.add("spawn.ro_bind", PASS, "write to RO bind -> EROFS")
                else:
                    rep.add("spawn.ro_bind", FAIL, f"write to RO bind -> {e}")
            try:
                os.unlink(agent_models)
                rep.add("spawn.ro_bind.unlink", FAIL, "UNLINK on the RO bind succeeded")
            except OSError as e:
                if e.errno in (16, 30):  # EBUSY / EROFS
                    rep.add("spawn.ro_bind.unlink", PASS, "unlink on RO bind -> EBUSY")
                else:
                    rep.add("spawn.ro_bind.unlink", FAIL, f"unlink on RO bind -> {e}")
        # extension baseline (drift = warning). pi's own built-ins ride the
        # -e set too, but they are the build, not drift — the registry
        # recorder's rule applies here as well
        loaded = probe_plan.extension_names
        extra = tuple(sorted(
            n for n in set(loaded) - set(baseline)
            if not n.startswith("builtin:")
        ))
        if extra:
            rep.add("spawn.extensions", WARN, f"loaded beyond image baseline: {extra} (drift)")
        else:
            rep.add("spawn.extensions", PASS, f"loaded set == baseline ({list(loaded) or 'none'})")
        # ---- live run (THE integration gate) -----------------------------
        # Everything above makes NO network call: classic deploy failures
        # (hairpin NAT on the router's public name, a dead key, a broken
        # router path, a dead PUBLIC egress path) only surface when a REAL
        # model call leaves the VM. ONE prompt does both jobs: it makes the
        # agent search the web, so the same run certifies public egress +
        # the installed pi-web-access (the router is reached edge-internally
        # — a dead public path looks green to the no-prompt gate).
        # Key-gated: without EXA_API_KEY the run degrades to the echo-only
        # prompt and spawn.live_search is not reported.
        exa_key = os.environ.get(args.exa_key_env, "")
        if api_key:
            prompt_text = (
                "Use the web search tool to search for 'pi coding agent'. "
                "Reply with the first result's title, and make your final "
                "line exactly: SERVITOR-LIVE-OK"
                if exa_key else "Reply with exactly: SERVITOR-LIVE-OK")
            t1 = time.monotonic()
            try:
                # prompt_and_wait_settled installs the settle waiter BEFORE
                # the prompt (a fast run can settle between the prompt's
                # reply and a post-hoc waiter). 300 s: two model turns +
                # one Exa round trip.
                disposition, aborted = await driver.prompt_and_wait_settled(
                    prompt_text, timeout=300)
                if disposition == "handled":
                    # pi consumed the prompt WITHOUT starting a run —
                    # a precise failure, not a 300 s settle timeout that
                    # would blame key/router/egress.
                    rep.add(
                        "spawn.live_prompt", FAIL,
                        f"prompt disposition {disposition!r} — consumed "
                        "without a run; no model call to certify")
                    if exa_key:
                        rep.add(
                            "spawn.live_search", FAIL,
                            "no run started — no search evidence (same "
                            "cause as spawn.live_prompt)")
                elif aborted:
                    rep.add(
                        "spawn.live_prompt", FAIL,
                        "run aborted before settling — key? router? (VM journal: "
                        "sudo virsh console servitor)")
                    if exa_key:
                        rep.add(
                            "spawn.live_search", FAIL,
                            "run aborted before settling — no search evidence "
                            "(same cause as spawn.live_prompt)")
                else:
                    msgs = await driver.get_messages()
                    answers = [
                        _msg_text(m)
                        for m in msgs
                        if m.get("role") == "assistant" and _msg_text(m)
                    ]
                    echoed = any("SERVITOR-LIVE-OK" in a for a in answers)
                    rep.add(
                        "spawn.live_prompt",
                        PASS if echoed else FAIL,
                        f"live run settled in {time.monotonic() - t1:.1f}s "
                        "(VM -> edge -> router -> model end to end)"
                        if echoed else
                        "no SERVITOR-LIVE-OK echo "
                        f"(last answer: {(answers[-1][:120] if answers else 'none')}) — "
                        "hairpin NAT / router path / key")
                    if exa_key:
                        # Match the SEARCH tool by name, not just any
                        # successful toolResult: a file/bash success would
                        # otherwise certify egress. `web_search` is the
                        # extension's contract tool name — a rename shows up
                        # here as FAIL.
                        ok = [
                            m for m in msgs
                            if m.get("role") == "toolResult"
                            and m.get("toolName") == "web_search"
                            and not m.get("isError") and _msg_text(m).strip()
                        ]
                        rep.add(
                            "spawn.live_search",
                            PASS if ok else FAIL,
                            "live search succeeded (public egress + extension, "
                            "same run as spawn.live_prompt)"
                            if ok else
                            "no successful web_search tool result — "
                            "public egress from the guest (host ufw route rule?), "
                            "the extension, or the tool name drifted off the "
                            "contract (web_search) — see the transcript")
            except asyncio.TimeoutError:
                rep.add(
                    "spawn.live_prompt", FAIL,
                    "live run did not settle within 300 s — the model call "
                    "is hanging (key? router?; VM journal: "
                    "sudo virsh console servitor)")
                if exa_key:
                    rep.add(
                        "spawn.live_search", FAIL,
                        "live run did not settle within 300 s — no search "
                        "evidence (same cause as spawn.live_prompt)")
            except Exception as e:
                rep.add(
                    "spawn.live_prompt", FAIL,
                    f"live run failed: {type(e).__name__}: {e}")
                if exa_key:
                    rep.add(
                        "spawn.live_search", FAIL,
                        f"live run failed: {type(e).__name__}: {e}")
    except Exception as e:
        rep.add("spawn.no_prompt", FAIL, f"no-prompt spawn failed: {type(e).__name__}: {e}")
    finally:
        errors = await _probe_cleanup(driver, sp, ops, state)
        if errors:
            rep.add("spawn.cleanup", WARN, "; ".join(errors))


def check_update_waiting(rep: Report, args: argparse.Namespace) -> None:
    from app.update_pending import load

    flag = load(args.update_pending_path) if args.update_pending_path else None
    if flag is None:
        return
    detail = f"staged target pending: restart={flag.restart} doctor={flag.doctor} " \
        f"reason={flag.reason}"
    if flag.doctor_backoff_sec > 0:
        # an armed cert-retry backoff can hold the flag past this run:
        # surface the delay + the next attempt in the verdict
        retry_in = max(0, int(flag.doctor_attempt_ts
                              + flag.doctor_backoff_sec - time.time()))
        detail += (f" cert retry backoff: delay {int(flag.doctor_backoff_sec)}s, "
                   f"next attempt in {retry_in}s")
    rep.add("update.waiting", WARN, detail + " (certifies the RUNNING state; full green after the deferred restart)")


# ---------------------------------------------------------------------- #


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="servitorctl doctor")
    p.add_argument("--state", required=True)
    p.add_argument("--config-src", default=None,
                   help="the active config dir (default: the active pointer)")
    p.add_argument("--registry", default=None)
    _dep = deployment_env()
    p.add_argument("--pi-node", default=_dep["SERVITOR_PI_NODE_BIN"] or "/usr/sbin/node")
    p.add_argument("--pi-cli", default=_dep["SERVITOR_PI_CLI_JS"])
    p.add_argument("--pi-ext", default=_dep["SERVITOR_PI_EXT_DIR"])
    p.add_argument("--pi-write-prose", default=_dep["SERVITOR_PI_WRITE_PROSE_DIR"])
    p.add_argument("--toolkit", default=_dep["SERVITOR_TOOLKIT_DIR"] or "/opt/toolkit")
    p.add_argument("--gen-base-url", default=_dep["SERVITOR_GEN_BASE_URL"],
                   help="the panel machine gen surface (default: SERVITOR_GEN_BASE_URL; "
                        "empty = media gen disabled)")
    p.add_argument("--slots", default=",".join(f"slot{i}" for i in range(1, 17)))
    p.add_argument("--probe-slot", default=None,
                   help="slot for the no-prompt spawn probe (default: the image's "
                        "dedicated slot0 — outside --slots, which the app's pool owns)")
    p.add_argument("--api-key-env", default="OMNISSIAH_API_KEY")
    p.add_argument("--exa-key-env", default="EXA_API_KEY")
    p.add_argument("--baseline-ext", action="append", default=[])
    p.add_argument("--update-pending-path", default=None,
                   help="default: <state>/update-pending.json")
    p.add_argument("--skip-spawn", action="store_true",
                   help="skip the no-prompt spawn check (degraded modes)")
    args = p.parse_args(argv)
    args.slots = [s.strip() for s in args.slots.split(",") if s.strip()]
    from app.iso.layout import PROBE_SLOT

    if not args.probe_slot:
        args.probe_slot = PROBE_SLOT
    # default update-pending path: derived from state (env-only paths)
    if not args.update_pending_path:
        args.update_pending_path = str(Path(args.state) / "update-pending.json")
    # default config-src: the active pointer under <state>/config
    if not args.config_src:
        from app.iso.configswap import active_dir

        args.config_src = active_dir(f"{args.state.rstrip('/')}/config")
    return args


async def main(argv: list[str]) -> int:
    args = parse_args(argv)
    rep = Report()
    print(f"DOCTOR servitor — {socket.gethostname()} {time.strftime('%Y-%m-%d %H:%M:%S')}")
    check_env(rep, args)
    check_gen_surface(rep, args)
    check_state_fs(rep, args.state)
    check_state_mount(rep, args.state)
    check_machine_id(rep)
    check_ancestors(rep, args.state, args.toolkit)
    check_toolkit_gen(rep, args.toolkit)
    check_config_version(rep, f"{args.state.rstrip('/')}/config")
    check_slots(rep, args.slots + [args.probe_slot])
    from app.registry import Registry

    registry = Registry(args.registry or f"{args.state}/registry.db")
    check_versions(rep, args, registry)
    check_quarantined_slots(rep, args, registry)
    check_off_pool_rows(rep, args, registry)
    check_firewall_rules(rep)
    check_browser_pool(rep, args, registry)
    check_ui(rep)
    check_disk(rep, args.state)
    check_delivery(rep, args.state)
    check_session_mounts(rep, args.state, registry)
    check_usage_meters(rep, args.state)
    check_learnings(rep, args.state, registry)
    check_keys_absent(rep, args, args.state)
    check_update_waiting(rep, args)
    if args.skip_spawn:
        rep.add("spawn.no_prompt", SKIP, "--skip-spawn")
    else:
        await check_no_prompt_spawn(rep, args)
    print(f"RESULT: {'FAIL' if rep.fails else 'GREEN'} ({rep.fails} fail, {rep.warns} warn)")
    return 1 if rep.fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
