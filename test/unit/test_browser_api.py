"""Browser endpoints and their judgement (root-free unit tests).

Pinned here is the API's *judgement*, not the processes: a refused capability
set is a 400; ``GET …/browser``
answers 200 with the reason for a session with no browser (a 503 would say
"the app is broken"); the handoff flag is a row write plus one app-wide event,
refused for a session with no browser; frames are a viewer's ask, not the
session's state (asking with no browser is 409, and the frame route is a RAM
lookup whose 404 is the normal answer). The HTTP half runs against build_app
with a fake app state (no lifespan), per the test_fork_gate pattern; the
lifecycle half binds the real methods to a fake config, so the derivations are
the shipped ones.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api import models
from app.api.app import build_app
from app.iso import browser as browser_mod
from app.iso.browser import BrowserError, RestartFailed
from app.caps import TOOL_INHERIT, CapabilityError, Grant
from app.lifecycle import EventFeed, Lifecycle
from app.registry import ALLOCATED, FREE

SID = "11111111-2222-3333-4444-555555555555"

BROWSER_GRANT = Grant(capabilities=("bash", "browser"), tools=TOOL_INHERIT, browser=True,
                      lib=False, preset="browser")
PLAIN_GRANT = Grant(capabilities=("read", "bash"), tools=TOOL_INHERIT, browser=False,
                    lib=False, preset="normal")


def _row(browser: bool = False, handoff: str | None = None):
    return SimpleNamespace(
        id=SID, display_name="s", named=False, slot="slot1", state=ALLOCATED, busy=False,
        stable=False, capabilities=BROWSER_GRANT if browser else PLAIN_GRANT,
        browser=browser, browser_handoff=handoff,
        interrupted=False, session_file=None, config_version="v1",
        update_waiting=False, new_extensions=[], last_activity=0.0,
        live_process=False, dialogs_pending=0,
    )


class _Registry:
    """In-memory rows. A real Registry cannot cross TestClient's threads (sqlite
    pins its connection to the thread that opened it — the app never does this,
    one event loop owns it), and the shipped registry's capability grant is
    pinned by name in test_capabilities.py."""

    def __init__(self, *rows):
        self.rows = {r.id: r for r in rows}
        self.writes = []

    def get(self, sid):
        return self.rows.get(sid)

    def list_sessions(self, include_released=True):
        return list(self.rows.values())

    def session_for_slot(self, slot):
        # the real registry's slot ownership query: the live-or-allocating
        # row holding a slot (a released/FREE row holds none). The browser
        # release-race reap decides against this.
        for r in self.rows.values():
            if r.slot == slot and r.state != FREE:
                return r
        return None

    def set_browser_handoff(self, sid, note):
        self.writes.append((sid, note))
        self.rows[sid].browser_handoff = note


def _lc(reg: _Registry) -> Lifecycle:
    """A Lifecycle with the real browser methods and a fake config: a registry
    of in-memory rows, a state volume in tmp, and a pool on the default bases.

    ``slot1`` does not exist as a user here, so ``browser_plan`` raises — which
    is exactly the path that must answer 200 rather than 503.
    """
    from app.iso.browser import BrowserPorts
    from app.iso.layout import state_paths

    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleNamespace(
        registry=reg,
        state=state_paths("/tmp/servitor-unit-state"),
        sse_ring_bytes=None, browser_ports=BrowserPorts(cdp_base=9300, vnc_base=5900),
    )
    lc.live = {}
    lc._hubs = {}
    lc._handoff_seen = {}
    lc._casts = {}
    lc._frames_wanted, lc._cast_graveyard, lc._browser_raises = set(), set(), set()
    lc.events = EventFeed(hub_getter=lc.hub)
    return lc


def _client(lc: Lifecycle, edge_key: str = "") -> TestClient:
    """Keyless by default (dev gate off); pass a key to run the gate."""
    state = SimpleNamespace(
        registry=lc.cfg.registry, lc=lc, boot_report=[],
        usage=SimpleNamespace(report=lambda: {}),
    )
    cfg = SimpleNamespace(browser_origin=None, edge_key=edge_key)
    return TestClient(build_app(state, cfg))


def test_a_refused_capability_set_is_400_at_the_door(tmp_path):
    """The surface is decided before anything is allocated: a bad set is
    a 400."""
    lc = _lc(_Registry(_row()))

    async def refuse(*a, **k):
        raise CapabilityError("capability 'browser' requires 'bash'")

    lc.start_session = refuse
    client = _client(lc)
    r = client.post("/api/v1/sessions", json={"capabilities": ["browser"]})
    assert r.status_code == 400
    assert "requires" in r.json()["detail"]


def test_browser_status_is_200_with_a_reason(tmp_path):
    lc = _lc(_Registry(_row(browser=False)))
    client = _client(lc)
    r = client.get(f"/api/v1/sessions/{SID}/browser")
    assert r.status_code == 200
    body = r.json()
    assert body["wanted"] is False and body["up"] is False
    assert body["problems"], "the reason must be in the body, not in a status code"


def test_browser_status_of_a_browser_session_reports_the_pool_it_cannot_reach(tmp_path):
    """slot1 has no passwd entry in a dev checkout: the row wants a browser and
    the app says so with the reason (the doctor's dev/no-slot fallback, same
    rule as the background sweep)."""
    lc = _lc(_Registry(_row(browser=True)))
    client = _client(lc)
    body = client.get(f"/api/v1/sessions/{SID}/browser").json()
    assert body["wanted"] is True and body["up"] is False
    assert body["problems"]


def test_handoff_needs_a_browser_and_is_a_row_flag_plus_an_event(tmp_path):
    lc = _lc(_Registry(_row(browser=False)))
    client = _client(lc)
    r = client.post(f"/api/v1/sessions/{SID}/browser/handoff", json={"note": "captcha"})
    assert r.status_code == 409

    reg = _Registry(_row(browser=True))
    lc = _lc(reg)
    client = _client(lc)
    seen = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))
    stopped: list[str] = []

    async def fake_stop(sid):
        stopped.append(sid)
        return {"stopped": 1}

    lc.browser_stop = fake_stop  # type: ignore[method-assign]
    r = client.post(f"/api/v1/sessions/{SID}/browser/handoff", json={"note": "  captcha at 2FA  "})
    assert r.status_code == 200 and r.json()["handoff"] == "captcha at 2FA"
    models.BrowserHandoff.model_validate(r.json())
    assert reg.get(SID).browser_handoff == "captcha at 2FA"
    assert seen == [("browser_handoff", "captcha at 2FA")]

    # the human's "hand back": the flag clears (deletion of a standing
    # marker is pinned in test_handoff_marker.py — this fake world has
    # no marker and no uid to verify one against). No process is running
    # here, so the done ends the handoff's exemption and stops the
    # browser with it — nothing else would ever stop it.
    r = client.post(f"/api/v1/sessions/{SID}/browser/handoff", json={})
    assert r.json()["handoff"] is None
    assert reg.get(SID).browser_handoff is None
    assert reg.writes == [(SID, "captcha at 2FA"), (SID, None)]
    assert stopped == [SID]


def test_watch_off_and_the_frame_route_serves_ram(tmp_path):
    """Asking for a session with no browser is 409 (there is nothing to watch),
    and the frame route is a RAM lookup: a rolled-over seq is a 404, the normal
    answer on a page that just moved. One cast serves the whole session, so an
    "off" from any viewer stops it for all of them."""
    lc = _lc(_Registry(_row(browser=False)))
    client = _client(lc)
    assert client.post(f"/api/v1/sessions/{SID}/browser/watch", json={"on": True}).status_code == 409

    lc = _lc(_Registry(_row(browser=True)))
    client = _client(lc)
    watch_off = client.post(f"/api/v1/sessions/{SID}/browser/watch", json={"on": False})
    assert watch_off.json() == {"watching": False}
    models.BrowserWatch.model_validate(watch_off.json())
    assert client.get(f"/api/v1/sessions/{SID}/browser/frame/1").status_code == 404

    lc._casts[SID] = _StubCastFrames()
    r = client.get(f"/api/v1/sessions/{SID}/browser/frame/7")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.content == b"jpeg-bytes"
    assert "no-store" in r.headers["cache-control"]
    assert client.get(f"/api/v1/sessions/{SID}/browser/frame/6").status_code == 404


class _StubCastFrames:
    plan = SimpleNamespace(cdp_url="")
    running = True
    subject = None

    def frame(self, seq):
        return SimpleNamespace(jpeg=b"jpeg-bytes") if seq == 7 else None

    def request_stop(self):
        type(self).running = False

    async def stop(self):
        pass


def test_row_dict_carries_the_browser_fields(tmp_path):
    from app.api.app import _row_dict

    reg = _Registry(_row(browser=True))
    lc = _lc(reg)
    reg.set_browser_handoff(SID, "login expired")
    row = reg.get(SID)
    d = _row_dict(row, lc, 0, lc.read_only_grant(row))
    assert d["browser"] is True
    assert d["browser_handoff"] == "login expired"


def test_launch_url_is_derived_from_the_row(tmp_path):
    """The env's CDP URL follows the slot NAME, so a row cannot point a session
    at another slot's browser."""
    lc = _lc(_Registry(_row(browser=True)))
    assert lc._browser_cdp_url(SimpleNamespace(browser=True, slot="slot1")).endswith(":9301")
    other = SimpleNamespace(browser=True, slot="slot7")
    assert lc._browser_cdp_url(other).endswith(":9307")
    assert lc._browser_cdp_url(SimpleNamespace(browser=False, slot="slot7")) is None
    lc.cfg.browser_ports = None
    assert lc._browser_cdp_url(SimpleNamespace(browser=True, slot="slot7")) is None


