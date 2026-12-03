"""Servitor environment contract — the single source for env var names.

Every env var the app reads is named in `.env.example`, and nothing
hardcodes an address/port/path. This module is the one place env vars are
read; app code goes through :class:`Config` and never touches
``os.environ`` directly (the gate AST-scans for violations).

Addresses, ports, and subnets have no defaults: they come from the env
file, full stop. The state-volume root is NOT env: the guest unit passes
it as the --state flag.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

# Every env var the app (and the deploy scripts it drives) reads, exactly
# once. test/check_contract.py asserts ENV_NAMES + HOST_DEPLOY_ENV_NAMES
# (disjointly) equals the names in .env.example.
ENV_NAMES: tuple[str, ...] = (
    # machine credentials (the only secrets; env-only)
    "OMNISSIAH_API_KEY",
    "EXA_API_KEY",  # search extension key; env-first in pi-web-access
    # network contract (the edge is the gate; the credential is its proof)
    "SERVITOR_BIND",
    "SERVITOR_PORT",
    "SERVITOR_EDGE_KEY",  # unset/empty = gate off (dev/standalone)
    "SERVITOR_EDGE_SUBNET",
    "SERVITOR_OPS_SUBNET",
    "SERVITOR_BROWSER_ORIGIN",  # the one origin allowed to use the API from a browser (CORS)
    # lifecycle / delivery (ops parameters, never capability caps)
    "SERVITOR_GC_IDLE_DAYS",
    "SERVITOR_IDLE_KILL_SEC",  # settled-process reclaim: kill threshold (default 1 h)
    "SERVITOR_DRAIN_GRACE_SECS",
    "SERVITOR_HEARTBEAT_SECS",
    "SERVITOR_SSE_RING_BYTES",  # per-session SSE delivery cap (memory bound; default 50 MB)
    "SERVITOR_FILES_SWEEP_SEC",  # watched-outbox sweep (deltas to the UI; no client polling)
    "SERVITOR_STABLE_GRACE_SEC",  # mtime age after which an artifact is 'stable'
    # version selections (version FLOORS — deploy/update.sh floats them in-major)
    "SERVITOR_PI_VERSION",
    "SERVITOR_PI_WEB_ACCESS_VERSION",
    "SERVITOR_PI_WRITE_PROSE_VERSION",  # the write_prose extension (a 0.x floor: in-major floats across its minors, like the extension)
    "SERVITOR_PLAYWRIGHT_CLI_VERSION",  # the browser CLI (a 0.x floor: in-major floats across its minors, like the extension)
    # browser pool (loopback endpoints, one pair per slot; NEVER published)
    "SERVITOR_BROWSER_CDP_PORT_BASE",  # slot i answers CDP on base+i, loopback only
    "SERVITOR_BROWSER_VNC_PORT_BASE",  # slot i serves the viewer on base+i, loopback only
    # deployment layout (absolute paths; the guest unit passes them via the
    # EnvironmentFile — never resolved from PATH at runtime)
    "SERVITOR_PI_NODE_BIN",  # absolute node binary
    "SERVITOR_PI_CLI_JS",  # absolute pi CLI entry
    "SERVITOR_PI_EXT_DIR",  # absolute pi-web-access package dir (sync-owned)
    "SERVITOR_PI_WRITE_PROSE_DIR",  # absolute pi-write-prose package dir (sync-owned)
    "SERVITOR_TOOLKIT_DIR",  # absolute toolkit dir (RO overlay lower)
    "SERVITOR_GEN_BASE_URL",  # the panel machine gen surface (…/machine/gen); env-only relay to the pi subprocesses
    "SERVITOR_DOCTOR_CWD",  # cwd for the doctor command (the app tree)
)

# Host-side deploy names — read ONLY by the host deploy scripts and the
# guest image build, never by the app. They live in .env.example (the
# complete record of the host .env) but are outside the app contract on
# purpose — the gate asserts they stay disjoint from ENV_NAMES.
HOST_DEPLOY_ENV_NAMES: tuple[str, ...] = (
    "SERVITOR_VM_IP",  # the VM's edge address (ssh target; baked into the image)
    "SERVITOR_HOST_BRIDGE_IP",  # host edge-bridge IP; the guest firewall admits 22 from its /32
    "SERVITOR_DNS_UPSTREAM",  # guest public DNS upstreams (baked into the image)
    "SERVITOR_PULL_DIR",  # host directory `make pull` mirrors the kept shelf into
    # update-run knobs (deploy/update.sh only; empty in .env = its header default):
    "UPDATE_DOCTOR",
    "IMAGE_MAX_AGE_DAYS",
    "SHUTDOWN_TIMEOUT",
)

# Test-scoped names — read ONLY by the test suites (scratch roots, the
# parent test's selection into the netns child, the mock server port).
# Never the app, never the host .env, never in .env.example; the gate
# asserts every test/ read is contracted or in this tuple, and that this
# tuple stays disjoint from the contracted set.
TEST_SCOPED_ENV_NAMES: tuple[str, ...] = (
    "SERVITOR_TEST_ROOT",
    "PI_PREFIX",
    "EXT_PREFIX",
    "WP_PREFIX",
    "PORT",
)


class ConfigError(RuntimeError):
    """A required env var is missing or malformed (fail closed)."""

@dataclass(frozen=True)
class Config:
    """Validated runtime configuration. Immutable after load."""

    # network contract
    bind: str  # ingress address; no default — env-only
    port: int  # the one published port; no default — env-only
    edge_key: str | None  # None/empty = gate off (dev/standalone — the bind is the control)
    edge_subnet: str | None  # None = dev loopback
    ops_subnet: str | None  # None = dev loopback
    browser_origin: str | None  # the one browser origin (CORS allow-list); None = API-only
    # state volume root (local, non-overlay fs); from the --state flag
    root: str
    gc_idle_days: int = 14
    idle_kill_sec: int = 3600
    heartbeat_secs: int = 15
    sse_ring_bytes: int | None = None  # None = 50 MB default
    files_sweep_sec: int = 4
    stable_grace_sec: int = 60
    # machine credentials (may be absent at app boot; spawn fails closed
    # without OMNISSIAH_API_KEY — model.id == "unknown")
    omnissiah_api_key: str | None = None
    exa_api_key: str | None = None


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(
            f"{name} is required (see .env.example). No default: addresses "
            f"and ports come from the env file only."
        )
    return value


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    value = env.get(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be positive, got {parsed}")
    return parsed


def _optional_int(env: Mapping[str, str], name: str) -> int | None:
    """An optional positive integer (absent/empty → None)."""
    value = env.get(name, "").strip()
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be positive, got {parsed}")
    return parsed


def load_http_config(env: Mapping[str, str] | None = None, *, root: str) -> Config:
    """Config for the HTTP front door: only the network contract
    (SERVITOR_BIND / SERVITOR_PORT) and the state root are required; the
    ops parameters fall back to their documented defaults."""
    if env is None:
        env = os.environ
    port_raw = _require(env, "SERVITOR_PORT")
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ConfigError(f"SERVITOR_PORT must be an integer, got {port_raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"SERVITOR_PORT out of range: {port}")
    return Config(
        bind=_require(env, "SERVITOR_BIND"),
        port=port,
        edge_key=_optional(env, "SERVITOR_EDGE_KEY"),
        edge_subnet=_optional(env, "SERVITOR_EDGE_SUBNET"),
        ops_subnet=_optional(env, "SERVITOR_OPS_SUBNET"),
        browser_origin=_optional(env, "SERVITOR_BROWSER_ORIGIN"),
        root=root,
        gc_idle_days=_int(env, "SERVITOR_GC_IDLE_DAYS", 14),
        idle_kill_sec=_int(env, "SERVITOR_IDLE_KILL_SEC", 3600),
        heartbeat_secs=_int(env, "SERVITOR_HEARTBEAT_SECS", 15),
        sse_ring_bytes=_optional_int(env, "SERVITOR_SSE_RING_BYTES"),
        files_sweep_sec=_int(env, "SERVITOR_FILES_SWEEP_SEC", 4),
        stable_grace_sec=_int(env, "SERVITOR_STABLE_GRACE_SEC", 60),
        omnissiah_api_key=_optional(env, "OMNISSIAH_API_KEY"),
        exa_api_key=_optional(env, "EXA_API_KEY"),
    )


# --- deployment layout (absolute paths; the only sanctioned reads) -------
# The guest's systemd unit passes these via the EnvironmentFile
# (/etc/servitor/servitor.env). Everything below is env.py — the rest of
# the app may only use these helpers (contract check).

DEPLOYMENT_ENV_NAMES: tuple[str, ...] = (
    "SERVITOR_PI_NODE_BIN",
    "SERVITOR_PI_CLI_JS",
    "SERVITOR_PI_EXT_DIR",
    "SERVITOR_PI_WRITE_PROSE_DIR",
    "SERVITOR_TOOLKIT_DIR",
    "SERVITOR_GEN_BASE_URL",
    "SERVITOR_DOCTOR_CWD",
)

#: The VNC standard port (display 0): a protocol constant, not a deployment
#: value. It is where x11vnc's stray default listener always sits —
#: libvncserver's IPv6 listener keeps this default no matter what -rfbport
#: moves (app/iso/browser.py) — and the guest firewall drops it for every
#: uid (deploy/guest/firewall-nftables.sh). A slot endpoint on it would
#: answer on a port this app can never reach, so the pool bases must keep
#: clear of it: refused here, not discovered at the first browser start.
VNC_STANDARD_PORT = 5900

#: The integer deployment settings with their documented defaults (the browser
#: pool's loopback port bases).
DEPLOYMENT_INT_DEFAULTS: dict[str, int] = {
    "SERVITOR_BROWSER_CDP_PORT_BASE": 9300,
    "SERVITOR_BROWSER_VNC_PORT_BASE": VNC_STANDARD_PORT,
}


def deployment_ints(env: Mapping[str, str] | None = None) -> dict[str, int]:
    """The integer deployment settings, validated as ports. A base must leave
    the whole slot pool inside the 16-bit range (a base that would overflow is
    a config error, not a silently wrapped port), the two pools must not
    overlap (a shared port is a bind failure at the first browser start), and
    neither pool may reach the VNC standard port (the firewall's blanket
    drop: an endpoint there is unreachable by the app itself). Malformed
    values are a ConfigError like every other parse here — the app dies with
    the env file's fault, not a bare ValueError."""
    if env is None:
        env = os.environ
    out: dict[str, int] = {}
    for name, default in DEPLOYMENT_INT_DEFAULTS.items():
        raw = (env.get(name) or "").strip()
        if not raw:
            out[name] = default
            continue
        try:
            value = int(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
        if not (1 <= value <= 65535 - 16):
            raise ConfigError(f"{name} must leave room for the slot pool: got {value!r}")
        out[name] = value
    cdp = out["SERVITOR_BROWSER_CDP_PORT_BASE"]
    vnc = out["SERVITOR_BROWSER_VNC_PORT_BASE"]
    if cdp + 1 <= vnc + 16 and vnc + 1 <= cdp + 16:
        raise ConfigError(
            "SERVITOR_BROWSER_CDP_PORT_BASE and SERVITOR_BROWSER_VNC_PORT_BASE "
            f"overlap: slot ports {cdp + 1}..{cdp + 16} and {vnc + 1}..{vnc + 16} "
            "share a port"
        )
    for base, name in (
        (cdp, "SERVITOR_BROWSER_CDP_PORT_BASE"),
        (vnc, "SERVITOR_BROWSER_VNC_PORT_BASE"),
    ):
        # base+i for some i in 1..16 is the standard port iff the pool's
        # span covers it: the overlap check above cannot see this (a CDP pool
        # adjacent UNDER the VNC pool passes it and still lands on 5900)
        if VNC_STANDARD_PORT - 16 <= base <= VNC_STANDARD_PORT - 1:
            raise ConfigError(
                f"{name}={base}: slot port {VNC_STANDARD_PORT} "
                f"(base+{VNC_STANDARD_PORT - base}) sits on the VNC standard "
                "port, which the guest firewall drops for every uid (x11vnc's "
                "stray default listener) — a slot endpoint there is "
                "unreachable by the app itself"
            )
    return out


def deployment_env(env: Mapping[str, str] | None = None) -> dict[str, str | None]:
    """The deployment layout paths (absolute). Never PATH-resolved at
    runtime: the spawn line, doctor, and toolkit all use these."""
    env = env if env is not None else os.environ
    return {name: _optional(env, name) for name in DEPLOYMENT_ENV_NAMES}


def optional_env(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """A single named lookup. env.py is the only file where env names may
    appear (contract check); callers must name a contracted variable."""
    if name not in ENV_NAMES:
        raise ConfigError(f"{name} is not a contracted env name")
    env = env if env is not None else os.environ
    return _optional(env, name)


def drain_grace_secs(env: Mapping[str, str] | None = None) -> int:
    """The app's abort-then-drain grace (SERVITOR_DRAIN_GRACE_SECS,
    default 90). It must stay STRICTLY below the unit's TimeoutStopSec
    (120) or systemd escalates to SIGKILL mid-drain and the recorded
    cause lies. The CLI's --shutdown-grace-sec overrides it."""
    env = env if env is not None else os.environ
    return _int(env, "SERVITOR_DRAIN_GRACE_SECS", 90)
