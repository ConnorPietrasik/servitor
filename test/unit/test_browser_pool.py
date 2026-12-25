"""Unit: the per-slot browser pool (the parts that need no root and no chromium).

Under test is the *derivation and the gates*, not the processes: the
ports/display/paths a slot gets (a session must never name another session's
browser), what a golden clone carries and what is not a seed at all, how a
browser that outlived its starter is still found and stopped, the once-per-slot
start, what counts as an X server being up, the handoff marker's ownership
rules, and the registry columns that make a browser a create-time property.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.iso.browser as browser_mod
from app.caps import TOOL_INHERIT, Grant
from app.env import ConfigError, deployment_ints
from app.iso.cdp import BoundsMismatch
from app.iso.browser import (CLONE_EXCLUDE, GOLDEN_USER, BrowserError,
                             BrowserPorts, _browser_stack, _x_listening,
                             _x_socket, absent_status, cdp_url_for, ensure_area,
                             ensure_golden, handoff_marker, plan, read_handoff,
                             slot_index, stop, wipe_area)
from app.iso.layout import state_paths
from app.iso.spawn import SlotIdentity
from app.registry import ALLOCATED, Registry

BROWSER_GRANT = Grant(capabilities=("bash", "browser"), tools=TOOL_INHERIT,
                      browser=True, lib=False, preset="browser")
PLAIN_GRANT = Grant(capabilities=("read", "bash"), tools=TOOL_INHERIT,
                    browser=False, lib=False, preset="normal")

PORTS = BrowserPorts(cdp_base=9300, vnc_base=5900)


@pytest.fixture(autouse=True)
async def _supervisors_do_not_outlive_their_test():
    """An ensure_started in a test leaves an x11vnc supervisor task behind (its
    fake VNC never dies); the loop is function-scoped, so the flag is set, the
    task cancelled and drained before it can outlive the test it belongs to.
    (Production never cancels these — the flag is the stop — but a test's fake
    world has no release to set it, so the teardown takes the fast path.)"""
    yield
    for state in list(browser_mod._STATE.values()):
        state.stopping = True
    tasks = [s.task for s in browser_mod._STATE.values() if s.task is not None]
    for t in tasks:
        t.cancel()
    for t in tasks:
        with contextlib.suppress(BaseException):
            await t
    browser_mod._STATE.clear()


def _slot(name: str = "slot1", uid: int = 9001) -> SlotIdentity:
    return SlotIdentity(name=name, uid=uid, gid=uid, home=f"/home/{name}")


@pytest.fixture()
def state(tmp_path):
    return state_paths(str(tmp_path / "state"))


def test_plan_derives_everything_from_the_slot_name(state):
    p = plan(session_id="s1", slot=_slot("slot3", 9003), state=state, ports=PORTS)
    assert (p.display, p.cdp_port, p.vnc_port) == (3, 9303, 5903)
    assert p.uid == 9003
    # the profile and the area it lives in are the SLOT's, under the browser area
    assert p.profile == f"{state.browser}/slot3/profile"
    assert p.area == f"{state.browser}/slot3"
    assert p.cdp_url.endswith(":9303")
    assert p.display_arg == ":3"
    # the launch env's URL is the same derivation, from the name alone
    assert cdp_url_for("slot3", PORTS) == p.cdp_url


def test_port_bases_are_validated_like_every_other_env_parse():
    """A typo'd base is a ConfigError, not a bare ValueError out of App.__init__
    (the app dies with the env file's fault, same as every other bad int)."""
    for bad in ("abc", "9 300", "9.3", "0x249c"):
        for name in ("SERVITOR_BROWSER_CDP_PORT_BASE", "SERVITOR_BROWSER_VNC_PORT_BASE"):
            with pytest.raises(ConfigError, match="must be an integer"):
                deployment_ints({name: bad})
    for bad in ("0", "65535", "65536"):
        with pytest.raises(ConfigError, match="slot pool"):
            deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": bad})


def test_the_two_port_bases_may_not_overlap():
    """A port shared between the CDP and VNC pools is a bind failure at the
    first browser start (uvicorn/x11vnc/chromium all bind at boot time): the
    config is the thing to refuse, not the symptom."""
    with pytest.raises(ConfigError, match="overlap"):
        deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": "5900"})  # same range twice
    with pytest.raises(ConfigError, match="overlap"):
        deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": "5910"})  # 5911..5916 shared
    # adjacent ranges are fine
    out = deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": "5883",
                           "SERVITOR_BROWSER_VNC_PORT_BASE": "5900"})
    assert out["SERVITOR_BROWSER_CDP_PORT_BASE"] == 5883


def test_no_slot_endpoint_may_use_the_vnc_standard_port():
    """5900 is the port x11vnc's stray default listener always occupies, and
    the guest firewall drops it for every uid (deploy/guest/firewall-nftables.sh)
    — a slot endpoint on it would answer on a port the app itself can never
    reach. The overlap check above cannot see this: a pool adjacent UNDER the
    standard port passes it and still lands a slot port on it."""
    # cdp_base=5884: slot16's CDP port is 5900 (the overlap check accepts this)
    with pytest.raises(ConfigError, match="standard port"):
        deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": "5884"})
    # vnc_base=5890: slot10's VNC port is 5900
    with pytest.raises(ConfigError, match="standard port"):
        deployment_ints({"SERVITOR_BROWSER_VNC_PORT_BASE": "5890"})
    # the boundary just below the pool is legal: 5883's pool ends at 5899
    out = deployment_ints({"SERVITOR_BROWSER_CDP_PORT_BASE": "5883"})
    assert out["SERVITOR_BROWSER_CDP_PORT_BASE"] == 5883
    # and a moved base stays legal: the stray port is 5900, not the base
    out = deployment_ints({"SERVITOR_BROWSER_VNC_PORT_BASE": "6100"})
    assert out["SERVITOR_BROWSER_VNC_PORT_BASE"] == 6100


def test_slot0_and_non_slots_get_no_browser(state):
    # slot0 is the doctor's probe slot: outside the app's pool, and the
    # firewall pins no port for it — a browser on it would answer on a port
    # every other slot can drive
    with pytest.raises(BrowserError):
        plan(session_id="s", slot=_slot("slot0", 9000), state=state, ports=PORTS)
    for bad in ("browser", "slot", "slotx", "root"):
        with pytest.raises(BrowserError):
            slot_index(bad)
    # past the pinned range is a different refusal, and the reason is the
    # firewall: deploy/guest/firewall-nftables.sh pins slot1..slot16's ports to
    # their own uid, so a slot17 browser would answer on a port every other slot
    # can drive. A wider --slots pool is fine; those slots just get no browser.
    with pytest.raises(BrowserError, match="firewall"):
        slot_index("slot17")
    with pytest.raises(BrowserError, match="firewall"):
        plan(session_id="s", slot=_slot("slot17", 9017), state=state, ports=PORTS)


def test_clone_keeps_logins_and_drops_caches(state, monkeypatch):
    """The clone is what makes a logged-in template usable in parallel: cookies
    and storage ride along, the volatile caches do not (they are the megabytes,
    and Chrome rebuilds them). Excluded-by-name, so a Chrome that moves a file
    between directories still carries the logins — the cost, if a NEW cache dir
    appears, is that it is silently copied too (the doctor's golden-size check
    is the meter for that)."""
    golden = Path(state.browser_golden)
    (golden / "Default" / "Network").mkdir(parents=True)
    (golden / "Default" / "Cache").mkdir()
    (golden / "Default" / "Cache" / "f0").write_text("x")
    (golden / "Default" / "Code Cache" / "x").parent.mkdir()
    (golden / "Default" / "Code Cache" / "x").write_text("x")
    (golden / "Default" / "Service Worker").mkdir()
    (golden / "Default" / "Service Worker" / "x").write_text("x")
    (golden / "Crashpad").mkdir()
    (golden / "Crashpad" / "x").write_text("x")
    (golden / "Default" / "Network" / "Cookies").write_text("cookies")
    (golden / "Default" / "Local Storage").mkdir()
    (golden / "Local State").write_text("{}")
    assert "Cache" in CLONE_EXCLUDE and "Service Worker" in CLONE_EXCLUDE

    # chown/chmod are root's business; here we only judge what landed where
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)

    p = plan(session_id="s", slot=_slot("slot2", 9002), state=state, ports=PORTS)
    note = ensure_area(p)
    assert note and "seeded from" in note and "no profile yet" in note
    prof = p.profile
    assert os.path.isfile(f"{prof}/Default/Network/Cookies")
    assert os.path.isdir(f"{prof}/Default/Local Storage")
    assert os.path.isfile(f"{prof}/Local State")
    for gone in ("Cache", "Code Cache", "Service Worker"):
        assert not os.path.exists(f"{prof}/Default/{gone}")
    assert not os.path.exists(f"{prof}/Crashpad")

    # an existing clone is never re-copied over (a live session's logins win)
    assert ensure_area(p) is None
    assert os.path.isfile(f"{prof}/Default/Network/Cookies")


