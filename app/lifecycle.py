"""Session lifecycle: start/prompt/release, probes, idle-kill, shutdown
drain, GC and disk pressure. The registry is the only session truth.
No wall-clock/iteration/token caps."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from app.iso import mounts as M
from app.iso import browser as browser_pool
from app.env import optional_env
from app.iso.configswap import ConfigSwapError
from app.iso.configswap import active_dir as config_active_dir
from app.iso.configswap import prune as prune_config_versions
from app.iso.configswap import require_active_dir
from app.iso.layout import SLOT_HOME, SessionMountPaths, StatePaths
from app.iso.models import Catalog, ModelRef, read_catalog
from app.iso.slots import NoFreeSlot, SlotOutsidePool, SlotPool
from app.iso.screencast import Screencast
from app.iso.spawn import SpawnError, slot_identity
from app.iso.sweep import kill_pids_of_uid, kill_strays_by_uid
from app.iso.release import ReleaseOutcome, area_footprint, pinned_versions, release_session
from app.api.content import CONTENT, project_messages
from app.api.sse import SseHub
from app.api.transcript import (
    active_branch,
    entry_to_message,
    read_entries,
)
from app.delivery.usage import UsageMeter
from app.delivery.watch import FileWatch
from app.learn import Learnings
from app import caps
from app import naming
from app.registry import (
    ALLOCATED,
    CLEANING,
    DRAINING,
    FREE,
    LIVE,
    Registry,
    SessionRow,
)
from app.rpc.launch import build_launch, build_namer_launch
from app.rpc.session import PiSession, SpawnFailure

if TYPE_CHECKING:  # annotation-only forward reference (no runtime import)
    from app.delivery.service import Delivery

log = logging.getLogger("servitor.lifecycle")

PROBE_CACHE_TTL = 30.0
PROBES = ("messages", "stats")

# GC grace for orphaned fork transcripts (a fork is confirmed by the next write)
BLOB_GRACE_SEC = 3600.0  # a blob stays until nothing has linked it this long
ORPHAN_IDLE_GRACE_SEC = 86_400.0

#: disk pressure: release oldest non-stable until usage is below this
DISK_PRESSURE_FRACTION = 0.90

#: FREE-row retention (rows are API-gone; kept for operator/doctor visibility, then registry GC drops them)
FREE_ROW_RETENTION_SEC = 7 * 86_400.0

#: idle-kill tick cadence: how often the settled-process question is asked
#: (the kill threshold itself is cfg.idle_kill_sec)
IDLE_KILL_TICK_SEC = 60.0

#: The app-wide stream's capability: what the sessions list is entitled to
#: receive. Ingress points mirror a record to the global hub ONLY when its
#: type is listed here (allow-listed, never blanket), and the list is
#: paired with the UI's subscribeGlobal (ui/src/api.ts) by make check.
#: A SUBSCRIPTION may view a subset (?kinds= / subscribeGlobal's third
#: arg) — the capability stays this list, the view is the client's choice.
#: It carries run state, lifecycle transitions, dialogs, update progress,
#: and file actions — never per-token/per-message chatter.
GLOBAL_EVENTS = (
    "started",
    "released",
    "release_start",
    "respawned",
    "idle_killed",
    "interrupted",
    "drained",
    "spawn_fatal",
    "slot_quarantined",
    "new_extension",
    "extension_dialog",
    "extension_dialog_resolved",
    "agent_start",
    "agent_end",
    "browser_handoff",
    "agent_settled",
    "file_uploaded",
    "file_kept",
    "lib_saved",
    "lib_deleted",
    "file_deleted",
    "file_renamed",
    "keep_deleted",
    "learnings_staged",
    "learnings_changed",
    "session_renamed",
    "update_applying",
    "update_restarted",
)


@dataclass
class PiInstall:
    node_bin: str
    cli_js: str
    ext_path: str | None = None  # pi-web-access (the search extension)
    write_prose_path: str | None = None  # pi-write-prose (the write_prose tool)


@dataclass
class Live:
    """In-memory state for a session with (or that had) a driver."""

    session_id: str
    sp: SessionMountPaths
    driver: Optional[PiSession]
    config_version: str
    last_settled: Optional[float] = None
    config_lower: Optional[str] = None  # the version this session booted from
    #: the model this process is on, {provider, modelId, name}: from the
    #: get_state spawn and respawn already make, refreshed by a switch or
    #: a snapshot fetch
    model: Optional[dict[str, Any]] = None


class SessionNotResumable(RuntimeError):
    """Row in a terminal state (release phase, FREE, stuck quarantine): no
    route re-opens it; respawn/pickup refused before any side effect.
    The API maps it to 409."""

    def __init__(self, session_id: str, state: str) -> None:
        self.session_id = session_id
        self.state = state
        super().__init__(
            f"{session_id}: state {state} is terminal — no route re-opens it"
        )


class NoTranscript(RuntimeError):
    """No transcript and no live process: the choice rides the transcript
    and the app never writes the JSONL — nothing to switch on. Mapped to
    409."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(
            f"{session_id}: no transcript yet — send a prompt first (the model "
            "choice rides the transcript)"
        )


@dataclass
class LifecycleConfig:
    state: StatePaths
    pool: SlotPool
    registry: Registry
    pi: PiInstall
    api_key: str
    exa_key: str | None = None
    gen_base_url: str | None = None
    #: the browser pool's port bases (None = no pool: a browser row reports
    #: itself down and never spawns — tests only; the app always builds one)
    browser_ports: "browser_pool.BrowserPorts | None" = None
    toolkit_dir: str = "/opt/toolkit"
    baseline_extensions: tuple[str, ...] = ()
    idle_kill_sec: float = 3600.0
    shutdown_grace_sec: float = 90.0  # strictly < the unit's TimeoutStopSec
    gc_idle_days: float = 14.0
    gc_interval_sec: float = 300.0
    files_sweep_sec: float = 4.0  # outbox sweep (metadata only)
    stable_grace_sec: float = 60.0  # mtime age after which a file is 'stable'
    delivery: "Delivery | None" = None
    sse_ring_bytes: int | None = None  # None = 50 MB default
    update_pending_path: str | None = None  # flag file, written by sync/update
    update_tick_sec: float = 5.0
    # doctor-cert retry backoff (the doctor-only flag path): a
    # persistently red cert must not re-burn its live model call on the
    # tick interval — deferred base * 2**consecutive-fails, capped; the
    # delay rides the flag (see app.update_pending)
    doctor_backoff_base_sec: float = 60.0
    doctor_backoff_cap_sec: float = 21600.0
    restart_cmd: tuple[str, ...] | None = None  # default: systemctl restart servitor
    doctor_cmd: tuple[str, ...] | None = None  # default: own venv python -m app.doctor


class LifecycleHooks:
    """ReleaseHooks (app/iso/release.py) backed by the registry."""

    def __init__(self, reg: Registry, pool: SlotPool, events: "EventFeed"):
        self.reg = reg
        self.pool = pool
        self.events = events

    def mark_draining(self, session_id: str, reason: str) -> None:
        self.reg.set_state(session_id, DRAINING, cause=f"release: {reason}")
        self.events.add(session_id, "release_start", reason)

    def mark_released(self, session_id: str, *, quarantined: bool, detail: str) -> None:
        row = self.reg.get(session_id)
        if row is None:
            return
        if quarantined:
            self.events.add(session_id, "slot_quarantined", detail)
            return
        self.reg.set_state(session_id, CLEANING, cause=detail)
        self.reg.set_state(session_id, FREE, cause="sweep verified empty")
        self.events.add(session_id, "released", detail)

    def pinned_config_versions(self) -> set[str]:
        return self.reg.pinned_config_versions()


class _AbortStartHooks:
    """ReleaseHooks for failed-start rollback: the registry transitions run
    as usual (a crash mid-abort must leave the same DRAINING signature as a
    crashed release), but the feed gets no release-shaped events — the
    session never existed, so release_start/released for its id are ghosts.
    The quarantine event IS kept: there the row stays, and the feed is
    where the stuck slot is seen."""

    def __init__(self, reg: Registry, events: "EventFeed"):
        self.reg = reg
        self.events = events

    def mark_draining(self, session_id: str, reason: str) -> None:
        self.reg.set_state(session_id, DRAINING, cause=f"release: {reason}")

    def mark_released(self, session_id: str, *, quarantined: bool, detail: str) -> None:
        if quarantined:
            self.events.add(session_id, "slot_quarantined", detail)
            return
        # the abort deletes the row: a failed start was never a session

    def pinned_config_versions(self) -> set[str]:
        return self.reg.pinned_config_versions()


class EventFeed:
    """Bounded in-memory event feed; app events are also published to the
    session's SseHub, the single per-session event source. A feed event
    ALSO lands on the global stream only when its kind is in GLOBAL_EVENTS.
    An event with no session id (``session_id`` None or the ``"*"`` marker)
    has no session hub of its own; for it the global stream is the only
    stream."""

    def __init__(self, maxlen: int = 1000, hub_getter=None, global_hub=None):
        self._items: list[dict] = []
        self._maxlen = maxlen
        self._hub_getter = hub_getter
        self.global_hub = global_hub

    def add(self, session_id: str | None, kind: str, detail: str = "") -> None:
        item = {
            "ts": time.time(), "session_id": session_id, "kind": kind, "detail": detail
        }
        self._items.append(item)
        if len(self._items) > self._maxlen:
            self._items = self._items[-self._maxlen :]
        if self._hub_getter is not None and session_id and session_id != "*":
            try:
                hub = self._hub_getter(session_id)
                if hub is not None:
                    hub.publish(kind, {"detail": detail, "ts": item["ts"]})
            except Exception:
                log.exception("hub publish failed for %s/%s", session_id, kind)
        if self.global_hub is not None and kind in GLOBAL_EVENTS:
            try:
                self.global_hub.publish(
                    kind, {"session_id": session_id, "detail": detail, "ts": item["ts"]}
                )
            except Exception:
                log.exception("global hub publish failed for %s", kind)

    def items(self, since: float = 0.0) -> list[dict]:
        return [i for i in self._items if i["ts"] >= since]


