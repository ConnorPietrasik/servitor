"""Live frames of what the agent is looking at, for the chat's frame strip.

Design contract
---------------
- **A second CDP client, and a watching one.** The app attaches to the slot's
  own DevTools endpoint and asks for ``Page.startScreencast``. It sends no
  input, no navigation, no evaluation: a watcher that could drive the browser
  would be a second hand on a logged-in session.
- **Frames exist only while a human is watching AND asked for them.** The
  stream subscriber means someone is here; the explicit watch means they want
  the bytes. Off means zero traffic — no CDP connection, no screencast, no
  frames in RAM.
- **Transient by construction.** Two frames in RAM per watched session — never
  on disk, never in the registry, never in the transcript, never in the SSE
  ring. The stream carries the pointer; the JPEG is fetched by seq, and a
  rolled-over pointer is a 404 the viewer ignores.
- **The subject is the newest page tab.** Chrome has no "which tab is in
  front" answer (a tab list has no focus field), so the watcher follows the
  newest page tab, and every frame carries the url and title it came from:
  the UI names the tab it is showing instead of implying one. A *new* tab on
  a page takes the watch, and so does a tab's FIRST real page (the app's own
  initial tab is born about:blank, and so is a tab the agent opens before
  navigating it): a blank tab is never the subject, so the moment it gets a
  page it is the newest real one. A tab that merely changed never steals it.
- **No new chromium flags for this.** Background tabs freeze and stop producing
  frames; the remedy is ``Page.setWebLifecycleState`` applied lazily, only when
  a subject has produced nothing — not another automation-flavoured flag in the
  launch line of a logged-in profile (a stable fingerprint is worth more than
  anything a flag would buy). The stall checks (that wake, and the self-capture
  below) run on a TICK, not on traffic: a page that is quiet enough to stall
  produces no events at all, so the remedy that exists for it must not wait
  for one.
- **A cast has a generation.** ``seq`` restarts at 1 for every cast object,
  and a cast is re-created on every reap-and-restart (the watchdog, an off,
  the idle kill) — so the pointer carries the cast's ``gen`` (monotonic for
  the process). A mounted viewer resets its bookkeeping on a HIGHER gen and
  drops a lower one: a pointer from a superseded cast is stale no matter what
  its seq says, and a fresh cast's low seq is not.
- **The frame the watcher takes itself.** Chrome sends no screencast frame
  until the page has painted, so a frozen-at-attach tab would otherwise give
  the viewer nothing at all: one ``Page.captureScreenshot`` per subject while
  the ring is still empty, retried on the tick (self-limiting — the stream
  that starts beating is the stream, and it is never a second input surface).
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib import parse as urlparse
from urllib import request as urlrequest

from websockets import exceptions as ws_exc  # noqa: F401
from websockets.asyncio.client import connect as ws_connect

from app.iso.browser import BrowserPlan

log = logging.getLogger("servitor.screencast")

#: A pass of the watch loop with no event within the tick interval. A quiet
#: page is exactly the page with no events, so the stall checks must not be
#: parked behind the queue.
_TICK: object = object()

#: Monotonic across the process: a cast that is re-created starts its own seq
#: back at 1, and the pointer carries this so a mounted viewer can tell a
#: fresh cast from a stale frame (see the module contract, "generation").
_CAST_GENS = itertools.count(1)

#: A frame a phone can read at strip size, cheap to hold: 480x300 jpeg at
#: quality 35 is 12-25 KB on a real ATS form.
FRAME_MAX_W = 480
FRAME_MAX_H = 300
FRAME_JPEG_QUALITY = 35
FRAME_EVERY_NTH = 2

#: Never hand a viewer two frames closer than this, however busy the page is
#: re-rendering. Frames are always acked (an unacked frame stops the flow), this
#: only decides what the human is told about.
FRAME_MIN_INTERVAL_SEC = 0.75

#: Frames held in RAM: the one just announced plus the one in flight. A viewer
#: that fetches a pointer two generations old gets a 404 and waits for the next.
FRAME_KEEP = 2

#: A frame bigger than this is not a strip thumbnail (a 4K page, or a Chrome
#: that ignored the size request): drop it, logged.
FRAME_MAX_BYTES = 96 * 1024

#: A subject that has produced nothing this long. The compositor sends no
#: frame until the page renders, so a sitting page would leave an empty
#: thumbnail: take one frame ourselves (``_capture``) and wake a frozen
#: background tab, which produces nothing on its own either.
STALL_SEC = 6.0

#: The quiet-page heartbeat: the stall checks (the wake, the self-capture
#: retries) run on this, so a page that produces nothing still gets them.
TICK_SEC = 1.0

#: How often a subject with nothing on record may be re-captured while it stays
#: silent. Self-limiting: the first real frame fills the ring and this stops.
CAPTURE_MIN_SEC = 5.0

#: Reconnect backoff. A browser that is restarting needs a few tries; a browser
#: that is gone is noticed by the HTTP probe, not by hammering a dead port.
BACKOFF_SEC = (1.0, 2.0, 5.0)


@dataclass(frozen=True)
class Frame:
    seq: int
    gen: int
    jpeg: bytes
    url: str
    title: str
    w: int
    h: int

    def pointer(self) -> dict:
        """What the stream carries. Bytes stay behind the route. The viewer
        resets its bookkeeping on a higher gen and drops a lower one (a
        re-created cast restarts its seq at 1)."""
        return {
            "seq": self.seq,
            "gen": self.gen,
            "w": self.w,
            "h": self.h,
            "bytes": len(self.jpeg),
            "url": self.url[:200],
            "title": self.title[:120],
        }


def _blank(url: str) -> bool:
    return url in ("", "about:blank") or url.startswith(("chrome://", "chrome-extension://", "devtools://"))


class Screencast:
    """One session's frame source. Started by an explicit watch, stopped by
    leaving, hiding, or switching the feature off."""

    def __init__(self, plan: BrowserPlan, on_frame: Callable[[Frame], None]) -> None:
        self.plan = plan
        self.on_frame = on_frame
        self._gen = next(_CAST_GENS)
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ring: deque[Frame] = deque(maxlen=FRAME_KEEP)
        self._seq = 0
        self._last_at = 0.0
        self._seen: set[str] = set()
        # last URL seen per target, blank included: the blank memory is what
        # makes a tab's first real page a followable event
        self._last_url: dict[str, str] = {}
        self._subject: dict | None = None
        self._want_stop = False
        self._last_nav = 0.0

    # ---------------- the two things the rest of the app uses --------------- #

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def subject(self) -> dict | None:
        return dict(self._subject) if self._subject else None

    def frame(self, seq: int) -> Frame | None:
        for f in self._ring:
            if f.seq == seq:
                return f
        return None

    async def start(self) -> None:
        if self.running:
            return
        self._want_stop = False
        self._stop.clear()
        self._task = asyncio.get_running_loop().create_task(self._supervise())

    async def stop(self) -> None:
        """Stop and drop every frame. Nothing of a viewer's stays behind."""
        self._want_stop = True
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except Exception:
                self._task.cancel()
            self._task = None
        self._ring.clear()
        self._subject = None

    def request_stop(self) -> None:
        """Stop without waiting, for a caller that cannot await (a session mid
        release). The task ends when its connection does — which is what the
        release is about to do to that browser anyway — and the frames leave
        with it: nothing of a viewer outlives the session."""
        self._want_stop = True
        self._stop.set()
        self._ring.clear()
        self._subject = None

    # ---------------------------- the protocol ------------------------------ #

    async def _supervise(self) -> None:
        attempt = 0
        while not self._want_stop:
            try:
                await self._once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except _WS_ERRORS as e:
                log.debug("screencast of %s ended: %s", self.plan.slot, e)
            except Exception:
                log.exception("screencast of %s raised", self.plan.slot)
            if self._want_stop:
                break
            # a browser that is not up yet is a reason to keep trying, not to
            # give up: a viewer who opened the chat while the browser was still
            # down should start seeing frames the moment it answers. The
            # watchdog ends this when nobody is watching any more.
            if not await asyncio.to_thread(_cdp_alive, self.plan):
                log.debug("no browser answering on %s yet", self.plan.slot)
                attempt = len(BACKOFF_SEC) - 1
            delay = BACKOFF_SEC[min(attempt, len(BACKOFF_SEC) - 1)]
            attempt += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _once(self) -> None:
        ws_url = await asyncio.to_thread(_browser_ws_url, self.plan)
        async with ws_connect(
            ws_url,
            max_size=8 * 1024 * 1024,
            open_timeout=5,
            ping_interval=20,
            ping_timeout=10,
        ) as ws:
            rpc = _Rpc(ws)
            # one reader, always turning: it resolves the replies our own calls
            # wait on AND hands the events here. One loop doing both would
            # deadlock on the first call.
            events: asyncio.Queue = asyncio.Queue(maxsize=8)
            reader = asyncio.create_task(self._read(ws, rpc, events))
            try:
                await self._watch(rpc, events)
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

    async def _read(self, ws, rpc: "_Rpc", events: asyncio.Queue) -> None:
        async for raw in ws:
            msg = _loads(raw)
            if msg is None:
                continue
            if "id" in msg:  # a reply to something we asked for
                rpc.resolve(msg)
                continue
            if events.full():
                # Newest wins, whatever the event: a reader blocking on a full
                # queue stops resolving our own replies too, and the watcher
                # then sits out an RPC timeout for a page session's chatter —
                # while the viewer sees nothing at all.
                try:
                    dropped = events.get_nowait()
                except asyncio.QueueEmpty:
                    dropped = None
                if (
                    isinstance(dropped, dict)
                    and dropped.get("method") == "Page.screencastFrame"
                ):
                    # a frame is the one event whose loss is not recoverable: its
                    # ack is what keeps Chrome's three-unacked quota open, and the
                    # watcher will never see a frame it was evicted before. Drop
                    # it un-acked and the stream stops with no error anywhere —
                    # the eviction sends the ack the watcher never will, and does
                    # NOT await the reply: this reader is the task that resolves
                    # replies, so an awaited ack would sit out its whole RPC
                    # timeout on a reply it alone could deliver, and lose it.
                    dparams = dropped.get("params") or {}
                    await rpc.ack(dropped.get("sessionId"), dparams.get("sessionId"))
            await events.put(msg)

    async def _next(self, events: asyncio.Queue):
        """The next event, None the moment a stop has been asked for, or the
        tick sentinel when the page has been quiet for a tick interval.

        Waiting on the queue alone is not waiting to stop: a watcher on a quiet
        page has no event coming, so without this every ``stop()`` would sit out
        its whole timeout and get cancelled anyway. And the stall checks run on
        the tick, not on the queue: a page that is quiet enough to stall is
        exactly the page that will not send the event they are parked behind.
        """
        get = asyncio.ensure_future(events.get())
        stop = asyncio.ensure_future(self._stop.wait())
        tick = asyncio.ensure_future(asyncio.sleep(TICK_SEC))
        try:
            done, _pending = await asyncio.wait(
                (get, stop, tick), return_when=asyncio.FIRST_COMPLETED
            )
            if stop in done:
                return None
            if get in done:
                return get.result()
            return _TICK
        finally:
            for t in (get, stop, tick):
                t.cancel()

    async def _watch(self, rpc: "_Rpc", events: asyncio.Queue) -> None:
        await rpc.send("Target.setDiscoverTargets", {"discover": True})
        session_id = await self._pick(rpc)
        woke = False
        since_frame = time.monotonic()
        last_shot = 0.0
        while True:
            msg = await self._next(events)
            if msg is None:
                return  # a stop was asked for; nothing here may outlive it
            if msg is not _TICK:
                method = msg.get("method")
                params = msg.get("params") or {}
                if method in ("Target.targetCreated", "Target.targetInfoChanged"):
                    info = params.get("targetInfo") or {}
                    if info.get("type") != "page":
                        continue
                    tid = str(info.get("targetId"))
                    url = str(info.get("url") or "")
                    fresh = tid not in self._seen
                    self._seen.add(tid)
                    prev = self._last_url.get(tid)
                    self._last_url[tid] = url
                    if _blank(url):
                        # never the subject — but the blank is remembered: it is
                        # what makes the tab's first real page a followable event
                        # (the app's initial tab is born about:blank, and so is a
                        # tab opened before it is navigated)
                        continue
                    if self._subject and tid == self._subject["targetId"]:
                        moved = url != self._subject.get("url")
                        # the URL only: the browser-level target info carries a
                        # PROVISIONAL title (often the bare host), so it is copied
                        # here but never trusted — the title comes from
                        # _refresh_title, at the capture this may do.
                        self._subject = {**self._subject, "url": url}
                        if moved and time.monotonic() - self._last_nav > 1.5:
                            # a navigation is exactly when a viewer wants the new
                            # page, and the page may repaint without ever sending a
                            # frame; take one, rate-floored against a redirect storm
                            self._last_nav = time.monotonic()
                            await self._capture(rpc, session_id)
                            since_frame = time.monotonic()
                    elif fresh and method == "Target.targetCreated":
                        # the agent opened a tab on a page: that is the thing it
                        # is looking at now
                        session_id = await self._follow(rpc, info, session_id)
                        woke = False
                        since_frame = time.monotonic()
                    elif prev is not None and _blank(prev):
                        # the tab's FIRST real page just landed: the app's own
                        # initial about:blank tab, or a tab born blank. A blank
                        # tab is never the subject, so this cannot fire for one —
                        # and the newest real page is exactly what "newest page
                        # tab" means
                        session_id = await self._follow(rpc, info, session_id)
                        woke = False
                        since_frame = time.monotonic()
                elif method == "Target.targetDestroyed":
                    self._last_url.pop(str(params.get("targetId")), None)
                    if self._subject and params.get("targetId") == self._subject["targetId"]:
                        self._subject = None
                        session_id = await self._pick(rpc)
                        woke = False
                        since_frame = time.monotonic()
                elif method == "Page.loadEventFired":
                    # the right moment for a fresh frame: the document is rendered
                    # and its own title is readable by now. In-page route changes
                    # fire no load event (the move detection above covers them); a
                    # tab renamed without navigating waits for the next capture.
                    if msg.get("sessionId") == session_id:
                        await self._capture(rpc, session_id)
                        since_frame = time.monotonic()
                elif method == "Page.screencastFrame":
                    since_frame = time.monotonic()
                    await rpc.notify_ack(msg.get("sessionId") or session_id,
                                         params.get("sessionId"))
                    self._offer(params)
            # the stall checks run on EVERY pass — event or tick. A page that
            # is quiet enough to stall produces no events at all, so parking
            # the remedy behind the queue is parking it behind the thing it
            # exists for.
            if session_id:
                now = time.monotonic()
                if not woke and now - since_frame > STALL_SEC:
                    # a frozen background tab produces nothing: wake it, once
                    # per subject, and take a frame ourselves rather than wait
                    # for a render that may never come
                    woke = True
                    await rpc.send(
                        "Page.setWebLifecycleState", {"state": "active"},
                        session_id=session_id,
                    )
                if not self._ring and now - last_shot > CAPTURE_MIN_SEC:
                    last_shot = now
                    await self._capture(rpc, session_id)

    async def _pick(self, rpc: "_Rpc") -> str | None:
        """Choose the subject from the current tab list and watch it. With no
        memory to go on (first look, or the subject just closed) the last
        non-blank page tab is the best answer there is."""
        doc = await rpc.send("Target.getTargets")
        infos = [t for t in (doc or {}).get("targetInfos", []) if t.get("type") == "page"]
        self._seen |= {str(t.get("targetId")) for t in infos}
        self._last_url.update(
            {str(t.get("targetId")): str(t.get("url") or "") for t in infos})
        pick = [t for t in infos if not _blank(str(t.get("url") or ""))]
        if not pick:
            self._subject = None
            return None
        return await self._follow(rpc, pick[-1], None)

    async def _follow(
        self, rpc: "_Rpc", info: dict, previous: str | None
    ) -> str | None:
        """Watch one tab. Returns the session id its frames arrive on."""
        if previous:
            try:
                await rpc.send("Page.stopScreencast", session_id=previous)
            except Exception:
                # the previous tab can be gone by the time this stop reaches
                # it (its destroy event can be evicted from the full event
                # queue, and the one that brings THIS tab is already in
                # hand): its screencast died with it, so a session that is
                # already gone needs no stopping — and a stop that errors
                # must not abort the follow it precedes
                pass
        attached = await rpc.send(
            "Target.attachToTarget",
            {"targetId": str(info["targetId"]), "flatten": True},
        )
        session_id = str((attached or {}).get("sessionId") or "") or None
        if not session_id:
            return None
        self._subject = {
            "targetId": str(info["targetId"]),
            "url": str(info.get("url") or ""),
            # provisional: the browser level's belief (often the URL); the
            # capture below refreshes it from the document
            "title": str(info.get("title") or ""),
        }
        self._ring.clear()
        await rpc.send("Page.enable", session_id=session_id)
        await rpc.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": FRAME_JPEG_QUALITY,
                "maxWidth": FRAME_MAX_W,
                "maxHeight": FRAME_MAX_H,
                "everyNthFrame": FRAME_EVERY_NTH,
            },
            session_id=session_id,
        )
        # one frame now, not whenever the page next feels like rendering: a
        # viewer who opens the chat should see the tab, not an empty box
        await self._capture(rpc, session_id)
        return session_id

    async def _refresh_title(self, rpc: "_Rpc") -> None:
        """Read the subject's own title from the browser level. Chrome has no
        title event — a script setting ``document.title`` fires nothing in any
        domain — and the browser-level target info carries only a provisional
        title. ``Target.getTargetInfo`` reports the document's own title, so
        the caption is read here, at the moments a frame is taken. A blank
        read never overwrites what is shown."""
        if not self._subject:
            return
        try:
            info = await rpc.send(
                "Target.getTargetInfo", {"targetId": self._subject["targetId"]}
            )
        except Exception as e:
            log.debug("title refresh on %s failed: %s", self.plan.slot, e)
            return
        title = str(((info or {}).get("targetInfo") or {}).get("title") or "")
        if title:
            self._subject = {**self._subject, "title": title}

    async def _capture(self, rpc: "_Rpc", session_id: str) -> None:
        """Ask for one frame ourselves, sized like a screencast frame.

        ``Page.captureScreenshot`` ignores the screencast's max-width, so the
        scale comes from the viewport the page actually has.
        """
        try:
            await self._refresh_title(rpc)
            metrics = await rpc.send("Page.getLayoutMetrics", session_id=session_id)
            vp = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
            width = float(vp.get("clientWidth") or vp.get("width") or 0)
            height = float(vp.get("clientHeight") or vp.get("height") or 0)
            params: dict = {"format": "jpeg", "quality": FRAME_JPEG_QUALITY, "fromSurface": True}
            if width > 0 and height > 0:
                scale = min(1.0, FRAME_MAX_W / width)
                params["clip"] = {
                    "x": 0, "y": 0, "width": width, "height": height, "scale": scale,
                }
                # what the JPEG actually is: a viewport narrower than the cap
                # scales 1.0, and a pointer that claims 480 wide for a 360-wide
                # image makes the viewer lay out a frame that cannot exist
                width, height = round(width * scale), round(height * scale)
            else:
                width, height = FRAME_MAX_W, FRAME_MAX_H
            shot = await rpc.send("Page.captureScreenshot", params, session_id=session_id)
        except Exception as e:
            log.debug("capture on %s failed: %s", self.plan.slot, e)
            return
        data = (shot or {}).get("data")
        if not data:
            return
        self._offer(
            {"data": data, "metadata": {"deviceSurfaceSize": {"width": width, "height": height}}},
            force=True,
        )

    def _offer(self, params: dict, force: bool = False) -> None:
        raw = params.get("data") or ""
        meta = params.get("metadata") or {}
        try:
            jpeg = base64.b64decode(raw, validate=False)
        except Exception:
            return
        if len(jpeg) > FRAME_MAX_BYTES:
            log.debug("dropping %d-byte frame on %s (not a thumbnail)", len(jpeg), self.plan.slot)
            return
        now = time.monotonic()
        if not force and now - self._last_at < FRAME_MIN_INTERVAL_SEC:
            return
        self._last_at = now
        self._seq += 1
        subject = self._subject or {}
        surface = meta.get("deviceSurfaceSize") or {}
        frame = Frame(
            seq=self._seq,
            gen=self._gen,
            jpeg=jpeg,
            url=str(subject.get("url") or ""),
            title=str(subject.get("title") or ""),
            w=int(surface.get("width") or FRAME_MAX_W),
            h=int(surface.get("height") or FRAME_MAX_H),
        )
        self._ring.append(frame)
        self.on_frame(frame)


