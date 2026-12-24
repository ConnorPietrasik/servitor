"""The screencast watcher: protocol against a fake DevTools endpoint.

The frame source is the one piece of the browser pool that speaks a *protocol*,
so it gets a protocol test: a fake CDP endpoint (a real websocket server on
loopback) that answers the handful of calls a watcher makes and pushes frames.
What is pinned:

- watching, not driving — no method that touches the page may ever leave;
- the subject rule: a *new* tab on a page takes the watch, and so does a tab's
  first real page (the initial tab is born blank, and so is a tab the agent
  opens before navigating it — blank is never the subject), a tab that merely
  changed never steals it, a closed subject falls back to the remaining pages;
- every frame is acked — even when the viewer is throttled — routed *on the
  session it came from* with the event's own session field echoed; the fake
  enforces Chrome's shape and its three-unacked stall;
- the ring is two frames deep, oversized frames are dropped, and ``stop`` leaves
  nothing in RAM and is *heard*, not waited out;
- the caption is the document's own title (a provisional target-info title never
  overwrites it), and a frame taken by hand reports the pixels it actually has;
- the endpoint Chrome names must be *this* slot's own.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from app.iso import devtools, screencast as sc
from app.iso.screencast import FRAME_MAX_BYTES, Frame, Screencast

JPEG = base64.b64encode(b"\xff\xd8\xff" + b"frame" * 40 + b"\xff\xd9").decode()

TAB_ONE = {"type": "page", "targetId": "t1", "url": "https://jobs.example/role", "title": "Role"}
TAB_TWO = {"type": "page", "targetId": "t2", "url": "https://ats.example/apply", "title": "Apply"}
NEW_TAB = {"type": "page", "targetId": "t0", "url": "chrome://new-tab-page/", "title": "New tab"}


def _plan(slot: str = "slot1", port: int = 9301) -> SimpleNamespace:
    class P:
        pass

    p = P()
    p.slot, p.uid, p.gid = slot, 9001, 9001
    p.cdp_port, p.vnc_port, p.display = port, 5901, 1
    p.cdp_url = f"http://127.0.0.1:{port}"
    return p


class FakeCdp:
    """The few DevTools calls a watcher makes, and the events it reacts to."""

    def __init__(self, targets: list[dict]) -> None:
        self.targets = targets
        self.methods: list[str] = []
        self.acks = 0
        self.ack_errors: list[str] = []
        self.stopped: list[str] = []
        self.attached: list[str] = []
        self.sessions: set[str] = set()
        # Chrome's flow control: it sends three frames and then nothing until
        # they are acknowledged — a watcher that does not ack does not fail, it
        # just stops receiving.
        self.quota = 3
        self.unacked = 0
        self.stalled = False
        self.ws_url = ""
        # methods that get no reply at all: a caller that sends one sits in its
        # RPC timeout, so the test can hold the watcher mid-call. The ids of
        # the blocked calls are recorded so a test can release them late.
        self.blocked: set[str] = set()
        self.blocked_calls: list[int] = []
        # a hand-taken frame is opt-in per test: the fake answers the capture
        # with nothing until a test says what the JPEG is
        self.screenshot: str | None = None
        self.viewport = {"width": 765, "height": 437}
        self._conn = None

    async def handler(self, ws) -> None:
        self._conn = ws
        async for raw in ws:
            msg = json.loads(raw)
            method = msg.get("method")
            params = msg.get("params") or {}
            self.methods.append(method)
            rid = msg.get("id")
            if method in self.blocked:
                self.blocked_calls.append(rid)
                continue  # a reply that never comes: the caller sits out its timeout
            if method.startswith("Page.") and msg.get("sessionId") not in self.sessions:
                # faithful: a page-domain command that is not routed to an
                # attached session is not there to be found at all
                await self._error(
                    rid, -32601, f"'{method}' wasn't found")
                continue
            if method == "Target.setDiscoverTargets":
                await self._reply(rid, {})
            elif method == "Target.getTargets":
                await self._reply(rid, {"targetInfos": self.targets})
            elif method == "Target.attachToTarget":
                self.attached.append(str(params.get("targetId")))
                session = f"s-{params.get('targetId')}"
                self.sessions.add(session)
                await self._reply(rid, {"sessionId": session})
            elif method == "Target.getTargetInfo":
                want = str(params.get("targetId"))
                info = next((t for t in self.targets if str(t.get("targetId")) == want), None)
                await self._reply(rid, {"targetInfo": info} if info else {})
            elif method == "Page.enable":
                await self._reply(rid, {})
            elif method == "Page.startScreencast":
                await self._reply(rid, {})
            elif method == "Page.stopScreencast":
                self.stopped.append(str(msg.get("sessionId")))
                await self._reply(rid, {})
            elif method == "Page.screencastFrameAck":
                if params.get("sessionId") is None:
                    await self._error(
                        rid, -32602, "Invalid parameters",
                        "Failed to deserialize params.sessionId - "
                        "BINDINGS: mandatory field missing at position 8")
                    continue
                self.acks += 1
                self.unacked = max(0, self.unacked - 1)
                await self._reply(rid, {})
            elif method == "Page.setWebLifecycleState":
                await self._reply(rid, {})
            elif method == "Page.getLayoutMetrics":
                await self._reply(rid, {"cssLayoutViewport": {
                    "clientWidth": self.viewport["width"],
                    "clientHeight": self.viewport["height"],
                }})
            elif method == "Page.captureScreenshot":
                await self._reply(rid, {"data": self.screenshot} if self.screenshot else {})
            else:
                await self._reply(rid, {})

    async def _reply(self, rid, result) -> None:
        await self._conn.send(json.dumps({"id": rid, "result": result}))

    async def _error(self, rid, code: int, message: str, data: str = "") -> None:
        self.ack_errors.append(f"{code} {message}")
        err: dict = {"code": code, "message": message}
        if data:
            err["data"] = data
        await self._conn.send(json.dumps({"id": rid, "error": err}))

    # -- server-pushed events ------------------------------------------------ #

    async def frame(self, session_id: str, data: str = JPEG) -> bool:
        """Push one frame the shape chromium really sends: the flat session id
        routes the event at the TOP level, and ``params.sessionId`` is a
        separate field (an integer) that the ack has to echo. False when the
        ack quota is spent — Chrome is not delivering until it sees an ack.
        """
        if self.unacked >= self.quota:
            self.stalled = True
            return False
        self.unacked += 1
        await self._conn.send(
            json.dumps(
                {
                    "sessionId": session_id,
                    "method": "Page.screencastFrame",
                    "params": {
                        "data": data,
                        "sessionId": 1,
                        "metadata": {"deviceSurfaceSize": {"width": 480, "height": 300}},
                    },
                }
            )
        )
        return True

    async def push(self, session_id: str, n: int, timeout: float = 5.0) -> int:
        """Send n frames, minding the ack quota. Returns how many actually got
        out — a watcher that does not ack gets three and then silence. Paced,
        because three frames in flight is Chrome's real limit, not a bug in the
        watcher."""
        sent = 0
        deadline = asyncio.get_running_loop().time() + timeout
        while sent < n:
            if await self.frame(session_id):
                sent += 1
                await asyncio.sleep(0.02)  # let the ack make the round trip
                continue
            if asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.02)
        return sent

    async def created(self, info: dict) -> None:
        await self._conn.send(json.dumps({"method": "Target.targetCreated", "params": {"targetInfo": info}}))

    async def changed(self, info: dict) -> None:
        await self._conn.send(json.dumps({"method": "Target.targetInfoChanged", "params": {"targetInfo": info}}))

    async def destroyed(self, target_id: str) -> None:
        await self._conn.send(json.dumps({"method": "Target.targetDestroyed", "params": {"targetId": target_id}}))

    def drop_session(self, session_id: str) -> None:
        """Chrome destroys a flattened session the moment its target dies —
        a test hand that races a tab's death ahead of the watcher's stop."""
        self.sessions.discard(session_id)

    async def page_event(self, method: str, session_id: str, params: dict | None = None) -> None:
        await self._conn.send(json.dumps(
            {"method": method, "sessionId": session_id, "params": params or {}}
        ))


@pytest.fixture()
async def cdp():
    fake = FakeCdp([NEW_TAB, TAB_ONE])
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        fake.ws_url = f"ws://127.0.0.1:{port}/devtools/browser/fake"
        yield fake


def _cast(monkeypatch, fake: FakeCdp, plan=None) -> tuple[Screencast, list[Frame]]:
    got: list[Frame] = []
    plan = plan or _plan()
    monkeypatch.setattr(sc, "_browser_ws_url", lambda p: fake.ws_url)
    monkeypatch.setattr(sc, "FRAME_MIN_INTERVAL_SEC", 0.0)  # deliver every frame
    return Screencast(plan, on_frame=got.append), got


async def _wait(predicate, timeout: float = 5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_a_watch_frames_one_tab_and_never_touches_it(cdp, monkeypatch):
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    await cdp.frame("s-t1")
    assert await _wait(lambda: len(got) == 1)
    assert got[0].url == TAB_ONE["url"] and got[0].title == "Role"
    assert (got[0].w, got[0].h) == (480, 300)
    assert cast.subject["targetId"] == "t1"

    # the blank new-tab page was never the subject
    assert "t0" not in cdp.attached

    await cast.stop()
    driving = [m for m in cdp.methods if m.startswith(("Input.", "Runtime.", "Emulation."))
               or m in ("Page.navigate", "Page.reload", "Page.addScriptToEvaluateOnNewDocument")]
    assert driving == [], f"a watcher must never drive: {driving}"
    assert cdp.acks == 1, "every frame the client saw was acked"


async def test_the_caption_is_read_not_remembered(cdp, monkeypatch):
    """Chrome emits no title event, and the browser-level target info carries a
    provisional title, so the caption is read at capture time. A change event
    naming the URL must not overwrite what the document actually says."""
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    await cdp.changed({**TAB_ONE, "title": "jobs.example"})  # the provisional one
    await asyncio.sleep(0.1)
    assert cast.subject["title"] == "Role", "a target-info title is not trusted"

    cdp.screenshot = JPEG
    cdp.targets = [{**TAB_ONE, "title": "Senior Backend Engineer — Jobs"}]
    await cdp.page_event("Page.loadEventFired", "s-t1")
    assert await _wait(lambda: bool(got))
    assert got[-1].title == "Senior Backend Engineer — Jobs"
    assert "Target.getTargetInfo" in cdp.methods
    await cast.stop()


async def test_a_frame_taken_by_hand_reports_the_pixels_it_has(cdp, monkeypatch):
    """``captureScreenshot`` ignores the screencast's max-width, so the scale
    comes from the viewport — and the pointer describes the JPEG that exists: a
    360-wide viewport scales 1.0 and IS 360 wide, not the 480 cap."""
    cdp.viewport = {"width": 360, "height": 240}
    cdp.screenshot = JPEG
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: bool(got)), "the first frame is taken, not waited for"
    assert (got[-1].w, got[-1].h) == (360, 240)

    cdp.viewport = {"width": 1440, "height": 900}  # the cap does apply here
    cdp.screenshot = JPEG
    await cdp.page_event("Page.loadEventFired", "s-t1")
    assert await _wait(lambda: len(got) > 1)
    assert (got[-1].w, got[-1].h) == (480, 300)
    await cast.stop()


async def test_a_stop_is_honoured_not_waited_out(cdp, monkeypatch):
    """``stop()`` sets the event, and a watcher on a quiet page has no event
    coming to wake a queue read — so the wait has to include the stop, or every
    watch-off and watchdog reap sits out the full join timeout before the task
    is cancelled anyway."""
    cast, _got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    started = time.monotonic()
    await cast.stop()
    took = time.monotonic() - started
    assert took < 2.0, f"the stop won the wait, the timeout did not ({took:.1f}s)"


async def test_the_ack_keeps_the_stream_open(cdp, monkeypatch):
    """The whole point of the ack: Chrome sends three frames and then stops. An
    ack not routed to the page it came from is answered `'Page.screencastFrameAck'
    wasn't found`, and one without the event's own session field `mandatory field
    missing` — in both cases the viewer simply stops getting frames. The fake
    enforces Chrome's shape and its quota: past three unacked frames nothing is
    delivered, and everything the watcher receives must have been acked.
    """
    cast, got = _cast(monkeypatch, cdp)
    monkeypatch.setattr(sc, "FRAME_MIN_INTERVAL_SEC", 0.0)  # not what this test is about
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    sent = await cdp.push("s-t1", 8)
    assert sent == 8, "Chrome stopped delivering: the acks are not landing"
    assert not cdp.stalled, "a frame waited on an ack that never came"
    assert cdp.ack_errors == [], f"Chrome refused the watcher: {cdp.ack_errors}"
    assert await _wait(lambda: cdp.acks == 8)
    assert len(got) == 8
    await cast.stop()


async def test_a_new_tab_takes_the_watch_a_changed_tab_never_steals_it(cdp, monkeypatch):
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    await cdp.changed({**TAB_ONE, "title": "Role — updated"})
    await asyncio.sleep(0.1)
    assert cast.subject["targetId"] == "t1", "a title change is not a new subject"

    await cdp.created(TAB_TWO)
    assert await _wait(lambda: cast.subject and cast.subject["targetId"] == "t2")
    assert "s-t1" in cdp.stopped, "the old tab's screencast is stopped, not leaked"
    assert cdp.attached == ["t1", "t2"]

    await cdp.frame("s-t2")
    assert await _wait(lambda: len(got) == 1 and got[0].url == TAB_TWO["url"])

    # the subject closed: fall back to a page that is still there
    await cdp.destroyed("t2")
    assert await _wait(lambda: cast.subject and cast.subject["targetId"] in ("t1",))
    await cast.stop()


async def test_the_first_page_of_the_initial_blank_tab_takes_the_watch(cdp, monkeypatch):
    """The browser the app launches comes up on a single about:blank tab, so
    the agent's first navigation (`open`/`goto` on that tab) is a targetInfo
    CHANGED, not a creation — and it must still take the watch, or the viewer
    sees nothing at all until the cast is re-created."""
    cdp.targets = [NEW_TAB]  # the world at attach: only the blank tab
    cdp.screenshot = JPEG
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Target.getTargets" in cdp.methods)
    assert cast.subject is None, "a blank tab is not a subject"
    assert "t0" not in cdp.attached

    real = {**NEW_TAB, "url": "https://jobs.example/role", "title": "Role"}
    cdp.targets = [real]
    await cdp.changed(real)
    assert await _wait(lambda: cast.subject and cast.subject["targetId"] == "t0")
    assert cdp.attached == ["t0"]

    await cdp.frame("s-t0")
    assert await _wait(lambda: bool(got))
    assert got[-1].url == real["url"] and got[-1].title == "Role"
    await cast.stop()


async def test_a_tab_born_blank_takes_the_watch_on_its_first_page(cdp, monkeypatch):
    """A tab created blank and then navigated is the newest real page the
    moment it gets one — the watch moves to it, as it would to a tab born on a
    page. A blank birth alone changes nothing."""
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)
    assert cast.subject["targetId"] == "t1"

    born_blank = {"type": "page", "targetId": "t3", "url": "about:blank", "title": ""}
    await cdp.created(born_blank)
    await asyncio.sleep(0.1)
    assert cast.subject["targetId"] == "t1", "a blank tab is not a subject"
    assert "t3" not in cdp.attached

    real = {"type": "page", "targetId": "t3", "url": "https://boards.example/apply",
            "title": "Apply"}
    cdp.screenshot = JPEG
    cdp.targets = list(cdp.targets) + [real]
    await cdp.changed(real)
    assert await _wait(lambda: cast.subject and cast.subject["targetId"] == "t3")
    assert "s-t1" in cdp.stopped, "the old tab's screencast is stopped, not leaked"
    assert cdp.attached == ["t1", "t3"]

    await cdp.frame("s-t3")
    assert await _wait(lambda: any(f.url == real["url"] for f in got))
    await cast.stop()


async def test_a_follow_survives_the_old_session_already_gone(cdp, monkeypatch):
    """A destroy can be evicted from the full event queue (newest wins,
    whatever the event), so the creation of the NEXT tab can reach the
    watcher before the death of the previous one: the follow's stop of the
    old session then answers 'session not found'. The old tab's screencast
    died with it — the stop is a no-op that must not abort the follow, or
    the watch task dies on a benign race and pays a reconnect for it."""
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)
    assert cast.subject["targetId"] == "t1"

    cdp.drop_session("s-t1")  # the tab is gone before the stop reaches it
    cdp.targets = [NEW_TAB, TAB_TWO]
    await cdp.created(TAB_TWO)
    assert await _wait(lambda: cast.subject and cast.subject["targetId"] == "t2")
    assert cdp.attached == ["t1", "t2"], "the follow went on after the failed stop"

    await cdp.frame("s-t2")
    assert await _wait(lambda: bool(got))
    assert cast.running, "a benign stop failure is not a dead watcher"
    await cast.stop()


async def test_throttle_and_the_two_frame_ring(cdp, monkeypatch):
    cast, got = _cast(monkeypatch, cdp)
    monkeypatch.setattr(sc, "FRAME_MIN_INTERVAL_SEC", 5.0)  # everything after the first is throttled
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    assert await cdp.push("s-t1", 4) == 4, "the quota stalled: the acks are not landing"
    assert await _wait(lambda: cdp.acks == 4)
    assert len(got) == 1, "the viewer is handed one frame per interval"
    assert len(cast._ring) <= sc.FRAME_KEEP

    await cast.stop()
    assert cast.frame(got[0].seq) is None and cast.subject is None, "nothing of a viewer stays"


async def test_an_oversized_frame_is_dropped_but_still_acked(cdp, monkeypatch):
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)

    big = base64.b64encode(b"x" * (FRAME_MAX_BYTES + 10)).decode()
    await cdp.frame("s-t1", big)
    assert await _wait(lambda: cdp.acks == 1)
    assert got == [], "not a thumbnail: not the viewer's"
    await cast.stop()


async def test_an_evicted_frame_is_acked_where_it_was_dropped(cdp, monkeypatch):
    """The queue-full eviction drops the OLDEST event, and a screencast frame
    is the only event whose loss is unrecoverable: its ack is what keeps
    Chrome's unacked quota open. The watcher acks a frame when it CONSUMES it
    — a frame evicted before consumption is acked nowhere, and the quota closes
    for good (the stream dies with no error anywhere). So the eviction itself
    sends the ack of the frame it drops.

    The quota stays Chrome's real three — it is the pressure that makes the
    dropped ack load-bearing. The watcher is held in its title RPC (the reply
    arrives late, as against a slow page), so the queue fills while nothing is
    consumed and the evictions have to carry the acks alone. The frames left in
    the queue are acked when the watcher wakes — the stream survives, it does
    not stall for good."""
    cdp.blocked = {"Target.getTargetInfo"}
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    # _follow stops in its capture's title read: the watch loop never starts,
    # so nothing is consumed from here on until the reply lands late
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)
    assert await _wait(lambda: cdp.blocked_calls)

    # fill the queue past eight: the evictions drop from the FRONT, so the
    # frame is pushed first — the one the eviction must acknowledge is the
    # oldest in the queue
    assert await cdp.frame("s-t1")
    await asyncio.sleep(0.02)
    for t in range(6):
        await cdp.changed({**TAB_ONE, "title": f"chatter {t}"})
    sent = 1
    for _ in range(4):
        if not await cdp.frame("s-t1"):
            break  # the quota is spent: the frames sitting in the queue
        sent += 1
        await asyncio.sleep(0.02)
    # the oldest frame was evicted first and its ack went out at the eviction;
    # the frames left in the queue sit unacked and the quota closed on the
    # next push — which is exactly the state the fix must have produced
    assert sent == 4
    assert cdp.acks == 1, "the evicted frame's ack is sent where it was dropped"
    assert cdp.stalled and cdp.ack_errors == []

    # the title reply lands late: the watcher wakes, drains the queue, and acks
    # what is in it — the quota opens again and the stream keeps flowing. The
    # block is lifted first: the watcher's next title read (its ring capture)
    # must pass, not sit in the same hole
    cdp.blocked.clear()
    for rid in cdp.blocked_calls:
        await cdp._reply(rid, {"targetInfo": TAB_ONE})
    assert await _wait(lambda: cdp.acks >= 4)
    assert await cdp.frame("s-t1"), "the quota reopened: the stream is alive"
    assert await _wait(lambda: cdp.acks >= 5)
    assert got, "the frames that survived the queue reached the viewer"
    await cast.stop()


async def test_a_viewer_who_arrived_early_keeps_waiting_for_the_browser():
    """Opening the chat while the browser is still starting must not end the
    watch: the retry loop stays until a viewer leaves (the watchdog), so the
    frames start on their own when chromium answers."""
    got: list[Frame] = []
    cast = Screencast(_plan(port=1), on_frame=got.append)
    await cast.start()
    await asyncio.sleep(1.2)  # longer than the first backoff step
    assert cast.running, "a dead endpoint is a reason to retry, not to quit"
    assert got == []
    await cast.stop()
    assert not cast.running


def test_the_endpoint_chrome_names_must_be_ours(monkeypatch):
    # the endpoint check lives in the shared devtools module now, so the
    # fetch it consults is patched there, not on the watcher
    plan = _plan(port=9301)
    monkeypatch.setattr(devtools, "http_json", lambda url, timeout=2.0: {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9307/devtools/browser/other"
    })
    with pytest.raises(RuntimeError, match="not this slot"):
        sc._browser_ws_url(plan)

    monkeypatch.setattr(devtools, "http_json", lambda url, timeout=2.0: {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9301/devtools/browser/ours"
    })
    assert sc._browser_ws_url(plan).endswith("/devtools/browser/ours")


def test_pointer_carries_no_bytes():
    f = Frame(seq=7, gen=2, jpeg=b"x" * 5000, url="https://ats.example/apply",
              title="Apply", w=480, h=300)
    p = f.pointer()
    assert p["seq"] == 7 and p["gen"] == 2 and p["bytes"] == 5000
    assert "jpeg" not in str(p) and "x" * 100 not in str(p)


def test_a_recreated_cast_is_a_new_generation(monkeypatch):
    """seq restarts at 1 for every cast object, and a cast is re-created on
    every reap-and-restart (the watchdog, an off, the idle kill) — so the
    pointer carries a process-monotonic gen: a mounted viewer resets its
    bookkeeping on a higher gen and drops a lower one. Without it, a viewer
    whose seen-seq is 47 drops every frame of the replacement cast (which
    starts at 1) for the rest of its life."""
    a, _ = _cast(monkeypatch, FakeCdp([TAB_ONE]))
    b, _ = _cast(monkeypatch, FakeCdp([TAB_ONE]))
    assert a._gen != b._gen
    assert a._gen < b._gen, "monotonic: a later cast is never an older gen"
    # a fresh cast numbers its first frame 1 again — that is why the gen exists
    a._offer({"data": JPEG, "metadata": {"deviceSurfaceSize": {"width": 1, "height": 1}}}, force=True)
    b._offer({"data": JPEG, "metadata": {"deviceSurfaceSize": {"width": 1, "height": 1}}}, force=True)
    assert a._ring[-1].seq == 1 and b._ring[-1].seq == 1
    assert a._ring[-1].gen == a._gen and b._ring[-1].gen == b._gen


async def test_a_quiet_page_still_gets_woken_and_recaptured(cdp, monkeypatch):
    """The stall remedy exists for the page that produces nothing — and a page
    that produces nothing has no events, so the checks must run on the tick,
    not on traffic: parked behind the queue, the wake and the self-capture
    would never fire for exactly the tab they were written for (a
    frozen-at-attach tab whose first capture was blank)."""
    monkeypatch.setattr(sc, "TICK_SEC", 0.02)
    monkeypatch.setattr(sc, "STALL_SEC", 0.1)
    monkeypatch.setattr(sc, "CAPTURE_MIN_SEC", 0.1)
    cast, got = _cast(monkeypatch, cdp)
    await cast.start()
    assert await _wait(lambda: "Page.startScreencast" in cdp.methods)
    # the attach-time capture found a blank tab (the fake hands over no
    # screenshot yet): the ring is empty, and the page is otherwise silent
    assert got == []

    # the wake runs on the tick, with no event pushed at all
    assert await _wait(lambda: "Page.setWebLifecycleState" in cdp.methods), (
        f"the frozen tab was never woken: {cdp.methods}")

    # the tab paints (the wake worked) — but the compositor is still quiet:
    # the self-capture, on its tick, is what fills the ring
    cdp.screenshot = JPEG
    assert await _wait(lambda: got), "the ring stayed empty: the self-capture never ran"
    await cast.stop()


# ---- the lifecycle gate: frames need an ask AND a subscriber --------------- #


class _StubCast:
    def __init__(self, url: str = "http://127.0.0.1:9301") -> None:
        self.plan = SimpleNamespace(cdp_url=url)
        self.stopped = False
        self.running = True
        self.subject = None

    async def start(self):
        self.running = True

    async def stop(self):
        self.stopped = True
        self.running = False

    def request_stop(self):
        self.stopped = True
        self.running = False

    def frame(self, seq):
        return None


def _lc_bare():
    """A Lifecycle with just enough config for the frame gate."""
    from app.lifecycle import EventFeed, Lifecycle

    reg = SimpleNamespace(get=lambda sid: SimpleNamespace(id=sid, state="allocated", browser=True, slot="slot1"))
    lc = Lifecycle.__new__(Lifecycle)
    lc.cfg = SimpleNamespace(registry=reg, state=None, sse_ring_bytes=None, browser_ports=None)
    lc.live, lc._hubs, lc._handoff_seen, lc._casts = {}, {}, {}, {}
    lc._frames_wanted, lc._cast_graveyard, lc._browser_raises = set(), set(), set()
    lc.shutting_down = False
    lc.files = SimpleNamespace(forget=lambda sid: None)
    lc.usage = SimpleNamespace(invalidate=lambda: None)
    lc._probe_cache = {}
    lc.events = EventFeed(hub_getter=lc.hub)
    return lc


async def test_watch_off_is_a_full_teardown(tmp_path):
    from app.iso.browser import BrowserError

    lc = _lc_bare()
    cast = _StubCast()
    lc._casts["s1"] = cast
    seen = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))
    out = await lc.browser_watch("s1", False)
    assert out == {"watching": False} and cast.stopped and lc._casts == {}
    # the connected watchers hear the ask is gone: a viewer that wanted frames
    # re-tells on its next resume or stream edge, not on the silence
    assert seen == [("browser_frame_off", "a viewer's off")]

    lc2 = _lc_bare()
    lc2.cfg.registry = SimpleNamespace(
        get=lambda sid: SimpleNamespace(id=sid, state="allocated", browser=False, slot="slot1")
    )
    with pytest.raises(BrowserError):
        await lc2.browser_watch("s1", False)


async def test_a_cast_with_no_subscriber_is_stopped():
    lc = _lc_bare()
    cast = _StubCast()
    lc._casts["s1"] = cast
    seen = []
    lc.events.add = lambda sid, kind, detail="": seen.append((kind, detail))
    await lc.frames_watchdog()  # no hub at all
    assert cast.stopped and lc._casts == {}
    assert seen == [], "the watchdog's stop has no watcher to tell"
    assert lc._cast_graveyard == set(), "finished on the spot: nothing to hold"

    live = _StubCast()
    lc._casts["s2"] = live
    hub = SimpleNamespace(closed=False, consumer_count=1)
    lc._hubs["s2"] = hub
    await lc.frames_watchdog()
    assert not live.stopped, "someone is watching: the cast keeps running"

    hub.consumer_count = 0
    await lc.frames_watchdog()
    assert live.stopped


async def test_a_cast_still_exiting_is_held_until_it_is_done():
    """The tick never awaits a screencast's teardown, so a reaped cast is kept
    referenced until its task has really finished — an unreferenced task can be
    garbage collected before it exits."""
    lc = _lc_bare()
    slow = _StubCast()
    slow.request_stop = lambda: setattr(slow, "stopped", True)  # exits slowly
    lc._casts["s1"] = slow
    await lc.frames_watchdog()
    assert slow.stopped and slow.running and slow in lc._cast_graveyard

    slow.running = False
    await lc.frames_watchdog()
    assert lc._cast_graveyard == set(), "pruned once it is finished"


async def test_an_ask_that_outlived_its_cast_comes_back(monkeypatch):
    """A locked phone is not a viewer that said "off": the wake-up re-attaches to
    the same hub and does not ask again, so the ask is remembered and the
    watchdog puts the cast back — while an ask with nobody connected starts
    nothing, and the viewer's own off ends it for good.
    """
    lc = _lc_bare()
    made: list[_StubCast] = []

    def make(plan, on_frame=None):
        cast = _StubCast()
        made.append(cast)
        return cast

    monkeypatch.setattr("app.lifecycle.Screencast", make)
    lc.browser_plan = lambda row: SimpleNamespace(cdp_url="http://127.0.0.1:9301")
    hub = SimpleNamespace(closed=False, consumer_count=0)
    lc._hubs["s1"] = hub
    lc._frames_wanted.add("s1")

    await lc.frames_watchdog()
    assert made == [], "an ask with no subscriber starts no connection at all"

    hub.consumer_count = 1
    await lc.frames_watchdog()
    assert len(made) == 1 and lc._casts.get("s1") is made[0]

    hub.consumer_count = 0  # the phone locks
    await lc.frames_watchdog()
    assert made[0].stopped and lc._casts == {}

    hub.consumer_count = 1  # it wakes: the same stream, no new ask
    await lc.frames_watchdog()
    assert len(made) == 2 and lc._casts.get("s1") is made[1], "the viewer got its frames back"

    await lc.browser_watch("s1", False)  # and this is the viewer saying off
    hub.consumer_count = 1
    await lc.frames_watchdog()
    assert lc._casts == {} and len(made) == 2, "off means off, not off for now"


def test_a_frame_publishes_a_pointer_only_with_a_subscriber():
    lc = _lc_bare()
    published = []
    frame = Frame(seq=3, gen=1, jpeg=b"j", url="u", title="t", w=1, h=1)

    lc._publish_frame("s1", frame)  # no hub: nothing published, no crash
    assert published == []

    hub = SimpleNamespace(closed=False, consumer_count=1, publish=lambda n, d: published.append((n, d)))
    lc._hubs["s1"] = hub
    lc._publish_frame("s1", frame)
    assert published == [("browser_frame", frame.pointer())]

    hub.closed = True
    lc._publish_frame("s1", frame)
    assert len(published) == 1


def test_release_leaves_no_cast():
    lc = _lc_bare()
    cast = _StubCast()
    lc._casts["s1"] = cast
    lc._drop_session_state("s1")
    assert cast.stopped and lc._casts == {}


def _lc_real(tmp_path, monkeypatch):
    """A Lifecycle built the way the app builds it — the point being the
    containers its __init__ makes."""
    import app.iso.slots as slotsmod
    from app.iso.layout import state_paths
    from app.iso.slots import Slot, SlotPool

    monkeypatch.setattr(  # this host has no slot users
        slotsmod, "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    from app.lifecycle import Lifecycle, LifecycleConfig, PiInstall
    from app.registry import Registry

    return Lifecycle(LifecycleConfig(
        state=state_paths(str(tmp_path / "state")),
        pool=SlotPool(("slot1",)),
        registry=Registry(str(tmp_path / "registry.db")),
        pi=PiInstall(node_bin="node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    ))


async def test_the_frame_bookkeeping_works_on_a_real_lifecycle(tmp_path, monkeypatch):
    """Every other gate here runs on a hand-assembled Lifecycle, so none of them
    can see a mistake in the real __init__ (a container of the wrong kind there
    is an AttributeError in the first housekeeping tick of a live guest). So the
    real object runs the real paths.
    """
    lc = _lc_real(tmp_path, monkeypatch)
    assert await lc.frames_watchdog() == [], "nothing asked, nothing running"

    lc._frames_wanted.add("gone")  # an ask for a session that is not there
    assert await lc.frames_watchdog() == []
    assert lc._frames_wanted == set(), "an ask whose row is gone is dropped, not kept"

    cast = _StubCast()
    lc._casts["s1"] = cast
    lc._cast_graveyard.add(cast)
    assert await lc.frames_watchdog() == ["s1"] and lc._cast_graveyard == set()

    lc._raise_browser("gone")  # the fire-and-forget path and its bookkeeping
    await asyncio.gather(*list(lc._browser_raises))
    assert lc._browser_raises == set()