def test_the_xauth_cookie_is_written_before_the_server_reads_it(state, monkeypatch):
    """The display's gate is the cookie file: an Xvfb that loads no cookie
    accepts every local connection, so the app writes it on every cold start —
    one record in the layout the image's X stack reads (big-endian Xau: family
    Local, this host, the slot's display number, the protocol name without its
    NUL, 16 random bytes), 0600 and slot-owned, and replaced whole (Xvfb must
    never see a half-written file)."""
    import shutil as which_shutil

    chowns: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: chowns.append((path, uid, gid)))
    p = plan(session_id="s", slot=_slot("slot3", 9003), state=state, ports=PORTS)
    os.makedirs(p.area, exist_ok=True)
    browser_mod._write_xauth(p)

    raw = open(p.xauth, "rb").read()
    pos = 0

    def take(n: int) -> bytes:
        nonlocal pos
        out = raw[pos:pos + n]
        assert len(out) == n
        pos += n
        return out

    family = int.from_bytes(take(2), "big")
    fields: list[bytes] = []
    while pos < len(raw):
        n = int.from_bytes(take(2), "big")
        fields.append(take(n))
    assert family == 256  # FamilyLocal (the numbering the image's libXau uses)
    assert fields[0] == socket.gethostname().encode()
    assert fields[1] == b"3"  # slot3's display number
    assert fields[2] == b"MIT-MAGIC-COOKIE-1"  # no trailing NUL
    assert len(fields[3]) == 16  # the cookie

    assert os.stat(p.xauth).st_mode & 0o777 == 0o600
    assert chowns == [(f"{p.xauth}.tmp", 9003, 9003)]
    assert not os.path.exists(f"{p.xauth}.tmp")

    # a cold start rotates the cookie: nothing live holds the old one
    first = open(p.xauth, "rb").read()
    browser_mod._write_xauth(p)
    assert open(p.xauth, "rb").read() != first

    # the record the app wrote is the record the real xauth reads back
    if which_shutil.which("xauth") is not None:
        import subprocess

        out = subprocess.run(
            ["xauth", "-f", p.xauth, "list"], capture_output=True, text=True,
        ).stdout
        assert "MIT-MAGIC-COOKIE-1" in out and p.display_arg.strip(":") in out


def test_a_stale_xauth_tmp_from_a_hard_kill_cannot_wedge_cold_starts(state, monkeypatch):
    """A hard kill between tmp creation and replace leaves `xauth.tmp` behind:
    nothing but the app ever writes that name, so the next cold start clears
    it and writes a fresh cookie — without the clear, one SIGKILL would block
    the slot's browser forever (and with an unhelpful 500)."""
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: None)
    p = plan(session_id="s", slot=_slot("slot3", 9003), state=state, ports=PORTS)
    os.makedirs(p.area, exist_ok=True)

    tmp = f"{p.xauth}.tmp"
    with open(tmp, "wb") as f:
        f.write(b"half of a dead attempt")

    browser_mod._write_xauth(p)

    assert not os.path.exists(tmp)
    assert os.stat(p.xauth).st_mode & 0o777 == 0o600
    assert b"half of a dead attempt" not in open(p.xauth, "rb").read()


def test_clone_without_a_golden_says_so(state, monkeypatch):
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    p = plan(session_id="s", slot=_slot("slot1"), state=state, ports=PORTS)
    note = ensure_area(p)
    assert note and state.browser_golden in note


def test_an_empty_golden_is_no_seed(state, monkeypatch):
    """A golden directory that holds nothing is not a seed: copying it would
    report a seed that never existed and leave the slot starting empty with no
    hint that the seed is what is missing."""
    (Path(state.browser_golden)).mkdir(parents=True)
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    p = plan(session_id="s", slot=_slot("slot1"), state=state, ports=PORTS)
    note = ensure_area(p)
    assert note and "no seed profile" in note
    assert os.path.isdir(p.profile)


def test_no_browser_user_means_no_golden_area_at_all(state, monkeypatch):
    """A host with no unprivileged owner for the seed (a dev checkout) gets NO
    golden directory: a root-owned seed would fail the doctor the moment the
    user exists, and there is nothing to seed anyway."""
    import pwd

    def missing(name):
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", missing)
    note = ensure_golden(state)
    assert note and GOLDEN_USER in note
    assert not os.path.exists(state.browser_golden)


def test_the_stack_match_is_uid_program_and_argv(state, monkeypatch):
    """The kill that stops an adopted browser reaches this slot's browser stack
    and nothing else: same uid is not enough (that is the session's own pi), the
    program must be one of the three stack binaries (a slot-uid shell that merely
    names the profile in its argv is the agent's own tooling, and it is not to
    be killed for reading the slot's browser), and the markers are this slot's
    own paths, so another slot's chromium is not it either."""
    p = plan(session_id="s1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    rows = {
        "10": (9001, ["/usr/bin/chromium", f"--user-data-dir={p.profile}"]),
        "11": (9001, ["/usr/bin/chromium", "--type=renderer", f"--user-data-dir={p.profile}"]),
        "12": (9001, ["/usr/bin/Xvfb", ":1", "-auth", p.xauth]),
        "13": (9001, ["/usr/bin/x11vnc", "-display", ":1", "-auth", p.xauth, "-rfbport", "5901"]),
        "14": (9001, ["/usr/bin/python3", "/usr/bin/pi", "--session-dir", "/srv/sessions/s1"]),
        "15": (9002, ["/usr/bin/chromium", f"--user-data-dir={p.profile.replace('slot1', 'slot2')}"]),
        # the agent's own tooling: slot uid, the profile named in argv, not the stack
        "16": (9001, ["/bin/bash", "-c", f"grep -r HANDOFF {p.profile}"]),
        "17": (9001, ["/usr/bin/grep", "-l", "xauth", p.xauth]),
    }
    monkeypatch.setattr(os.path, "isdir", lambda path: path == "/proc")
    monkeypatch.setattr(os, "listdir", lambda path: list(rows) + ["self"])
    monkeypatch.setattr("app.iso.browser._uid_of", lambda pid: rows[str(pid)][0])
    monkeypatch.setattr("app.iso.browser._cmdline_args", lambda pid: list(rows[str(pid)][1]))
    assert _browser_stack(p) == [10, 11, 12, 13]


#: the pid the geometry fixtures pretend /proc holds an Xvfb at
_XVFB_PID = 4242


def _stack_with_xvfb(monkeypatch, p, geometry: str | None):
    """Make /proc say this slot's stack carries an Xvfb launched at
    *geometry* (None: launched without ``-screen``). That argv is the only
    remaining record of a stack nobody here started — Xvfb's screen is fixed
    at spawn, so what it was launched with is what it is running."""
    argv = ["/usr/bin/Xvfb", ":9"]
    if geometry:
        argv += ["-screen", "0", geometry]
    argv += ["-auth", p.xauth]
    monkeypatch.setattr("app.iso.browser._browser_stack", lambda plan: [_XVFB_PID])
    monkeypatch.setattr("app.iso.browser._cmdline_args", lambda pid: list(argv))


def _no_stack(monkeypatch):
    """/proc holds no stack for this slot: the display is unknowable."""
    monkeypatch.setattr("app.iso.browser._browser_stack", lambda plan: [])


