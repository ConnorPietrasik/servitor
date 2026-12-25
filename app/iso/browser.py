"""The per-slot browser pool: one real chromium per session, as the slot uid.

Design contract
---------------
- **One browser per session, owned by the slot.** Chrome locks a whole
  user-data-dir (``SingletonLock``), so N concurrent browsers need N dirs and
  N endpoints. A slot gets its own display, CDP port, VNC port and profile.
- **They run as the slot uid**: ``release()`` step 3 kills the uid's
  processes, so there is no second lifecycle to get wrong.
- **Loopback only, pinned by uid.** The guest firewall pins each slot's pair
  to that slot's own uid (plus root); nothing new is published — the human
  viewer rides the app's own port as a proxied websocket.
- **The profile is durable, and the slot is who it is.** ``browser/<slot>`` is
  a long-lived Chrome profile: logins survive between sessions, so a slot
  logged into once stays warm. ``release()`` excludes it from the owner sweep;
  ``wipe_area()`` is the only deletion. ``browser/golden`` is an optional
  *seed* — copied in only when a slot has never had a profile, never written
  back to (one bad cookie in a shared template would poison every future slot).
- **The endpoint is never caller-supplied.** Ports are derived from the slot
  name in the registry row; a session cannot name another session's browser.
- **x11vnc is supervised.** It is the one member of the stack whose death is
  recoverable in place: it holds no display, no profile and no lock — only its
  port — so a per-stack task respawns it while Xvfb and chromium keep running.
  It gives up after three instant deaths (a wedged VNC must not become a
  respawn loop). It never respawns into a stack that is going down:
  ``stop()`` and ``forget()`` set the stack's ``stopping`` flag BEFORE they
  signal anything, and the task checks it at every decision point — after the
  death wait, after the CDP probe, and after a spawn, killing the child a
  losing race would orphan. The task is never cancelled: a cancel mid-spawn
  is the one way to leave a child nobody names. A stack that outlived its
  starter (an app restart) is adopted on the next ``ensure_started`` — no
  handles, so the supervisor polls the VNC port for liveness instead of a
  child's returncode. Xvfb and chromium deaths are NOT recoverable in place —
  the display and the profile lock are gone — and they surface in
  ``status()``'s problems instead. What survives an adoption is the launch
  line itself: the display a stack runs on is read back from the Xvfb that is
  still running (:func:`_screen_of`), so a resize never judges a request
  against a ceiling it cannot see.

Headed on purpose: the human viewer and X-level input (invisible to page JS)
are how a captcha or a login gets handed over. Never ``--headless``, never
``--no-sandbox`` — the launch line keeps a real browser's fingerprint.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import stat as statmod
import struct
import time
from dataclasses import dataclass
from urllib import request as urlrequest

from app.delivery.store import owned_open
from app.iso.layout import StatePaths
from app.iso.spawn import SlotIdentity
from app.rpc.launch import DEFAULT_PATH

log = logging.getLogger("servitor.browser")

#: The loopback address, from the kernel constant (an address literal is not
#: allowed in app code).
LOOPBACK = socket.inet_ntoa(struct.pack(">I", socket.INADDR_LOOPBACK))

X11_SOCKET_DIR = "/tmp/.X11-unix"

#: The display a fresh stack starts at. Resizing the window live is bounded
#: by this framebuffer; growing past it restarts the stack at the new
#: geometry (Xvfb's screen size is set at spawn — its RandR cannot change
#: it on this image, so there is no live path to a bigger display).
SCREEN_DEFAULT = (1440, 900)
#: The largest display a resize may ask for.
SCREEN_CEILING = (2560, 1440)
#: The smallest window/display a resize may ask for.
SCREEN_MIN = (320, 240)


def geometry_str(size: tuple[int, int]) -> str:
    """An Xvfb ``-screen`` geometry for a (width, height)."""
    return f"{size[0]}x{size[1]}x24"


def check_bounds(width: int, height: int) -> None:
    """A resize request inside the display's geometry, or a BrowserError."""
    if not (SCREEN_MIN[0] <= width <= SCREEN_CEILING[0]
            and SCREEN_MIN[1] <= height <= SCREEN_CEILING[1]):
        raise BrowserError(
            f"{width}x{height} is outside the display range "
            f"{SCREEN_MIN[0]}x{SCREEN_MIN[1]}..{SCREEN_CEILING[0]}x{SCREEN_CEILING[1]}"
        )

#: Volatile Chrome state, never copied into a clone. Excluded rather than
#: allow-listed, so a Chrome release that moves a file between directories
#: still carries the logins instead of silently losing them.
CLONE_EXCLUDE = (
    "Cache",
    "Cache_Data",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GPUPersistentCache",
    "Service Worker",
    "Crashpad",
    "Crash Reports",
    "blob_storage",
    "segmentation_platform",
    "component_crx_cache",
    "Old_Profiles",
)


class BrowserError(RuntimeError):
    """The browser cannot be brought up (missing binary, no slot index)."""


class RestartFailed(BrowserError):
    """A restart-on-grow stopped the stack and the re-raise did not finish
    cleanly. ``started`` says whether a new stack is up at the new
    geometry: the lifecycle announces ``browser_down`` (and ``browser_up``
    when ``started``) before the error reaches the human, so a failed
    restart never leaves the UI showing a browser that is gone. A plain
    ``BrowserError`` from a restart means the stop never took — the old
    stack is still answering, and nothing was announced."""

    def __init__(self, message: str, *, started: bool):
        super().__init__(message)
        self.started = started


@dataclass(frozen=True)
class BrowserPorts:
    """The two per-slot port bases (env-supplied; never a literal here)."""

    cdp_base: int
    vnc_base: int


#: The slots a browser can be planned for: the firewall pins exactly this
#: range of per-slot ports (deploy/guest/firewall-nftables.sh). A wider
#: ``--slots`` pool is fine for sessions; the slots past this are refused a
#: browser with the reason, never handed an unpinned port.
SLOT_MAX = 16


@dataclass(frozen=True)
class BrowserPlan:
    """Everything one slot's browser needs, derived — never supplied."""

    session_id: str
    slot: str
    uid: int
    gid: int
    display: int
    cdp_port: int
    vnc_port: int
    area: str  # the slot's browser dir: cwd + HOME + profile parent
    profile: str  # chromium --user-data-dir
    golden: str
    xauth: str
    log_path: str

    @property
    def cdp_url(self) -> str:
        return f"http://{LOOPBACK}:{self.cdp_port}"

    @property
    def display_arg(self) -> str:
        return f":{self.display}"


def slot_index(slot: str) -> int:
    """slot1..``SLOT_MAX`` → 1..``SLOT_MAX``. slot0 is the doctor's probe slot and
    gets no browser; so does anything past the pinned range."""
    if not slot.startswith("slot"):
        raise BrowserError(f"{slot!r} is not a slot name")
    try:
        index = int(slot[4:])
    except ValueError as exc:
        raise BrowserError(f"{slot!r} is not a slot name") from exc
    if index < 1:
        raise BrowserError(f"{slot} is outside the app's slot pool (slot0 is the probe)")
    if index > SLOT_MAX:
        raise BrowserError(
            f"{slot} is past the browser pool (slot1..slot{SLOT_MAX}: "
            "deploy/guest/firewall-nftables.sh pins only those ports to their uid)"
        )
    return index