def test_wipe_needs_a_browser_and_refuses_a_slot_it_cannot_resolve(tmp_path):
    """The one route that deletes browser state. A session with no browser has
    nothing to wipe; a slot this host cannot resolve must not get a wipe aimed
    at some other slot's directory — 409 with the reason, never a half-attempt.
    """
    lc = _lc(_Registry(_row(browser=False)))
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/wipe")
    assert r.status_code == 409

    lc = _lc(_Registry(_row(browser=True)))
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/wipe")
    assert r.status_code == 409 and "slot" in r.json()["detail"]


async def test_wipe_stops_the_browser_then_deletes_the_durable_profile(tmp_path, monkeypatch):
    """Stop first, delete second, and say what went: the profile is the slot's
    accumulated logins, so the response counts what a human just destroyed.
    Frames stop with it — there is nothing left to film."""
    from app.iso import browser as pool

    reg = _Registry(_row(browser=True))
    lc = _lc(reg)
    lc.browser_plan = lambda row: SimpleNamespace(slot="slot1")  # type: ignore[method-assign]
    calls = []

    async def fake_stop(p):
        calls.append("stop")
        return 3

    async def fake_wipe(p):
        calls.append("wipe")
        return {"wiped": True, "files": 4210, "bytes": 912345, "path": "/state/browser/slot1"}

    monkeypatch.setattr(pool, "stop_locked", fake_stop)
    monkeypatch.setattr(pool, "wipe_area", fake_wipe)
    lc._casts[SID] = _StubCastFrames()
    seen = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))

    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/wipe")
    assert r.status_code == 200, r.json()
    assert calls == ["stop", "wipe"], "never delete a profile under a running browser"
    assert r.json()["wiped"] is True and r.json()["files"] == 4210 and r.json()["stopped"] == 3
    assert seen and seen[0][0] == "browser_down" and "4210" in seen[0][1]
    assert SID not in lc._casts