def test_the_display_of_a_stack_nobody_started_is_read_from_its_xvfb(state, monkeypatch):
    """An app restart empties the bookkeeping while Xvfb keeps running with its
    ``-screen`` in argv, and a resize must judge a request against that
    framebuffer instead of guessing: an unknown ceiling lets an oversized
    resize land off-screen and read back as a success. Nothing is guessed
    back either — no Xvfb in the stack, no ``-screen``, or a geometry that is
    not numbers is None, the unknown the callers already handle."""
    p = plan(session_id="geo1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    _stack_with_xvfb(monkeypatch, p, "1920x1080x24")
    assert browser_mod._stack_geometry(p) == (1920, 1080)

    # one fact, one source: a stack this process started keeps its recorded
    # geometry, and an adopted one falls back to the argv
    recorded = browser_mod._StackState(procs=[], screen=(800, 600))
    adopted = browser_mod._StackState(procs=[], adopted=True)
    assert browser_mod._screen_of(p, recorded) == (800, 600)
    assert browser_mod._screen_of(p, adopted) == (1920, 1080)

    # a geometry with no depth, and one that is not a geometry
    _stack_with_xvfb(monkeypatch, p, "1280x1024")
    assert browser_mod._stack_geometry(p) == (1280, 1024)
    _stack_with_xvfb(monkeypatch, p, "wide")
    assert browser_mod._stack_geometry(p) is None

    # an Xvfb started without -screen, and a stack with no Xvfb in it at all
    _stack_with_xvfb(monkeypatch, p, None)
    assert browser_mod._stack_geometry(p) is None
    _no_stack(monkeypatch)
    assert browser_mod._stack_geometry(p) is None
    assert browser_mod._screen_of(p, adopted) is None


async def test_stop_reaches_a_browser_this_process_never_started(state, monkeypatch):
    """An app restart empties the children list while the browser — whose
    profile is durable, so it is worth re-raising — is still up. The stack is
    found by uid plus argv and killed the way release kills: TERM, then KILL."""
    import signal as sig

    p = plan(session_id="s1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})  # the restart emptied it
    stack = [111, 222]
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("app.iso.browser._browser_stack", lambda plan: list(stack))
    monkeypatch.setattr(os, "kill", lambda pid, s: killed.append((pid, s)))

    assert await stop(p, grace=0.3) == 2
    assert killed == [
        (111, sig.SIGTERM), (222, sig.SIGTERM),
        (111, sig.SIGKILL), (222, sig.SIGKILL),  # still listed when grace ran out
    ]

    # nothing of this slot's running: a truthful 0, and no kill issued at all
    killed.clear()
    stack.clear()
    assert await stop(p, grace=0.2) == 0
    assert killed == []


async def test_a_dead_x11vnc_comes_back_but_never_into_a_down_stack(state, monkeypatch):
    """x11vnc is the one stack member whose death is recoverable in place — no
    display, no profile, no lock, only its port — so a crash respawns it while
    Xvfb and chromium keep running. It must NOT respawn into a stack that is
    going down: our own stop sets the stack's stopping flag before the kill
    lands, and a release's uid kill takes chromium with it (the CDP probe sees
    that)."""
    p = plan(session_id="vnc1", slot=_slot("slot2", os.getuid()), state=state,
             ports=PORTS)
    procs_by_name: dict[str, list] = {}
    up = {"chrome": False}

    class Proc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        name = Path(argv[0]).name
        proc = Proc()
        procs_by_name.setdefault(name, []).append(proc)
        if name == "chromium":
            up["chrome"] = True
        return proc

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    async def yes(*a, **kw):
        return True

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", yes)
    monkeypatch.delitem(browser_mod._STATE, "vnc1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot2", raising=False)

    assert (await browser_mod.ensure_started(p))["started"] is True
    assert list(procs_by_name) == ["Xvfb", "chromium", "x11vnc"]

    # a crash: the VNC dies on its own while the stack is still up — it comes
    # back, and the replacement joins the supervised stack (a stop reaches it)
    vnc = procs_by_name["x11vnc"][0]
    vnc.kill()
    deadline = asyncio.get_running_loop().time() + 5
    while len(procs_by_name["x11vnc"]) < 2:
        assert asyncio.get_running_loop().time() < deadline, "no respawn of a crashed VNC"
        await asyncio.sleep(0.02)
    assert browser_mod._STATE["vnc1"].procs[-1] is procs_by_name["x11vnc"][1]

    # our own teardown is not a crash: stop sets the flag before the kill
    # lands, so a VNC death inside it does not respawn
    assert await browser_mod.stop(p, grace=0.2) >= 1
    procs_by_name["x11vnc"][-1].kill()
    await asyncio.sleep(0.2)
    assert len(procs_by_name["x11vnc"]) == 2, \
        "a stop is not a crash: nothing respawns into a stack that is going down"


async def test_instant_death_streak_is_three_in_a_row(state, monkeypatch):
    """The respawn guard counts IMMEDIATE deaths in a row, not total respawns:
    the two-second window runs from each replacement's start to its death, and
    a replacement that outlives it breaks the streak. A VNC that dies once a
    day is never given up on; three fast deaths in a row still are (a wedged
    VNC must not become a respawn loop)."""
    p = plan(session_id="vnc-streak", slot=_slot("slot3", os.getuid()), state=state,
             ports=PORTS)
    vncs: list = []
    up = {"chrome": False}

    class Proc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        name = Path(argv[0]).name
        proc = Proc()
        if name == "x11vnc":
            vncs.append(proc)
        if name == "chromium":
            up["chrome"] = True
        return proc

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    async def yes(*a, **kw):
        return True

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", yes)
    monkeypatch.delitem(browser_mod._STATE, "vnc-streak", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot3", raising=False)

    async def wait_vncs(n: int):
        deadline = asyncio.get_running_loop().time() + 5
        while len(vncs) < n:
            assert asyncio.get_running_loop().time() < deadline, \
                f"expected a {n}th x11vnc (the streak bookkeeping stopped respawning)"
            await asyncio.sleep(0.02)

    try:
        assert (await browser_mod.ensure_started(p))["started"] is True

        # the original dies, and its replacement OUTLIVES the two-second window:
        # its death breaks any streak, so the count starts over from here
        vncs[0].kill()
        await wait_vncs(2)
        await asyncio.sleep(2.3)
        vncs[1].kill()
        # and three immediate deaths from here give up (the streak: 1, 2, 3)
        await wait_vncs(3)
        vncs[2].kill()
        await wait_vncs(4)
        vncs[3].kill()
        await wait_vncs(5)
        vncs[4].kill()
        await asyncio.sleep(0.5)
        assert len(vncs) == 5, \
            "three instant deaths in a row must end the supervision (and no earlier: " \
            "a replacement that ran longer resets the streak)"
    finally:
        await browser_mod.stop(p, grace=0.2)


async def test_a_stack_that_outlived_its_starter_is_adopted_and_watched(state, monkeypatch):
    """An app restart empties the bookkeeping while the browser — whose
    profile is durable, so it is worth re-raising — stays up. The next
    ensure_started must ADOPT it: a supervisor exists again, watching the VNC
    port (no handles survived the restart) instead of a child's returncode, so
    a dead x11vnc is still recoverable in place. Without the adoption, a
    restart would leave the viewer watched by nobody: a dead x11vnc then means
    a full stop+start cycle for the session, and for a handoff-pending browser
    the door a human was called to goes dark."""
    p = plan(session_id="ado1", slot=_slot("slot5", os.getuid()), state=state,
             ports=PORTS)
    vncs: list = []
    vnc_port = {"open": True}
    up = {"chrome": True}  # the stack survived the restart

    class Proc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        proc = Proc()
        if Path(argv[0]).name == "x11vnc":
            vncs.append(proc)
            vnc_port["open"] = True
        return proc

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    async def fake_tcp(port, timeout=1.5):
        return vnc_port["open"]

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_tcp_open", fake_tcp)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    os.makedirs(p.area, exist_ok=True)  # the durable area: it outlived the restart too
    monkeypatch.delitem(browser_mod._STATE, "ado1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot5", raising=False)

    out = await browser_mod.ensure_started(p)
    assert out["started"] is False and out["already"] is True
    st = browser_mod._STATE["ado1"]
    assert st.adopted and st.procs == [], "no handles: it is nobody's child"
    assert st.task is not None

    # the survivor's x11vnc dies (its port closes): the supervisor — port-based
    # liveness, since it holds no child — respawns it, and the replacement
    # joins the adopted stack as an owned child
    vnc_port["open"] = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while not vncs:
        assert loop.time() < deadline, "no respawn of the adopted stack's dead VNC"
        await asyncio.sleep(0.02)
    assert browser_mod._STATE["ado1"].procs[-1] is vncs[0]

    # and a stop of the adopted stack cannot stop at the children it holds:
    # the survivors the scan finds go down with it (the profile stays)
    import signal as sig

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("app.iso.browser._browser_stack", lambda plan: [999])
    monkeypatch.setattr(os, "kill", lambda pid, s: killed.append((pid, s)))
    assert await browser_mod.stop(p, grace=0.2) == 2  # the child, plus the scan's survivor
    assert (999, sig.SIGTERM) in killed and (999, sig.SIGKILL) in killed


async def test_an_adopted_stack_keeps_the_display_it_is_running_on(state, monkeypatch):
    """Adoption used to leave the geometry unknown, so every resize and fill
    on a stack that outlived an app restart had no ceiling to judge against.
    The Xvfb that owns the display is still running and still carries its
    ``-screen``: adoption reads it, and from then on status, resize and fill
    all know the framebuffer."""
    p = plan(session_id="ado2", slot=_slot("slot6", os.getuid()), state=state, ports=PORTS)

    class Proc:
        returncode = None

    async def fake_spawn(plan, argv, log_file):
        return Proc()

    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    _stack_with_xvfb(monkeypatch, p, "1440x900x24")
    os.makedirs(p.area, exist_ok=True)
    monkeypatch.delitem(browser_mod._STATE, "ado2", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot6", raising=False)

    out = await browser_mod.ensure_started(p)
    assert out["started"] is False and out["already"] is True
    assert browser_mod._STATE["ado2"].screen == (1440, 900)


async def test_forget_is_a_release_in_flight_and_never_a_respawn_trigger(state, monkeypatch):
    """The release's uid kill is one-shot: it scans once and does not rescan.
    So a replacement spawned AFTER that scan — the x11vnc dying during the
    release while CDP still answers — would outlive the release. forget() is
    called from release's step 1, before anything is killed, and the flag it
    sets is what the supervisor settles every decision against: no respawn
    into a release in flight."""
    p = plan(session_id="rel1", slot=_slot("slot6", os.getuid()), state=state,
             ports=PORTS)
    vncs: list = []
    up = {"chrome": False}

    class Proc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        proc = Proc()
        if Path(argv[0]).name == "x11vnc":
            vncs.append(proc)
        if Path(argv[0]).name == "chromium":
            up["chrome"] = True
        return proc

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    async def yes(*a, **kw):
        return True

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", yes)
    monkeypatch.delitem(browser_mod._STATE, "rel1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot6", raising=False)

    assert (await browser_mod.ensure_started(p))["started"] is True

    # the VNC dies on its own, and the release lands: step 1 forgets the
    # session before the uid kill (which takes chromium with it)
    vncs[0].kill()
    browser_mod.forget("rel1")
    # long past the supervisor's next decision point — if the flag failed,
    # the CDP probe (chromium still up) would have let a replacement in
    await asyncio.sleep(1.0)
    assert len(vncs) == 1, "no respawn into a release in flight"


async def test_a_stop_that_lands_mid_spawn_kills_the_losing_child(state, monkeypatch):
    """The last window of the respawn race: the supervisor is mid-spawn when
    the stop lands. Cancellation used to be the guard here — and a cancel
    mid-spawn is the one way to leave a child nobody names. Now the spawn runs
    to completion, and the post-spawn check kills the child the stop's kill
    already missed: no orphan x11vnc holding the slot's VNC port."""
    p = plan(session_id="race1", slot=_slot("slot7", os.getuid()), state=state,
             ports=PORTS)
    vncs: list = []
    up = {"chrome": False}
    began = asyncio.Event()
    hold = asyncio.Event()

    class Proc:
        def __init__(self):
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        name = Path(argv[0]).name
        proc = Proc()
        if name == "x11vnc":
            vncs.append(proc)
            if len(vncs) > 1:  # a replacement, not the original: hold it open
                began.set()
                await hold.wait()  # the stop lands in the gap
        if name == "chromium":
            up["chrome"] = True
        return proc

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    async def yes(*a, **kw):
        return True

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", yes)
    monkeypatch.setattr("app.iso.browser._browser_stack", lambda plan: [])
    monkeypatch.delitem(browser_mod._STATE, "race1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot7", raising=False)

    assert (await browser_mod.ensure_started(p))["started"] is True

    vncs[0].kill()
    await asyncio.wait_for(began.wait(), timeout=5)  # the supervisor is mid-spawn
    # the stop lands: flag set, state popped, the living children signalled —
    # the child being spawned is not born yet, so the stop never signals it
    assert await browser_mod.stop(p, grace=0.2) == 2  # Xvfb + chromium
    hold.set()  # the spawn completes now
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while vncs[1].returncode is None:
        assert loop.time() < deadline, "the post-spawn check never ran"
        await asyncio.sleep(0.02)
    assert vncs[1].returncode == -9, "the losing child is killed by the supervisor"
    await asyncio.sleep(0.1)
    assert len(vncs) == 2, "and nothing respawns after a stop"


def test_handoff_marker_is_owned_or_nothing(tmp_path):
    path = str(tmp_path / "HANDOFF.md")
    (tmp_path / "HANDOFF.md").write_text("# captcha\nsolve it at the 2FA step\n")
    uid = os.getuid()
    sig = handoff_marker(path, uid)
    assert sig is not None and len(sig) == 3
    # the read is gated exactly like the stat, and from the same open: the
    # signature recorded and the bytes published cannot come from different files
    got = read_handoff(path, uid)
    assert got is not None and got[0] == sig[:2]
    assert got[1].startswith("captcha")
    # another uid's file is not this session's marker (the timer reads as root)
    assert handoff_marker(path, uid + 1) is None
    assert read_handoff(path, uid + 1) is None
    # no slot uid resolved (dev / unknown slot): skip, never read
    assert handoff_marker(path, None) is None
    assert read_handoff(path, None) is None
    assert handoff_marker(str(tmp_path / "nope.md"), uid) is None
    assert read_handoff(str(tmp_path / "gone.md"), uid) is None
    # a directory is not a marker
    (tmp_path / "dir.md").mkdir()
    assert handoff_marker(str(tmp_path / "dir.md"), uid) is None
    # a symlink is not the file it names: the marker has to be the session's own
    # file, and a link into someone else's tree would be read as root
    (tmp_path / "sym.md").symlink_to(tmp_path / "HANDOFF.md")
    assert handoff_marker(str(tmp_path / "sym.md"), uid) is None
    assert read_handoff(str(tmp_path / "sym.md"), uid) is None
    # a hardlink is not ownership: the same inode behind a second name
    (tmp_path / "link.md").hardlink_to(tmp_path / "HANDOFF.md")
    assert handoff_marker(str(tmp_path / "link.md"), uid) is None
    assert read_handoff(path, uid) is None, "the gate is on the read too"


def test_handoff_note_is_one_capped_line(tmp_path):
    uid = os.getuid()
    p = tmp_path / "HANDOFF.md"

    def note(text: str) -> str:
        p.write_text(text)
        got = read_handoff(str(p), uid)
        assert got is not None, "the test's own file is owned by the test's uid"
        return got[1]

    assert note("\n\n# take over please\n" + "y" * 500 + "\nsecond line\n") == "take over please"
    assert note("x" * 600) == "x" * 200
    assert note("\n   \n")  # never empty: a marker with no words still summons


async def test_a_stale_x_socket_is_not_an_x_server(tmp_path, monkeypatch):
    """The release path escalates to SIGKILL, and a killed Xvfb leaves
    ``/tmp/.X11-unix/X9`` standing. Existence is then a lie: chromium started
    against a socket nobody is listening on exits, and the human is told
    "chromium exited". So the wait asks whether anything answers."""
    monkeypatch.setattr(browser_mod, "X11_SOCKET_DIR", str(tmp_path))
    plan = SimpleNamespace(display=9)
    sock = _x_socket(plan)
    open(sock, "w").close()  # the stale socket file a dead Xvfb leaves behind
    assert not _x_listening(sock)
    assert not await browser_mod._wait_x_socket(plan, timeout=0.3), (
        "the start must not proceed against a socket nothing answers on")

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    os.unlink(sock)  # what Xvfb itself does with a socket it cannot connect to
    srv.bind(sock)
    srv.listen(1)
    try:
        assert _x_listening(sock)
        assert await browser_mod._wait_x_socket(plan, timeout=0.5)
    finally:
        srv.close()


async def test_two_callers_start_one_browser(state, monkeypatch):
    """An idempotent start is one that cannot be raced. "Is it up?" is a port
    probe and a start takes seconds, so without a lock two callers both see a
    dead port and both spawn: a second Xvfb on a live display, a second
    chromium refused by the profile's SingletonLock, and a supervision list
    pointing at the stack that is on its way out."""
    p = plan(session_id="dual", slot=_slot("slot3", os.getuid()), state=state,
             ports=PORTS)
    spawned: list[str] = []
    up = {"chrome": False}

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    class Proc:
        def __init__(self):
            self.returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        name = Path(argv[0]).name
        spawned.append(name)
        if name == "chromium":
            up["chrome"] = True  # answers on its port as soon as it is up
        return Proc()

    async def yes(*a, **kw):
        return True

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", yes)
    monkeypatch.delitem(browser_mod._STATE, "dual", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot3", raising=False)

    first, second = await asyncio.gather(
        browser_mod.ensure_started(p), browser_mod.ensure_started(p)
    )
    assert spawned.count("chromium") == 1, f"two browsers on one slot: {spawned}"
    assert spawned.count("Xvfb") == 1, "a second Xvfb would answer 'already active'"
    assert first["started"] is True
    assert second["started"] is False and second["already"] is True, (
        "the waiter must find the browser, not stack on it")


# ---- registry: a browser comes from the grant, the handoff note is transient -- #

def test_registry_browser_flag_is_create_time(tmp_path):
    reg = Registry(str(tmp_path / "r.db"))
    reg.upsert_session("aaaa1111", slot="slot1", state=ALLOCATED,
                       capabilities=BROWSER_GRANT)
    row = reg.get("aaaa1111")
    assert row.browser is True and row.browser_handoff is None

    reg.set_browser_handoff("aaaa1111", "login expired on the ATS")
    assert reg.get("aaaa1111").browser_handoff == "login expired on the ATS"
    reg.set_browser_handoff("aaaa1111", None)
    assert reg.get("aaaa1111").browser_handoff is None

    # a respawn (the upsert's update branch) cannot add or remove a browser
    reg.upsert_session("aaaa1111", slot="slot1", state=ALLOCATED,
                       capabilities=BROWSER_GRANT)
    assert reg.get("aaaa1111").browser is True
    # and a session granted no browser never grows one
    reg.upsert_session("bbbb2222", slot="slot2", state=ALLOCATED,
                       capabilities=PLAIN_GRANT)
    assert reg.get("bbbb2222").browser is False


def test_absent_status_answers_200_for_a_session_with_no_browser():
    st = absent_status("s1", "slot1", "this session has no browser", wanted=False)
    assert st["wanted"] is False and st["up"] is False
    assert st["problems"] == ["this session has no browser"]
    # the UI reads these unconditionally
    assert st["profile"]["exists"] is False and st["golden"]["exists"] is False


async def test_wipe_is_the_only_deletion_and_waits_for_the_browser(state, monkeypatch):
    """A durable profile needs exactly one way out, and it must not pull the
    floor out from under a chromium that is still writing: the endpoint goes
    quiet first, or the wipe refuses."""
    p = plan(session_id="s1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    (Path(p.area) / "profile" / "Default").mkdir(parents=True)
    (Path(p.area) / "profile" / "Default" / "Cookies").write_text("slot logins")
    (Path(p.area) / "browser.log").write_text("chromium said hi")

    async def answering(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"}

    monkeypatch.setattr("app.iso.browser._cdp_version", answering)
    with pytest.raises(BrowserError, match="stop the browser"):
        await wipe_area(p)
    assert Path(p.area).is_dir(), "a live browser's profile stays put"

    async def quiet(plan, timeout=1.0):
        return None

    monkeypatch.setattr("app.iso.browser._cdp_version", quiet)
    out = await wipe_area(p)
    assert out["wiped"] is True and out["files"] == 2
    assert not Path(p.area).exists()
    assert (await wipe_area(p))["wiped"] is False  # nothing left: not an error



async def test_the_seed_is_measured_by_what_it_holds(state, monkeypatch):
    """`ensure_golden` creates the golden directory on any guest that has the
    `browser` user, so "the seed exists" is true everywhere and tells a human
    nothing. What the panel shows, and what `ensure_area` copies on, is whether
    it holds anything."""
    p = plan(session_id="sh1", slot=_slot("slot4", os.getuid()), state=state,
             ports=PORTS)

    async def down(plan, timeout=1.0):
        return None

    async def closed(port, timeout=1.5):
        return False

    monkeypatch.setattr(browser_mod, "_cdp_version", down)
    monkeypatch.setattr(browser_mod, "_tcp_open", closed)
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda plan: [])

    os.makedirs(state.browser_golden, exist_ok=True)  # what ensure_golden does on a guest
    os.chmod(state.browser_golden, 0o700)
    st = await browser_mod.status(p, wanted=True)
    assert st["golden"]["exists"] is True and st["golden"]["entries"] == 0
    assert not [q for q in st["problems"] if "golden" in q], "an empty seed is empty, not wrong"

    (Path(state.browser_golden) / "Cookies").write_text("x")
    (Path(state.browser_golden) / "Local State").write_text("{}")
    again = await browser_mod.status(p, wanted=True)
    assert again["golden"]["entries"] == 2, "a seed that holds files is a seed"


async def test_the_profile_footprint_is_walked_once_per_window(state, monkeypatch):
    """The profile's files/bytes meter is O(profile) — a warm Chrome profile is
    tens of thousands of files — so a run of status calls pays the walk once
    and reads the rest from the cache. A missing profile is NEVER cached: a
    slot that seeds its profile between two calls must show it on the second,
    not sit out the window as an empty one."""
    p = plan(session_id="s1", slot=_slot("slot1", 9001), state=state, ports=PORTS)

    async def down(plan, timeout=1.0):
        return None

    async def closed(port, timeout=1.5):
        return False

    monkeypatch.setattr(browser_mod, "_cdp_version", down)
    monkeypatch.setattr(browser_mod, "_tcp_open", closed)
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda p: [])
    monkeypatch.setattr(browser_mod, "_footprint_cache", {})  # a cold cache

    walks: list[str] = []
    real = browser_mod._tree_footprint

    def counting(root: str) -> tuple[int, int]:
        walks.append(root)
        return real(root)

    monkeypatch.setattr(browser_mod, "_tree_footprint", counting)

    # a missing profile: every call walks (there is nothing to cache)
    st = await browser_mod.status(p, wanted=True)
    assert st["profile"]["exists"] is False and len(walks) == 1
    await browser_mod.status(p, wanted=True)
    assert len(walks) == 2, "a missing profile must not sit out the window as empty"

    # a real profile: the first call walks, the next one within the window does not
    (Path(p.profile) / "Default").mkdir(parents=True)
    (Path(p.profile) / "Default" / "Cookies").write_text("x" * 100)
    walks.clear()
    st = await browser_mod.status(p, wanted=True)
    assert st["profile"]["files"] == 1 and st["profile"]["bytes"] == 100
    assert len(walks) == 1
    await browser_mod.status(p, wanted=True)
    assert len(walks) == 1, "within the window the meter is read from the cache"

    # an explicit wipe recomputes exactly (it is the deletion's report, not the meter)
    out = await browser_mod.wipe_area(p)
    assert out["wiped"] is True and out["files"] == 1
    # and it takes the meter with it: the cache above is still warm from the
    # walk, so a wiped profile must not come back as files that no longer stand
    st = await browser_mod.status(p, wanted=True)
    assert st["profile"]["exists"] is False
    assert st["profile"]["files"] == 0 and st["profile"]["bytes"] == 0


# ---- resize: live inside the framebuffer, restart past it ----------------- #

def test_geometry_and_bounds_validation():
    from app.iso.browser import SCREEN_CEILING, SCREEN_DEFAULT, SCREEN_MIN, check_bounds, geometry_str

    assert geometry_str(SCREEN_DEFAULT) == "1440x900x24"
    assert geometry_str(SCREEN_CEILING) == "2560x1440x24"
    check_bounds(SCREEN_MIN[0], SCREEN_MIN[1])
    check_bounds(SCREEN_CEILING[0], SCREEN_CEILING[1])
    for bad in ((319, 240), (2561, 1440), (320, 239), (320, 1441)):
        with pytest.raises(BrowserError, match="outside the display range"):
            check_bounds(*bad)


async def test_resize_live_within_the_framebuffer(state, monkeypatch):
    """A size the live display can hold is a CDP move: no stop, no restart,
    and the reported screen is the one the stack was started at."""
    p = plan(session_id="rz1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz1": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_set_window_size",
                        lambda plan, w, h: _bounds(w, h))
    monkeypatch.setattr(browser_mod, "stop_locked", _never)  # a restart would be a bug
    out = await browser_mod.resize(p, 800, 600)
    assert out == {"width": 800, "height": 600, "windowState": "normal",
                   "screen": {"width": 1440, "height": 900}, "restarted": False}


async def _answering(plan, timeout=1.0):
    return {"Browser": "Chrome/fake"}


async def _bounds(width, height):
    return {"width": width, "height": height, "windowState": "normal"}


async def _never(*a, **k):
    raise AssertionError("a live resize must not stop the stack")


async def test_resize_past_the_framebuffer_restarts_at_the_new_geometry(state, monkeypatch):
    """A request past a *known* framebuffer skips the live attempt entirely
    (CDP would report an off-screen window as if it fit) and goes straight
    to a stop + re-raise at the requested geometry. The single ``set`` is
    the post-restart sizing — a live attempt would precede the stop."""
    p = plan(session_id="rz2", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz2": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    events = []

    async def recording_size(plan, w, h):
        events.append(("set", w, h))
        return await _bounds(w, h)

    async def fake_stop(plan, grace=3.0):
        events.append("stop")
        return 3

    async def fake_ensure(plan, screen=None):
        events.append(("ensure", screen))
        return {"started": True}

    monkeypatch.setattr(browser_mod, "_set_window_size", recording_size)
    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    out = await browser_mod.resize(p, 1920, 1080)
    assert events == ["stop", ("ensure", (1920, 1080)), ("set", 1920, 1080)]
    assert out["restarted"] is True
    assert out["screen"] == {"width": 1920, "height": 1080}


async def test_resize_of_an_adopted_stack_judges_its_xvfb_display(state, monkeypatch):
    """No bookkeeping survived the restart, so the ceiling comes from the Xvfb
    that is still running: 1920x1080 is past its 1440x900, and the request
    goes straight to the re-raise — never to a live set that a WM-less
    Chromium would accept off-screen and read back as a success."""
    p = plan(session_id="rz9", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _stack_with_xvfb(monkeypatch, p, "1440x900x24")

    events = []

    async def recording_size(plan, w, h):
        events.append(("set", w, h))
        return await _bounds(w, h)

    async def fake_stop(plan, grace=3.0):
        events.append("stop")
        return 3

    async def fake_ensure(plan, screen=None):
        events.append(("ensure", screen))
        return {"started": True}

    monkeypatch.setattr(browser_mod, "_set_window_size", recording_size)
    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    out = await browser_mod.resize(p, 1920, 1080)
    assert events == ["stop", ("ensure", (1920, 1080)), ("set", 1920, 1080)]
    assert out["restarted"] is True
    assert out["screen"] == {"width": 1920, "height": 1080}


async def test_resize_inside_an_adopted_stack_display_is_a_live_move(state, monkeypatch):
    """The same recovered geometry is what makes a shrink a live move: the
    tabs survive, and the reported screen is the display the stack is really
    running on instead of a null the UI has to guess around."""
    p = plan(session_id="rz9b", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _stack_with_xvfb(monkeypatch, p, "1440x900x24")
    monkeypatch.setattr(browser_mod, "_set_window_size",
                        lambda plan, w, h: _bounds(w, h))
    monkeypatch.setattr(browser_mod, "stop_locked", _never)
    out = await browser_mod.resize(p, 800, 600)
    assert out == {"width": 800, "height": 600, "windowState": "normal",
                   "screen": {"width": 1440, "height": 900}, "restarted": False}


async def test_resize_unknown_screen_verified_mismatch_restarts(state, monkeypatch):
    """A display that cannot be read at all (no recorded geometry, no Xvfb
    argv): the live attempt is all the evidence there is, and only a
    BoundsMismatch — CDP accepted the set but the read-back came back
    clamped *down* — earns the restart; the post-restart sizing then lands on
    the new geometry. A fallback, not the ceiling detector: a WM-less
    Chromium does not clamp, so the normal path never gets here. The stub
    raises the same type the real ``cdp.set_window_size`` raises on a clamp,
    because returning a mismatched dict is not a behaviour it has."""
    p = plan(session_id="rz7", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    events = []
    attempts = 0

    async def clamped_first(plan, w, h):
        nonlocal attempts
        attempts += 1
        events.append(("set", w, h))
        if attempts == 1:
            raise BoundsMismatch(
                f"{plan.slot}: window did not take width {w} "
                "(reported 1440x900 normal)",
                got={"width": 1440, "height": 900, "windowState": "normal"},
            )
        return await _bounds(w, h)

    async def fake_stop(plan, grace=3.0):
        events.append("stop")
        return 3

    async def fake_ensure(plan, screen=None):
        events.append(("ensure", screen))
        return {"started": True}

    monkeypatch.setattr(browser_mod, "_set_window_size", clamped_first)
    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    out = await browser_mod.resize(p, 1920, 1080)
    assert events == [("set", 1920, 1080), "stop", ("ensure", (1920, 1080)),
                      ("set", 1920, 1080)]
    assert out["restarted"] is True
    assert out["screen"] == {"width": 1920, "height": 1080}


async def test_resize_unknown_screen_clamped_up_never_restarts(state, monkeypatch):
    """A read-back *larger* than the request is a floor (Chromium's
    minimum window size), not a display ceiling: the display fits the
    request, so a restart at the same geometry would clamp up again.
    Refused, stack and tabs left up."""
    p = plan(session_id="rz7e", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    async def floored(plan, w, h):
        raise BoundsMismatch(
            f"{plan.slot}: window did not take width {w} "
            "(reported 400x300 normal)",
            got={"width": 400, "height": 300, "windowState": "normal"},
        )

    monkeypatch.setattr(browser_mod, "_set_window_size", floored)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)
    with pytest.raises(BrowserError, match="window did not resize"):
        await browser_mod.resize(p, 320, 240)


async def test_resize_unknown_screen_one_dimension_clamped_down_restarts(state, monkeypatch):
    """One dimension clamped down is display evidence even when the
    other was clamped up: the width ceiling is what the restart fixes."""
    p = plan(session_id="rz7f", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    events = []
    attempts = 0

    async def mixed_first(plan, w, h):
        nonlocal attempts
        attempts += 1
        events.append(("set", w, h))
        if attempts == 1:
            raise BoundsMismatch(
                f"{plan.slot}: window did not take width {w} "
                "(reported 1440x1200 normal)",
                got={"width": 1440, "height": 1200, "windowState": "normal"},
            )
        return await _bounds(w, h)

    async def fake_stop(plan, grace=3.0):
        events.append("stop")
        return 3

    async def fake_ensure(plan, screen=None):
        events.append(("ensure", screen))
        return {"started": True}

    monkeypatch.setattr(browser_mod, "_set_window_size", mixed_first)
    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    out = await browser_mod.resize(p, 1920, 1080)
    assert events == [("set", 1920, 1080), "stop", ("ensure", (1920, 1080)),
                      ("set", 1920, 1080)]
    assert out["restarted"] is True


async def test_resize_unknown_screen_mismatch_without_dimensions_never_restarts(state, monkeypatch):
    """A BoundsMismatch whose read-back carries no dimensions is not
    evidence either way: refused as a plain error, never a crash from
    inspecting ``got`` and never a restart."""
    p = plan(session_id="rz7g", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    async def dimensionless(plan, w, h):
        raise BoundsMismatch(
            f"{plan.slot}: window did not take width {w}",
            got={"windowState": "normal"},
        )

    monkeypatch.setattr(browser_mod, "_set_window_size", dimensionless)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)
    with pytest.raises(BrowserError, match="window did not resize"):
        await browser_mod.resize(p, 1920, 1080)


async def test_resize_unknown_screen_live_error_never_restarts(state, monkeypatch):
    """With no display to read, a plain CDP failure on the live attempt
    is not display-too-small evidence: refused, stack left up. Only a
    BoundsMismatch clamped down (see above) earns the re-raise."""
    p = plan(session_id="rz7c", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    async def boom(plan, w, h):
        raise RuntimeError("CDP said no")

    monkeypatch.setattr(browser_mod, "_set_window_size", boom)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)
    with pytest.raises(BrowserError, match="window did not resize"):
        await browser_mod.resize(p, 1920, 1080)


async def test_resize_known_screen_mismatch_never_restarts(state, monkeypatch):
    """A BoundsMismatch on a request that fits the *known* framebuffer
    is not display-too-small evidence (the display is known to hold
    it), so it is refused rather than closing the tabs for a restart
    at a size the old display already had room for."""
    p = plan(session_id="rz7d", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz7d": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def clamped(plan, w, h):
        raise BoundsMismatch(
            f"{plan.slot}: window did not take width {w} "
            "(reported 400x300 normal)",
            got={"width": 400, "height": 300, "windowState": "normal"},
        )

    monkeypatch.setattr(browser_mod, "_set_window_size", clamped)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)
    with pytest.raises(BrowserError, match="window did not resize"):
        await browser_mod.resize(p, 800, 600)


async def test_resize_unknown_screen_maximized_bounds_do_not_prove_the_display(state, monkeypatch):
    """Without a window manager a maximized window reports a guessed
    size (1050x1004 on a 1440x900 framebuffer), so its bounds are not
    the display: a request past the guess must still get its live
    attempt, and a verified live set is not a restart."""
    p = plan(session_id="rz7b", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE", {})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    # resize judges the framebuffer from the recorded geometry or the Xvfb's
    # argv, never from window bounds, so a guessed maximized size cannot
    # steer it to a restart
    async def recording_size(plan, w, h):
        return await _bounds(w, h)

    monkeypatch.setattr(browser_mod, "_set_window_size", recording_size)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)  # a restart would be a bug
    out = await browser_mod.resize(p, 1440, 900)
    assert out == {"width": 1440, "height": 900, "windowState": "normal",
                   "screen": None, "restarted": False}


async def test_restart_with_the_old_stack_still_answering_is_refused(state, monkeypatch):
    """``_ensure_started`` reports an already-up stack as-is, ignoring
    the requested geometry: if CDP still answers after the stop, the
    old stack was never taken down, so this is a plain refusal — not a
    success at the new geometry, and no post-restart sizing."""
    p = plan(session_id="rz9", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz9": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def fake_stop(plan, grace=3.0):
        return 3

    async def fake_ensure(plan, screen=None):
        return {"started": False, "already": True,
                "note": "browser already up on its port"}

    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    monkeypatch.setattr(browser_mod, "_set_window_size", _never)
    with pytest.raises(BrowserError, match="still answering after stop") as ei:
        await browser_mod.resize(p, 1920, 1080)
    assert not isinstance(ei.value, browser_mod.RestartFailed)


async def test_restart_whose_re_raise_fails_is_a_restart_failed(state, monkeypatch):
    """The stop took and the re-raise failed: the stack is down, so the
    error says so (``started=False``) for the lifecycle to announce."""
    p = plan(session_id="rz10", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz10": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def fake_stop(plan, grace=3.0):
        return 3

    async def fake_ensure(plan, screen=None):
        raise BrowserError("chromium never answered")

    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    with pytest.raises(browser_mod.RestartFailed) as ei:
        await browser_mod.resize(p, 1920, 1080)
    assert ei.value.started is False
    assert isinstance(ei.value, BrowserError)


async def test_restart_with_unreadable_window_is_not_a_fabricated_success(state, monkeypatch):
    """The new stack is up but neither the set nor a read answers: the
    window is unknown, so the restart reports that (``started=True``)
    instead of the requested size dressed up as a fact."""
    p = plan(session_id="rz11", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz11": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def fake_stop(plan, grace=3.0):
        return 3

    async def fake_ensure(plan, screen=None):
        return {"started": True}

    async def boom(plan, w, h):
        raise RuntimeError("CDP said no")

    async def no_bounds(plan):
        return None

    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    monkeypatch.setattr(browser_mod, "_set_window_size", boom)
    monkeypatch.setattr(browser_mod, "_get_window_bounds", no_bounds)
    with pytest.raises(browser_mod.RestartFailed) as ei:
        await browser_mod.resize(p, 1920, 1080)
    assert ei.value.started is True


async def test_restart_with_a_failed_post_restart_set_is_not_a_success(state, monkeypatch):
    """If the post-restart set fails, a readable-but-wrong window is not
    a success: the stack is up at the new geometry, but the window did
    not land at the request, so this is a ``RestartFailed`` (started)
    — never the guessed bounds reported as the requested size."""
    p = plan(session_id="rz12", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz12": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def fake_stop(plan, grace=3.0):
        return 3

    async def fake_ensure(plan, screen=None):
        return {"started": True}

    async def boom(plan, w, h):
        raise RuntimeError("CDP said no")

    async def guessed(plan):
        return {"width": 1050, "height": 1004, "windowState": "maximized"}

    monkeypatch.setattr(browser_mod, "stop_locked", fake_stop)
    monkeypatch.setattr(browser_mod, "_ensure_started", fake_ensure)
    monkeypatch.setattr(browser_mod, "_set_window_size", boom)
    monkeypatch.setattr(browser_mod, "_get_window_bounds", guessed)
    with pytest.raises(browser_mod.RestartFailed) as ei:
        await browser_mod.resize(p, 1920, 1080)
    assert ei.value.started is True


async def test_maximize_of_an_adopted_stack_sizes_to_its_display(state, monkeypatch):
    """The fill is a set to the framebuffer, not a promise: with the geometry
    recovered from the Xvfb, a stack that outlived an app restart fills for
    real instead of reporting the size a window manager would have given it."""
    p = plan(session_id="rz8b", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz8b": browser_mod._StackState(procs=[], adopted=True)})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _stack_with_xvfb(monkeypatch, p, "1440x900x24")
    monkeypatch.setattr(browser_mod, "_set_window_size", lambda plan, w, h: _bounds(w, h))
    monkeypatch.setattr(browser_mod, "_maximize_window", _never)
    out = await browser_mod.maximize(p)
    assert out == {"width": 1440, "height": 900, "windowState": "normal",
                   "screen": {"width": 1440, "height": 900}, "restarted": False}


async def test_maximize_unknown_screen_uses_the_window_state(state, monkeypatch):
    """With no display to read at all there is nothing to size to: the fill
    is the maximized state itself — a window manager's promise, which is all
    it can be here — and the reported screen stays unknown."""
    p = plan(session_id="rz8", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz8": browser_mod._StackState(procs=[], adopted=True)})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    _no_stack(monkeypatch)

    async def fake_maximize(plan):
        return {"width": 1440, "height": 900, "windowState": "maximized"}

    monkeypatch.setattr(browser_mod, "_maximize_window", fake_maximize)
    monkeypatch.setattr(browser_mod, "_set_window_size", _never)
    out = await browser_mod.maximize(p)
    assert out == {"width": 1440, "height": 900, "windowState": "maximized",
                   "screen": None, "restarted": False}


async def test_resize_with_a_dead_browser_is_refused(state, monkeypatch):
    p = plan(session_id="rz3", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_cdp_version", _quiet)
    with pytest.raises(BrowserError, match="no browser answering"):
        await browser_mod.resize(p, 800, 600)


async def _quiet(plan, timeout=1.0):
    return None


async def test_resize_live_attempt_error_never_restarts(state, monkeypatch):
    """A CDP failure on the live attempt is not evidence the display is
    too small: it is refused, and the stack (and its tabs) is left up."""
    p = plan(session_id="rz3b", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz3b": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)

    async def boom(plan, w, h):
        raise RuntimeError("CDP said no")

    monkeypatch.setattr(browser_mod, "_set_window_size", boom)
    monkeypatch.setattr(browser_mod, "stop_locked", _never)  # a restart would be a bug
    with pytest.raises(BrowserError, match="window did not resize"):
        await browser_mod.resize(p, 800, 600)


async def test_maximize_restores_the_window_to_its_display(state, monkeypatch):
    p = plan(session_id="rz4", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz4": browser_mod._StackState(procs=[], screen=(1920, 1080))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    # with a known framebuffer, "fill" sizes the window to it directly
    # (a maximized state is a promise only a window manager would keep)
    monkeypatch.setattr(browser_mod, "_set_window_size",
                        lambda plan, w, h: _bounds(w, h))
    out = await browser_mod.maximize(p)
    assert out["windowState"] == "normal" and out["restarted"] is False
    assert out["screen"] == {"width": 1920, "height": 1080}


async def test_resize_holds_the_start_lock_for_the_live_attempt(state, monkeypatch):
    """The live set must not interleave with a stop or a fresh ensure:
    while the start lock is held, a resize waits before touching CDP."""
    p = plan(session_id="rzlock", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rzlock": browser_mod._StackState(procs=[], screen=(1440, 900))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    called = asyncio.Event()

    async def recording_size(plan, w, h):
        called.set()
        return await _bounds(w, h)

    monkeypatch.setattr(browser_mod, "_set_window_size", recording_size)
    lock = browser_mod.start_lock(p.slot)
    async with lock:
        task = asyncio.create_task(browser_mod.resize(p, 800, 600))
        await asyncio.sleep(0.1)
        assert not called.is_set(), "resize ran its live set under no start lock"
    assert (await asyncio.wait_for(task, 5)) == {
        "width": 800, "height": 600, "windowState": "normal",
        "screen": {"width": 1440, "height": 900}, "restarted": False}


async def test_maximize_holds_the_start_lock_for_the_fill(state, monkeypatch):
    """Same as the resize: a fill waits for the start lock before its set."""
    # a distinct slot from the resize lock test: the module-level lock
    # dict is shared across tests, and a lock contended in one test's
    # event loop must not be contended again in another's
    p = plan(session_id="rzlock2", slot=_slot("slot2", 9002), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rzlock2": browser_mod._StackState(procs=[], screen=(1920, 1080))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    called = asyncio.Event()

    async def recording_size(plan, w, h):
        called.set()
        return await _bounds(w, h)

    monkeypatch.setattr(browser_mod, "_set_window_size", recording_size)
    lock = browser_mod.start_lock(p.slot)
    async with lock:
        task = asyncio.create_task(browser_mod.maximize(p))
        await asyncio.sleep(0.1)
        assert not called.is_set(), "maximize ran its set under no start lock"
    assert (await asyncio.wait_for(task, 5))["screen"] == {"width": 1920, "height": 1080}


async def test_status_reports_the_live_window_and_the_start_geometry(state, monkeypatch):
    p = plan(session_id="rz5", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz5": browser_mod._StackState(procs=[], screen=(1920, 1080))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda plan: [])
    async def fake_bounds(plan):
        return {"width": 800, "height": 600, "windowState": "normal"}

    monkeypatch.setattr(browser_mod, "_get_window_bounds", fake_bounds)
    st = await browser_mod.status(p, wanted=True)
    assert st["window"] == {"width": 800, "height": 600, "windowState": "normal"}
    assert st["screen"] == {"width": 1920, "height": 1080}


async def test_status_reports_the_display_of_an_adopted_stack(state, monkeypatch):
    """An adopted stack's framebuffer is not a null the UI has to work around:
    the /proc walk that counts the stack also reads its Xvfb's geometry, so
    the viewer's resize controls know the ceiling."""
    p = plan(session_id="rz5c", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz5c": browser_mod._StackState(procs=[], adopted=True)})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    _stack_with_xvfb(monkeypatch, p, "1920x1080x24")

    async def fake_bounds(plan):
        return {"width": 800, "height": 600, "windowState": "normal"}

    monkeypatch.setattr(browser_mod, "_get_window_bounds", fake_bounds)
    st = await browser_mod.status(p, wanted=True)
    assert st["screen"] == {"width": 1920, "height": 1080}


async def test_the_process_count_is_one_number_on_either_side_of_a_restart(state, monkeypatch):
    """The meter means one thing — the stack as /proc knows it, chromium's own
    children included, the same population ``stop()`` signals — whichever side
    of an app restart this process is on. Counting the three children while
    owned and the whole stack once adopted made one browser read 3, then 9, on
    the strength of nobody's business but who started it."""
    p = plan(session_id="cnt1", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    # the stack as the guest really holds it: the three this process spawned,
    # plus chromium's renderers/gpu/zygote, which carry the same profile
    stack = list(range(10, 20))
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda plan: list(stack))
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"cnt1": browser_mod._StackState(
                            procs=[SimpleNamespace(returncode=None) for _ in range(3)],
                            screen=(1920, 1080))})
    owned = await browser_mod.status(p, wanted=True)
    assert owned["processes"] == len(stack), "the children are not the stack"

    # the identical browser, after the app that spawned it went away
    monkeypatch.setattr(browser_mod, "_STATE", {})
    adopted = await browser_mod.status(p, wanted=True)
    assert adopted["processes"] == owned["processes"]


async def test_a_live_stack_the_scan_misses_is_never_a_zero(state, monkeypatch):
    """A scan that finds nothing — a launcher whose argv[0] is outside
    ``_STACK_PROGRAMS`` — must not turn a browser this process is holding into
    a 0. The children are the floor the meter keeps for exactly that miss."""
    p = plan(session_id="cnt2", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda plan: [])
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"cnt2": browser_mod._StackState(
                            procs=[SimpleNamespace(returncode=None) for _ in range(3)],
                            screen=(1920, 1080))})
    st = await browser_mod.status(p, wanted=True)
    assert st["processes"] == 3


async def test_status_window_probe_is_capped_not_a_gate(state, monkeypatch):
    """A CDP endpoint that never answers the bounds probe must not
    stall the status fetch: the meter gives up under one budget and
    reports no window, while the free recorded screen still lands."""
    p = plan(session_id="rz5b", slot=_slot("slot1", 9001), state=state, ports=PORTS)
    monkeypatch.setattr(browser_mod, "_STATE",
                        {"rz5b": browser_mod._StackState(procs=[], screen=(1920, 1080))})
    monkeypatch.setattr(browser_mod, "_cdp_version", _answering)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.setattr(browser_mod, "_browser_stack", lambda plan: [])

    async def hanging(plan):
        await asyncio.sleep(60)
        return {"width": 800, "height": 600, "windowState": "normal"}

    monkeypatch.setattr(browser_mod, "_get_window_bounds", hanging)
    st = await browser_mod.status(p, wanted=True)
    assert st["window"] is None
    assert st["screen"] == {"width": 1920, "height": 1080}


async def _yes(*a, **k):
    return True


async def test_ensure_started_starts_at_the_requested_geometry(state, monkeypatch):
    """A restart-on-grow starts Xvfb at the new size, not the default."""
    p = plan(session_id="rz6", slot=_slot("slot1", os.getuid()), state=state, ports=PORTS)
    spawned = []
    up = {"chrome": False}

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    class Proc:
        def __init__(self):
            self.returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        spawned.append(list(argv))
        if Path(argv[0]).name == "chromium":
            up["chrome"] = True
        return Proc()

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", _yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.delitem(browser_mod._STATE, "rz6", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot1", raising=False)

    assert (await browser_mod.ensure_started(p, screen=(2560, 1440)))["started"] is True
    xvfb_argv = next(a for a in spawned if Path(a[0]).name == "Xvfb")
    assert "2560x1440x24" in xvfb_argv
    # the CRTC must be seated at the screen size, or Xvfb leaves it at
    # the 1280x1024 default and the pointer clamps there
    assert xvfb_argv[xvfb_argv.index("-crtcs") + 1] == "1@2560x1440"
    assert browser_mod._STATE["rz6"].screen == (2560, 1440)


async def test_fresh_start_sizes_the_window_to_the_framebuffer(state, monkeypatch):
    """--start-maximized is nominal without a window manager, so a fresh
    start sizes the window to the framebuffer explicitly once CDP
    answers — and a failed sizing never fails the start."""
    p = plan(session_id="sz1", slot=_slot("slot1", os.getuid()), state=state, ports=PORTS)
    up = {"chrome": False}

    async def fake_cdp(plan, timeout=1.0):
        return {"Browser": "Chrome/fake"} if up["chrome"] else None

    class Proc:
        def __init__(self):
            self.returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0.01)
            return self.returncode

    async def fake_spawn(plan, argv, log_file):
        if Path(argv[0]).name == "chromium":
            up["chrome"] = True
        return Proc()

    sized = []

    async def fake_size(plan, w, h):
        sized.append((w, h))
        return {"width": w, "height": h, "windowState": "normal"}

    monkeypatch.setattr(browser_mod, "_cdp_version", fake_cdp)
    monkeypatch.setattr(browser_mod, "_spawn", fake_spawn)
    monkeypatch.setattr(browser_mod, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(browser_mod, "_wait_x_socket", _yes)
    monkeypatch.setattr(browser_mod, "_tcp_open", _yes)
    monkeypatch.setattr(browser_mod, "_set_window_size", fake_size)
    monkeypatch.delitem(browser_mod._STATE, "sz1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot1", raising=False)

    assert (await browser_mod.ensure_started(p))["started"] is True
    assert sized == [(1440, 900)], "a fresh start fills the default framebuffer"

    # a sizing failure is logged, never a failed start
    async def boom(plan, w, h):
        raise RuntimeError("CDP said no")

    monkeypatch.setattr(browser_mod, "_set_window_size", boom)
    monkeypatch.delitem(browser_mod._STATE, "sz1", raising=False)
    monkeypatch.delitem(browser_mod._STARTS, "slot1", raising=False)
    up["chrome"] = False
    assert (await browser_mod.ensure_started(p))["started"] is True