def plan(
    *,
    session_id: str,
    slot: SlotIdentity,
    state: StatePaths,
    ports: BrowserPorts,
) -> BrowserPlan:
    """The plan for one slot. Pure: no side effects, nothing to clean up."""
    index = slot_index(slot.name)
    area = state.browser_for(slot.name)
    return BrowserPlan(
        session_id=session_id,
        slot=slot.name,
        uid=slot.uid,
        gid=slot.gid,
        display=index,
        cdp_port=ports.cdp_base + index,
        vnc_port=ports.vnc_base + index,
        area=area,
        profile=f"{area}/profile",
        golden=state.browser_golden,
        xauth=f"{area}/xauth",
        log_path=f"{area}/browser.log",
    )


def _which(name: str) -> str:
    path = shutil.which(name, path=DEFAULT_PATH)
    if path is None:
        raise BrowserError(f"{name} is not installed (the guest image must ship it)")
    return path


def ensure_area(p: BrowserPlan) -> str | None:
    """Create the slot's browser area, seeding it from golden if the slot has
    never had a profile. Returns a note for the status payload.

    Root copies (golden is 0700 and belongs to another user), then hands the
    area to the slot uid — after which the area is *durable*: nothing here, and
    no ``release()``, deletes it. An existing profile is used as it stands,
    because it is that slot's accumulated logins.
    """
    note = None
    os.makedirs(p.area, exist_ok=True)
    os.chmod(p.area, 0o700)
    os.chown(p.area, p.uid, p.gid)
    if os.path.isdir(p.profile):
        return None
    if os.path.isdir(p.golden) and os.listdir(p.golden):
        # an empty golden is no seed: copying it would report "seeded" and hand
        # the slot a profile that came from nowhere
        shutil.copytree(
            p.golden,
            p.profile,
            ignore=shutil.ignore_patterns(*CLONE_EXCLUDE),
            symlinks=True,
        )
        note = f"seeded from {p.golden} (this slot had no profile yet)"
    else:
        os.makedirs(p.profile, exist_ok=True)
        note = (
            f"{p.golden} holds no seed profile and {p.slot} has none yet — "
            "starting empty. It persists: log in through the viewer once and "
            "this slot stays warm."
        )
    for root, dirs, files in os.walk(p.profile):
        for name in dirs + files:
            full = os.path.join(root, name)
            try:
                os.lchown(full, p.uid, p.gid)
            except OSError:
                pass
    os.chown(p.profile, p.uid, p.gid)
    os.chmod(p.profile, 0o700)
    return note


def _child_env(p: BrowserPlan) -> dict[str, str]:
    """A minimal, explicit environment. HOME and cwd are the slot's browser
    area, so every stray file Chrome writes lands inside the slot's durable
    profile area."""
    return {
        "PATH": DEFAULT_PATH,
        "HOME": p.area,
        "USER": p.slot,
        "LOGNAME": p.slot,
        "LANG": "C.UTF-8",
        "DISPLAY": p.display_arg,
        "XAUTHORITY": p.xauth,
        "XDG_RUNTIME_DIR": p.area,
        "XDG_CACHE_HOME": f"{p.area}/cache",
        "XDG_CONFIG_HOME": f"{p.area}/config",
        "XDG_DATA_HOME": f"{p.area}/data",
    }


def _chromium_argv(p: BrowserPlan) -> list[str]:
    return [
        _which("chromium"),
        f"--user-data-dir={p.profile}",
        f"--remote-debugging-port={p.cdp_port}",
        f"--remote-debugging-address={LOOPBACK}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-dev-shm-usage",
        "--start-maximized",
        # the two that matter for a real account: no automation blink feature
        # (without it, the CDP attach sets navigator.webdriver), and a working
        # (software) WebGL so the fingerprint is complete rather than
        # conspicuously absent. --disable-blink-features sits on chromium's
        # bad-flag list, so the image ships the managed policy
        # CommandLineFlagSecurityWarningsEnabled=false (build.sh) that silences
        # its bar — a visible bar means a policy-less image, not a dead flag.
        "--disable-blink-features=AutomationControlled",
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--enable-unsafe-swiftshader",
        # cookies must decrypt in a copied profile with no keyring daemon here
        "--password-store=basic",
        "about:blank",
    ]


async def _spawn(p: BrowserPlan, argv: list[str], log_file) -> "asyncio.subprocess.Process":
    from app.iso.spawn import spawn_setuid

    return await spawn_setuid(
        argv,
        slot=SlotIdentity(name=p.slot, uid=p.uid, gid=p.gid, home=p.area),
        cwd=p.area,
        env=_child_env(p),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=log_file,
        stderr=log_file,
    )


def _write_xauth(p: BrowserPlan) -> None:
    """The slot's MIT-MAGIC-COOKIE-1 record, written fresh on every cold start.

    Xvfb that loads no cookie enforces no authentication and accepts every
    local connection — a missing or unparseable file is an open display, and
    the socket's 0700 is set only after the socket exists. So the file must be
    in place before Xvfb spawns, and it must parse as exactly one record in
    the layout the image's X stack reads: big-endian Xau (family, address,
    number, name, data — no header), the protocol name without its NUL, since
    the NUL-padded form is loaded as no cookie. 0600, slot-owned: the cookie
    is the display's key.
    """
    cookie = secrets.token_bytes(16)
    record = (256).to_bytes(2, "big")  # FamilyLocal
    for blob in (socket.gethostname().encode(), str(p.display).encode(),
                 b"MIT-MAGIC-COOKIE-1", cookie):
        record += len(blob).to_bytes(2, "big") + blob
    tmp = f"{p.xauth}.tmp"
    try:
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # a hard kill between open and replace left the previous attempt's
            # tmp behind: nothing but this writer ever creates the name, so a
            # stale one is ours to clear (without this, one SIGKILL wedges
            # every later cold start of the slot)
            os.unlink(tmp)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(record)
        os.chown(tmp, p.uid, p.gid)
        os.replace(tmp, p.xauth)  # Xvfb never sees a half-written file
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _x_socket(p: BrowserPlan) -> str:
    return f"{X11_SOCKET_DIR}/X{p.display}"


def _x_listening(sock: str) -> bool:
    """Is an X server actually answering on this socket?

    Existence is not the test: a killed Xvfb leaves its socket file behind,
    and chromium started against a stale one just exits. A nonblocking connect
    answers the real question: refused, absent or not-a-socket is nothing
    listening; accepted or still in progress is a server.
    """
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return os.path.exists(sock)
    probe.setblocking(False)
    try:
        probe.connect(sock)
    except BlockingIOError:
        return True  # a connect in progress: a server is there
    except OSError:
        return False
    else:
        return True
    finally:
        probe.close()


async def _wait_x_socket(p: BrowserPlan, timeout: float = 15.0) -> bool:
    """Wait for Xvfb's socket to answer, then make it slot-private: an X socket
    is world-connectable by default and /tmp is shared, so another slot could
    otherwise watch or drive this browser. The xauth cookie is the
    authentication; the mode is the belt.
    """
    sock = _x_socket(p)
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if _x_listening(sock):
            try:
                os.chmod(sock, 0o700)
            except OSError:
                pass
            return True
        await asyncio.sleep(0.1)
    return False


