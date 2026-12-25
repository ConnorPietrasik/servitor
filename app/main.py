"""The servitor app entry: the HTTP/SSE API on the one published port
(uvicorn), with the JSON-over-stdio protocol kept behind ``--stdio``
(crash drill + lifecycle regression tests use it). The front door is
thin: the same Lifecycle object in both modes.

Protocol (stdio mode): one JSON object per line on stdin/stdout:

    {"id": 1, "cmd": "start_session", "args": {"display_name": "x"}}
    -> {"id": 1, "ok": true, "result": {...}}

Commands: start_session (display_name?, preset? xor capabilities? + prompt?),
prompt, settle, steer, follow_up, abort, list_sessions, list_capabilities,
session_capabilities, probe, release, events, idle_kill_tick, gc_tick,
boot_report, shutdown, exit.

CLI (env contract wins for keys — the key rides env only, never argv;
bind/port likewise, from SERVITOR_BIND/SERVITOR_PORT in HTTP mode):

    python -m app.main --state ROOT --config-src DIR [--router-url URL]
        --pi-node BIN --pi-cli JS --pi-ext DIR --pi-write-prose DIR --toolkit DIR
        [--slots slot1,slot2] [--api-key-env OMNISSIAH_API_KEY]
        [--exa-key-env EXA_API_KEY]
        [--idle-kill-sec N] [--shutdown-grace-sec N]
        [--gc-idle-days N] [--gc-interval-sec N]
        [--baseline-ext NAME ...] [--stdio]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from app.delivery.service import Delivery
from app import caps
from app.env import ConfigError, deployment_env, deployment_ints, drain_grace_secs
from app.iso.browser import BrowserPorts, ensure_golden
from app.iso.configswap import active_version, next_version, require_active_dir, stage_and_swap
from app.iso.layout import SLOT_NAMES, state_paths
from app.iso.slots import SlotPool
from app.lifecycle import Lifecycle, LifecycleConfig, PiInstall
from app.registry import Registry

log = logging.getLogger("servitor.app")


def _stage_config(config_root: str, config_src: str, router_url: str | None) -> str | None:
    """Stage a config version if none is active yet (boot from scratch).
    Mirrors deploy/sync.sh: stage + swap; the active pointer is the truth.
    The staging copy lives OUTSIDE config_root and is never left behind.
    """
    if active_version(config_root):
        return None
    stage = Path(config_root).parent / f"cfgsrc-{next_version(config_root)}"
    shutil.copytree(config_src, stage)
    if router_url:
        models_path = stage / "models.json"
        models = json.loads(models_path.read_text())
        for prov in models.get("providers", {}).values():
            prov["baseUrl"] = router_url
        models_path.write_text(json.dumps(models, indent=2))
    try:
        return stage_and_swap(config_root, str(stage))
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _browser_ports() -> BrowserPorts:
    """The per-slot port bases (env-only; validated to leave room for the
    pool). The pool is inert until a session asks for a browser."""
    ints = deployment_ints()
    return BrowserPorts(
        cdp_base=ints["SERVITOR_BROWSER_CDP_PORT_BASE"],
        vnc_base=ints["SERVITOR_BROWSER_VNC_PORT_BASE"],
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="servitor")
    p.add_argument("--state", required=True, help="state volume root")
    p.add_argument("--config-src", required=True, help="agent config source dir")
    p.add_argument("--router-url", default=None, help="test only: mock router base URL")
    # guest unit (EnvironmentFile) passes these via env; CLI wins
    _dep = deployment_env()
    p.add_argument("--pi-node", default=_dep["SERVITOR_PI_NODE_BIN"])
    p.add_argument("--pi-cli", default=_dep["SERVITOR_PI_CLI_JS"])
    p.add_argument("--pi-ext", default=_dep["SERVITOR_PI_EXT_DIR"])
    p.add_argument("--pi-write-prose", default=_dep["SERVITOR_PI_WRITE_PROSE_DIR"])
    p.add_argument("--toolkit", default=_dep["SERVITOR_TOOLKIT_DIR"] or "/opt/toolkit")
    p.add_argument("--gen-base-url", default=_dep["SERVITOR_GEN_BASE_URL"],
                   help="the panel machine gen surface (default: SERVITOR_GEN_BASE_URL; "
                        "None/empty = media gen disabled)")
    p.add_argument("--slots", default=",".join(SLOT_NAMES))
    p.add_argument("--api-key-env", default="OMNISSIAH_API_KEY")
    p.add_argument("--exa-key-env", default="EXA_API_KEY")
    p.add_argument("--idle-kill-sec", type=float, default=3600.0)
    p.add_argument("--shutdown-grace-sec", type=float, default=None,
                   help="abort-then-drain grace, seconds (default: "
                        "SERVITOR_DRAIN_GRACE_SECS, else 90; strictly < "
                        "the unit's TimeoutStopSec)")
    p.add_argument("--gc-idle-days", type=float, default=14.0)
    p.add_argument("--gc-interval-sec", type=float, default=300.0)
    p.add_argument("--baseline-ext", action="append", default=[])
    p.add_argument("--registry", default=None, help="registry db path (default <state>/registry.db)")
    p.add_argument("--stdio", action="store_true", help="JSON-over-stdio front door")
    # the update mechanism (host sync/update write the flag; the tick applies)
    p.add_argument("--update-pending-path", default=None,
                   help="default <state>/update-pending.json; empty string disables")
    p.add_argument("--restart-cmd", default="systemctl:restart:servitor",
                   help="colon-separated restart command")
    p.add_argument("--doctor-cmd", default=None, help="colon-separated doctor command")
    args = p.parse_args(argv)
    if not args.pi_node or not args.pi_cli:
        p.error("--pi-node and --pi-cli required (CLI or SERVITOR_PI_NODE_BIN/SERVITOR_PI_CLI_JS)")
    # normalise here, not where the pool is built: an emptied selection must
    # die before ensure_golden/_stage_config have touched any state
    args.slots = tuple(s.strip() for s in args.slots.split(",") if s.strip())
    if not args.slots:
        p.error("--slots must name at least one slot (comma-separated)")
    if not args.baseline_ext:
        # the image-bundled extensions ARE the baseline: without this
        # fallback every spawn's own -e mounts are reported as drift (the
        # doctor's probe has the identical fallback)
        args.baseline_ext = [Path(p).name for p in (args.pi_ext, args.pi_write_prose) if p]
    if args.shutdown_grace_sec is None:
        args.shutdown_grace_sec = float(drain_grace_secs())
    if args.update_pending_path is None:
        args.update_pending_path = f"{args.state}/update-pending.json"
    return args


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.http_server = None  # the uvicorn Server (HTTP mode; the stop path needs it)
        self.browser_restore = None  # the off-startup browser re-raise (HTTP door)
        self.state = state_paths(args.state)
        golden_note = ensure_golden(self.state)
        if golden_note:
            log.info("golden browser profile: %s", golden_note)
        # the config stages BEFORE the registry opens: a boot from scratch
        # has no active version yet, and the capability catalogue lives in
        # the config
        staged = _stage_config(self.state.config, args.config_src, args.router_url)
        if staged:
            log.info("staged config version %s at boot", staged)
        self.registry = Registry(args.registry or f"{args.state}/registry.db")
        self.pool = SlotPool(args.slots)
        self.delivery = Delivery(args.state)
        self.lc = Lifecycle(
            LifecycleConfig(
                state=self.state,
                pool=self.pool,
                registry=self.registry,
                pi=PiInstall(node_bin=args.pi_node, cli_js=args.pi_cli, ext_path=args.pi_ext, write_prose_path=args.pi_write_prose),
                api_key=os.environ.get(args.api_key_env, ""),
                exa_key=os.environ.get(args.exa_key_env) or None,
                gen_base_url=args.gen_base_url or None,
                browser_ports=_browser_ports(),
                toolkit_dir=args.toolkit,
                baseline_extensions=tuple(args.baseline_ext),
                idle_kill_sec=args.idle_kill_sec,
                shutdown_grace_sec=args.shutdown_grace_sec,
                gc_idle_days=args.gc_idle_days,
                gc_interval_sec=args.gc_interval_sec,
                delivery=self.delivery,
                update_pending_path=args.update_pending_path or None,
                restart_cmd=tuple(c for c in args.restart_cmd.split(":") if c) or None,
                doctor_cmd=tuple(c for c in args.doctor_cmd.split(":") if c) if args.doctor_cmd else None,
            )
        )

    async def reconcile(self) -> None:
        # first thing each front door does, inside its loop: the boot
        # pass blocks (proc scans, table reads) and runs in threads
        self.boot_report = await self.lc.boot_reconcile()

    async def handle(self, cmd: str, args: dict) -> object:
        lc = self.lc
        if cmd == "start_session":
            # the stdio door has no pydantic: the HTTP door's shapes are
            # enforced here, or a bare string reads as a set of characters
            for key in ("preset", "prompt"):
                if args.get(key) is not None and not isinstance(args[key], str):
                    raise ValueError(f"{key} must be a string or absent")
            choice = args.get("capabilities")
            if choice is not None and (
                not isinstance(choice, list)
                or not all(isinstance(c, str) for c in choice)
            ):
                raise ValueError("capabilities must be a list of capability ids")
            return await lc.start_session(
                args.get("display_name"),
                preset=args.get("preset"),
                capabilities=args.get("capabilities"),
                prompt=args.get("prompt"),
            )
        if cmd == "list_capabilities":
            lower = await asyncio.to_thread(
                require_active_dir, str(self.state.config))
            cat, prompts = await asyncio.gather(
                asyncio.to_thread(caps.load, lower),
                asyncio.to_thread(caps.prompt_names, lower),
            )
            # the registry's sqlite connection is pinned to THIS thread
            # (one event loop owns it) — never hand a query to a worker
            presets = self.registry.list_presets()
            return {
                "config_version": active_version(str(self.state.config)),
                # the ONE picker shape, shared with the HTTP door
                **caps.picker_payload(cat, prompts, presets),
            }
        if cmd == "session_capabilities":
            row = self.registry.get(args["session_id"])
            if row is None:
                raise KeyError(args["session_id"])
            return await asyncio.to_thread(lc.capabilities_of, row)
        if cmd == "prompt":
            return {"disposition": await lc.prompt(args["session_id"], args["text"])}
        if cmd == "settle":
            sid = args["session_id"]
            live = lc.live.get(sid)
            if live is None or live.driver is None:
                return {"aborted": False, "no_process": True}
            st = await live.driver.get_state()
            run_active = bool(
                st.get("isStreaming") or st.get("isCompacting")
                or st.get("pendingMessageCount", 0) > 0
            )
            if not run_active:
                # 'settle' = wait until idle: already idle ⇒ return at once
                # (a waiter installed after the fact would hang)
                return {"aborted": bool(live.driver.last_settled_aborted),
                        "already_settled": True}
            fut = live.driver.settle_waiter()
            return {"aborted": await fut, "already_settled": False}
        if cmd == "steer":
            live = lc.live.get(args["session_id"])
            return {"disposition": await live.driver.steer(args["text"])}
        if cmd == "follow_up":
            live = lc.live.get(args["session_id"])
            return {"disposition": await live.driver.follow_up(args["text"])}
        if cmd == "abort":
            live = lc.live.get(args["session_id"])
            await live.driver.abort()
            return {"ok": True}
        if cmd == "commands":
            live = lc.live.get(args["session_id"])
            names = [c.get("name") for c in await live.driver.get_commands()]
            return {"commands": names}
        if cmd == "list_sessions":
            rows = self.registry.list_sessions()
            return {
                "sessions": [
                    {
                        "id": r.id,
                        "display_name": r.display_name,
                        "slot": r.slot,
                        "state": r.state,
                        "stable": r.stable,
                        "capabilities": r.capabilities.to_json(),
                        "browser": r.browser,
                        "interrupted": r.interrupted,
                        "session_file": r.session_file,
                        "config_version": r.config_version,
                        "update_waiting": r.update_waiting,
                        "new_extensions": list(r.new_extensions),
                        "last_activity": r.last_activity,
                        "live_process": r.id in lc.live
                        and lc.live[r.id].driver is not None
                        and not lc.live[r.id].driver.exited,
                    }
                    for r in rows
                ]
            }
        if cmd == "probe":
            return {"result": await lc.probe(args["session_id"], args.get("which", "messages"))}
        if cmd == "release":
            out = await lc.release(args["session_id"], reason=args.get("reason", "user close"))
            return {
                "released": out.released,
                "quarantined": out.quarantined,
                "errors": out.errors,
                "config_pruned": out.config_pruned,
            }
        if cmd == "set_stable":
            self.registry.set_stable(args["session_id"], bool(args.get("stable", True)))
            return {"ok": True}
        if cmd == "events":
            return {"items": self.lc.events.items(args.get("since", 0.0))}
        if cmd == "idle_kill_tick":
            return {"killed": await lc.idle_kill_tick()}
        if cmd == "gc_tick":
            return {"released": await lc.gc_tick()}
        if cmd == "update_tick":
            return await lc.update_tick() or {"no_flag": True}
        if cmd == "boot_report":
            return {"boot_reconciled": self.boot_report}
        if cmd == "shutdown":
            await lc.shutdown(cause=args.get("cause", "app stop"))
            return {"ok": True}
        if cmd == "exit":
            await lc.shutdown(cause=args.get("cause", "app stop"))
            return {"ok": True}
        raise ValueError(f"unknown command {cmd}")

    async def run(self) -> None:
        await self.reconcile()
        self.lc.start_gc()
        self.lc.start_update_tick()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
        while True:
            line = await reader.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                self._send({"ok": False, "error": f"bad json: {e}"})
                continue
            mid = msg.get("id")
            try:
                result = await self.handle(str(msg.get("cmd", "")), msg.get("args", {}))
                self._send({"id": mid, "ok": True, "result": result})
            except Exception as e:
                log.exception("command %s failed", msg.get("cmd"))
                self._send({"id": mid, "ok": False, "error": f"{type(e).__name__}: {e}"})
            if str(msg.get("cmd", "")) in ("shutdown", "exit"):
                break

    def _send(self, obj: dict) -> None:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    async def run_http(self) -> None:
        """Front door: uvicorn on SERVITOR_BIND:SERVITOR_PORT
        (env-only, no defaults). The fastapi/uvicorn imports are lazy:
        the stdio front door runs without them."""
        await self.reconcile()
        import uvicorn

        from app.api.app import build_app
        from app.api.sse import ring_cap
        from app.env import load_http_config

        env = dict(os.environ)
        cfg = load_http_config(env, root=self.args.state)
        # the published port and the browser pool's loopback pairs must not
        # share a port: uvicorn binds first and the first x11vnc then dies on
        # a port the app owns (a viewer failure the human cannot fix from
        # inside the session)
        ports = self.lc.cfg.browser_ports
        if ports is not None:
            for base, name in ((ports.cdp_base, "CDP"), (ports.vnc_base, "VNC")):
                if base + 1 <= cfg.port <= base + 16:
                    raise ConfigError(
                        f"SERVITOR_PORT {cfg.port} falls in the browser pool's "
                        f"{name} range {base + 1}..{base + 16}"
                    )
        # per-hub memory policy (default 50 MB); hubs are lazy, so wiring
        # it now is before any of them exists
        self.lc.cfg.sse_ring_bytes = cfg.sse_ring_bytes
        # the guest unit passes only --state/--config-src: without this the
        # CLI defaults would silently win over the env file
        self.lc.cfg.gc_idle_days = cfg.gc_idle_days
        self.lc.cfg.idle_kill_sec = cfg.idle_kill_sec
        self.lc.cfg.files_sweep_sec = cfg.files_sweep_sec
        self.lc.cfg.stable_grace_sec = cfg.stable_grace_sec
        self.lc.files.grace = float(cfg.stable_grace_sec)
        # the global stream's hub was minted at Lifecycle init, before this
        # env value could land on cfg (session hubs are lazy and read it
        # fresh) — re-apply the cap there
        self.lc.global_hub.cap = ring_cap(cfg.sse_ring_bytes)
        # start_update_tick is idempotent; the ASGI lifespan starts the GC
        self.lc.start_update_tick()
        asgi = build_app(self, cfg)
        server = uvicorn.Server(
            uvicorn.Config(
                asgi,
                host=cfg.bind,
                port=cfg.port,
                log_level="info",
                lifespan="on",
                timeout_keep_alive=75,
                # backstop for the 'waiting for connections' phase: normal
                # stop closes every SSE hub at SIGTERM (the stop path) and
                # the drain that follows (lifecycle.shutdown) is the budget.
                # This fires only for a connection that survives the hub
                # close — a bug — so it stays small.
                timeout_graceful_shutdown=20.0,
            )
        )
        # the stop path (app.py's lifespan) needs the server to set
        # should_exit; stash it before serve() installs its handlers
        self.http_server = server
        await server.serve()


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")
    args = parse_args(argv)
    app = App(args)
    try:
        if args.stdio:
            asyncio.run(app.run())
        else:
            asyncio.run(app.run_http())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