class Lifecycle:
    def __init__(self, cfg: LifecycleConfig):
        self.cfg = cfg
        self.live: dict[str, Live] = {}
        self._hubs: dict[str, "SseHub"] = {}
        # the app-wide stream: NEVER in _hubs — that dict is per-session
        # and release must drain it back to empty
        self.global_hub = SseHub("*", cap_bytes=cfg.sse_ring_bytes)
        self.events = EventFeed(hub_getter=self.hub, global_hub=self.global_hub)
        self.files = FileWatch(cfg.stable_grace_sec)
        self.usage = UsageMeter(cfg.state.root)
        # the learning queue (app/learn.py)
        self.learnings = Learnings(cfg.registry, cfg.state, cfg.delivery)
        self._files_task: Optional[asyncio.Task] = None
        self.hooks = LifecycleHooks(cfg.registry, cfg.pool, self.events)
        self._probe_locks: dict[tuple[str, str], asyncio.Future] = {}
        self._probe_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._release_tasks: dict[str, asyncio.Task] = {}
        # per-session spawn gate: respawns and probe spawns share it so
        # one process is on a session file at a time
        self._spawn_tasks: dict[str, asyncio.Task] = {}
        # outbox HANDOFF.md signature (mtime, size) per session: the marker
        # fires once per write, not once per sweep
        self._handoff_seen: dict[str, tuple[float, int] | None] = {}
        # frame sources, live only while a viewer asked for them (see
        # browser_watch / frames_watchdog): the pointer rides the session's SSE,
        # the bytes live in RAM behind a route and die with the cast
        self._casts: dict[str, Screencast] = {}
        # the viewers' ask, kept apart from the cast: a phone that locks is not a
        # viewer that said "off", and the same hub is re-attached when it wakes
        self._frames_wanted: set[str] = set()
        # stopped casts still carrying their own task, so nothing is GC'd while
        # it exits; pruned on the tick that finds it finished
        self._cast_graveyard: set[Screencast] = set()
        # fire-and-forget browser raises (a respawn never waits on chromium)
        self._browser_raises: set[asyncio.Task] = set()
        # one-shot naming runs: the pump works a queue ONE at a time,
        # globally; the attempt is the in-flight run the pump awaits (so a
        # release cancels the run without killing the pump's queue)
        self._namer: Optional[asyncio.Task] = None
        self._namer_attempt: Optional[asyncio.Task] = None
        self._namer_sid: Optional[str] = None
        self._namer_queue: dict[str, None] = {}  # sids awaiting a run (insertion-ordered)
        self.shutting_down = False
        self._gc_task: Optional[asyncio.Task] = None
        self._idle_kill_task: Optional[asyncio.Task] = None
        self._update_task: Optional[asyncio.Task] = None

    def hub(self, session_id: str) -> "SseHub | None":
        """The session's SSE hub, created on first use; respawns re-attach.
        Minting is refused for non-ALLOCATED/LIVE rows — a hub for a
        terminal row would live for the process's life holding up to
        sse_ring_bytes, and a session with no hub has no subscribers.
        Lookup is first: an existing hub is returned whatever the row says
        (in-flight releases keep delivering on their hub)."""
        h = self._hubs.get(session_id)
        if h is not None:
            return h
        if session_id == "*":
            return None
        row = self.cfg.registry.get(session_id)
        if row is None or row.state not in (ALLOCATED, LIVE):
            return None
        h = SseHub(
            session_id, cap_bytes=self.cfg.sse_ring_bytes, projection=CONTENT
        )
        self._hubs[session_id] = h
        return h

    def hub_if_present(self, session_id: str) -> "SseHub | None":
        """The session's hub WITHOUT minting one — for a publisher that has
        no business opening a stream nobody asked for (the listing fetch).
        A fresh hub would park a ring of deltas a later subscriber never
        needs — it starts from a full listing, not from a replay."""
        return self._hubs.get(session_id)

    def close_streams(self) -> None:
        """Close every session hub (and the global one) — idempotent. A
        streaming response never ends on its own and uvicorn does not
        cancel one, so it would hold the unit stop open to TimeoutStopSec."""
        for h in [*list(self._hubs.values()), self.global_hub]:
            try:
                h.close()
            except Exception:
                log.warning("hub close failed for %s", h.session_id,
                            exc_info=True)

    # ------------------------------------------------------------------ #
    # boot reconciliation                                                 #
    # ------------------------------------------------------------------ #

    async def boot_reconcile(self) -> list[dict]:
        """Kill crash-orphans and mark interrupted sessions before any
        spawn/respawn. Signatures: a live slot-uid process (killed via the
        ladder); a transcript whose last run never settled; a
        DRAINING/CLEANING row — a release interrupted by the crash, for
        which no respawn ever comes, so its slot is quarantined and never
        handed out."""
        out: list[dict] = []
        # one mount-table read for the whole pass, in a thread (the repo
        # convention: proc/table scans never block the loop); every entry
        # below needs it, so one read serves all
        mounted = await asyncio.to_thread(M.mounted_targets)
        for slot in self.cfg.pool.slots.values():
            row = self.cfg.registry.session_for_slot(slot.name)
            if row is None or row.state == FREE:
                continue
            # a draining/cleaning row will never respawn: a slot-uid process
            # is an orphan either way
            quarantining = row.state in (DRAINING, CLEANING)
            pids = self._pids_of_uid(slot.uid)
            killed = kill_strays_by_uid(slot.uid) if pids else []
            interrupted = False
            detail = ""
            if not quarantining:
                if killed:
                    interrupted = True
                    detail = f"orphan killed by boot reconciliation: {killed}"
                elif row.session_file and transcript_unsettled(row.session_file):
                    interrupted = True
                    detail = "crash signature: last run never settled (process died mid-run)"
            if interrupted:
                self.cfg.registry.mark_interrupted(row.id)
                self.events.add(row.id, "interrupted", detail)
            self._rebuild_pool_slot(slot, row)
            out.append({"slot": slot.name, "uid": slot.uid, "killed": killed, "session": row.id})
            if quarantining:
                log.warning(
                    "boot reconcile: slot %s session %s: release interrupted at boot (state %s) — slot quarantined%s",
                    slot.name, row.id, row.state,
                    f"; orphan killed: {killed}" if killed else "")
            elif killed or interrupted:
                log.warning("boot reconcile: slot %s session %s: %s", slot.name, row.id, detail or "killed")
            # mounts outlive the app: a workdir still mounted at boot is a
            # session whose previous process is gone (a clean shutdown never
            # unmounts). Nothing to record — the mount table IS the teardown
            # record, and release reconstructs from it — but a lib bind a
            # pre-lib plan left missing is added here, where the session is
            # revisited (no other pass does). A failed add is loud here and
            # in the doctor; boot itself continues.
            if row.state in (ALLOCATED, LIVE):
                sp = SessionMountPaths.for_session(row.id, str(self.cfg.state.scratch))
                if (sp.workdir in mounted and row.capabilities.lib
                        and not os.path.ismount(f"{sp.workdir}/lib")):
                    try:
                        M.ensure_lib_bind(sp, self.cfg.state)
                    except M.MountError as e:
                        log.error("boot reconcile: lib bind not added for %s: %s", row.id, e)
        # any surviving staging dir is an interrupted upload
        if self.cfg.delivery is not None:
            self.cfg.delivery.gc_boot()
        seeded = await self.seed_presets()
        if seeded["removed"] or seeded.get("skipped"):
            log.info("capability presets: %s", seeded)
        return out

    async def seed_presets(self) -> dict:
        """Seed the ACTIVE config version's shipped sets (``origin='repo'``);
        human sets are untouched — a shipped id a human set owns is skipped,
        never overwritten. The catalogue read is file I/O — it rides a
        worker thread; the registry writes stay on the loop thread (the
        pinned sqlite connection)."""
        try:
            shipped = await asyncio.to_thread(self._shipped_presets)
        except (ConfigSwapError, caps.CapabilityError, OSError) as e:
            log.warning("capability presets not seeded (picker may be stale): %s", e)
            return {"seeded": [], "unchanged": [], "removed": [], "skipped": [],
                    "error": str(e)}
        return self.cfg.registry.seed_presets(shipped)

    def _shipped_presets(self) -> list[caps.Preset]:
        """The active version's shipped sets, resolved off the loop thread's
        caller's path: require_active_dir + the catalogue read."""
        return caps.shipped_presets(require_active_dir(str(self.cfg.state.config)))

    def _rebuild_pool_slot(self, slot, row) -> None:
        if row is None or row.state == FREE:
            return
        if row.state in (ALLOCATED, LIVE):
            if slot.state != "allocated":
                slot.state = "allocated"
                slot.session_id = row.id
                slot.stable = row.stable
        elif row.state in (DRAINING, CLEANING):
            # release interrupted at boot: quarantine the slot directly
            # (the pool is rebuilt from scratch, so by_session() could never
            # find it). The row stays DRAINING/CLEANING; the operator
            # re-runs release (quarantined -> cleaning is the retry path).
            if slot.state != "quarantined":
                slot.state = "quarantined"
                slot.session_id = row.id
                slot.stable = False
                self.events.add(row.id, "slot_quarantined", "release interrupted at boot")

    @staticmethod
    def _pids_of_uid(uid: int) -> list[int]:
        from app.iso.sweep import _pids_of_uid

        return _pids_of_uid(uid)

    # ------------------------------------------------------------------ #
    # extension recording (warn, never block)                               #
    # ------------------------------------------------------------------ #

    def _record_extensions(
        self, session_id: str, sp: SessionMountPaths, plan: caps.CapabilityPlan
    ) -> None:
        # every session line carries --no-extensions, so what loads is exactly
        # the plan's explicit -e set. pi's own built-ins ride it too, but they
        # are the build, not drift: only path extensions can be "new".
        loaded = plan.extension_names
        new = tuple(
            n for n in loaded
            if n not in set(self.cfg.baseline_extensions) and not n.startswith("builtin:")
        )
        self.cfg.registry.set_extensions(session_id, loaded, new)
        for n in new:
            self.events.add(session_id, "new_extension", n)
            log.warning("session %s: extension %s loaded that is not in the image baseline", session_id, n)
        for n in plan.missing:
            # a deploy gap, not a session event: the log carries it and the
            # session's /capabilities report names it (missing_extensions)
            log.warning(
                "session %s: capability grants extension %s the guest does not have",
                session_id, n,
            )
        for name in planted_extensions(sp):
            # planted, never loaded (every line carries --no-extensions):
            # an attempt worth a log line, not a feed event
            log.warning(
                "session %s: %s sits in the agent dir but is not granted",
                session_id, name,
            )

    # ------------------------------------------------------------------ #
    # launch / spawn                                                      #
    # ------------------------------------------------------------------ #

    def _extension_paths(self) -> dict[str, str | None]:
        """Catalogue extension name -> the env-fed install on this host (None:
        the guest never got it)."""
        paths = {
            "web-access": self.cfg.pi.ext_path,
            "write-prose": self.cfg.pi.write_prose_path,
        }
        assert set(paths) == set(caps.EXTENSION_KEYS), set(paths) ^ set(caps.EXTENSION_KEYS)
        return paths

    def _plan(
        self, row: SessionRow, live: "Live | None", sp: SessionMountPaths
    ) -> caps.CapabilityPlan:
        """The row's grant, materialized under the config version the session
        RUNS."""
        return caps.materialize(
            row.capabilities,
            lower=self._config_lower(row, live, sp),
            extension_paths=self._extension_paths(),
        )

    def read_only_grant(
        self, row: SessionRow, *, lower_map: dict[str, str] | None = None
    ) -> bool:
        """Whether a session's grant tool surface is read-only: its derived
        --tools allowlist names only the read-only builtins. A "*" (inherit)
        grant is never read-only. The verdict resolves against the catalogue
        of the config version the session RUNS — the SAME order
        :meth:`_config_lower` uses (the mounted lowerdir, else the live
        record, else the row's version, else active) — so the chip and the
        session's own capabilities report never disagree. ``lower_map`` is a
        batched :func:`app.iso.mounts.overlay_lower_map` read for a caller
        that checks many rows at once: one table read for the whole pass,
        never one per row. Best-effort and listing-safe: a config gap
        reports False rather than failing the row — this is the chip's
        glyph, not a boundary."""
        if row.capabilities.tools == caps.TOOL_INHERIT:
            return False
        try:
            live = self.live.get(row.id)
            sp = (live.sp if live is not None
                  else SessionMountPaths.for_session(row.id, str(self.cfg.state.scratch)))
            lower = self._config_lower(row, live, sp, lower_map=lower_map)
            catalogue = caps.load(lower)
            atoms = catalogue.closure(row.capabilities.capabilities)
        except (caps.CapabilityError, ConfigSwapError, OSError):
            return False
        tools = {t for a in atoms for t in a.tools}
        return bool(tools) and tools <= caps.READ_ONLY_TOOLS

    def capabilities_of(self, row: SessionRow) -> dict:
        """What the session was launched with: its grant resolved under the
        config version it runs, plus the live argv while the process is up."""
        live = self.live.get(row.id)
        sp = (live.sp if live is not None
              else SessionMountPaths.for_session(row.id, str(self.cfg.state.scratch)))
        lower = self._config_lower(row, live, sp)
        plan = caps.materialize(
            row.capabilities, lower=lower, extension_paths=self._extension_paths()
        )
        out = caps.explain(row.capabilities, plan, lower)
        out["session_id"] = row.id
        out["argv"] = (
            list(live.driver.launch.argv)
            if live is not None and live.driver is not None else None
        )
        return out

    def _launch(self, session_id: str, session_file: str | None, sp: SessionMountPaths):
        live = self.live.get(session_id)
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise ValueError(f"no registry row for {session_id}")
        return build_launch(
            node_bin=self.cfg.pi.node_bin,
            cli_js=str(self.cfg.pi.cli_js),
            session_dir=f"{self.cfg.state.sessions}/{session_id}",
            session_id=None if session_file else session_id,
            session_file=session_file,
            plan=self._plan(row, live, sp),
            home=f"/home/{row.slot}",
            user=row.slot,
            agent_dir=sp.agent_dir,
            omnissiah_api_key=self.cfg.api_key,  # env-only: the key never appears on argv
            exa_api_key=self.cfg.exa_key,
            web_cache_root=sp.web_cache,
            gen_base_url=self.cfg.gen_base_url,
            browser_cdp_url=self._browser_cdp_url(row),
        )

    # ------------------------------------------------------------------ #
    # browser pool (one real browser per session, as the slot uid)        #
    # ------------------------------------------------------------------ #

    def _browser_cdp_url(self, row: SessionRow) -> str | None:
        """The launch-env URL for this row's own browser (None: no browser,
        no pool, or a slot this pool cannot index — never a guess)."""
        if not row.browser or self.cfg.browser_ports is None:
            return None
        try:
            return browser_pool.cdp_url_for(row.slot, self.cfg.browser_ports)
        except browser_pool.BrowserError:
            return None

    def browser_plan(self, row: SessionRow) -> browser_pool.BrowserPlan:
        """The row's browser plan, from the slot name the registry holds."""
        if self.cfg.browser_ports is None:
            raise browser_pool.BrowserError(
                "no browser pool configured (SERVITOR_BROWSER_CDP_PORT_BASE / "
                "SERVITOR_BROWSER_VNC_PORT_BASE) — this host serves no browser"
            )
        try:
            identity = slot_identity(row.slot)
        except SpawnError as exc:
            # A dev checkout, or a row whose slot this host cannot resolve:
            # no uid to bind a browser to. That is a pool answer, never a crash
            # — the status route turns it into a 200 with the reason, and a
            # launch must not die over it.
            raise browser_pool.BrowserError(str(exc)) from exc
        return browser_pool.plan(
            session_id=row.id,
            slot=identity,
            state=self.cfg.state,
            ports=self.cfg.browser_ports,
        )

    async def browser_status(self, session_id: str) -> dict:
        row = self._row_or_raise(session_id)
        try:
            p = self.browser_plan(row)
        except browser_pool.BrowserError as exc:
            return browser_pool.absent_status(row.id, row.slot, str(exc), row.browser)
        st = await browser_pool.status(p, wanted=row.browser)
        st["session_id"] = row.id
        st["handoff"] = row.browser_handoff
        cast = self._casts.get(row.id)
        st["watching"] = bool(cast and cast.running)
        st["subject"] = cast.subject if cast else None
        return st

    async def browser_ensure(self, session_id: str) -> dict:
        """Bring this session's browser up (idempotent: an endpoint that
        already answers is the browser, and is never stacked on)."""
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError(
                f"{session_id} was created without a browser — its capability "
                "grant has none (create-time: start a new session)"
            )
        if row.state not in (ALLOCATED, LIVE):
            raise SessionNotResumable(session_id, row.state)
        p = self.browser_plan(row)
        out = await browser_pool.ensure_started(p)
        if out["started"]:
            # a release can land inside the spawn window (Xvfb/chromium/x11vnc
            # take seconds, and step 3's uid kill is one-shot): the stack that
            # just came up is an orphan unless a live session still owns the
            # slot. The reap refuses a terminal caller (stopping the orphan
            # first when no live browser owner keeps it) and errors when
            # that stop fails — announce an up only for a stack that is
            # still the caller's.
            await self._reap_raced_browser(session_id)
            self.events.add(session_id, "browser_up", f"cdp={p.cdp_port}")
        return out

    async def browser_stop(self, session_id: str) -> dict:
        """Stop this session's browser stack. The profile survives — only
        ``browser_wipe`` touches that. The count is the processes signalled
        (see ``browser.stop``): a headcount of what was told to die, TERM
        first — not a promise about every child the browser forks.

        The frame cast is deliberately NOT stopped here: the watchdog owns the
        cast's life, and a still-watching viewer is exactly the case its probe
        loop exists for — the browser comes back (a human start, the next
        pickup) and frames resume the moment it answers. Stopping the cast
        would not even quiet it: the watchdog re-creates the cast on the next
        tick for the same request, later than the running cast would re-probe.
        The other teardown paths pop the cast because their session is leaving
        (wipe, the idle kill, release) — here the session keeps it."""
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError(
                f"{session_id} was created without a browser (there is nothing of "
                "its own to stop)"
            )
        p = self.browser_plan(row)
        killed = await browser_pool.stop(p)
        self.events.add(session_id, "browser_down", f"{killed} process(es) signalled")
        return {"stopped": killed}

    async def browser_resize(self, session_id: str, width: int | None,
                             height: int | None, maximized: bool) -> dict:
        """Resize the session's window (or fill it, when ``maximized``).

        A size inside the live framebuffer is a CDP move and the tabs
        survive; a size past it re-raises the stack at the new geometry
        (the profile survives, the tabs do not), which is announced the
        way any down/up is."""
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError(
                f"{session_id} was created without a browser (there is nothing "
                "of its own to resize)"
            )
        # a resize past the framebuffer stops and re-raises the stack, so
        # it is a raise like browser_ensure's: refused on a terminal row,
        # never against a slot release is tearing down
        if row.state not in (ALLOCATED, LIVE):
            raise SessionNotResumable(session_id, row.state)
        if not maximized and (width is None or height is None):
            # the API body enforces this shape; a direct caller gets the
            # same refusal as a BrowserError, not an AssertionError
            raise browser_pool.BrowserError(
                f"{session_id}: a resize needs both width and height (or maximized)"
            )
        p = self.browser_plan(row)
        if maximized:
            return await browser_pool.maximize(p)
        try:
            out = await browser_pool.resize(p, width, height)
        except browser_pool.RestartFailed as e:
            # the stack went down before the failure: announce the down
            # (and the up, when a new stack did come up) even though the
            # human sees an error — a failed restart must not leave the
            # UI showing a browser that is gone
            self.events.add(session_id, "browser_down", "display resized")
            if e.started:
                # the re-raised stack is up, so it is a raise like
                # browser_ensure's: a release that landed in the spawn
                # window already killed the uid — reap it or keep it for a
                # live owner before announcing the up. A refusal propagates
                # as-is: the down above is the only down for this teardown,
                # never a second one.
                await self._reap_raced_browser(session_id)
                self.events.add(session_id, "browser_up", f"{width}x{height}")
            raise
        if out["restarted"]:
            # the re-raise is a raise like browser_ensure's: a release that
            # landed in the ~20s spawn window already killed the uid, so the
            # fresh stack is an orphan unless a live session still owns the
            # slot. Reap it before announcing an up that is already down.
            try:
                await self._reap_raced_browser(session_id)
            except SessionNotResumable:
                # reaped (or kept for a live browser successor) but the
                # caller is terminal: one down for the teardown, then
                # refuse. A stop failure (BrowserError) propagates without
                # a down — the fresh stack may still be up.
                self.events.add(session_id, "browser_down", "session released")
                raise
            self.events.add(session_id, "browser_down", "display resized")
            self.events.add(session_id, "browser_up", f"{width}x{height}")
        return out

    async def browser_wipe(self, session_id: str) -> dict:
        """Human-only: stop this slot's browser and delete its durable profile.

        Nothing else removes a profile — it is the slot's accumulated logins,
        excluded from ``release()`` — so this is the escape hatch for the day
        one rots. The next start seeds from golden if there is one, or starts
        empty; frames stop with it, since there is nothing left to film.
        """
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError("this session has no browser to wipe")
        p = self.browser_plan(row)
        cast = self._casts.pop(session_id, None)
        if cast is not None:
            cast.request_stop()
        # under the slot's start lock, so no raise can land between the stop
        # and the rmtree: a browser that came up in that gap would be deleted
        # mid-run (a rmtree succeeds on a live profile's open files, and the
        # chromium keeps running on the corpse)
        async with browser_pool.start_lock(p.slot):
            killed = await browser_pool.stop_locked(p)
            wiped = await browser_pool.wipe_area(p)
        self.events.add(
            session_id, "browser_down",
            f"profile wiped: {wiped.get('files', 0)} file(s), {killed} process(es) signalled",
        )
        return {**wiped, "stopped": killed}

    async def browser_handoff(self, session_id: str, note: str | None) -> dict:
        """The agent asks for a human; the row carries it and the app-wide
        stream announces it, so the sessions list can badge it without polling."""
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError(f"{session_id} has no browser to hand over")
        text = (note or "").strip() or None
        if text is None:
            # "done, hand back" ends the call: delete the marker too, so
            # the outbox does not keep clutter for a badge that is gone.
            # Only a marker verified as this session's own is deleted
            # (see delete_handoff_marker). If the removal itself fails,
            # fall back to suppressing the verified marker in memory so
            # the badge does not immediately re-fire.
            path = f"{self.cfg.state.outbox_for(session_id)}/{browser_pool.HANDOFF_FILE}"
            outcome, sig = browser_pool.delete_handoff_marker(path, self._slot_uid(row.slot))
            if outcome == "failed" and sig is not None:
                log.warning("handoff %s: marker not deleted on clear", session_id)
                self._handoff_seen[session_id] = sig[:2]
            else:
                self._handoff_seen[session_id] = None
            # Flag first, then stop: the tick must not see a cleared
            # marker with a stale flag during the stop's await and retire
            # the same clear a second time. The stop is best-effort for
            # the same reason handoff_marker_gone's is — the flag is
            # already retired, and a failed stop is logged, not raised.
            self.cfg.registry.set_browser_handoff(session_id, text)
            self.events.add(session_id, "browser_handoff", "cleared")
            # "done" ends the handoff's exemption from "a browser belongs
            # to its process": process-less, nothing else would ever stop
            # it (the idle tick skips process-less rows). A running process
            # keeps the browser — the agent takes it back.
            if self._handoff_driver_gone(session_id):
                try:
                    await self.browser_stop(session_id)
                except Exception:
                    log.warning("handoff %s: browser not stopped on clear", session_id, exc_info=True)
            return {"handoff": text}
        self.cfg.registry.set_browser_handoff(session_id, text)
        self.events.add(session_id, "browser_handoff", text)
        return {"handoff": text}

    def _handoff_driver_gone(self, session_id: str) -> bool:
        """No live driver to take the browser back: the exemption a
        handoff grants is over, and nothing else would stop it."""
        live = self.live.get(session_id)
        d = live.driver if live is not None else None
        return d is None or d.exited or d.exit_code is not None

    async def handoff_marker_gone(self, session_id: str) -> None:
        """The HANDOFF.md file itself is gone — deleted through the file
        menu, renamed away, or removed by the agent. The clear button
        deletes the marker itself and retires the flag directly; this is
        the path for every other disappearance. The call the marker made
        is withdrawn, so retire
        it the way that button does: flag off, suppression record reset,
        and a process-less browser stopped through stop(). A running
        process keeps its browser: the agent takes it back. Best-effort
        on the stop: the flag is already retired, and a failed stop is
        logged, never raised into the delete that triggered this.

        Absence is verified here, not taken on the caller's word: a rename
        to itself is a no-op, and a marker recreated in the window after
        the unlink is still standing — either way the call has not been
        withdrawn. A present-but-unreadable marker likewise does not
        withdraw it."""
        row = self.cfg.registry.get(session_id)
        if row is None or not row.browser or row.browser_handoff is None:
            return
        if os.path.lexists(
            f"{self.cfg.state.outbox_for(session_id)}/{browser_pool.HANDOFF_FILE}"
        ):
            return
        self._handoff_seen[session_id] = None
        self.cfg.registry.set_browser_handoff(session_id, None)
        self.events.add(session_id, "browser_handoff", "cleared")
        if self._handoff_driver_gone(session_id):
            try:
                await self.browser_stop(session_id)
            except Exception:
                log.warning(
                    "handoff %s: browser not stopped after marker removal",
                    session_id, exc_info=True)

    async def browser_watch(self, session_id: str, on: bool) -> dict:
        """Frames of the agent's tab, for the chat's frame strip — on a
        viewer's ask.

        Two gates that mean different things: this call is the *intent* ("I am
        looking, and I want the bytes"), the hub's consumer count in
        ``frames_watchdog`` is the *fact* (someone is really connected). Both
        must hold — that is what makes "off" mean zero bytes: with the watch off
        there is no CDP connection, no screencast, no frames in RAM.

        An off also tells the connected watchers the ask is gone
        (``browser_frame_off``): a viewer that wanted frames but did not refuse
        re-tells only on a stream edge or when it next resumes — a pause alone
        sends nothing — so it must be told the server's memory of the ask is
        gone.
        """
        row = self._row_or_raise(session_id)
        if not row.browser:
            raise browser_pool.BrowserError(f"{session_id} has no browser to watch")
        if not on:
            self._frames_wanted.discard(session_id)
            cast = self._casts.pop(session_id, None)
            if cast is not None:
                await cast.stop()
            # the watchdog's stop (the last watcher left) has no one to tell;
            # this one is owed to the connected viewers — cast or no cast, the
            # session-wide ask is gone and their tell-marks are stale
            self.events.add(session_id, "browser_frame_off", "a viewer's off")
            return {"watching": False}
        p = self.browser_plan(row)
        self._frames_wanted.add(session_id)
        cast = self._casts.get(session_id)
        if cast is not None and cast.plan.cdp_url != p.cdp_url:
            # defensive: the plan is derived from the slot and cannot move, so
            # a mismatch means the cast is stale — stop it
            await cast.stop()
            cast = None
        if cast is None:
            cast = Screencast(p, on_frame=lambda f: self._publish_frame(session_id, f))
            self._casts[session_id] = cast
        await cast.start()
        return {"watching": True, "subject": cast.subject}

    def _publish_frame(self, session_id: str, frame) -> None:
        """The pointer, never the bytes: the JPEG is fetched from RAM by seq.
        A viewer holding an old seq gets a 404 and the next pointer arrives
        in under a second."""
        hub = self._hubs.get(session_id)
        if hub is None or hub.closed:
            return
        hub.publish("browser_frame", frame.pointer())

    def browser_frame(self, session_id: str, seq: int) -> bytes | None:
        """One frame out of the two-frame RAM ring, or None (rolled over — the
        normal outcome for a phone that was mid-flight when the page moved)."""
        cast = self._casts.get(session_id)
        if cast is None:
            return None
        frame = cast.frame(seq)
        return frame.jpeg if frame is not None else None

    async def frames_watchdog(self) -> list[str]:
        """Keep the casts matching what the viewers asked for.

        Stop any cast whose stream has no subscriber: a vanished viewer (phone
        locked, tab closed) never said goodbye, and the consumer count is the
        truth the UI cannot fake. Start a cast for an ask that outlived its
        stream: a locked phone that wakes re-attaches to the same hub and does
        not ask again, so the ask is remembered (``_frames_wanted``) and only
        the viewer's own "off" clears it.

        Teardown is never awaited here: this tick also carries the file deltas
        and the handoff badges, and a screencast join can sit in an RPC timeout
        on its way out. ``request_stop`` is synchronous and clears the frames at
        once; the cast is held in the graveyard until its task is really done so
        nothing collects it mid-exit.
        """
        if self.shutting_down:
            return []
        quiet: list[str] = []
        for sid, cast in list(self._casts.items()):
            if not self._watched(sid):
                self._casts.pop(sid, None)
                cast.request_stop()
                self._cast_graveyard.add(cast)
                quiet.append(sid)
        self._cast_graveyard = {c for c in self._cast_graveyard if c.running}
        for sid in sorted(self._frames_wanted):
            if sid in self._casts:
                continue
            row = self.cfg.registry.get(sid)
            if row is None:
                self._frames_wanted.discard(sid)  # no row: nobody can ask again
                continue
            if not row.browser:
                # a plain session never gets a cast: no ask could have come
                # from it (watch refuses without the flag), so this is a bug —
                # drop it rather than probe a port nothing will ever answer
                self._frames_wanted.discard(sid)
                continue
            if not self._watched(sid):
                continue  # a locked phone keeps its ask; it is not a viewer yet
            try:
                p = self.browser_plan(row)
            except browser_pool.BrowserError:
                self._frames_wanted.discard(sid)
                continue
            cast = Screencast(p, on_frame=lambda f, s=sid: self._publish_frame(s, f))
            self._casts[sid] = cast
            await cast.start()
        return quiet

    def _watched(self, session_id: str) -> bool:
        """Is someone really connected to this session's stream?"""
        hub = self._hubs.get(session_id)
        return hub is not None and not hub.closed and hub.consumer_count > 0

    async def restore_browsers(self) -> list[dict]:
        """Re-raise the browsers a restart owes, after boot reconciliation
        killed the processes (the profiles and logins survived). Runs as a
        task off the startup path: a pool of chromium stacks is far longer
        than the deploy's readiness window. Best-effort — one failure never
        blocks the rest. Abandoned on shutdown.

        A browser belongs to its session's process, so only the process-less
        exemption is re-raised here: a session whose handoff badge is up —
        no timer, and no restart, closes the door a human was called to.
        Every other settled session stays quiet: its first pickup respawns
        the process and raises the stack with it (including the first one
        after a reboot), and nothing would ever stop a browser such a row
        re-held (the idle tick skips process-less rows). A flag-less
        marker is left for the tick: it was never announced, so recording
        it here would suppress it forever. A flagged row's standing
        marker is recorded, so the first tick after boot does not
        announce the same call a second time. A flag whose marker is
        already absent is retired, not re-raised: the call was withdrawn
        before the restart and the tick has not run yet.
        """
        out: list[dict] = []
        if self.cfg.browser_ports is None:
            return out
        for row in self.cfg.registry.list_sessions(include_released=False):
            if self.shutting_down:
                break
            if not row.browser or row.state not in (ALLOCATED, LIVE):
                continue
            if row.browser_handoff is None:
                continue
            path = f"{self.cfg.state.outbox_for(row.id)}/{browser_pool.HANDOFF_FILE}"
            sig = browser_pool.handoff_marker(path, self._slot_uid(row.slot))
            if sig is not None:
                self._handoff_seen[row.id] = sig[:2]
            if not os.path.lexists(path):
                # Flag without a marker: the marker was withdrawn before
                # the restart and the tick that would retire the flag has
                # not run yet. Retire it instead of re-raising a browser
                # for a call nobody is making; a present-but-unreadable
                # marker (lexists) still re-raises below.
                try:
                    await self.handoff_marker_gone(row.id)
                except Exception as exc:
                    log.warning(
                        "retire handoff %s (%s) at restore: %s",
                        row.id, row.slot, exc)
                continue
            try:
                res = await self.browser_ensure(row.id)
                out.append({"session": row.id, "slot": row.slot, **res})
            except Exception as exc:
                out.append({"session": row.id, "slot": row.slot, "error": str(exc)})
                log.warning("restore browser %s (%s): %s", row.id, row.slot, exc)
        return out

    def _row_or_raise(self, session_id: str) -> SessionRow:
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        return row

    def _config_lower(
        self, row: SessionRow, live: "Live | None", sp: SessionMountPaths,
        *, lower_map: dict[str, str] | None = None,
    ) -> str:
        """The config version this session RUNS — shared by the capability plan
        (prompt and skill paths) and the model catalog, which may never
        resolve different versions: the mounted lowerdir (the mount is the
        truth and outlives the process and the app), else the recorded lower,
        else the row's version, else active. ``lower_map`` is a batched
        :func:`app.iso.mounts.overlay_lower_map` read — for a caller that
        checks many rows at once, one table read instead of one per row."""
        lower = (
            lower_map.get(sp.agent_dir) if lower_map is not None
            else M.overlay_lower_dir(sp.agent_dir)
        )
        if lower is None and live is not None:
            lower = live.config_lower or None
        if lower is None:
            lower = (
                (row.config_version
                 and _lower_for_version(str(self.cfg.state.config), row.config_version))
                or require_active_dir(str(self.cfg.state.config))
            )
        return lower

    def _make_driver(self, session_id: str, session_file: str | None, live: Live) -> PiSession:
        launch = self._launch(session_id, session_file, live.sp)
        slot_name = self.cfg.registry.get(session_id).slot
        ident = slot_identity(slot_name)
        driver = PiSession(launch, ident, cwd=live.sp.workdir)
        driver.on_settled = (
            lambda _s, aborted, **k: self._on_settled(session_id, aborted))
        hub = self.hub(session_id)
        if hub is None:
            raise RuntimeError(
                f"{session_id}: no event hub at spawn (row missing or "
                f"not allocated/live)")
        driver.on_event = self._record_sink(session_id, hub)
        # dialogs park in the driver (the child blocks until answered or aborted)
        driver.on_dialog = lambda _d, rec: self._on_dialog(session_id, rec)
        driver.on_dialog_resolved = lambda _d, rids: self._on_dialog_resolved(
            session_id, rids
        )
        return driver

    def _record_sink(self, session_id: str, hub: "SseHub"):
        """The driver's event sink: the session's hub always, and the global
        stream for the types in GLOBAL_EVENTS — the same contract the feed
        mirrors under (so the list follows run state without polling)."""

        def _sink(record: dict[str, Any]) -> None:
            hub.on_event(record)
            name = str(record.get("type", ""))
            if name in GLOBAL_EVENTS:
                try:
                    # run-state records carry no `detail` (the feed's
                    # ingress does); the list reads only session_id and the
                    # gap flag, so the payload is {session_id, ts}
                    self.global_hub.publish(
                        name, {"session_id": session_id, "ts": time.time()}
                    )
                except Exception:
                    log.exception("global publish failed for %s", name)

        return _sink

    def _on_dialog(self, session_id: str, rec: dict) -> None:
        """An extension dialog parked (select/confirm/input/editor); the run
        waits for the human. The UI re-fetches the full record via
        GET .../dialogs and answers via POST. A dialog dies with the process.
        """
        method = str(rec.get("method", ""))
        rid = str(rec.get("id", ""))
        title = str(rec.get("title", ""))
        detail = f"{method} ({rid}): {title}" if title else f"{method} ({rid})"
        self.events.add(session_id, "extension_dialog", detail)
        log.info("session %s: extension dialog pending — %s", session_id, detail)

    def _on_dialog_resolved(self, session_id: str, rids: list[str]) -> None:
        """pi resolved parked dialogs on its own (its timeout or an abort);
        the run's settle swept them. The UI re-fetches the pending set on
        this event — the dialogs are gone and no answer is on the way.
        """
        for rid in rids:
            self.events.add(session_id, "extension_dialog_resolved", rid)
        log.info(
            "session %s: %d extension dialog(s) resolved by pi at settle: %s",
            session_id, len(rids), rids,
        )

    def _on_settled(self, session_id: str, aborted: bool = False) -> None:
        live = self.live.get(session_id)
        if live is not None:
            live.last_settled = time.time()
        if not aborted:
            row = self.cfg.registry.get(session_id)
            if row is not None and row.interrupted:
                # the flag means "the last run never COMPLETED": a clean
                # settle refutes it; an ABORTED settle must not — it is the
                # drain's mark for a parked session
                self.cfg.registry.mark_interrupted(session_id, False)
        self.cfg.registry.touch(session_id)

    # ------------------------------------------------------------------ #
    # start / prompt / respawn                                            #
    # ------------------------------------------------------------------ #

    async def resolve_grant(
        self,
        *,
        preset: str | None = None,
        capabilities: list[str] | None = None,
        prompt: str | None = None,
        lower: str | None = None,
    ) -> caps.Grant:
        """Resolve a preset, an explicit set, or nothing (the narrowest
        read-only set) into a grant. An explicit ``prompt`` is the human's
        choice and overrides the resolved set's own (the no-choice default
        included); it must be a prompt the version carries. ``lower`` pins
        the version the grant resolves against (the ACTIVE one when absent);
        a caller that will MOUNT a version passes it here, so validation and
        mount can never resolve different versions. The catalogue and
        prompt-vocabulary reads are file I/O — they ride a worker thread;
        the registry lookup stays on the loop thread (the pinned sqlite
        connection)."""
        catalogue, prompts = await asyncio.to_thread(self._vocabulary, lower)
        if preset is None and capabilities is None:
            grant = self._default_grant(catalogue)
            if prompt is not None:
                grant = replace(grant, prompt=prompt)
        else:
            chosen: caps.Preset | None = None
            if preset is not None:
                chosen = self.cfg.registry.get_preset(preset)
                if chosen is None:
                    raise caps.CapabilityError(
                        f"no capability preset {preset!r} — the saved sets are listed by "
                        "GET /capabilities"
                    )
            grant = caps.Grant.of(catalogue, preset=chosen, capabilities=capabilities,
                                  prompt=prompt)
        # the version's own vocabulary closes the set: a name it does not
        # carry (the base SYSTEM.md included — prompt_names excludes it) is
        # a refusal here, not a spawn-time 503
        if grant.prompt is not None and grant.prompt not in prompts:
            raise caps.CapabilityError(
                f"prompt {grant.prompt!r} is not a prompt this config version "
                f"carries (it offers: {prompts or 'none'})"
            )
        return grant

    def _vocabulary(self, lower: str | None = None) -> tuple["caps.Catalogue", list[str]]:
        """One version's catalogue + prompt names, resolved off the event
        loop (the active version when ``lower`` is absent; require_active_dir
        + the catalogue read are file I/O)."""
        lower = lower or require_active_dir(str(self.cfg.state.config))
        return caps.load(lower), caps.prompt_names(lower)

    def _default_grant(self, catalogue: "caps.Catalogue") -> caps.Grant:
        """The no-choice default: this config's narrowest read-only set."""
        found = caps.narrowest_read_only(catalogue)
        if found is None:
            raise caps.ConfigUnavailable(
                "name a preset or a capability set: this config version ships no "
                "read-only set to fall back on"
            )
        return caps.Grant.of(catalogue, preset=found)

    async def start_session(
        self,
        display_name: str | None = None,
        *,
        preset: str | None = None,
        capabilities: list[str] | None = None,
        prompt: str | None = None,
    ) -> dict:
        """Allocate slot + mounts + first spawn. Under slot pressure,
        release the oldest non-stable session with no run in flight; if
        none is releasable the start is REFUSED (NoFreeSlot → 503).
        There is no queue: a parked row has no end state (nothing could
        wake it, and with no slot it could not be released either).

        The capability grant (``preset``, an explicit ``capabilities`` set,
        or nothing) is resolved before anything is allocated — against the
        ONE version the session mounts, pinned here: a swap landing
        mid-create cannot leave the session booting a version whose
        catalogue never validated its grant."""
        if self.shutting_down:
            raise RuntimeError("app is shutting down")
        lower = await asyncio.to_thread(require_active_dir, str(self.cfg.state.config))
        grant = await self.resolve_grant(
            preset=preset, capabilities=capabilities, prompt=prompt, lower=lower
        )
        if display_name is not None:
            # the create-time name settles on the rename path's rules — the
            # same shape and the same length gate. An explicitly empty name
            # is an error, not an unnamed session: None is how a caller says
            # "no name".
            display_name = naming.settled_name(display_name)
        session_id = _new_session_id()
        # the row exists before side effects
        slot = None
        try:
            slot = self.cfg.pool.allocate(session_id)
        except NoFreeSlot:
            if await self._release_oldest_for_pressure():
                slot = self.cfg.pool.allocate(session_id)
            else:
                raise NoFreeSlot(
                    "all slots are held by live sessions and none is "
                    "releasable — stable sessions and sessions with a run "
                    "in flight are never candidates — try again later"
                )
        assert slot is not None
        self.cfg.registry.upsert_session(
            session_id,
            display_name=display_name,
            slot=slot.name,
            state=ALLOCATED,
            capabilities=grant,
        )

        # A failure at ANY step from here rolls back through release_session
        # (the single cleanup path) and deletes the row: a leaked ALLOCATED
        # row would pin its slot for the life of the process.
        sp = SessionMountPaths.for_session(session_id, str(self.cfg.state.scratch))
        live = Live(
            session_id=session_id, sp=sp, driver=None,
            config_version="", config_lower="",
        )
        self.live[session_id] = live
        try:
            version = _config_version_of(lower)
            live.config_version = version
            live.config_lower = lower
            # durable pin: a respawn after a reboot (mounts gone) must
            # resolve the SAME lower the session booted from
            self.cfg.registry.set_config_version(session_id, version)
            plan = caps.materialize(
                grant, lower=lower, extension_paths=self._extension_paths()
            )
            await asyncio.to_thread(M.ensure_session_dirs, sp, self.cfg.state)
            await asyncio.to_thread(
                M.mount_session, sp, lower, self.cfg.state, slot.uid, slot.gid,
                self.cfg.toolkit_dir, False, lib=plan.lib,
            )
            self._record_extensions(session_id, sp, plan)
            driver = self._make_driver(session_id, None, live)
            await driver.start()
            # retain before the handoff: any later failure must reach the
            # abort's shutdown
            live.driver = driver
            st = await driver.get_state()
            session_file = st.get("sessionFile")
            live.model = self._model_ref(st.get("model"))
            self.cfg.registry.set_session_file(session_id, session_file)
            self.cfg.registry.set_state(session_id, LIVE, cause="spawn ok")
            self.cfg.registry.touch(session_id)
            self.events.add(
                session_id, "started",
                f"slot={slot.name} config={version} caps={grant.preset or 'custom'}",
            )
            if grant.browser:
                # the browser is a session's tool, not a launch requirement: it
                # comes up in the BACKGROUND after the process is live — a slow
                # first profile start must never hold the create request, let
                # alone make the session itself look like a failed start — and a
                # failure is only a log line (the status route reports what is
                # actually answering)
                self._raise_browser(session_id)
            return {"session_id": session_id, "slot": slot.name,
                    "session_file": session_file, "config_version": version,
                    "capabilities": grant.to_json(), "browser": grant.browser}
        except Exception:
            await self._abort_start(session_id, live, slot)
            raise

    async def _abort_start(self, session_id: str, live: Live, slot) -> None:
        """Failed-start rollback through release_session (the single
        cleanup path), then drop the live entry, hub and row — a failed
        start was never a session. EXCEPT on quarantine: the DRAINING row
        stays (the operator re-runs release), as on a stuck release; the
        feed sees no release-shaped events for the ghost session."""
        quarantined = False
        try:
            outcome = await release_session(
                session_id=session_id,
                slot=slot,
                state=self.cfg.state,
                pool=self.cfg.pool,
                hooks=_AbortStartHooks(self.cfg.registry, self.events),
                sp=live.sp,
                driver=live.driver,
                reason="start aborted",
            )
            quarantined = outcome.quarantined
            if quarantined:
                log.error(
                    "start %s aborted: slot %s QUARANTINED (sweep not "
                    "verified clean): %s",
                    session_id, slot.name, "; ".join(outcome.errors),
                )
            elif outcome.errors:
                log.warning(
                    "start %s aborted: slot %s freed with errors: %s",
                    session_id, slot.name, "; ".join(outcome.errors),
                )
        except Exception:
            # fail closed: a bug here must not leak the slot — quarantine,
            # never hand out
            log.exception("start %s aborted: release_session raised", session_id)
            quarantined = True
            try:
                self.cfg.pool.quarantine(
                    session_id, "abort: release_session raised")
            except Exception:
                pass
            if slot.state == "quarantined":
                self.events.add(session_id, "slot_quarantined",
                                "abort: release_session raised")
        if live.driver is not None:
            try:
                await live.driver.close()
            except Exception:
                pass
        self.live.pop(session_id, None)
        self._drop_session_state(session_id)
        if not quarantined:
            self.cfg.registry.delete(session_id)

    async def prompt(self, session_id: str, text: str) -> str:
        """Steer/prompt with respawn-on-pickup. A transcript-less row is
        `idle, nothing to resume` — a disposition, not an error. An
        accepted prompt is a write on the active transcript: it confirms
        any pending fork, so the registry is re-synced and orphaned
        session files are retired ("handled" confirms nothing)."""
        if self.shutting_down:
            raise RuntimeError("app is shutting down; prompts refused")
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        live = self.live.get(session_id)
        if live is not None and live.driver is not None and not live.driver.exited:
            driver = live.driver
        else:
            # respawn only when the registry says a transcript exists
            if not row.session_file:
                return "idle_no_transcript"
            driver = await self._respawn_until_live(session_id)
        disposition = await driver.prompt(text)
        if disposition != "handled":
            await self.retire_after_write(session_id, driver)
        return disposition

    async def _respawn_until_live(self, session_id: str) -> PiSession:
        """Pickup under the spawn gate, judged on the fresh state: up to
        two attempts, returning a live driver. None after two means the
        fresh row decides — a still-resumable row is a process failure
        (502), NOT the 409 'terminal' claim that would tell a client to
        stop retrying a retry that wins; a terminal row is the typed
        refusal (409, never a 500 on the driver-less Live)."""
        for _ in range(2):
            await self._respawn(session_id)
            driver = self._live_driver(session_id)
            if driver is not None:
                return driver
        row = self.cfg.registry.get(session_id)
        if row is not None and row.state in (ALLOCATED, LIVE):
            raise SpawnFailure(
                f"{session_id}: respawned process exited before pickup")
        raise SessionNotResumable(session_id, row.state if row else "GONE")

    async def _respawn(self, session_id: str) -> None:
        """Respawn-on-pickup under the per-session spawn gate: one
        process per session file at a time. Concurrent pickups share the
        in-flight work task (the release() shielded-shared-task
        precedent) — two respawns would put two processes on one file
        and orphan the loser. Every pass re-checks liveness first, so a
        second caller never closes and respawns the driver the first
        just started; a rider whose in-flight task failed or ended
        driver-less re-takes the gate and is judged on the fresh row,
        never inheriting someone else's failure."""
        while True:
            if self._live_driver(session_id) is not None:
                return  # already live: nothing to respawn
            task = self._spawn_tasks.get(session_id)
            if task is not None and not task.done():
                # a respawn (or a probe spawn) is in flight: ride it
                # out, then re-check from the top
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass  # its failure is re-judged on the fresh row
                continue
            # the gate is free: take it. The re-get/create/assign below
            # has no await between, so racing waiters never double-take.
            task = self._spawn_tasks.get(session_id)
            if task is None or task.done():
                task = asyncio.get_running_loop().create_task(
                    self._respawn_work(session_id))
                self._spawn_tasks[session_id] = task
                task.add_done_callback(
                    lambda t, sid=session_id: self._spawn_task_done(sid, t))
            # our own attempt: its failure is this pickup's failure
            await asyncio.shield(task)
            return

    async def _respawn_work(self, session_id: str) -> None:
        """The respawn itself, holding the gate — the only code that
        puts a process on a session file. Liveness is re-checked at the
        top (a driver started while a caller waited for the gate is kept,
        never killed and respawned); the row is re-checked before the
        stray kill (a release that won in the scan's window frees the
        slot — the stale uid may now be another session's); and row +
        Live are re-checked after the spawn (a release that won the race
        takes the driver with it). The scan and the kill run in threads:
        the kill's TERM grace blocks up to ~2 s and must not stall the
        loop — and that yield is what opens the windows the re-checks
        guard. A discarded or fatal publish is unpublished by the same
        path (_drop_live_entry) — the racing release never owed it."""
        if self.shutting_down:
            raise RuntimeError("app is shutting down; respawns refused")
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        if row.state not in (ALLOCATED, LIVE):
            # terminal row: refuse before any side effect; the API maps
            # this to 409
            raise SessionNotResumable(session_id, row.state)
        if not row.session_file:
            raise ValueError(f"{session_id}: no transcript to respawn from")
        if self._live_driver(session_id) is not None:
            return  # a live driver beat us to the gate: nothing to respawn
        live = self.live.get(session_id)
        slot_name = row.slot
        ident = slot_identity(slot_name)

        # kill a live process on the slot uid before respawning.
        # Runs in a thread: a blocking proc scan (release() precedent).
        stray = await asyncio.to_thread(self._pids_of_uid, ident.uid)
        if stray:
            # the scan yielded to the loop: a release that won there
            # frees the slot, and the stale-uid kill would take down
            # whatever session now owns it. Refuse on the fresh row
            # (the API maps to 409) — release's step-3 stray kill covers
            # the uid, so nothing is owed.
            row = self.cfg.registry.get(session_id)
            if row is None or row.state not in (ALLOCATED, LIVE):
                raise SessionNotResumable(
                    session_id, row.state if row else "GONE")
            # pid-scoped, not a uid rescan: the kill's grace outlives the
            # re-check, and a rescan would strike a session that took the
            # slot in the window
            await asyncio.to_thread(kill_pids_of_uid, ident.uid, stray)

        sp = live.sp if live is not None else SessionMountPaths.for_session(
            session_id, str(self.cfg.state.scratch))
        # one plan for the whole respawn: the mounts, the extension record,
        # and the driver all resolve the SAME grant against the SAME lower
        plan = self._plan(row, live, sp)
        if live is None:
            # mounts survive the process: re-mount only if needed. One
            # table read for the check (in a thread — the repo convention
            # is that proc/table scans never block the loop).
            lower = ""
            mounted = await asyncio.to_thread(M.mounted_targets)
            if sp.workdir not in mounted:
                lower = (row.config_version and _lower_for_version(str(self.cfg.state.config), row.config_version)) \
                    or require_active_dir(str(self.cfg.state.config))
                await asyncio.to_thread(M.ensure_session_dirs, sp, self.cfg.state)
                await asyncio.to_thread(
                    M.mount_session, sp, lower, self.cfg.state, ident.uid, ident.gid,
                    self.cfg.toolkit_dir, False, lib=plan.lib,
                )
            else:
                # mounts survive the process: their teardown record is the
                # kernel's (release reconstructs from the table) — the only
                # work left is the lib bind a pre-lib plan left missing
                # (idempotent: ensure_lib_bind is a no-op when it is up).
                # A bind that fails to add is loud in the log and in the
                # doctor; the pickup proceeds (the workdir stays mounted)
                if plan.lib:
                    try:
                        await asyncio.to_thread(M.ensure_lib_bind, sp, self.cfg.state)
                    except M.MountError as e:
                        log.error("respawn %s: lib bind not added: %s", session_id, e)
            live = Live(session_id=session_id, sp=sp, driver=None,
                        config_version=row.config_version or "", config_lower=lower)
            self.live[session_id] = live

        if live.driver is not None:
            try:
                await live.driver.close()
            except Exception:
                pass
        self._record_extensions(session_id, sp, plan)
        driver = self._make_driver(session_id, row.session_file, live)
        try:
            await driver.start()
            st = await driver.get_state()
        except SpawnFailure:
            log.error("respawn of %s failed fatally: releasing", session_id)
            self.events.add(session_id, "spawn_fatal", "respawn failed; releasing")
            # the failed driver is not on the Live, so release() would
            # never close it: tear it down here (best effort — a failed
            # start must still reach the release, the only cleanup path)
            try:
                await driver.shutdown(eof_grace=1, term_grace=1)
                await driver.close()
            except Exception:
                pass
            # unpublish before the release: a release racing this spawn
            # may have read self.live before the publish and never owed
            # the entry's unmount — and the release below sees no entry,
            # so its area delete meets unmounted paths
            await self._drop_live_entry(session_id, live)
            await self.release(session_id, reason="fatal spawn error")
            raise
        # identity assert: the process must be on OUR session
        if st.get("sessionId") != session_id:
            await driver.shutdown(eof_grace=1, term_grace=1)
            await driver.close()
            raise RuntimeError(
                f"identity assert failed: spawned on {st.get('sessionId')}, expected {session_id}"
            )
        # a release (or shutdown) may have won under the spawn: it set
        # the row terminal and popped the Live — discard the driver and
        # refuse with the typed error the API maps to 409
        row2 = self.cfg.registry.get(session_id)
        if (row2 is None or row2.state not in (ALLOCATED, LIVE)
                or self.live.get(session_id) is not live):
            await driver.shutdown(eof_grace=1, term_grace=1)
            await driver.close()
            await self._drop_live_entry(session_id, live)
            raise SessionNotResumable(
                session_id, row2.state if row2 else "GONE")
        live.driver = driver
        live.model = self._model_ref(st.get("model"))
        # the fresh process settles nothing yet: the predecessor's
        # settle time must not make it idle-kill eligible on the next
        # tick (the tick exempts a process with no settled history)
        live.last_settled = None
        self.cfg.registry.touch(session_id)
        self.events.add(session_id, "respawned", "transcript intact")
        if row2.browser:
            # the browser belongs to the session's process, so it comes back
            # with it: an idle reap stops it, and this respawn is what raises
            # it again. Fire-and-forget: a prompt owes its transcript, not a
            # browser.
            self._raise_browser(session_id)

    def _raise_browser(self, session_id: str) -> None:
        """Bring a session's browser up in the background, as its process came
        up. Fire-and-forget on purpose, and a failure is only a log line: the
        status route reports what is actually answering, and the agent's
        preflight asks the human when the endpoint stays silent.
        """
        if self.shutting_down:
            return
        task = asyncio.get_running_loop().create_task(
            self._raise_browser_work(session_id)
        )
        self._browser_raises.add(task)
        task.add_done_callback(self._browser_raises.discard)

    async def _raise_browser_work(self, session_id: str) -> None:
        # browser_ensure owns the release-race reap now (a stack that came up
        # against a slot already killed is stopped there); this is only the
        # fire-and-forget wrapper around it — a failure is a log line, never
        # a raise out of the task.
        try:
            await self.browser_ensure(session_id)
        except Exception as exc:
            log.info("browser of %s did not come up with its session: %s",
                     session_id, exc)

    async def _reap_raced_browser(self, session_id: str) -> None:
        """The release-race guard for a browser that just came up: a release
        that raced the start already killed the uid, so the stack this start
        produced is an orphan unless a live session still owns the slot.
        Returns normally only when the caller may announce the stack up
        (the caller is live and a live browser owner holds the slot).
        A terminal caller is refused with ``SessionNotResumable`` — the
        stack is stopped first when no live browser owner keeps it, and
        kept (never stopped) when a browser successor holds the slot, but
        a kept successor's stack is not the caller's success. A failed
        orphan stop is a ``BrowserError``, never a keep.

        Every raise path funnels through here — the human POST /browser, the
        fire-and-forget auto-raise, the restore tick and a resize re-raise —
        so no spawn path can leak a stack onto a slot that is already swept
        clean and handed on. A browser successor on the SAME slot keeps the
        stack (same profile, same ports: it IS the successor's browser); a
        plain successor, or one already releasing, would have no browser to
        keep it and no API to stop it, so only a live browser owner keeps it.
        The check and the kill run under the slot's start lock: a successor's
        browser can only come up while holding it, and its row lands before
        its spawn, so "no live browser owner" here cannot mean "a successor is
        starting" — the stop matches by uid plus profile, and a browser
        successor shares both."""
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise SessionNotResumable(session_id, "GONE")
        async with browser_pool.start_lock(row.slot):
            caller = self.cfg.registry.get(session_id)
            if caller is None:
                raise SessionNotResumable(session_id, "GONE")
            owner = self.cfg.registry.session_for_slot(row.slot)
            if (owner is not None and owner.browser
                    and owner.state in (ALLOCATED, LIVE)):
                # A live browser owner keeps the stack — but only the
                # owner's own call may report it up.
                if caller.state not in (ALLOCATED, LIVE):
                    raise SessionNotResumable(session_id, caller.state)
                return
            # No live browser owner: an orphan. Stop it, and treat a
            # failed stop as an error, not as a keep.
            try:
                # the lock is already held: the un-locked core
                await browser_pool.stop_locked(self.browser_plan(caller))
            except Exception as exc:
                log.warning("orphaned browser of %s not stopped", session_id)
                raise browser_pool.BrowserError(
                    f"orphaned browser of {session_id} not stopped: {exc}"
                ) from exc
            if caller.state not in (ALLOCATED, LIVE):
                raise SessionNotResumable(session_id, caller.state)
            # Caller live but no live browser owner (a non-browser or
            # releasing successor holds the slot): the stack is stopped,
            # so the browser is not up — a browser failure, not a
            # terminal row.
            raise browser_pool.BrowserError(
                f"{session_id}: browser stopped — no live browser owner "
                "holds the slot"
            )

    async def _drop_live_entry(self, session_id: str, live: Live) -> None:
        """Unpublish a Live the abandoning flow published (discarded
        driver, fatal spawn): the release that won the race read
        self.live before the publish and never owed its unmount or pop,
        and no later release comes — a FREE row's release is a no-op.
        Best effort: an adopting release's targets are already unmounted
        (not mounted anymore, skipped) and its pop is a no-op against
        ours; a stuck mount is loud in the log, never a raise."""
        # the teardown set, as in release step 4: the mount table under
        # scratch/<sid> IS the record. A target the table no longer names
        # is owed no unmount (skipped).
        ops = await asyncio.to_thread(M.session_mount_ops, live.sp)
        if ops:
            stuck = await asyncio.to_thread(M.aunmount_all_safe, ops)
            if stuck:
                log.error("respawn %s: discard unmount stuck: %s",
                          session_id, ", ".join(stuck))
        self.live.pop(session_id, None)

    def _spawn_task_done(self, session_id: str, task: "asyncio.Task") -> None:
        """Drop a finished gate entry. The identity check matters: a
        fresh work task may have taken the gate before this callback
        ran. A failed task is recorded here: a creator whose await was
        cancelled never surfaces it, and without the record it would
        surface at GC."""
        if self._spawn_tasks.get(session_id) is task:
            del self._spawn_tasks[session_id]
        if not task.cancelled():
            exc = task.exception()
            if exc is not None and not isinstance(exc, SessionNotResumable):
                log.warning("spawn work for %s failed: %r", session_id, exc)

    # ------------------------------------------------------------------ #
    # model catalog / switch                                              #
    # ------------------------------------------------------------------ #

    def active_catalog(self) -> Catalog:
        """The catalog a new session boots from: the active config version.
        Worker-safe (no registry read) — the route offloads it whole."""
        lower = require_active_dir(str(self.cfg.state.config))
        return read_catalog(lower, Path(lower).name)

    def catalog_lower(self, session_id: str) -> str:
        """The config lower this session's catalog is read from: its own
        version, never ``active`` (pi resolves the pair against the
        models.json it mounted). Loop-thread only — the registry is
        loop-bound and so is the live map; the file read itself is what the
        route offloads (read_catalog), and it takes this lower, not a
        session id."""
        row = self._row_or_raise(session_id)
        live = self.live.get(session_id)
        sp = (
            live.sp
            if live is not None
            else SessionMountPaths.for_session(session_id, str(self.cfg.state.scratch))
        )
        return self._config_lower(row, live, sp)

    async def set_model(self, session_id: str, ref: ModelRef) -> dict[str, Any]:
        """Switch a session's model: no restart, no config rewrite — pi
        persists the choice in the transcript (restored on respawn), so a new
        session still boots the config's default. A dead process is respawned
        first; a run in flight is not interrupted."""
        if self.shutting_down:
            raise RuntimeError("app is shutting down; model switches refused")
        row = self._row_or_raise(session_id)
        live = self.live.get(session_id)
        if live is not None and live.driver is not None and not live.driver.exited:
            driver = live.driver
        elif not row.session_file:
            raise NoTranscript(session_id)
        else:
            driver = await self._respawn_until_live(session_id)
        model = self._model_ref(await driver.set_model(ref.provider, ref.id)) or {
            "provider": ref.provider, "modelId": ref.id, "name": ref.name or None,
        }
        live = self.live.get(session_id)
        if live is not None and live.driver is driver:
            live.model = model
        if not row.session_file:
            # first write on a never-prompted session: pi names the
            # transcript, never guess it
            await self.retire_after_write(session_id, driver)
        self.cfg.registry.touch(session_id)
        self.events.add(session_id, "model_changed", f"{ref.provider}/{ref.id}")
        return model

    @staticmethod
    def _model_ref(model: Any) -> Optional[dict[str, Any]]:
        """One shape for both sources (get_state's Model object, a transcript
        model_change) — {provider, modelId, name|None}. ``modelId`` wins: a
        transcript entry's ``id`` is the entry's id, not the model's."""
        if not isinstance(model, dict):
            return None
        provider = model.get("provider")
        mid = model.get("modelId") or model.get("id")
        if not provider or not mid:
            return None
        return {
            "provider": str(provider),
            "modelId": str(mid),
            "name": str(model["name"]) if model.get("name") else None,
        }

    @classmethod
    def _branch_model(
        cls, branch: list[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        """The last model_change on the branch — for a dead process the file
        is the answer (DESIGN.md, "The live process is the transcript's
        authority": reading the file is allowed precisely because the
        process is dead)."""
        for entry in reversed(branch):
            if entry.get("type") == "model_change":
                return cls._model_ref(entry)
        return None

    # ------------------------------------------------------------------ #
    # probe                                                               #
    # ------------------------------------------------------------------ #

    async def probe(self, session_id: str, which: str = "messages") -> Any:
        """Reads of a session with no live process: short-lived RPC spawn
        as the slot uid (concurrent probes coalesce; the spawn rides the
        per-session spawn gate, so a probe never runs beside a respawn),
        no model call, results briefly cached. A terminal row is refused
        up front (409) — never spawned on, never served from the cache:
        release() will never visit it again to drop a cached entry."""
        if which not in PROBES:
            raise ValueError(f"unknown probe {which!r}")
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        if row.state not in (ALLOCATED, LIVE):
            raise SessionNotResumable(session_id, row.state)
        if not row.session_file or not os.path.exists(row.session_file):
            raise ValueError(f"{session_id}: probe refused — no transcript (first-touch rule)")
        live = self.live.get(session_id)
        if live is not None and live.driver is not None and not live.driver.exited:
            return await self._probe_via(live.driver, which)
        key = (session_id, which)
        cached = self._probe_cache.get(key)
        if cached and time.time() - cached[0] < PROBE_CACHE_TTL:
            return cached[1]
        fut = self._probe_locks.get(key)
        if fut is not None:
            return await fut
        fut = asyncio.get_running_loop().create_future()

        def _mark_retrieved(f: "asyncio.Future") -> None:
            # an exception set for a fut with no coalesced waiter would
            # otherwise surface at GC as "never retrieved"
            if not f.cancelled():
                f.exception()

        fut.add_done_callback(_mark_retrieved)
        self._probe_locks[key] = fut
        try:
            result = await self._gated_probe(session_id, which)
            # re-read at write time: a row that went terminal under the
            # probe must not cache — release() already dropped the entry,
            # or (a crashed release) never will
            row2 = self.cfg.registry.get(session_id)
            if row2 is not None and row2.state in (ALLOCATED, LIVE):
                self._probe_cache[key] = (time.time(), result)
            fut.set_result(result)
            return result
        except Exception as e:
            fut.set_exception(e)
            raise
        finally:
            # a cancelled creator never resolves the fut: release a
            # coalesced waiter instead of leaving it hung
            if not fut.done():
                fut.cancel()
            self._probe_locks.pop(key, None)

    async def _probe_via(self, driver: PiSession, which: str) -> Any:
        return await _probe_command(driver, which)

    async def _gated_probe(self, session_id: str, which: str) -> Any:
        """A probe spawn under the same per-session gate as respawns:
        one process on a session file at a time. A probe that finds a
        live driver reads through it (never a second process); one that
        finds work in flight rides it out and re-checks from the top;
        otherwise it takes the gate and runs its own short-lived spawn.
        The ride re-judges on the fresh row rather than inheriting the
        in-flight task's failure."""
        while True:
            driver = self._live_driver(session_id)
            if driver is not None:
                return await self._probe_via(driver, which)
            task = self._spawn_tasks.get(session_id)
            if task is not None and not task.done():
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass
                continue
            task = self._spawn_tasks.get(session_id)
            if task is None or task.done():
                task = asyncio.get_running_loop().create_task(
                    self._run_probe(session_id, which))
                self._spawn_tasks[session_id] = task
                task.add_done_callback(
                    lambda t, sid=session_id: self._spawn_task_done(sid, t))
            return await asyncio.shield(task)

    async def _run_probe(self, session_id: str, which: str) -> Any:
        # the row is re-read at action time: a row that went terminal
        # while this probe waited for the gate is refused, not spawned on
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        if row.state not in (ALLOCATED, LIVE):
            raise SessionNotResumable(session_id, row.state)
        if not row.session_file or not os.path.exists(row.session_file):
            raise ValueError(
                f"{session_id}: probe refused — no transcript (first-touch rule)")
        live = self.live.get(session_id)
        sp = live.sp if live else SessionMountPaths.for_session(session_id, str(self.cfg.state.scratch))
        ident = slot_identity(row.slot)
        launch = self._launch(session_id, row.session_file, sp)
        driver = PiSession(launch, ident, cwd=sp.workdir)
        try:
            await asyncio.wait_for(driver.start(), 20)
            # a release may have won under the spawn: its sweep already
            # declared the slot clean — discard the probe process rather
            # than let it outlive the release
            row2 = self.cfg.registry.get(session_id)
            if row2 is None or row2.state not in (ALLOCATED, LIVE):
                await driver.shutdown(eof_grace=1, term_grace=1)
                await driver.close()
                raise SessionNotResumable(
                    session_id, row2.state if row2 else "GONE")
            try:
                return await asyncio.wait_for(_probe_command(driver, which), 20)
            finally:
                await driver.shutdown(eof_grace=2, term_grace=2)
                await driver.close()
        except asyncio.TimeoutError:
            try:
                await driver.shutdown(eof_grace=1, term_grace=1)
                await driver.close()
            except Exception:
                pass
            raise

    # ------------------------------------------------------------------ #
    # idle-kill                                                           #
    # ------------------------------------------------------------------ #

    def start_idle_kill(self) -> None:
        """Start the settled-process reclaim loop (idempotent). Only the
        HTTP front door starts it: the stdio door drives the tick by
        command, and a deployment has no operator at the stdin."""
        if self._idle_kill_task is None:
            self._idle_kill_task = asyncio.get_running_loop().create_task(
                self._idle_kill_loop()
            )

    async def _idle_kill_loop(self) -> None:
        while True:
            await asyncio.sleep(IDLE_KILL_TICK_SEC)
            try:
                await self.idle_kill_tick()
            except Exception:
                log.exception("idle-kill tick failed")

    async def idle_kill_tick(self) -> list[str]:
        """Settled-only idle kill (1 h default), via the ladder; never
        unmounts — mounts survive and the next pickup respawns. A run in
        progress, a watched session, a release in flight, or a process
        with no settled history is never eligible."""
        if self.shutting_down:
            return []
        now = time.time()
        killed: list[str] = []
        for session_id, live in list(self.live.items()):
            row = self.cfg.registry.get(session_id)
            if row is None or row.state != LIVE:
                # a release in flight owns the driver's ladder: joining
                # it with a second shutdown() would escalate it (that
                # call skips the closed stdin and lands on TERM)
                continue
            d = live.driver
            if d is None or d.exited or d.exit_code is not None:
                continue
            hub = self._hubs.get(session_id)
            if hub is not None and hub.consumer_count > 0:
                continue  # a human is watching
            try:
                st = await d.get_state()
            except Exception:
                continue  # a dead/odd process is handled by release, not here
            if st.get("isStreaming") or st.get("isCompacting"):
                continue
            if st.get("pendingMessageCount", 0) > 0:
                continue
            if live.last_settled is None:
                continue
            if now - live.last_settled < self.cfg.idle_kill_sec:
                continue
            code = await d.shutdown()
            self.cfg.registry.touch(session_id)
            self.events.add(session_id, "idle_killed", f"exit={code}; mounts kept")
            killed.append(session_id)
            # A browser belongs to its session's process: an idle session holds
            # a headed chromium (plus Xvfb and a VNC port) for nobody. The
            # profile is untouched — the logins are the slot's — and the next
            # pickup raises the stack again. A handoff keeps the browser up (no
            # timer closes the door a human was called to); a viewer watching
            # already kept this session out of the tick.
            fresh = self.cfg.registry.get(session_id)
            if fresh is not None and fresh.browser and not fresh.browser_handoff:
                cast = self._casts.pop(session_id, None)
                if cast is not None:
                    cast.request_stop()
                try:
                    await self.browser_stop(session_id)
                except Exception as exc:
                    log.warning("idle %s: browser not stopped: %s", session_id, exc)
        return killed

    # ------------------------------------------------------------------ #
    # shutdown: abort-then-drain                                          #
    # ------------------------------------------------------------------ #

    async def shutdown(self, cause: str = "app stop") -> None:
        """Abort-then-drain. Per-session the abort travels over stdin
        BEFORE that child's stdin closes, and a session with a run in
        flight is marked `interrupted` — but the waits are shared:
        notify all, close all stdins, wait on everything under ONE budget,
        then the ladder escalates for the survivors. Worst case stays
        under TimeoutStopSec regardless of N. Files and mounts survive.
        """
        self.shutting_down = True
        self.close_streams()
        if self._namer is not None:
            self._namer.cancel()  # a naming run dies with the app; its child goes with it
        if self._namer_attempt is not None:
            self._namer_attempt.cancel()  # the pump's cancel does NOT reach the attempt
        if self._gc_task is not None:
            self._gc_task.cancel()
            self._gc_task = None
        if self._files_task is not None:
            self._files_task.cancel()
            self._files_task = None
        if self._idle_kill_task is not None:
            self._idle_kill_task.cancel()
            self._idle_kill_task = None
        grace = self.cfg.shutdown_grace_sec
        term_grace = min(10.0, grace)
        probe_cap = min(10.0, grace)
        t0 = time.monotonic()

        # every live driver (a dead process is nothing to drain)
        drivers = [
            (session_id, live.driver)
            for session_id, live in list(self.live.items())
            if live.driver is not None and not live.driver.exited
        ]

        # phase 1 — notify: abort over stdin for every child with a run
        # in flight, BEFORE its stdin closes; gathered, so the phase costs
        # the slowest child, not the sum
        async def _notify(session_id: str, d) -> None:
            active = d.run_active
            try:
                st = await asyncio.wait_for(d.get_state(), timeout=probe_cap)
                active = active or bool(
                    st.get("isStreaming") or st.get("isCompacting")
                    or st.get("pendingMessageCount", 0) > 0
                )
            except Exception:
                pass  # probe failed: the local flag is all we have
            if active and not d.exited:
                try:
                    await asyncio.wait_for(d.abort(), timeout=probe_cap)
                except Exception as e:
                    log.warning("drain: abort to %s did not settle in "
                                "time: %s", session_id, e)
                self.cfg.registry.mark_interrupted(session_id)
                self.events.add(session_id, "interrupted", cause)

        for r in await asyncio.gather(
            *(_notify(session_id, d) for session_id, d in drivers),
            return_exceptions=True,
        ):
            if isinstance(r, Exception):
                log.warning("drain: notify step failed: %r", r)

        # phase 2 — close: stdin EOF on every child
        for r in await asyncio.gather(
            *(d.close_stdin() for _session_id, d in drivers),
            return_exceptions=True,
        ):
            if isinstance(r, Exception):
                log.warning("drain: stdin close failed: %r", r)

        # phase 3 — wait under ONE shared budget (started at phase 1), then
        # the ladder escalates: SIGTERM, then SIGKILL (guarantees exit)
        def _survivors() -> list[tuple[str, Any]]:
            return [(sid, d) for sid, d in drivers if not d.exited]

        ended_by: dict[str, str] = {}  # session_id -> the rung that ended it
        alive = _survivors()
        remaining = max(0.0, t0 + grace - time.monotonic())
        if alive and remaining > 0:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(d.wait_exited() for _sid, d in alive)),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                pass
        alive = _survivors()
        if alive:
            for _sid, d in alive:
                d.terminate()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(d.wait_exited() for _sid, d in alive)),
                    timeout=term_grace,
                )
            except asyncio.TimeoutError:
                pass
            for sid, d in alive:
                if d.exited:
                    ended_by[sid] = "SIGTERM"
        alive = _survivors()
        if alive:
            for _sid, d in alive:
                d.kill()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(d.wait_exited() for _sid, d in alive)),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                pass
            for sid, d in alive:
                if d.exited:
                    ended_by[sid] = "SIGKILL"

        # bookkeeping: drained event, reap driver tasks (mounts and files
        # survive; the session is back on the respawn-on-pickup path)
        for session_id, live in list(self.live.items()):
            d = live.driver
            if d is None:
                continue
            rung = ended_by.get(session_id)
            suffix = f" ({rung})" if rung else ""
            self.events.add(session_id, "drained", f"exit={d.exit_code}{suffix}")
            try:
                await d.close()
            except Exception:
                pass
            live.driver = None
        self.cfg.registry.close()

    # ------------------------------------------------------------------ #
    # GC + disk pressure (in-process, through release())                  #
    # ------------------------------------------------------------------ #

    def start_gc(self) -> None:
        if self._gc_task is None:
            self._gc_task = asyncio.get_running_loop().create_task(self._gc_loop())

    # ------------------------------------------------------------------ #
    # file sweep (deltas for the UI; never a poll from the client)        #
    # ------------------------------------------------------------------ #

    def start_files(self) -> None:
        """Start the outbox sweep loop (idempotent). Only the HTTP front
        door needs it — stdio has no SSE consumers to feed."""
        if self._files_task is None:
            self._files_task = asyncio.get_running_loop().create_task(
                self._files_loop()
            )

    async def _files_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.files_sweep_sec)
            try:
                await self.files_tick()
            except Exception:
                log.exception("file sweep failed")
            try:
                await self.handoff_tick()
            except Exception:
                log.exception("browser handoff sweep failed")
            try:
                await self.frames_watchdog()
            except Exception:
                log.exception("frame watchdog failed")

    async def handoff_tick(self) -> list[str]:
        """The agent's way to summon a human: it writes ``HANDOFF.md`` in its
        own outbox, and the marker becomes a row flag plus one app-wide event.

        No new surface for it: a session cannot be given a credential (with the
        API authenticating no user, the edge key would let it drive every other
        session), and a file needs none — it works from a plain shell command
        mid-captcha. Only a CHANGED marker (mtime + size) sets the flag, so
        a marker the sweep has already announced is not announced again.
        NOT gated on a hub with subscribers: the point is that nobody is
        watching yet. A session whose slot uid cannot be resolved is skipped —
        the timer reads with root privileges and never reads unbounded (the
        ``_sfiles_for`` rule).
        """
        if self.shutting_down:
            return []
        fired: list[str] = []
        for row in self.cfg.registry.list_sessions(include_released=False):
            if not row.browser or row.state not in (ALLOCATED, LIVE):
                continue
            # the marker's signature decides, not the flag: a row already showing
            # "captcha" must still update when the agent writes a truer line
            # while nobody has arrived yet
            path = f"{self.cfg.state.outbox_for(row.id)}/{browser_pool.HANDOFF_FILE}"
            got = browser_pool.read_handoff(path, self._slot_uid(row.slot))
            if got is None:
                self._handoff_seen.pop(row.id, None)
                if row.browser_handoff is not None and not os.path.lexists(path):
                    # The marker is absent, not merely unreadable: a
                    # deletion through the file menu, a rename, or the
                    # agent itself withdrew the call. Retire the flag
                    # the clear button would have — a flag left behind
                    # keeps the browser up past the idle kill, re-raises
                    # it on restart, and makes the next pickup kill the
                    # stack crudely instead of through stop().
                    await self.handoff_marker_gone(row.id)
                continue
            sig, note = got
            if self._handoff_seen.get(row.id) == sig:
                continue  # the same marker as last pass
            self._handoff_seen[row.id] = sig
            self.cfg.registry.set_browser_handoff(row.id, note)
            self.events.add(row.id, "browser_handoff", note or "cleared")
            fired.append(row.id)
        return fired

    def _slot_uid(self, slot_name: str) -> int | None:
        """The uid the session's files are owned by, or None (skip the read)."""
        try:
            return slot_identity(slot_name).uid
        except Exception:
            return None

    def ingest_learnings(self, session_id: str, entries: list[dict]) -> bool:
        """Queue what a gated read found; fire the badge event when the queue
        moved. Loop-thread only: the registry is loop-bound.
        """
        before = self.cfg.registry.pending_learning_count(session_id)
        new, moved = self.learnings.record(session_id, entries)
        pending = self.cfg.registry.pending_learning_count(session_id)
        if moved or pending != before:
            # counts, not entries: the queue is one ETag'd fetch away
            self.events.add(
                session_id,
                "learnings_staged",
                json.dumps(
                    {
                        "new": new,
                        "pending": pending,
                        # the GLOBAL pending count — the badge total
                        "pending_total": self.cfg.registry.learning_counts()["pending"],
                    },
                    separators=(",", ":"),
                ),
            )
            return True
        return False

    async def sweep_learnings(self, session_id: str, uid: int | None) -> bool:
        """One session's staged ledger: read off-loop, queue here. Release calls
        it before teardown — the outbox goes with the session. A ledger whose
        bytes have not moved since the last ingest is not re-read: a re-read
        would re-stamp the rows for nothing.
        """
        sig = self.learnings.staged_due(session_id)
        if sig is None:
            return False
        entries = await asyncio.to_thread(
            self.learnings.read_staged, session_id, uid
        )
        moved = self.ingest_learnings(session_id, entries or [])
        self.learnings.mark_ingested(session_id, sig)
        return moved

    async def learnings_tick(self) -> list[str]:
        """Ingest every live session's staged ledger. A session whose slot uid
        cannot be resolved is skipped; unlike files_tick, no subscriber is
        required — a fact is queued even when no one is watching. A ledger
        whose version stamp (dev/inode/size/mtime) has not moved since the
        last ingest is not read at all — the queue rows, and with them the
        listing's ETag, only move when the bytes do.
        """
        if self.shutting_down:
            return []
        items: list[tuple[str, int, tuple]] = []
        for row in self.cfg.registry.list_sessions(include_released=False):
            if row.state not in (ALLOCATED, LIVE):
                continue
            uid = self._slot_uid(row.slot)
            if uid is None:
                continue
            sig = self.learnings.staged_due(row.id)
            if sig is None:
                continue
            items.append((row.id, uid, sig))
        if not items:
            return []
        got = await asyncio.to_thread(
            self.learnings.read_staged_all, [(sid, uid) for sid, uid, _ in items]
        )
        changed: list[str] = []
        for sid, _uid, sig in items:
            if self.ingest_learnings(sid, got.get(sid) or []):
                changed.append(sid)
            # mark even a read that found nothing: an empty ledger is not
            # news, and re-reading it every tick is pure cost
            self.learnings.mark_ingested(sid, sig)
        return changed

    async def files_tick(self) -> list[str]:
        """Sweep the outboxes someone is actually watching; publish deltas.
        A session is swept only while its hub has a subscriber. Metadata
        only: no file bytes are read beyond the once-per-version sha/mime
        caches. Returns the sessions that published something."""
        if self.shutting_down:
            return []
        noisy: list[str] = []
        for sid, hub in list(self._hubs.items()):
            if hub.consumer_count == 0 or hub.closed:
                continue
            row = self.cfg.registry.get(sid)
            if row is None or row.state != LIVE:
                continue
            sfiles = self._sfiles_for(sid)
            if sfiles is None:
                continue
            try:
                _entries, delta = await asyncio.to_thread(self.files.sweep, sid, sfiles)
            except OSError:
                continue
            if delta is not None:
                hub.publish("files_changed", delta)
                noisy.append(sid)
        return noisy

    def _sfiles_for(self, session_id: str):
        """The session's delivery views, or None if its slot is unknown.
        The sweep runs on a timer with root privileges: without the slot's
        uid there is no gate to bind the reads to, so it skips rather than
        list/hash/serve inodes unbounded (the API path keeps its dev/no-slot
        fallback for interactive reads; the timer must not)."""
        if self.cfg.delivery is None:
            return None
        row = self.cfg.registry.get(session_id)
        if row is None:
            return None
        try:
            slot = slot_identity(row.slot)
        except Exception:
            return None
        return self.cfg.delivery.files(self.cfg.state, session_id, slot)

    # ------------------------------------------------------------------ #
    # update-pending tick                                                    #
    # ------------------------------------------------------------------ #

    def any_run_active(self) -> list[str]:
        return [
            sid
            for sid, live in self.live.items()
            if live.driver is not None
            and not live.driver.exited
            and live.driver.run_active
        ]

    def start_update_tick(self) -> None:
        """Apply the pending restart + doctor at the first idle moment;
        defer while a run is active."""
        if self._update_task is None:
            self._update_task = asyncio.get_running_loop().create_task(
                self._update_loop()
            )

    async def _update_loop(self) -> None:
        while True:
            try:
                await self.update_tick()
            except Exception:
                log.exception("update tick failed")
            await asyncio.sleep(self.cfg.update_tick_sec)

    async def update_tick(self) -> dict | None:
        """One pass over the flag. Returns the outcome (or None when the
        flag is absent — the normal steady state)."""
        if self.shutting_down:
            return None
        from app.update_pending import consume_restart, load

        path = self.cfg.update_pending_path
        if not path:
            return None
        flag = load(path)
        if flag is None:
            return None
        active = self.any_run_active()

        if not flag.doctor and not flag.restart:
            # an all-false flag is degenerate: a lingering file would wedge
            # sync's APPLIED gate
            from app.update_pending import clear as _clear_flag
            _clear_flag(path)
            return {"no_op": True, "reason": flag.reason}

        if flag.doctor and not active:
            # cert-only backoff (armed on the flag by a failed cert —
            # see app.update_pending): a persistently red doctor must
            # not re-burn its live model call on the tick interval.
            # A re-sync is the unblock (the fresh host flag resets it);
            # deploy/doctor.sh only shows the verdict — it never
            # advances or clears the flag.
            now = time.time()
            retry_at = flag.doctor_attempt_ts + flag.doctor_backoff_sec
            # a restart-staged flag is never deferred: its cert is
            # pre-restart, one-shot — a stale armed backoff (an on-disk
            # artifact of an older build) must not hold the restart
            if (flag.doctor_backoff_sec > 0 and not flag.restart
                    and now < retry_at):
                log.debug(
                    "update doctor deferring: %ds into a %ds backoff",
                    int(now - flag.doctor_attempt_ts),
                    int(flag.doctor_backoff_sec),
                )
                return {
                    "doctor_backoff": True,
                    "retry_in_sec": int(retry_at - now),
                    "reason": flag.reason,
                }
            # the in-guest cert: applied inline for a doctor-only flag,
            # pre-restart cert when a restart is staged
            try:
                result = await self._run_doctor()
            except Exception as e:
                # a raising cert is a red one: cert-only it arms the
                # backoff; pre-restart it must not hold the staged
                # restart (the post-restart tick re-certs)
                log.exception("update doctor (cert) raised")
                result = {"ok": False, "rc": None, "output": f"raised: {e}"}
            if not flag.restart:
                # clear the flag only on a PASSED cert: its existence means
                # "staged target pending" (sync's APPLIED gate keys on it)
                if result.get("ok") is True:
                    from app.update_pending import clear as _clear_flag
                    _clear_flag(path)
                    return {"doctor_applied": True, "rc": result.get("rc")}
                from app.update_pending import arm_doctor_backoff
                armed = arm_doctor_backoff(
                    path,
                    self.cfg.doctor_backoff_base_sec,
                    self.cfg.doctor_backoff_cap_sec,
                )
                tail = (result.get("output") or "")[-2000:]
                if armed is None or not armed.doctor:
                    # the flag vanished or lost its doctor bit mid-cert:
                    # this cert no longer concerns it — nothing kept, no
                    # retry scheduled (the next tick acts on the flag as
                    # it now stands)
                    log.error(
                        "update doctor (cert) failed — flag vanished or "
                        "re-written without a doctor bit mid-cert; no "
                        "retry scheduled:\n%s",
                        tail,
                    )
                    return {"doctor_failed": True, "rc": result.get("rc")}
                if armed.restart:
                    # the host staged a restart mid-cert: its cert is
                    # pre-restart, one-shot — no backoff (it never holds
                    # the restart); the next tick certs + restarts
                    log.error(
                        "update doctor (cert) failed — a restart is now "
                        "staged; the pre-restart cert runs on the next "
                        "tick (no backoff):\n%s",
                        tail,
                    )
                    return {
                        "doctor_failed": True,
                        "rc": result.get("rc"),
                        "restart_staged": True,
                    }
                log.error(
                    "update doctor (cert) failed — flag kept, next attempt "
                    "in %ds (backoff):\n%s",
                    int(armed.doctor_backoff_sec),
                    tail,
                )
                return {
                    "doctor_failed": True,
                    "rc": result.get("rc"),
                    "retry_in_sec": int(armed.doctor_backoff_sec),
                }
            if result.get("ok") is False:
                # a pre-restart doctor FAIL must not hold the staged restart
                # (the image ships keyless: it can never pass pre-restart);
                # the post-restart tick re-certs on the new state
                log.error(
                    "update doctor (pre-restart cert) failed — proceeding "
                    "with the staged restart anyway:\n%s",
                    (result.get("output") or "")[-2000:],
                )

        if flag.restart:
            if active:
                for sid in active:
                    self.cfg.registry.set_update_waiting(sid, True)
                log.info(
                    "update deferred (run active: %s) — flag survives, tick retries",
                    active,
                )
                return {"deferred": True, "active": active, "reason": flag.reason}
            # clear the per-session flags, then consume the restart bit
            # BEFORE restarting (crash-safe)
            for row in self.cfg.registry.list_sessions(include_released=False):
                if row.update_waiting:
                    self.cfg.registry.set_update_waiting(row.id, False)
            self.events.add("*", "update_applying", f"reason={flag.reason}")
            consume_restart(path)
            cmd = self.cfg.restart_cmd or ("systemctl", "restart", "servitor")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await proc.communicate()
            self.events.add("*", "update_restarted", f"cmd={' '.join(cmd)} rc={proc.returncode}")
            return {
                "restarted": True,
                "rc": proc.returncode,
                "output": out.decode(errors="replace")[-2000:],
            }

        # Only the doctor-only shape reaches here (a run is active): the
        # cert defers — the flag survives, the tick retries. Labeled, not
        # ``no_op``: an operator must not read "nothing pending". No
        # ``update_waiting`` stamp: nothing is staged to restart. The
        # shape matches the restart deferral above: one deferred shape.
        return {"deferred": True, "active": active, "reason": flag.reason}

    async def _run_doctor(self) -> dict:
        """Run the guest doctor in a subprocess (own venv on the guest;
        test override elsewhere). Bounded: 600 s; inherits the service
        environment (the 0600 env file)."""
        import sys

        cmd = self.cfg.doctor_cmd
        if cmd is None:
            active = config_active_dir(self.cfg.state.config)
            parts: list[str] = [
                sys.executable,
                "-m",
                "app.doctor",
                "--state",
                self.cfg.state.root,
                "--pi-node",
                self.cfg.pi.node_bin,
                "--pi-cli",
                self.cfg.pi.cli_js,
                "--toolkit",
                self.cfg.toolkit_dir,
            ]
            if active:
                parts += ["--config-src", active]
            if self.cfg.pi.ext_path:
                parts += ["--pi-ext", self.cfg.pi.ext_path]
            if self.cfg.pi.write_prose_path:
                parts += ["--pi-write-prose", self.cfg.pi.write_prose_path]
            cmd = tuple(parts)
        log.info("update doctor run: %s", " ".join(str(c) for c in cmd))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=optional_env("SERVITOR_DOCTOR_CWD") or ".",
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
        except (asyncio.TimeoutError, OSError) as e:
            return {"ok": False, "error": str(e)}
        text = out.decode(errors="replace")
        ok = proc.returncode == 0
        log.info("update doctor rc=%s tail=%s", proc.returncode, text[-800:])
        return {"ok": ok, "rc": proc.returncode, "output": text[-4000:]}

    async def _gc_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.gc_interval_sec)
            try:
                await self.gc_tick()
            except Exception:
                log.exception("gc tick failed")
            try:
                await self.learnings_tick()
            except Exception:
                log.exception("learning ledger sweep failed")

    async def gc_tick(self) -> list[str]:
        """Release sessions idle > gc_idle_days (not stable, no run in
        flight); reclaim unreferenced blobs and staged uploads past their
        TTL, and config versions no session pins (release step 6.5 prunes
        per release; this is the orphan sweep); sweep abandoned fork
        transcripts past the orphan grace; disk pressure releases the
        oldest non-stable until headroom; registry GC drops FREE rows past
        the retention."""
        if self.shutting_down:
            return []
        released: list[str] = []
        await self.gc_blobs()
        await self.gc_staged()
        await self.gc_config_versions()
        # rows on off-pool slots are never releasable from here (release
        # raises SlotOutsidePool): skip them in both release passes
        owned = set(self.cfg.pool.slots)
        # orphan sweep first: the reclaimed space may be the headroom
        await self.gc_orphaned_files()
        # idle GC
        cutoff = time.time() - self.cfg.gc_idle_days * 86400
        for row in self.cfg.registry.list_sessions():
            if row.state != LIVE or row.stable:
                continue
            if row.slot not in owned:
                continue
            if self._run_in_flight(row.id):
                continue
            if row.last_activity > cutoff:
                continue
            res = await self.release(row.id, reason="idle GC")
            if res.released:
                released.append(row.id)
        # disk pressure: release by what a session HOLDS, largest first
        # (age alone is the wrong order); stable sessions and runs in
        # flight are never candidates, and neither is a keep (it lives
        # outside every session area)
        if await asyncio.to_thread(self._disk_near_full):
            candidates = [
                r for r in self.cfg.registry.list_sessions()
                if r.state == LIVE and r.slot in owned and not r.stable
                and not self._run_in_flight(r.id)
            ]
            for row, (files, nbytes) in await asyncio.to_thread(self._eviction_order, candidates):
                if not await asyncio.to_thread(self._disk_near_full):
                    break
                log.info(
                    "disk pressure: releasing %s (holds %d file(s), %d bytes)",
                    row.id, files, nbytes,
                )
                res = await self.release(row.id, reason="disk pressure")
                if res.released:
                    released.append(row.id)
        # registry GC: drop FREE rows past retention
        dropped = self.cfg.registry.delete_released(
            time.time() - FREE_ROW_RETENTION_SEC
        )
        if dropped:
            log.info("registry GC: dropped %d released row(s) past retention", dropped)
        return released

    def _run_in_flight(self, session_id: str) -> bool:
        """A run is in flight: process live, a prompt accepted, not yet
        settled. The eviction filters veto on THIS, not on process
        liveness — a settled process is reclaimable (the next pickup
        respawns), and a dead process is by definition not running
        anything (a mid-run crash leaves run_active stale-True, so the
        exited check carries that case). The API's busy flag and
        any_run_active() compute the same predicate."""
        live = self.live.get(session_id)
        if live is None or live.driver is None or live.driver.exited:
            return False
        return live.driver.run_active

    async def ensure_alive(self, session_id: str) -> dict:
        """Panel action `start`: make sure the session's process is up.
        Never starts a run."""
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        live = self.live.get(session_id)
        if live is not None and live.driver is not None and not live.driver.exited:
            return {"alive": True, "respawned": False}
        if not row.session_file:
            return {"alive": False, "respawned": False, "idle_no_transcript": True}
        await self._respawn_until_live(session_id)
        return {"alive": True, "respawned": True}

    # ------------------------------------------------------------------ #
    # transcript fetch (reattach on load)                                 #
    # ------------------------------------------------------------------ #

    def _live_driver(self, session_id: str):
        live = self.live.get(session_id)
        if live is not None and live.driver is not None and not live.driver.exited:
            return live.driver
        return None

    @staticmethod
    def _disk_branch(path: str) -> list[dict[str, Any]]:
        """Blocking disk pass (runs on a worker thread): read the session
        file's entries and walk the active branch. Never touches the
        registry — its sqlite connection is loop-thread-bound."""
        return active_branch(read_entries(path))

    def _row_session_file(self, session_id: str) -> str:
        """The row's current session file ("" when the row is gone or has
        none yet). Loop-thread only — the registry is loop-bound."""
        row = self.cfg.registry.get(session_id)
        return row.session_file if row is not None and row.session_file else ""

    async def _disk_branch_for(self, session_id: str) -> list[dict[str, Any]]:
        """Disk fallback: the active branch of the row's CURRENT file.

        The blocking pass runs on a worker thread, so the loop is free
        while it runs — a fork's swap + orphan unlink (both loop-thread)
        can land there and leave the resolved path stale or gone. The
        row is therefore re-read after each pass and the current file
        read once more if it moved; a vanished orphan is an empty
        branch, never a 500. One re-resolve — a fork storm converges on
        the next fetch. The pre-check yield is load-bearing: the
        to_thread await can complete WITHOUT one (a fast worker finishes
        before wrap_future registers its callback), and a check that
        never yields would read the pre-swap row and pass on the
        abandoned branch."""
        branch: list[dict[str, Any]] | None = []
        for _ in range(2):
            path = self._row_session_file(session_id)
            try:
                branch = await asyncio.to_thread(self._disk_branch, path)
            except OSError:
                branch = None  # the orphan was unlinked mid-read (a fork)
            if branch is None:
                continue
            await asyncio.sleep(0)  # let queued loop work (a fork's swap)
                                    # land before the verification read
            if self._row_session_file(session_id) == path:
                return branch
        return branch if branch is not None else []

    @staticmethod
    def _branch_messages(
        branch: list[dict[str, Any]], want: frozenset[str] = frozenset()
    ) -> list[dict[str, Any]]:
        out = []
        for e in branch:
            if e.get("type") == "compaction":
                # a row, not a message: the branch's position marker for the
                # compaction, carrying its summary (projected like the other
                # bodies). entry_to_message's message-only contract stays
                # untouched
                m: dict[str, Any] | None = {
                    "id": e["id"],
                    "parent_id": e.get("parentId"),
                    "timestamp": e.get("timestamp"),
                    "role": "compaction",
                    "text": "",
                    "thinking": "",
                    "thinking_signature": "",
                    "tool_calls": [],
                    "summary": str(e.get("summary") or ""),
                }
                if e.get("tokensBefore") is not None:
                    m["tokens_before"] = e["tokensBefore"]
            else:
                m = entry_to_message(e)
            if m is not None:
                out.append(m)
        return project_messages(out, want)

    async def fetch_messages(
        self, session_id: str, want: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        """Authoritative active-branch messages (the UI's reattach base):
        pi RPC get_entries with a live process, the session file on disk
        otherwise. Returns {leaf_id, cursor, messages, model} — the model is
        the live process's own, else the branch's last model_change; it rides
        the snapshot, so nothing polls it.

        ``want`` projects the bodies out of the message rows (an empty set
        is the lean snapshot); branch and cursor are unaffected —
        projection changes rendering, never position."""
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        driver = self._live_driver(session_id)
        # cursor FIRST, on BOTH paths: the hub position before the
        # entries read — the disk pass awaits, so a post-read re-read
        # would skip the events published inside it. No hub (never
        # spawned, or released) → 0.
        hub = self.hub(session_id)
        cursor = hub.latest_id if hub is not None else 0
        state_model: Optional[dict[str, Any]] = None
        if driver is not None:
            try:
                # one state read serves both the fork's file sync and the
                # model: the live process is the transcript's authority
                # (DESIGN.md) — its get_state wins over the
                # branch's last switch, a resume pi could not honor having
                # fallen back
                st = await driver.get_state()
                await self._live_sync_file(session_id, driver, st)
                data = await driver.get_entries()
                entries = list(data.get("entries", []))
                leaf_id = data.get("leafId")
                state_model = self._model_ref(st.get("model"))
            except Exception:
                driver = None  # died mid-fetch: disk fallback
        if driver is not None:
            by_id = {e["id"]: e for e in entries}
            chain: list[dict[str, Any]] = []
            seen: set[str] = set()
            cur: dict[str, Any] | None = by_id.get(leaf_id) if leaf_id else None
            while cur is not None and cur["id"] not in seen:
                seen.add(cur["id"])
                chain.append(cur)
                pid = cur.get("parentId")
                cur = by_id.get(pid) if pid else None
            branch = list(reversed(chain))
            model = state_model or self._branch_model(branch)
            live = self.live.get(session_id)
            # refresh only on an answer: a degenerate read (no model in
            # state, none on the branch) must not clobber the row's
            # known model
            if live is not None and live.driver is driver and model is not None:
                live.model = model
            return {
                "leaf_id": leaf_id,
                "cursor": cursor,
                "messages": self._branch_messages(branch, want),
                "model": model,
            }
        branch = await self._disk_branch_for(session_id)
        return {
            "leaf_id": branch[-1]["id"] if branch else None,
            "cursor": cursor,
            "messages": self._branch_messages(branch, want),
            "model": self._branch_model(branch),
        }

    async def retire_after_write(self, session_id: str, driver) -> None:
        """After an accepted write on the live process: re-sync the registry
        and retire orphaned session files (the accepted write is what
        confirms a fork — until it lands the abandoned file stays put)."""
        await self._live_sync_file(session_id, driver)
        self.retire_orphaned_files(session_id)

    def retire_orphaned_files(self, session_id: str) -> int:
        """Delete the session files the registry no longer points at
        (orphaned by a fork). Call only after a write extended the active
        file: an unconfirmed orphan is still recoverable and is reclaimed
        by the grace-bounded sweep anyway. Best-effort; returns the number
        deleted."""
        row = self.cfg.registry.get(session_id)
        if row is None or not row.session_file:
            return 0
        sdir = self.cfg.state.sessions_for(session_id)
        active = os.path.basename(row.session_file)
        try:
            names = os.listdir(sdir)
        except OSError:
            return 0
        swept = 0
        for name in names:
            if name == active or not name.endswith(".jsonl"):
                continue
            try:
                os.unlink(os.path.join(sdir, name))
                swept += 1
            except OSError:
                log.warning("could not delete orphaned session file %s",
                            os.path.join(sdir, name), exc_info=True)
        return swept

    async def gc_blobs(self) -> int:
        """The blob store's reclaim, on the tick (see
        :meth:`app.delivery.blobs.Blobs.gc` for the refcount rule): a
        release's unlink turns into free space without a second bookkeeping
        layer."""
        if self.cfg.delivery is None:
            return 0
        n = await asyncio.to_thread(self.cfg.delivery.gc_blobs, BLOB_GRACE_SEC)
        if n:
            self.usage.invalidate()
        return n

    async def gc_staged(self) -> list[str]:
        """Sweep staged uploads nobody has touched past their TTL. The boot
        sweep only sees what was dead at boot; the tick is where the TTL
        bites for the app's life."""
        if self.cfg.delivery is None:
            return []
        gone = await asyncio.to_thread(self.cfg.delivery.gc_staged)
        if gone:
            self.usage.invalidate()
        return gone

    async def gc_config_versions(self) -> list[str]:
        """Reclaim config versions no session pins and that are neither
        active nor the rollback target (see app.iso.configswap.prune).
        release() already prunes as each session's last lower goes (its
        step 6.5); this tick is the orphan sweeper. Same pin set as the
        release pass: the live rows' versions plus the mounted lowers."""
        pinned = pinned_versions(
            str(self.cfg.state.config),
            self.cfg.registry.pinned_config_versions(),
        )
        res = await asyncio.to_thread(
            prune_config_versions, str(self.cfg.state.config), pinned
        )
        for v, why in res.errors:
            log.warning("config prune %s: %s", v, why)
        if res.pruned:
            log.info("config prune: reclaimed %s", ", ".join(res.pruned))
            self.usage.invalidate()
        return res.pruned

    async def gc_orphaned_files(self) -> int:
        """Sweep orphaned transcripts in sessions past the orphan grace
        (forks never confirmed by a write). Safe with a live process:
        re-sync first so the sweep never touches the file being written.
        Returns the number deleted."""
        cutoff = time.time() - ORPHAN_IDLE_GRACE_SEC
        swept = 0
        for row in self.cfg.registry.list_sessions():
            if row.state != LIVE or row.updated_at > cutoff:
                continue
            driver = self._live_driver(row.id)
            if driver is not None:
                # a live process may sit on a file the registry has not
                # flipped to yet (lazy fork file)
                await self._live_sync_file(row.id, driver)
            swept += self.retire_orphaned_files(row.id)
        if swept:
            log.info("orphan sweep: deleted %d abandoned session file(s)",
                     swept)
        return swept

    async def _sync_session_file(self, session_id: str, driver) -> None:
        """Follow the process's sessionFile after a fork (pi creates the
        new file lazily, on the next write). The abandoned file is NOT
        deleted here — retirement waits for the next accepted write, so an
        unconfirmed fork stays recoverable. The registry must never point
        at a missing file."""
        try:
            st = await driver.get_state()
            new_file = st.get("sessionFile")
            if new_file and os.path.exists(new_file):
                row = self.cfg.registry.get(session_id)
                if row is not None and row.session_file != new_file:
                    self.cfg.registry.set_session_file(session_id, new_file)
        except Exception:
            log.warning("could not sync sessionFile after fork", exc_info=True)

    async def _live_sync_file(
        self, session_id: str, driver, state: dict[str, Any] | None = None
    ):
        """Fetch-time sessionFile sync: pick up the fork's new file on
        any live fetch (and after any accepted write). A caller that
        already holds the process's state passes it in — one get_state,
        not two."""
        try:
            st = state if state is not None else await driver.get_state()
            new_file = st.get("sessionFile")
            if new_file and os.path.exists(new_file):
                row = self.cfg.registry.get(session_id)
                if row is not None and row.session_file != new_file:
                    self.cfg.registry.set_session_file(session_id, new_file)
                    return new_file
        except Exception:
            pass
        row = self.cfg.registry.get(session_id)
        return row.session_file if row else None

    async def fork(self, session_id: str, entry_id: str) -> dict[str, Any]:
        """Fork from a previous user message. Dead process ⇒ respawn
        first, then the RPC. An extension-canceled fork passes `cancelled`
        through: nothing is synced (nothing can be orphaned)."""
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        await self.ensure_alive(session_id)
        driver = self._live_driver(session_id)
        if driver is None:
            raise RuntimeError("session has no transcript to fork from")
        out = await driver.fork(entry_id)
        if not out.get("cancelled"):
            await self._sync_session_file(session_id, driver)
        return out

    # ------------------------------------------------------------------ #
    # naming (the human's word, or a fork that names it)                  #
    # ------------------------------------------------------------------ #

    def set_display_name(self, session_id: str, name: str) -> dict[str, Any]:
        """The human names the session: the registry marks the row named
        (the auto-namer never overrides a human's word) and the stream
        carries the change — no polling anywhere."""
        row = self.cfg.registry.get(session_id)
        if row is None or row.state == FREE:
            raise KeyError(session_id)
        # the human's word settles on the same shape and size a create-time
        # name must (naming.settled_name); the registry normalizes on write
        # too, so what the checks saw and the event carries is what lands
        name = naming.settled_name(name)
        self.cfg.registry.set_display_name(session_id, name, user=True)
        self.events.add(session_id, "session_renamed", name)
        return {"display_name": name, "named": True}

    async def request_autoname(self, session_id: str) -> dict[str, Any]:
        """The user has left a session they never named: a forked, ephemeral
        agent (naming.py) names it from the transcript's opening — the task
        never rides the session's own process. Advisory and idempotent: the
        row's named flag (the auto-namer settles it, so a session is named
        once) dedupes the ask, and asks that arrive while the pump is busy
        QUEUE — a busy namer delays a naming, it never drops one. A failure
        is a log line, never an error the caller sees."""
        if self.shutting_down:
            # the pump would exit on its own guard and clear the queue: an
            # ask answered "scheduled" here is work scheduled to be dropped
            raise RuntimeError("app is shutting down")
        row = self.cfg.registry.get(session_id)
        if row is None or row.state not in (ALLOCATED, LIVE):
            # anything past LIVE is on its way out (release is the one cleanup
            # path): the ask answers 404 rather than scheduling work that the
            # state guard in the pump would silently drop
            raise KeyError(session_id)
        if row.named:
            return {"scheduled": False, "named": True}
        scheduled = False
        if session_id not in self._namer_queue and self._namer_sid != session_id:
            self._namer_queue[session_id] = None
            scheduled = True
        if self._namer is None or self._namer.done():
            self._namer = asyncio.create_task(self._autoname_pump())
        return {"scheduled": scheduled, "named": False}

    async def _autoname_pump(self) -> None:
        """The naming queue's single worker: one run at a time, in ask order,
        until the queue drains. A failed run is re-queued — a transient
        router failure names the session on the retry instead of losing the
        ask. The pump survives the cancel of ITS attempt (a release killing
        the in-flight run) AND a pump-side fault: a fault counts as that
        run's failure and the loop keeps working. The queue is cleared
        whenever the pump ends — on a normal drain it is already empty; the
        only exit that can strand asks is shutdown cancellation, and
        shutdown refuses new asks first."""
        try:
            while self._namer_queue and not self.shutting_down:
                sid = next(iter(self._namer_queue))  # oldest ask first
                self._namer_queue.pop(sid)
                self._namer_sid = sid
                attempt: Optional[asyncio.Task] = None
                try:
                    attempt = asyncio.create_task(self._autoname_attempt(sid))
                    self._namer_attempt = attempt
                    outcome = await attempt
                except asyncio.CancelledError:
                    if attempt is None or not attempt.cancelled():
                        raise  # the pump's own cancellation (shutdown)
                    outcome = "cancelled"  # the attempt died (release): move on
                except Exception:
                    # the attempt catches Exception itself — what reaches
                    # here is a pump-side fault. Count it as the run's
                    # failure and keep the pump alive: the queue outlives
                    # every death but its own.
                    log.warning("autoname step failed for %s", sid, exc_info=True)
                    outcome = "failed"
                finally:
                    self._namer_attempt = None
                if outcome == "failed" and sid not in self._namer_queue:
                    self._namer_queue[sid] = None
        finally:
            # a normal drain reaches here with an empty queue; the only
            # non-empty clear is shutdown cancellation (asks are refused
            # from that point on, so nothing is stranded)
            self._namer = None
            self._namer_sid = None
            self._namer_queue.clear()

    async def _autoname_attempt(self, session_id: str) -> str:
        """One naming run: the excerpt from the transcript's own authority
        (the live process while it lives, the file when it is dead), one
        namer conversation against the session's OWN agent dir, and
        the name applied only while the row is still unnamed — a human may
        have named it while the model answered. Returns the run's outcome
        for the pump: "named", "failed" (retry-worthy), "skipped" (the row
        moved on or got its name — never retried), or "no_exchange" (nothing
        to name YET — the next ask retries)."""
        try:
            row = self.cfg.registry.get(session_id)
            if row is None or row.state not in (ALLOCATED, LIVE) or row.named:
                return "skipped"
            messages = (await self.fetch_messages(session_id)).get("messages", [])
            excerpt = naming.build_excerpt(messages)
            if excerpt is None:
                return "no_exchange"  # nothing to name yet; the next ask retries
            row = self.cfg.registry.get(session_id)
            if row is None or row.state not in (ALLOCATED, LIVE) or row.named:
                return "skipped"
            sp = SessionMountPaths.for_session(session_id, str(self.cfg.state.scratch))
            home = SLOT_HOME.format(slot=row.slot)
            launch = build_namer_launch(
                node_bin=self.cfg.pi.node_bin,
                cli_js=str(self.cfg.pi.cli_js),
                home=home,
                user=row.slot,
                # the session's OWN agent dir — the writable overlay its
                # process lives in, NEVER the config lower: pi needs a
                # writable agent dir (settings lock, catalog-refresh state)
                # and the lower is read-only — pointed at it, the models
                # file errors out and every naming dies with "no models"
                agent_dir=sp.agent_dir,
                omnissiah_api_key=self.cfg.api_key,  # env-only, like every line
            )
            title = await naming.run_namer(
                launch,
                naming.build_prompt(excerpt),
                ident=slot_identity(row.slot),
                cwd=home,
            )
            if title is None:
                return "failed"
            if self.cfg.registry.set_display_name(session_id, title, user=False):
                self.events.add(session_id, "session_renamed", title)
                log.info("session %s: auto-named %r", session_id, title)
                return "named"
            return "skipped"  # a human named it mid-run: the ask is done
        except Exception:
            log.warning("autoname failed for %s", session_id, exc_info=True)
            return "failed"

    def _eviction_order(self, rows: list[SessionRow]) -> list[tuple[SessionRow, tuple[int, int]]]:
        """Candidates sorted by what releasing them would free (largest
        first), least recently active among equals.

        Deduped within a session; bytes a session shares with another are
        counted for both, which is optimistic for ordering and never a reason
        to skip a candidate — the volume's own meter, not this estimate,
        decides when the pass stops.
        """
        st = self.cfg.state
        scored = [
            (
                row,
                area_footprint(
                    (
                        st.inbox_for(row.id),
                        st.outbox_for(row.id),
                        st.staging_for(row.id),
                        st.scratch_for(row.id),
                        st.sessions_for(row.id),
                    )
                ),
            )
            for row in rows
        ]
        scored.sort(key=lambda it: (-it[1][1], it[0].last_activity))
        return scored

    def _disk_near_full(self) -> bool:
        try:
            st = os.statvfs(self.cfg.state.scratch)
        except OSError:
            return False
        total = st.f_blocks * st.f_frsize
        if total == 0:
            return False
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        return (used / total) >= DISK_PRESSURE_FRACTION

    async def _release_oldest_for_pressure(self) -> bool:
        """Slot pressure: release the oldest non-stable session with no
        run in flight. Empty candidate set ⇒ False (the start is
        refused)."""
        owned = set(self.cfg.pool.slots)
        candidates = sorted(
            (
                r
                for r in self.cfg.registry.list_sessions()
                if r.state in (ALLOCATED, LIVE) and r.slot in owned
                and not r.stable and not self._run_in_flight(r.id)
            ),
            key=lambda r: r.last_activity,
        )
        if not candidates:
            return False
        res = await self.release(candidates[0].id, reason="slot pressure")
        return res.released

    # ------------------------------------------------------------------ #
    # release                                                             #
    # ------------------------------------------------------------------ #

    def _drop_session_state(self, session_id: str) -> None:
        """Drop the session's in-memory state at a terminal transition. The
        hub is closed, not just popped, so in-flight streams end now.
        Never call this from idle-kill: pickup respawns and clients
        re-attach to the same hub."""
        hub = self._hubs.pop(session_id, None)
        if hub is not None:
            hub.close()
        browser_pool.forget(session_id)
        self._frames_wanted.discard(session_id)
        cast = self._casts.pop(session_id, None)
        if cast is not None:
            # sync request: the task exits when the browser it watched dies
            # (release kills that uid seconds later), and the frames go with it
            cast.request_stop()
            # the same bookkeeping as the watchdog's reap: a stopped cast still
            # carries its own task, so nothing is GC'd while it exits
            self._cast_graveyard.add(cast)
        self._handoff_seen.pop(session_id, None)
        self.files.forget(session_id)
        self.usage.invalidate()
        for which in PROBES:
            self._probe_cache.pop((session_id, which), None)

    async def release(self, session_id: str, *, reason: str = "user close") -> Any:
        """Concurrent-release idempotency in front of the single cleanup
        path: a second release for a session whose release is already in
        flight does NOT re-enter release_session — it shares the in-flight
        task and gets the same outcome. The shared task is shielded: one
        caller disconnecting — or a GC tick being cancelled — never
        cancels the cleanup the other callers are waiting for. A release
        of an already-FREE row is an idempotent no-op: a late racer (or
        the fatal-spawn release behind a completed release) must not
        InvalidTransition on the terminal row."""
        task = self._release_tasks.get(session_id)
        if task is not None and not task.done():
            return await asyncio.shield(task)
        task = asyncio.get_running_loop().create_task(
            self._release(session_id, reason=reason)
        )
        self._release_tasks[session_id] = task
        task.add_done_callback(lambda t: self._release_task_done(session_id, t))
        return await asyncio.shield(task)

    def _release_task_done(self, session_id: str, task: "asyncio.Task") -> None:
        """Drop a finished in-flight release entry. The identity check
        matters: a FRESH release may have registered a newer task before
        this callback ran. A failed task is recorded here: a caller whose
        await was cancelled never surfaces it, and without the record it
        would surface at GC."""
        if self._release_tasks.get(session_id) is task:
            del self._release_tasks[session_id]
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                log.error("release %s failed: %r", session_id, exc)

    async def _release(self, session_id: str, *, reason: str = "user close") -> Any:
        # a naming run in flight for THIS session dies with it (release is
        # the one cleanup path: the attempt's cancel kills the child instead
        # of the run outliving the sweep of its slot). Only the attempt dies
        # — the pump keeps the queue for the sessions still waiting. A queued
        # ask for the released session is dropped: its row will never name.
        if self._namer_sid == session_id and self._namer_attempt is not None:
            self._namer_attempt.cancel()
        self._namer_queue.pop(session_id, None)
        row = self.cfg.registry.get(session_id)
        if row is None:
            raise KeyError(session_id)
        if row.state == FREE:
            # already released: idempotent no-op, not a FREE→DRAINING
            # InvalidTransition (a stuck DRAINING row must still reach
            # release_session — it is the operator's retry path)
            return ReleaseOutcome(session_id=session_id, slot=row.slot,
                                  released=False, quarantined=False)
        if row.slot not in self.cfg.pool.slots:
            # off-pool slot: refuse with the typed error the API maps to 4xx
            raise SlotOutsidePool(session_id, row.slot)
        live = self.live.get(session_id)
        slot = self.cfg.pool.get(row.slot)
        # the scratch layout is pure path arithmetic, so a release with NO
        # live entry still meets every mount the table shows under
        # scratch/<sid> (the teardown record is the table, not the entry)
        sp = live.sp if live is not None else SessionMountPaths.for_session(
            session_id, str(self.cfg.state.scratch))
        try:
            await self.sweep_learnings(session_id, self._slot_uid(row.slot))
        except Exception:
            # the queue's last chance to catch the ledger — but a failed
            # ingest must never block the one cleanup path
            log.exception("learning ingest before release failed")
        # the ledger goes with the session: the ingest map must not keep
        # its stamp for a sid that will never be swept again
        self.learnings.forget_staged(session_id)
        outcome = await release_session(
            session_id=session_id,
            slot=slot,
            state=self.cfg.state,
            pool=self.cfg.pool,
            hooks=self.hooks,
            sp=sp,
            driver=live.driver if live else None,
            reason=reason,
        )
        if live:
            if live.driver is not None:
                try:
                    await live.driver.close()
                except Exception:
                    pass
            self.live.pop(session_id, None)
        self._drop_session_state(session_id)
        return outcome


# ---------------------------------------------------------------------- #
# helpers                                                                 #
# ---------------------------------------------------------------------- #


def planted_extensions(sp: SessionMountPaths) -> tuple[str, ...]:
    """Extension files sitting in the session's own agent dir (pi's discovery
    rule, one level deep). No line loads them (every session carries
    --no-extensions)."""
    names: list[str] = []
    ext_dir = Path(sp.agent_dir) / "extensions"
    if ext_dir.is_dir():
        for entry in sorted(ext_dir.iterdir()):
            if entry.is_file() and entry.suffix in (".ts", ".js"):
                names.append(f"agent:{entry.name}")
            elif entry.is_dir() and (entry / "index.ts").exists():
                names.append(f"agent:{entry.name}/")
            elif entry.is_dir() and (entry / "package.json").exists():
                names.append(f"agent:{entry.name}/")
    return tuple(names)


def _new_session_id() -> str:
    import uuid

    return str(uuid.uuid4())


def transcript_unsettled(path: str) -> bool:
    """The transcript's last run never completed (crash signature): an
    empty assistant message, a dangling tool call, or a tool result with
    no following assistant message (pi's stdin-EOF shutdown aborts the
    in-flight run). An empty transcript is also unsettled."""
    import json as _json

    last_message: dict | None = None
    try:
        # a planted link must not make root read a root-readable target at
        # boot: tampered = unsettled
        if stat.S_ISLNK(os.lstat(path).st_mode):
            return True
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = _json.loads(line)
                except _json.JSONDecodeError:
                    continue  # torn tail line: conservatively unsettled
                if rec.get("type") == "message":
                    last_message = rec
    except OSError:
        return False  # no readable transcript: nothing to judge
    if last_message is None:
        return True
    msg = last_message.get("message", {})
    if msg.get("role") != "assistant":
        return True  # dangling user prompt / tool result
    content = msg.get("content") or []
    if isinstance(content, str):
        return not content.strip()
    has_text = any(
        isinstance(p, dict) and p.get("type") == "text" and str(p.get("text", "")).strip()
        for p in content
    )
    return not has_text


def _config_version_of(lower_dir: str) -> str:
    return Path(lower_dir).name


def _lower_for_version(config_root: str, version: str) -> str | None:
    p = Path(config_root) / version
    return str(p) if p.is_dir() else None


async def _probe_command(driver: PiSession, which: str) -> Any:
    if which == "messages":
        return await driver.get_messages()
    if which == "stats":
        return await driver.get_session_stats()
    raise ValueError(f"unknown probe {which}")