async def _cdp_version(p: BrowserPlan, timeout: float = 1.0) -> dict | None:
    def fetch() -> dict | None:
        try:
            with urlrequest.urlopen(f"{p.cdp_url}/json/version", timeout=timeout) as r:
                return dict(json.loads(r.read().decode()))
        except Exception:
            return None

    return await asyncio.to_thread(fetch)


async def _tcp_open(port: int, timeout: float = 1.5) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(LOOPBACK, port), timeout
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True


@dataclass
class _StackState:
    """One running stack's bookkeeping, shared by its supervisor and its stop.

    ``stopping`` is set by ``stop()``/``forget()`` BEFORE either signals
    anything: a respawn decision in flight settles against it, so a stop or a
    release can never lose the race to a fresh x11vnc (and the check-then-
    append below is synchronous, so no stop can land between them either).

    ``procs`` are this process's children for the stack — empty for an
    adopted one (a survivor of an app restart has no handles: ``stop()``
    finds it by uid plus argv, and the supervisor watches the VNC port
    instead of a child).
    """
    procs: list["asyncio.subprocess.Process"]
    stopping: bool = False
    adopted: bool = False
    task: "asyncio.Task | None" = None
    #: the framebuffer this stack runs on. Recorded at spawn; for an
    #: adopted stack read back from the Xvfb that is still running
    #: (:func:`_stack_geometry`). None only when neither is readable —
    #: the one case where no ceiling is knowable.
    screen: tuple[int, int] | None = None


#: one bookkeeping object per running stack (session id -> state). Lost on an
#: app restart — the ports are the truth: a browser that outlived its starter
#: is adopted on the next ``ensure_started``, and ``stop()`` finds a stack it
#: holds no children for by uid plus argv (a restart cannot make one
#: unstoppable).
_STATE: dict[str, _StackState] = {}

#: one start at a time per slot. The display, ports and profile belong to the
#: slot, so two callers asking for the same slot are the race, and "is it up"
#: (a port probe) is trustworthy only under this lock — a start takes seconds,
#: and a concurrent caller must see the finished browser, not stack on it.
_STARTS: dict[str, asyncio.Lock] = {}

def start_lock(slot: str) -> asyncio.Lock:
    """The once-per-slot start gate.

    Public on purpose: anything that brings this slot's browser up or clears
    its ports runs under it — ``ensure_started`` and ``stop`` both take it, and
    a caller that already holds it uses ``stop_locked``. A browser can only
    come up while holding this lock (and the session's row lands in the
    registry before its spawn), so a check-then-kill of the slot's stack made
    under it cannot hit a successor's fresh browser — the kill matches by uid
    plus profile, and a successor on the same slot shares both."""
    lock = _STARTS.get(slot)
    if lock is None:
        lock = _STARTS[slot] = asyncio.Lock()
    return lock


async def ensure_started(p: BrowserPlan, *, screen: tuple[int, int] | None = None) -> dict:
    """Bring this slot's browser up, or report the one that is already up.

    ``screen`` is the framebuffer to start at (the default when None),
    honored only on a fresh start: an already-up stack is reported as-is
    and keeps whatever geometry it was started at. A caller that needs a
    specific geometry must stop first and check ``started`` — a resize
    re-raising at a new geometry does exactly that, never by moving a
    running display."""
    async with start_lock(p.slot):
        return await _ensure_started(p, screen=screen)


async def _ensure_started(p: BrowserPlan, *, screen: tuple[int, int] | None = None) -> dict:
    """The start itself, under the slot's lock. Idempotent by endpoint, not by
    our own bookkeeping: a respawn (or an app restart) re-uses the live browser
    instead of stacking a second one on the same profile dir, which Chrome
    would refuse anyway."""
    if await _cdp_version(p) is not None:
        state = _STATE.get(p.session_id)
        if state is None:
            # a stack that outlived its starter (an app restart): adopt it. No
            # handles — the supervisor polls the VNC port for liveness, and a
            # stop finds the stack by uid plus argv. Without the adoption, a
            # restart would leave its x11vnc watched by nobody, and a dead
            # viewer is only "recoverable in place" while a supervisor exists.
            # the display it runs on is still readable — Xvfb carries its own
            # ``-screen`` — and a resize or a fill judges against it instead
            # of guessing: an unknown geometry would let an oversized resize
            # land off-screen and read back as a success
            state = _StackState(procs=[], adopted=True,
                                screen=await asyncio.to_thread(_stack_geometry, p))
            _STATE[p.session_id] = state
            state.task = asyncio.get_running_loop().create_task(_supervise_vnc(p, state))
            log.info(
                "browser %s: adopted the stack still up on its port%s — "
                "supervising its viewer", p.session_id,
                (f" (display {state.screen[0]}x{state.screen[1]})"
                 if state.screen else ""),
            )
        return {"started": False, "already": True, "note": "browser already up on its port"}

    # a dead CDP endpoint does not prove a dead stack: Xvfb and x11vnc survive
    # a chromium death, and a fresh start onto the half-alive stack would reuse
    # the old display and fight the old x11vnc for the port. Under the slot's
    # start lock, anything answering this slot's ports is its old stack — clear
    # it, then start clean.
    await _kill_stack(p, grace=2.0)

    clone_note = await asyncio.to_thread(ensure_area, p)
    os.makedirs(f"{p.area}/cache", exist_ok=True)
    os.chown(f"{p.area}/cache", p.uid, p.gid)
    log_file = None  # closed in the finally once open: a failure below must not leak it
    procs: list[asyncio.subprocess.Process] = []
    try:
        log_file = open(p.log_path, "wb")  # root opens it, the children write to it
        os.chown(p.log_path, p.uid, p.gid)
        _write_xauth(p)  # before Xvfb reads it: no cookie loaded is no gate at all
        geometry = screen or SCREEN_DEFAULT
        xvfb = await _spawn(p, [
            _which("Xvfb"), p.display_arg, "-screen", "0",
            geometry_str(geometry),
            # Xvfb initializes its RandR CRTC from the 1280x1024 default
            # before `-screen` is parsed, and the pointer is confined to
            # the CRTC's mode: without this, every click past 1280x1024
            # clamps there no matter what framebuffer was asked for.
            # `-crtcs` re-seats the CRTC at the screen size.
            "-crtcs", f"1@{geometry[0]}x{geometry[1]}",
            "-nolisten", "tcp", "-auth", p.xauth,
        ], log_file)
        procs.append(xvfb)
        if not await _wait_x_socket(p):
            raise BrowserError(
                f"Xvfb did not create {_x_socket(p)} — see {p.log_path}"
            )
        chrome = await _spawn(p, _chromium_argv(p), log_file)
        procs.append(chrome)
        for _ in range(100):  # up to ~20 s for the first profile start
            if await _cdp_version(p) is not None:
                break
            if chrome.returncode is not None:
                raise BrowserError(
                    f"chromium exited ({chrome.returncode}) — see {p.log_path}"
                )
            await asyncio.sleep(0.2)
        else:
            raise BrowserError(
                f"chromium never answered on {p.cdp_url} — see {p.log_path}"
            )
        # --start-maximized is nominal without a window manager: the
        # window opens at whatever size Chromium guesses (observed
        # 1050x1004 on a 1440x900 framebuffer — black desktop on the
        # right of the viewer's screen). Size it to the framebuffer
        # explicitly once CDP answers; best-effort, since the browser
        # is usable at its guessed size and a failed size must not
        # fail the start.
        try:
            await _set_window_size(p, geometry[0], geometry[1])
        except Exception:
            log.debug("browser %s: initial window sizing failed", p.session_id)
        vnc = await _spawn(p, _vnc_argv(p), log_file)
        procs.append(vnc)
        viewer_up = False
        for _ in range(25):
            if await _tcp_open(p.vnc_port, timeout=0.5):
                viewer_up = True
                break
            if vnc.returncode is not None:
                break
            await asyncio.sleep(0.2)
    except BaseException:
        for proc in procs:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        raise
    finally:
        if log_file is not None:
            log_file.close()

    old = _STATE.get(p.session_id)
    if old is not None:
        # a supervisor of the stack just cleared: exit at its next check, and
        # never respawn into the fresh stack about to replace it
        old.stopping = True
    state = _StackState(procs=procs, screen=screen or SCREEN_DEFAULT)
    _STATE[p.session_id] = state
    # x11vnc is the one stack member a supervisor may bring back on its own
    state.task = asyncio.get_running_loop().create_task(_supervise_vnc(p, state))
    note = clone_note
    if not viewer_up:
        # the agent can still work (CDP answers); the human just cannot tap in
        # yet — loud, because that is the one part the session cannot fix
        # from inside
        log.error(
            "browser %s: chromium is up but x11vnc is not answering on %s "
            "(exit %s) — see %s",
            p.session_id, p.vnc_port, vnc.returncode, p.log_path,
        )
        note = f"{note + '; ' if note else ''}viewer (x11vnc) is not answering"
    log.info(
        "browser up for %s on slot %s (display %s, cdp %s, vnc %s)%s",
        p.session_id, p.slot, p.display, p.cdp_port, p.vnc_port,
        f": {note}" if note else "",
    )
    return {"started": True, "already": False, "viewer": viewer_up, "note": note}