def test_the_viewer_ws_refuses_a_released_row_like_the_http_routes(tmp_path):
    """The WS route shares the HTTP gate: a released row is gone to its
    viewers too — and its slot may already belong to another session, whose
    screen this pipe must not become. A live row with a browser passes the
    gate: what it then fails on is the plan (an unresolvable slot in a dev
    checkout), not the row."""
    reg = _Registry(_row(browser=True))
    reg.rows[SID].state = FREE
    client = _client(_lc(reg))
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/api/v1/sessions/{SID}/browser/ws") as ws:
            ws.receive_text()
    assert excinfo.value.code == 4404, "a released row is a 404 in the HTTP form"

    client = _client(_lc(_Registry(_row(browser=True))))
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/api/v1/sessions/{SID}/browser/ws") as ws:
            ws.receive_text()
    assert excinfo.value.code == 4409, "past the row gate: the unresolvable slot is a plan error"


def test_the_viewer_ws_pipe_is_bidirectional_behind_the_key_gate(tmp_path):
    """The edge gate consumes the ``connect`` and re-delivers it through a
    wrapped receive; the viewer's route then reads its first real frame
    through that same wrapper. The key is set (the production shape), the
    fake screen answers, and a byte sent THROUGH the pipe proves the
    server-side read survives past the re-delivered connect: the wrapper
    must hold the transport's receive, not the shadowed name."""
    import socket
    import threading
    import time

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    got: list[bytes] = []

    def fake_vnc():
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        conn, _ = srv.accept()
        conn.sendall(b"RFB 003.008\n")
        got.append(conn.recv(16))
        conn.close()
        srv.close()

    t = threading.Thread(target=fake_vnc, daemon=True)
    t.start()

    lc = _lc(_Registry(_row(browser=True)))
    lc.browser_plan = lambda row: SimpleNamespace(vnc_port=port)  # type: ignore[method-assign]
    client = _client(lc, edge_key="test-key")  # keyed: the gate is on
    with client.websocket_connect(
        f"/api/v1/sessions/{SID}/browser/ws",
        headers={"X-Servitor-Edge-Key": "test-key"},
    ) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n", "screen -> viewer through the gate"
        ws.send_bytes(b"click")  # viewer -> screen: the second server-side read
        end = time.time() + 5
        while not got and time.time() < end:
            time.sleep(0.01)
        assert got == [b"click"], f"the byte must reach the screen: {got!r}"