class _Rpc:
    """The few CDP calls a watcher needs, with the ids tracked so a response is
    never mistaken for an event."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._ack_failed = False

    async def send(self, method: str, params: dict | None = None, session_id: str | None = None):
        self._id += 1
        rid = self._id
        msg: dict = {"id": rid, "method": method}
        if params:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self.ws.send(json.dumps(msg))
        try:
            return await asyncio.wait_for(fut, timeout=10)
        except asyncio.TimeoutError:
            # a reply that arrives after this resolves nothing (the id is gone
            # from the caller's hands either way); leaving the future here just
            # grows the map on a browser that has stopped answering
            self._pending.pop(rid, None)
            raise

    def resolve(self, msg: dict) -> None:
        fut = self._pending.pop(int(msg.get("id", 0)), None)
        if fut is None or fut.done():
            return
        if msg.get("error"):
            fut.set_exception(RuntimeError(str(msg["error"])[:200]))
        else:
            fut.set_result(msg.get("result") or {})

    async def ack(self, routing: str | None, frame_session=None) -> None:
        """The frame's ack, sent WITHOUT waiting for the reply. The reply is
        nobody's to wait on: a caller that can be woken by another task may
        await it (``notify_ack``), but the reader — the only task that
        resolves replies — must not await one it alone could deliver.

        Two values, both required:

        * the *routing* — the flat session id at the top level of the event.
          An un-routed ``Page.*`` command is not found at the browser endpoint.
        * the *param* — the event's own ``sessionId`` field, a separate value
          from the routing id (chromium sends an integer there).
        """
        param = frame_session if frame_session is not None else routing
        self._id += 1
        msg: dict = {
            "id": self._id,
            "method": "Page.screencastFrameAck",
            "params": {"sessionId": param},
        }
        if routing:
            msg["sessionId"] = routing
        await self.ws.send(json.dumps(msg))

    async def notify_ack(self, routing: str | None, frame_session=None) -> None:
        """The ack, awaited: for a caller that is not the reply-resolving
        reader (the watcher). Chrome stops sending after three unacknowledged
        frames, so this goes out before any decision about whether the human
        is told."""
        try:
            await self.ack(routing, frame_session)
        except Exception as exc:
            # a wrong ack's only symptom is a picture that stops moving and a
            # reply nobody reads — the first failure earns a line, only the
            # first (it would otherwise be per frame)
            if not self._ack_failed:
                self._ack_failed = True
                log.debug("screencastFrameAck failed (%s): the stream will stall", exc)


def _loads(raw) -> dict | None:
    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return msg if isinstance(msg, dict) else None


def _http_json(url: str, timeout: float = 2.0):
    with urlrequest.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _cdp_alive(plan: BrowserPlan) -> bool:
    try:
        return bool(_http_json(f"{plan.cdp_url}/json/version"))
    except Exception:
        return False


def _browser_ws_url(plan: BrowserPlan) -> str:
    """The browser-level DevTools socket, and only ever this slot's.

    Chrome names the endpoint itself, so the host and port are checked against
    the plan the registry row produced: a watcher must not be pointed at another
    slot's browser by the very endpoint it is asking to be watched.
    """
    doc = _http_json(f"{plan.cdp_url}/json/version")
    raw = str(doc.get("webSocketDebuggerUrl") or "")
    got = urlparse.urlsplit(raw)
    want = urlparse.urlsplit(plan.cdp_url)
    if got.scheme != "ws" or got.hostname != want.hostname or got.port != want.port:
        raise RuntimeError(
            f"{plan.slot}: DevTools offered {raw!r}, not this slot's own endpoint"
        )
    return raw


# the exception names a watcher can meet; everything else is a bug worth
# seeing, and both end the same way: reconnect
_WS_ERRORS = (ws_exc.WebSocketException, OSError, asyncio.TimeoutError)


__all__ = [
    "Frame",
    "Screencast",
    "FRAME_MAX_W",
    "FRAME_MAX_H",
    "FRAME_KEEP",
]