def _vnc_argv(p: BrowserPlan) -> list[str]:
    return [
        _which("x11vnc"),
        "-display", p.display_arg,
        "-rfbport", str(p.vnc_port),
        # loopback twice over: bind to it, and accept only clients that came
        # from it (the derived address — no written-out literal)
        "-listen", LOOPBACK, "-allow", LOOPBACK,
        # x11vnc's own IPv6 listeners off. Its libvncserver keeps one of its
        # own: -rfbport moves only the v4 port, so a v6 listener stays on
        # the VNC standard port (5900), all interfaces, and the first
        # instance to start holds it — a second door to that slot's screen
        # no rule pins. This flag never reaches that socket (it is
        # x11vnc's, not libvncserver's); the firewall's drop of the standard
        # port (deploy/guest/firewall-nftables.sh) closes it for every uid,
        # and the pinned v4 port is then the only door.
        "-noipv6",
        # no password: reachability IS the credential (this uid, or root
        # through the app's viewer route); -forever/-shared so a dropped
        # phone screen does not end the session's viewer
        "-nopw", "-forever", "-shared", "-xdamage",
        "-auth", p.xauth,
    ]


async def _supervise_vnc(p: BrowserPlan, state: _StackState) -> None:
    """Respawn x11vnc when it dies on its own while the stack is still up.

    See the module contract: x11vnc is the recoverable member; Xvfb and
    chromium are not, so their death ends the supervision (the session's
    stop/respawn cycle is the recovery, and it starts the whole stack).

    ``state.stopping`` is the guard against our own teardown: ``stop()`` and
    ``forget()`` set it BEFORE they signal anything, and this task checks it at
    every decision point — after the death wait, after the CDP probe, and
    after a spawn, killing the child a losing race would orphan. Nothing here
    is ever cancelled mid-spawn, so a stop or a release cannot lose the race
    to a fresh x11vnc; and a replacement is spawned only while CDP still
    answers, so a release's uid kill (which takes chromium down) reads as "the
    stack is down" — a VNC with no browser behind it is just a port on a
    corpse.

    Liveness: an owned child is event-driven (the reaped returncode); an
    adopted stack has no handle until this task spawns its first replacement,
    so its VNC port is the truth, polled each second.

    A replacement that dies again within two seconds counts as an instant
    death; three in a row and the supervision gives up (with a log line) — a
    wedged VNC must not become a respawn loop, and ``status()`` keeps saying
    the viewer is not answering.
    """
    born: float | None = None  # the last replacement's start (None: the original)
    failures = 0
    while True:
        if state.stopping:
            return
        vnc = state.procs[-1] if state.procs else None  # the VNC is spawned last
        if vnc is not None:
            if vnc.returncode is None:
                await vnc.wait()  # our child: the reap is event-driven
        else:
            # adopted: no handle — a dead x11vnc is a closed port
            await asyncio.sleep(1.0)
            if await _tcp_open(p.vnc_port, timeout=0.5):
                continue
        if state.stopping:
            return  # a stop (or forget) is taking the stack down
        if await _cdp_version(p, timeout=0.5) is None:
            return  # the stack is down — not our job to finish it
        # judged at the death, not the spawn: a replacement that died within
        # two seconds of (re)start is the same failure repeating, one in the
        # streak; one that ran longer has broken it
        if born is not None:
            failures = failures + 1 if time.monotonic() - born < 2.0 else 0
        if failures >= 3:
            log.error("browser %s: x11vnc keeps dying right after respawn; "
                      "giving up (see %s)", p.session_id, p.log_path)
            return
        log_file = None
        try:
            log_file = open(p.log_path, "ab")
            vnc = await _spawn(p, _vnc_argv(p), log_file)
        except Exception:
            if log_file is not None:
                log_file.close()
            log.exception("browser %s: x11vnc respawn failed", p.session_id)
            return
        if state.stopping:
            # the stop (or release) won the race: this child was born after its
            # kill landed — without this it would be an orphan the stop never
            # signalled
            try:
                vnc.kill()
            except ProcessLookupError:
                pass
            return
        state.procs.append(vnc)
        born = time.monotonic()
        log.info("browser %s: x11vnc came back on %d", p.session_id, p.vnc_port)


def _uid_of(pid: int) -> int:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return -1  # it was already gone