def test_the_viewer_ws_closes_4503_with_the_reason_when_the_screen_stays_down(
    tmp_path, monkeypatch
):
    """x11vnc is the stack member the supervisor brings back on its own, so a
    refused connect is not the end of the viewer: the route rides out the
    respawn window and only then closes with the reason the UI turns into the
    right note. A screen that stays down fails at the end of the budget —
    with the close code and reason the panel reads, not a bare drop, so a tap
    during a healthy respawn window never says "viewer closed"."""
    import socket

    from app.api import app as appmod

    monkeypatch.setattr(appmod, "VIEWER_VNC_BUDGET_SEC", 0.3)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    lc = _lc(_Registry(_row(browser=True)))
    lc.browser_plan = lambda row: SimpleNamespace(vnc_port=port)  # type: ignore[method-assign]
    client = _client(lc)
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/api/v1/sessions/{SID}/browser/ws") as ws:
            ws.receive_text()
    assert excinfo.value.code == 4503
    assert excinfo.value.reason == "browser viewer is not answering"


def test_the_viewer_ws_picks_up_x11vnc_when_it_answers_mid_budget(tmp_path):
    """The same window, the happy half: the screen comes up while the viewer
    waits (a respawn, or a stack that was still starting), and the pipe
    follows it — a tap during the respawn window simply works."""
    import socket
    import threading
    import time

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    def late_listener():
        time.sleep(0.4)  # x11vnc is a second behind; the budget is not
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        conn, _ = srv.accept()
        conn.sendall(b"RFB 003.008\n")
        conn.close()
        srv.close()

    t = threading.Thread(target=late_listener, daemon=True)
    t.start()
    lc = _lc(_Registry(_row(browser=True)))
    lc.browser_plan = lambda row: SimpleNamespace(vnc_port=port)  # type: ignore[method-assign]
    client = _client(lc)
    with client.websocket_connect(f"/api/v1/sessions/{SID}/browser/ws") as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n", "the pipe follows the respawned screen"


def test_stop_needs_a_browser_of_its_own(tmp_path, monkeypatch):
    """`stop` asks the row first, like every other browser route: a session
    created without a browser has none to stop — not "whatever is on its slot".
    """
    from app.iso import browser as pool

    lc = _lc(_Registry(_row(browser=False)))
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/stop")
    assert r.status_code == 503 and "without a browser" in r.json()["detail"]

    async def fake_stop(p):
        stopped.append(p.slot)
        return 2

    stopped: list[str] = []
    monkeypatch.setattr(pool, "stop", fake_stop)
    lc = _lc(_Registry(_row(browser=True)))
    lc.browser_plan = lambda row: SimpleNamespace(slot="slot1")  # type: ignore[method-assign]
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/stop")
    assert r.status_code == 200 and r.json() == {"stopped": 2}
    assert stopped == ["slot1"]


def test_the_planned_and_unplannable_statuses_are_one_shape(tmp_path, monkeypatch):
    """The panel types ONE browser status, but the payloads come from different
    code: the pool's `status()` (plus what the lifecycle adds) and
    `absent_status()` for a session whose browser cannot even be planned. A key
    one of them fills and the other does not is an undefined read in the
    viewer, so the shapes are pinned together here."""
    import app.lifecycle as lcmod
    from app.iso import browser as pool

    absent = _client(_lc(_Registry(_row(browser=False)))) \
        .get(f"/api/v1/sessions/{SID}/browser").json()

    async def down(p, timeout=1.0):
        return None

    async def closed(port, timeout=1.5):
        return False

    monkeypatch.setattr(lcmod, "slot_identity", lambda name: SimpleNamespace(
        name=name, uid=9001, gid=9001, home=f"/home/{name}"))
    monkeypatch.setattr(pool, "_cdp_version", down)
    monkeypatch.setattr(pool, "_tcp_open", closed)
    monkeypatch.setattr(pool, "_browser_stack", lambda p: [])
    planned = _client(_lc(_Registry(_row(browser=True)))) \
        .get(f"/api/v1/sessions/{SID}/browser").json()

    assert set(planned) == set(absent), (
        f"only the planned payload has {set(planned) - set(absent)}; "
        f"only absent has {set(absent) - set(planned)}")
    # and the model both halves feed: the pool's status() plus what the
    # lifecycle adds, checked against the contract's shape
    models.BrowserStatus.model_validate(planned)
    models.BrowserStatus.model_validate(absent)
    assert planned["golden"]["entries"] == 0 and absent["golden"]["entries"] == 0