def _cmdline_args(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode("utf-8", "replace").split("\0")
    except OSError:
        return []


#: The argv[0] names of the three processes a stack is made of.
_STACK_PROGRAMS = ("chromium", "Xvfb", "x11vnc")


def _browser_stack(p: BrowserPlan) -> list[int]:
    """The pids of this slot's browser stack, whether or not this process
    started it: the slot's uid AND an argv that identifies THIS slot's stack —
    the program is one of the three stack binaries (so a slot-uid process that
    merely names the profile in its argv — the agent's own shell reading it —
    is never matched) and carries this slot's profile dir (every Chromium
    child carries ``--user-data-dir``, renderers included) or its xauth file
    (Xvfb and x11vnc both take ``-auth``), as an exact argv element. The uid
    alone would reach the session's own pi.
    """
    if not os.path.isdir("/proc"):  # a dev checkout off Linux: no stack to find
        return []
    markers = (f"--user-data-dir={p.profile}", p.profile, p.xauth)
    pids: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if _uid_of(pid) != p.uid:
            continue
        args = _cmdline_args(pid)
        if not args or os.path.basename(args[0]) not in _STACK_PROGRAMS:
            continue
        if any(a in markers for a in args):
            pids.append(pid)
    return sorted(pids)


#: an Xvfb ``-screen`` geometry: ``WxH`` or ``WxHx24``.
_GEOMETRY_RE = re.compile(r"^(\d+)x(\d+)")


def _stack_geometry(p: BrowserPlan,
                    pids: list[int] | None = None) -> tuple[int, int] | None:
    """The framebuffer the live Xvfb was started at, read from its argv.

    Xvfb's screen size is fixed at spawn, so the geometry it was launched
    with *is* the display — and for a stack whose starter is gone, that
    argv is the only remaining record of it. Nothing is guessed back: no
    Xvfb in the stack, no ``-screen``, or a geometry that is not numbers is
    None, the unknown every caller already handles.
    """
    for pid in (_browser_stack(p) if pids is None else pids):
        args = _cmdline_args(pid)
        if not args or os.path.basename(args[0]) != "Xvfb":
            continue
        for i, arg in enumerate(args):
            if arg != "-screen" or i + 2 >= len(args):
                continue
            found = _GEOMETRY_RE.match(args[i + 2])
            if not found:
                continue
            width, height = int(found.group(1)), int(found.group(2))
            if width > 0 and height > 0:
                return (width, height)
    return None


def _screen_of(p: BrowserPlan, state: _StackState | None,
               pids: list[int] | None = None) -> tuple[int, int] | None:
    """The framebuffer this stack is running on, or None when it cannot be known.

    The recorded geometry is the truth for a stack this process started.
    For one it did not — an app restart emptied ``_STATE`` while Xvfb and
    chromium outlived it — the launch line still says it, through the same
    uid-plus-argv scan :func:`_browser_stack` already uses to find the
    stack. Only when neither is readable is the display unknowable, and
    that is the one case where a resize has no ceiling to judge against.
    """
    if state is not None and state.screen:
        return state.screen
    return _stack_geometry(p, pids)


async def _kill_stack(p: BrowserPlan, grace: float) -> int:
    """Stop a stack this process holds no (complete) set of children for: an
    app restart empties the bookkeeping while the browser — whose profile is
    durable, so it is worth re-raising — is still up, and a browser nobody can
    stop is a browser nobody can wipe (``wipe_area`` refuses while CDP
    answers). Root issues the kill, as release step 3 does, narrowed to
    :func:`_browser_stack`. Returns the number of processes signalled.
    """
    pids = await asyncio.to_thread(_browser_stack, p)
    if not pids:
        return 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    survivors = pids
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        survivors = await asyncio.to_thread(_browser_stack, p)
        if not survivors:
            break
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return len(pids)


async def stop(p: BrowserPlan, *, grace: float = 3.0) -> int:
    """Politely stop this session's browser stack (the human's stop, the idle
    kill and a wipe all go through this). The release path does not need it —
    killing the uid is release step 3, and ``forget()`` has already made sure
    no x11vnc respawn lands after that one-shot scan.

    Runs under the slot's start lock (see :func:`start_lock`; a caller that
    already holds it uses :func:`stop_locked`), and the stack's ``stopping``
    flag is set BEFORE anything is signalled: the x11vnc supervisor settles
    every respawn decision against it — and is never cancelled, a cancel
    mid-spawn being the one way to orphan a child — so a stop can never lose
    the race to a fresh x11vnc.

    Returns the number of processes signalled (TERM first, KILL after grace):
    this process's children when it holds them, plus every uid+argv match the
    final scan still finds — an adopted stack (no children at all), or the
    browser's own children, which a children list alone would leave up.
    """
    async with start_lock(p.slot):
        return await stop_locked(p, grace=grace)


async def stop_locked(p: BrowserPlan, *, grace: float = 3.0) -> int:
    """The stop, for a caller that already holds the slot's start lock."""
    state = _STATE.pop(p.session_id, None)
    if state is not None:
        # before any signal: a respawn decision in flight settles against it
        state.stopping = True
    procs = state.procs if state is not None else []
    live = [q for q in procs if q.returncode is None]
    for q in live:
        try:
            q.terminate()
        except ProcessLookupError:
            pass
    if live:
        try:
            await asyncio.wait_for(
                asyncio.gather(*(q.wait() for q in live), return_exceptions=True), grace
            )
        except asyncio.TimeoutError:
            for q in live:
                try:
                    q.kill()
                except ProcessLookupError:
                    pass
    killed = len(live)
    # a stack this process does not fully own — no bookkeeping at all (an app
    # restart, or a second stop), an adopted one, or its own children that
    # outlived the ladder — is signalled by uid plus argv, the only match that
    # finds it
    if state is None or state.adopted or await _cdp_version(p, timeout=0.5) is not None:
        killed += await _kill_stack(p, grace)
    return killed


#: one resize at a time per slot (like ``_STARTS``): two resizes racing
#: would interleave a live CDP set with a restart and settle on neither.
_RESIZE_LOCKS: dict[str, asyncio.Lock] = {}


def _resize_lock(slot: str) -> asyncio.Lock:
    lock = _RESIZE_LOCKS.get(slot)
    if lock is None:
        lock = _RESIZE_LOCKS[slot] = asyncio.Lock()
    return lock


def _get_window_bounds(p: BrowserPlan):
    from app.iso.cdp import get_window_bounds

    return get_window_bounds(p)


def _set_window_size(p: BrowserPlan, width: int, height: int):
    from app.iso.cdp import set_window_size

    return set_window_size(p, width, height)


def _maximize_window(p: BrowserPlan):
    from app.iso.cdp import maximize_window

    return maximize_window(p)


async def resize(p: BrowserPlan, width: int, height: int) -> dict:
    """Resize the main window to width×height, live when the framebuffer
    allows it.

    A size inside the live framebuffer is a CDP ``Browser.setWindowBounds``
    and the tabs survive. A size past it cannot be reached live — Xvfb's
    screen is set at spawn — so the stack is stopped and re-raised at the
    new geometry (the profile survives; the tabs do not).

    The framebuffer is the only ceiling this code can see, so a request past
    it goes straight to the re-raise and never to a live attempt: without a
    window manager Chromium neither clamps a set to the display nor reports
    a clamp (upstream ``X11Window`` assumes the request goes through), so an
    off-screen window reads back at the size that was asked for and a
    "verified" set would be a lie. The ceiling is the stack's recorded
    geometry or — for a stack this process did not start — the ``-screen``
    its Xvfb was launched with (:func:`_screen_of`).
    """
    check_bounds(width, height)
    async with _resize_lock(p.slot), start_lock(p.slot):
        # The start lock for the whole attempt, not just a restart: the
        # CDP probe and the recorded screen are only trustworthy under
        # it, and a stop or a fresh ensure must not interleave between
        # the probe and the live set (landing the set on a successor
        # stack, or reporting the screen the old one was started at).
        if await _cdp_version(p) is None:
            raise BrowserError(f"{p.slot}: no browser answering on its CDP port")
        # The live framebuffer: the stack's recorded geometry, or — for an
        # adopted one — the Xvfb that owns the display. A maximized window's
        # bounds do NOT prove it — without a window manager Chromium reports
        # a guessed size for a maximized window (1050x1004 on a 1440x900
        # framebuffer), so treating those bounds as the display would restart
        # a stack whose framebuffer fits the request.
        state = _STATE.get(p.session_id)
        screen_size = await asyncio.to_thread(_screen_of, p, state)
        if screen_size is not None and (width > screen_size[0] or height > screen_size[1]):
            return await _restart_at_locked(p, width, height)
        try:
            got = await _set_window_size(p, width, height)
        except Exception as e:
            # A request that fits the framebuffer is not a restart: the
            # display holds the size, so a mismatch there is not
            # display-too-small evidence, and closing the tabs to re-raise
            # at it would be worse than the refusal.
            #
            # With the geometry unknowable (nothing recorded, no readable
            # Xvfb argv) the live attempt is all the evidence there is, and
            # a read-back clamped *down* is the one shape that argues the
            # display is smaller than the request: re-raise at it. That is a
            # fallback, not the ceiling detector — a WM-less Chromium does
            # not clamp (see the docstring), so in the normal case an
            # oversized request never reaches here. A read-back *larger*
            # than the request is a floor (Chromium's minimum window size),
            # not a ceiling, and re-raising at the same geometry would clamp
            # up again. Every other failure (transport, unreadable bounds, a
            # state the window manager would have kept) leaves the stack and
            # its tabs untouched, and the human retries.
            from app.iso.cdp import BoundsMismatch

            if isinstance(e, BoundsMismatch) and screen_size is None:
                got = e.got if isinstance(e.got, dict) else {}
                try:
                    clamped_down = got["width"] < width or got["height"] < height
                except (KeyError, TypeError, ValueError):
                    clamped_down = False
                if clamped_down:
                    log.info(
                        "browser %s: %sx%s does not fit the live framebuffer; "
                        "re-raising the stack at the new geometry",
                        p.session_id, width, height,
                    )
                    return await _restart_at_locked(p, width, height)
            raise BrowserError(
                f"{p.slot}: window did not resize to {width}x{height} ({e})"
            ) from e
        # _set_window_size verifies against the request, so a return
        # here already landed at width×height.
        return {
            "width": width, "height": height,
            "windowState": got["windowState"],
            "screen": ({"width": screen_size[0], "height": screen_size[1]}
                       if screen_size else None),
            "restarted": False,
        }


async def _restart_at_locked(p: BrowserPlan, width: int, height: int) -> dict:
    """The re-raise, for a caller already holding the slot's start lock.

    The re-raise is verified, not assumed: ``_ensure_started`` reports an
    already-up stack as-is, so if CDP still answers after the stop the
    old stack was never taken down and this is a plain ``BrowserError``
    (nothing went down, nothing is announced). Once the stop has taken,
    a failed re-raise or an unverified window is a ``RestartFailed`` —
    the stack went down, and the lifecycle announces that even though
    the human sees an error. The post-restart sizing stays under the
    lock: a stop or wipe must not take the new stack down between the
    raise and its verification."""
    log.info(
        "browser %s: re-raising the stack at %sx%s", p.session_id, width, height
    )
    await stop_locked(p)
    try:
        out = await _ensure_started(p, screen=(width, height))
    except Exception as e:
        raise RestartFailed(
            f"{p.slot}: browser stopped for a {width}x{height} display "
            f"but the re-raise failed ({e})",
            started=False,
        ) from e
    if not out.get("started"):
        raise BrowserError(
            f"{p.slot}: browser still answering after stop — "
            f"not re-raised at {width}x{height}"
        )
    # A fresh --start-maximized is nominal without a window manager, so
    # size the window to the new framebuffer explicitly. The sizing
    # verifies against the request (``cdp.set_window_size``), so a
    # guessed or clamped read-back is an error, never a success with
    # the wrong size: the restart did happen, but the window did not
    # land at the requested geometry, and the human must hear that.
    try:
        got = await _set_window_size(p, width, height)
    except Exception as e:
        raise RestartFailed(
            f"{p.slot}: browser re-raised at {width}x{height} but its "
            f"window did not resize to it ({e})",
            started=True,
        ) from e
    return {
        "width": got["width"], "height": got["height"],
        "windowState": got["windowState"],
        "screen": {"width": width, "height": height},
        "restarted": True,
    }


async def maximize(p: BrowserPlan) -> dict:
    """Fill the main window back to its display."""
    # The same per-slot lock as resize: a fill racing a resize would
    # settle on neither (and a resize past the framebuffer restarts
    # the stack out from under an unlocked fill). The start lock too,
    # for the whole fill: the framebuffer and the CDP probe are
    # only trustworthy under it, and a stop or a fresh ensure must not
    # interleave between them and the set. The set itself verifies
    # against the request, so a fill CDP ignored is a refusal, not a
    # success reporting the old window.
    async with _resize_lock(p.slot), start_lock(p.slot):
        if await _cdp_version(p) is None:
            raise BrowserError(f"{p.slot}: no browser answering on its CDP port")
        screen_size = await asyncio.to_thread(_screen_of, p, _STATE.get(p.session_id))
        try:
            # a maximized state is a promise a window manager would keep; with
            # none, sizing the window to the framebuffer is the fill that
            # actually happens
            if screen_size:
                got = await _set_window_size(p, screen_size[0], screen_size[1])
            else:
                got = await _maximize_window(p)
        except Exception as e:
            raise BrowserError(
                f"{p.slot}: window did not fill its display ({e})"
            ) from e
        return {
            "width": got["width"], "height": got["height"],
            "windowState": got["windowState"],
            "screen": ({"width": screen_size[0], "height": screen_size[1]}
                       if screen_size else None),
            "restarted": False,
        }


async def wipe_area(p: BrowserPlan) -> dict:
    """Delete one slot's browser area for good — the only path that removes it
    (the profile is durable and excluded from ``release()``'s sweep, so a
    rotting one needs an explicit human act). The endpoint must go quiet
    first: removing a profile under a still-writing browser leaves a
    lock-laden corpse the next start cannot open."""
    for _ in range(20):
        if await _cdp_version(p, timeout=0.5) is None:
            break
        await asyncio.sleep(0.25)
    else:
        raise BrowserError(
            f"{p.cdp_url} is still answering — stop the browser before wiping its profile"
        )
    if not os.path.isdir(p.area):
        _footprint_forget(p.area)  # gone by other means: no meter may outlive it
        return {"wiped": False, "files": 0, "bytes": 0, "path": p.area}
    files, size = await asyncio.to_thread(_tree_footprint, p.area)
    await asyncio.to_thread(shutil.rmtree, p.area)  # root removes what the slot owns
    # after the rmtree, not before: a status walking the area mid-delete would
    # cache a partial count and sit out the TTL with it
    _footprint_forget(p.area)
    return {"wiped": True, "files": files, "bytes": size, "path": p.area}


def _tree_footprint(root: str) -> tuple[int, int]:
    files = total = 0
    for base, _dirs, names in os.walk(root, followlinks=False):
        for name in names:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                continue
            files += 1
    return files, total


#: The profile's footprint is a meter, not truth: a walk is O(profile) and a
#: warm Chrome profile is tens of thousands of files, so status calls within a
#: short window pay it once. Only an existing dir is cached — a profile that
#: does not exist yet (the browser has not seeded it) must show up on the next
#: call, not sit out the TTL as an empty one. The wipe recomputes exactly on
#: the way out, so the deletion's report is never the meter — and forgets the
#: area, so the next status is not the pre-wipe one beside ``exists: false``.
_FOOTPRINT_TTL_SEC = 30.0
_footprint_cache: dict[str, tuple[float, int, int]] = {}


def _footprint_forget(root: str) -> None:
    """Drop every cached meter at or under a path. A TTL entry outlives the tree
    it measured; only the wipe deletes one, and it must not hand the meter back
    as if the files stood."""
    for key in [k for k in _footprint_cache if k == root or k.startswith(root + "/")]:
        del _footprint_cache[key]


def _footprint_cached(path: str) -> tuple[int, int]:
    now = time.monotonic()
    hit = _footprint_cache.get(path)
    if hit is not None and now - hit[0] < _FOOTPRINT_TTL_SEC:
        return hit[1], hit[2]
    files, size = _tree_footprint(path)
    if os.path.isdir(path):
        _footprint_cache[path] = (now, files, size)
    return files, size


async def status(p: BrowserPlan, *, wanted: bool) -> dict:
    """What a human needs to decide whether to tap into this browser: is it
    up, whose profile is it, and what is wrong if it is not."""
    cdp = await _cdp_version(p)
    vnc_up = await _tcp_open(p.vnc_port)
    xvfb_up = await asyncio.to_thread(_x_listening, _x_socket(p))
    files, size = await asyncio.to_thread(_footprint_cached, p.profile)
    try:
        # how stale the slot's logins are: the hand-over-vs-wipe meter
        age_days = max(0.0, (time.time() - os.path.getmtime(p.profile)) / 86400.0)
    except OSError:
        age_days = None
    golden_exists = os.path.isdir(p.golden)
    golden_mode = golden_owner = None
    # the seed's emptiness, not just its existence: ensure_golden makes the
    # directory on any guest with the browser user, so "exists" says nothing
    # about whether it holds logins
    golden_entries = await asyncio.to_thread(_dir_count, p.golden) if golden_exists else 0
    if golden_exists:
        st = os.stat(p.golden)
        golden_mode = statmod.S_IMODE(st.st_mode)
        golden_owner = _user_of(st.st_uid)
    problems: list[str] = []
    if wanted and not cdp:
        problems.append("no browser answering on its CDP port")
    if wanted and cdp and not vnc_up:
        problems.append("x11vnc is not answering — the viewer will not connect")
    if golden_exists and golden_mode != 0o700:
        problems.append(f"golden profile mode is {oct(golden_mode)}, expected 0700")
    for binary in ("chromium", "Xvfb", "x11vnc"):
        if shutil.which(binary, path=DEFAULT_PATH) is None:
            problems.append(f"{binary} is not installed")
    state = _STATE.get(p.session_id)
    mine = sum(1 for q in state.procs if q.returncode is None) if state is not None else 0
    # One population on either side of a restart: every uid+argv match on this
    # slot's stack — chromium's own children included, the same set stop()
    # signals. The children are only a floor: a scan that misses must never
    # read a live browser as 0. One walk serves the count and the framebuffer
    # below — an adopted stack's display comes out of the same scan.
    scanned = await asyncio.to_thread(_browser_stack, p)
    stack = len(scanned) or mine
    # the live window, when CDP answers; the framebuffer this stack runs on
    # (recorded, or read from the adopted stack's Xvfb).
    # The window probe is a meter, not a gate: three CDP round trips at
    # a 10 s timeout each must not stall a status fetch on a browser
    # that accepts the socket and never answers, so the whole probe
    # gets one short budget here, not a timeout per call.
    window = None
    if cdp:
        try:
            window = await asyncio.wait_for(_get_window_bounds(p), timeout=3.0)
        except asyncio.TimeoutError:
            window = None
    screen_size = _screen_of(p, state, scanned)
    screen = ({"width": screen_size[0], "height": screen_size[1]}
              if screen_size else None)
    return {
        "wanted": wanted,
        "up": bool(cdp),
        "slot": p.slot,
        "display": p.display,
        "cdp_port": p.cdp_port,
        "vnc_port": p.vnc_port,
        "cdp_url": p.cdp_url,
        "cdp": {"answering": cdp is not None, "browser": (cdp or {}).get("Browser")},
        "window": window,
        "screen": screen,
        "vnc_port_open": vnc_up,
        "xvfb_socket": xvfb_up,
        "processes": stack,
        "profile": {
            "path": p.profile,
            "exists": os.path.isdir(p.profile),
            "files": files,
            "bytes": size,
            "age_days": None if age_days is None else round(age_days, 1),
            "durable": True,
        },
        "golden": {
            "path": p.golden,
            "exists": golden_exists,
            "entries": golden_entries,
            "mode": golden_mode,
            "owner": golden_owner,
        },
        "log": p.log_path,
        "problems": problems,
    }


def cdp_url_for(slot: str, ports: BrowserPorts) -> str:
    """The CDP URL a slot's browser answers on — derived from the slot name, so
    the launch env can carry it without a live plan (a session can never name a
    browser that is not its own)."""
    return f"http://{LOOPBACK}:{ports.cdp_base + slot_index(slot)}"


#: The agent's summon-a-human marker, in the session's own outbox — the area
#: that already exists for handing things out. A session cannot be given an API
#: credential (the API authenticates no user, so any credential handed to a slot
#: would let it drive every other session); a file needs no such trade-off and
#: works from a shell mid-captcha.
HANDOFF_FILE = "HANDOFF.md"
HANDOFF_NOTE_MAX = 200
#: How much of the marker is read at all: it is agent-written bytes, and the
#: headline is the only thing they are good for.
HANDOFF_READ_MAX = 1024


def _open_handoff(path: str, uid: int | None) -> tuple[int, os.stat_result] | None:
    """Open the marker through the root-read gate (:func:`owned_open`), which
    returns the descriptor's own stat with the fd — the recorded signature and
    the bytes read are the same file's, with no second fstat.
    """
    return owned_open(path, uid)


def handoff_marker(path: str, uid: int | None) -> tuple[float, int, int] | None:
    """``(mtime, size, uid)`` of the marker, or None. For a caller that only
    needs to know the marker is there and is the session's own."""
    got = _open_handoff(path, uid)
    if got is None:
        return None
    fd, st = got
    try:
        os.close(fd)
    except OSError:
        pass
    return (st.st_mtime, st.st_size, st.st_uid)


def read_handoff(path: str, uid: int | None) -> tuple[tuple[float, int], str] | None:
    """``((mtime, size), headline)`` from ONE gated open: the signature the sweep
    records and the text the human reads are then guaranteed to be the same
    file's. None when the marker is not the session's own."""
    got = _open_handoff(path, uid)
    if got is None:
        return None
    fd, st = got
    try:
        raw = os.read(fd, HANDOFF_READ_MAX)
    except OSError:
        raw = b""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return ((st.st_mtime, st.st_size), _first_line(raw))


def _handoff_put_back(dir_fd: int, name: str, tmp: str) -> bool:
    """Put the renamed entry back at ``name``, or drop it when a newer
    entry stands there. A hard link is created first: it fails instead of
    replacing a standing entry, so no check-then-rename window exists.
    True when the entry is back at ``name`` as its single link, or a newer
    entry stands at ``name`` and the private copy was dropped; False when
    it is still parked under ``tmp`` or left dual-linked (the ownership
    gate rejects ``nlink > 1``, so a dual-linked restore hides the
    marker)."""
    try:
        os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
    except FileExistsError:
        # A newer entry stands at ``name``: the private copy is redundant.
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            log.warning("handoff marker: could not drop renamed copy %s", tmp)
        return True
    except OSError:
        log.warning("handoff marker %s: could not restore %s", name, tmp)
        return False
    try:
        os.unlink(tmp, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        log.warning(
            "handoff marker %s: restored, but could not drop private name %s; "
            "marker left dual-linked", name, tmp)
        return False


def delete_handoff_marker(path: str, uid: int | None) -> tuple[str, tuple[float, int, int] | None]:
    """Delete the marker, but only if the entry captured is this session's own.

    Returns ``(outcome, sig)``: ``deleted`` / ``absent`` (nothing verified
    as this session's own — no marker, wrong owner, symlink, hardlink, uid
    unresolvable — or the entry vanished before the rename) / ``failed``
    (verified, but the removal itself raised, so the marker still stands).
    ``sig`` is the verified signature on every path after the initial gate
    (None only when the gate rejected); once the rename has landed it is
    the *captured* entry's signature from the re-verifying ``fstat``, not
    the initial gate's — the caller suppresses exactly that marker on
    ``failed``.

    The entry is renamed to a name only this process knows, then the
    private copy is re-verified by ``fstat`` before unlinking it, so a
    marker the agent writes after the rename is never touched. The
    semantics are handler-time: whatever stands at the path when the
    rename lands is the marker being cleared.
    """
    got = _open_handoff(path, uid)
    if got is None:
        return "absent", None
    _fd, st = got
    try:
        os.close(_fd)
    except OSError:
        pass
    sig = (st.st_mtime, st.st_size, st.st_uid)
    name = os.path.basename(path)
    try:
        dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return "failed", sig
    try:
        tmp = f".{name}.deleting-{secrets.token_hex(16)}"
        try:
            os.rename(name, tmp, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileNotFoundError:
            return "absent", sig
        except OSError:
            return "failed", sig
        try:
            rfd = os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        except OSError:
            # No descriptor to fstat: fall back to a stat of the private
            # name (only this process knows it) so ``sig`` still describes
            # the captured entry, not the pre-rename gate's file.
            try:
                captured = os.stat(tmp, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                captured = None
            if captured is not None:
                sig = (captured.st_mtime, captured.st_size, captured.st_uid)
            _handoff_put_back(dir_fd, name, tmp)
            return "failed", sig
        try:
            rst = os.fstat(rfd)
        except OSError:
            rst = None
        finally:
            try:
                os.close(rfd)
            except OSError:
                pass
        if rst is not None:
            # The rename may have captured a rewrite/replacement that
            # landed after the initial gate: from here on, ``sig`` must
            # describe this entry, or a ``failed`` suppression would
            # miss the restored marker and the tick would re-fire it.
            sig = (rst.st_mtime, rst.st_size, rst.st_uid)
        if (
            rst is None
            or not statmod.S_ISREG(rst.st_mode)
            or rst.st_uid != uid
            or rst.st_nlink > 1
        ):
            if not _handoff_put_back(dir_fd, name, tmp):
                return "failed", sig
            return "absent", None
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            _handoff_put_back(dir_fd, name, tmp)
            return "failed", sig
        return "deleted", sig
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _first_line(raw: bytes) -> str:
    for line in raw.decode("utf-8", "replace").splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text[:HANDOFF_NOTE_MAX]
    return "the agent asked for the browser"


def absent_status(session_id: str, slot: str, reason: str, wanted: bool) -> dict:
    """The status of a session whose browser cannot even be planned (no pool on
    this host, an unindexable slot name, or simply no browser asked for). A 200
    with the reason: a 503 would say "the app is broken" when the truth is
    "this session has no browser"."""
    return {
        "session_id": session_id,
        "wanted": wanted,
        "up": False,
        "slot": slot,
        "display": 0,
        "cdp_port": 0,
        "vnc_port": 0,
        "cdp_url": "",
        "cdp": {"answering": False, "browser": None},
        "window": None,
        "screen": None,
        "vnc_port_open": False,
        "xvfb_socket": False,
        "processes": 0,
        "profile": {"path": "", "exists": False, "files": 0, "bytes": 0,
                    "age_days": None, "durable": True},
        "golden": {"path": "", "exists": False, "entries": 0, "mode": None,
                  "owner": None},
        "log": "",
        "handoff": None,
        "watching": False,
        "subject": None,
        "problems": [reason],
    }


def forget(session_id: str) -> None:
    """A session that is leaving: the release (called from its step 1, before
    anything is killed) or the app's shutdown bookkeeping. The flag — not a
    cancel — is what matters: the x11vnc supervisor settles its next respawn
    decision against it and exits, so a spawn can never land after the
    release's one-shot uid-kill scan. The processes are nobody's children to
    reap here — killing the uid is release step 3."""
    state = _STATE.pop(session_id, None)
    if state is not None:
        state.stopping = True


#: The unprivileged owner of the golden profile. It owns no session and runs no
#: agent: it exists so the template's owner is neither root nor any slot — a
#: browser process can never read it, only the root app, and only to copy it.
GOLDEN_USER = "browser"


def ensure_golden(state: StatePaths) -> str | None:
    """Create the golden area (0700, owned by the ``browser`` user) if it is
    missing. Root does it because the state volume is root's; the mode and the
    owner keep the template out of every agent's reach. Returns a note when the
    image has no such user (a dev checkout), never an exception.

    With no unprivileged owner there is NO golden area, not a root-owned one:
    a root-owned seed would fail the doctor once the ``browser`` user exists,
    and a dev box has no logins to seed anyway.
    """
    import pwd

    golden = state.browser_golden
    try:
        pw = pwd.getpwnam(GOLDEN_USER)
    except KeyError:
        return f"{GOLDEN_USER!r} does not exist: no golden area (dev)"
    if not os.path.isdir(golden):
        os.makedirs(state.browser, exist_ok=True)
        os.makedirs(golden, exist_ok=True)
        os.chmod(golden, 0o700)
        os.chown(golden, pw.pw_uid, pw.pw_gid)
    return None


def _user_of(uid: int) -> str:
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _dir_count(path: str) -> int:
    """Top-level entries of a directory (0 when it cannot be read). For the
    golden seed this is the same emptiness predicate ``ensure_area`` copies on:
    a directory that exists and holds nothing is not a seed."""
    try:
        return len(os.listdir(path))
    except OSError:
        return 0