async def test_a_plain_sessions_ask_never_starts_a_cast():
    """A frames ask for a row without a browser cannot come from the API
    (watch refuses it), so the watchdog treats one as a bug: drop it, and do
    not start a cast that would probe a port nothing will ever answer."""
    lc = _lc(_Registry(_row(browser=False)))
    lc.shutting_down = False
    lc._hubs[SID] = SimpleNamespace(closed=False, consumer_count=1)
    lc._frames_wanted.add(SID)

    await lc.frames_watchdog()

    assert SID not in lc._frames_wanted
    assert SID not in lc._casts


def test_resize_needs_a_browser(tmp_path):
    lc = _lc(_Registry(_row(browser=False)))
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/resize",
                         json={"width": 800, "height": 600})
    assert r.status_code == 409


def test_resize_body_is_exactly_one_shape(tmp_path):
    lc = _lc(_Registry(_row(browser=True)))
    client = _client(lc)
    for bad in ({"width": 800}, {"height": 600}, {},
                {"maximized": True, "width": 800, "height": 600},
                {"width": 9999, "height": 600}, {"width": 800, "height": 100}):
        r = client.post(f"/api/v1/sessions/{SID}/browser/resize", json=bad)
        assert r.status_code == 422, bad


async def test_resize_without_a_size_is_a_browser_error_not_an_assert(tmp_path):
    """The API body enforces the shape; the lifecycle refuses a direct
    call the same way instead of asserting (asserts vanish under -O)."""
    lc = _lc(_Registry(_row(browser=True)))
    with pytest.raises(BrowserError, match="both width and height"):
        await lc.browser_resize(SID, None, None, False)


async def test_resize_on_a_terminal_row_is_refused(tmp_path, monkeypatch):
    """A resize past the framebuffer stops and re-raises the stack, so
    like browser_ensure it is refused on a terminal row — before any
    plan or pool call, never against a slot release is tearing down."""
    from app.lifecycle import SessionNotResumable

    row = _row(browser=True)
    row.state = FREE
    lc = _lc(_Registry(row))
    lc.browser_plan = lambda row: SimpleNamespace()

    async def never(plan, width, height):
        raise AssertionError("a terminal row must not reach the pool")

    monkeypatch.setattr(browser_mod, "resize", never)
    with pytest.raises(SessionNotResumable):
        await lc.browser_resize(SID, 1920, 1080, False)


async def test_resize_failed_restart_still_announces_the_down(tmp_path, monkeypatch):
    """A restart that stopped the stack and then failed must announce
    the down (and the up, when a new stack did come up) before the
    error reaches the human — the UI must not keep showing a browser
    that is gone."""
    lc = _lc(_Registry(_row(browser=True)))
    lc.browser_plan = lambda row: SimpleNamespace()
    kinds = []
    lc.events.add = lambda sid, kind, detail="": kinds.append(kind)

    async def fail_down(plan, width, height):
        raise RestartFailed("re-raise failed", started=False)

    monkeypatch.setattr(browser_mod, "resize", fail_down)
    with pytest.raises(RestartFailed):
        await lc.browser_resize(SID, 1920, 1080, False)
    assert kinds == ["browser_down"]

    kinds.clear()

    async def fail_started(plan, width, height):
        raise RestartFailed("bounds unreadable", started=True)

    monkeypatch.setattr(browser_mod, "resize", fail_started)
    with pytest.raises(RestartFailed):
        await lc.browser_resize(SID, 1920, 1080, False)
    assert kinds == ["browser_down", "browser_up"]


async def test_resize_delegates_and_announces_a_restart(tmp_path):
    reg = _Registry(_row(browser=True))
    lc = _lc(reg)
    seen = []

    async def fake_resize(session_id, width, height, maximized):
        seen.append((session_id, width, height, maximized))
        return {"width": width, "height": height, "windowState": "maximized",
                "screen": {"width": width, "height": height}, "restarted": True}

    lc.browser_resize = fake_resize
    r = _client(lc).post(f"/api/v1/sessions/{SID}/browser/resize",
                         json={"width": 1920, "height": 1080})
    assert r.status_code == 200
    assert r.json()["restarted"] is True
    assert seen == [(SID, 1920, 1080, False)]
