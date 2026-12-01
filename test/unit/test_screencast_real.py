"""Unit: the watcher against a REAL chromium, when this machine has one.

The fake DevTools endpoint (test_screencast.py) proves the protocol handling;
it cannot prove what Chrome actually does: a page that merely sits there
produces NO screencast frame at all — not one — so a watcher that waits for the
compositor shows a viewer an empty box forever. That is why ``_follow`` takes a
frame itself. And this is the only place that can prove the other half: Chrome
stops the stream three frames in unless every frame is acknowledged on the page
it came from, so a watcher with a misrouted ack looks alive and sends nothing
(test_the_stream_keeps_flowing_while_the_page_paints). Skips when no chromium
binary is here (the CI box has no browser); nothing needs root — the sandbox off
is a test-environment fact, the guest never passes it.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time

import pytest

from app.iso import screencast as sc
from app.iso.screencast import FRAME_KEEP, FRAME_MAX_W, Screencast

BROWSER = (
    shutil.which("chromium")
    or shutil.which("chromium-browser")
    or shutil.which("google-chrome")
    or shutil.which("google-chrome-stable")
)

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no chromium binary on this host")

PAGE = """<!doctype html><meta charset=utf-8>
<title>Apply — Senior Flight Software Engineer</title>
<style>body{font:14px/1.4 sans-serif;max-width:720px;margin:24px auto}
input,textarea{width:100%;padding:8px;margin:6px 0}</style>
<h1>Senior Flight Software Engineer</h1>
<label>Full name *</label><input value="Ada Lovelace">
<label>Why this role?</label><textarea rows=8>I have shipped flight software on real
spacecraft and I want to do it again with hardware close to the code.</textarea>
"""


def jpeg_size(raw: bytes):
    """Width/height out of the JPEG SOF marker — no image library needed."""
    i = 2
    while i < len(raw) - 9:
        if raw[i] != 0xFF:
            i += 1
            continue
        marker = raw[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            h, w = struct.unpack(">HH", raw[i + 5 : i + 9])
            return w, h
        i += 2 + struct.unpack(">H", raw[i + 2 : i + 4])[0]
    return None


class _RealBrowser:
    """A chromium with a DevTools endpoint of its own, on a profile of its own."""

    def __init__(self, work: str, page: str, initial: str | None = None) -> None:
        self.work, self.page = work, page
        self.initial = initial  # what the first tab shows at launch
        self.proc = None
        self.cdp_url = ""

    async def start(self) -> None:
        port_file = os.path.join(self.work, "profile", "DevToolsActivePort")
        log = open(os.path.join(self.work, "chrome.log"), "wb")
        self.proc = await asyncio.create_subprocess_exec(
            BROWSER,
            "--headless=new",
            "--no-sandbox",  # this host is a test container (often root); the guest never passes it
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={self.work}/profile",
            "--remote-debugging-port=0",
            self.initial or f"file://{self.page}",
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        for _ in range(120):  # a first profile start is not instant
            if os.path.exists(port_file):
                try:
                    port = int(open(port_file).readline().strip())
                except ValueError:
                    port = 0
                if port:
                    self.cdp_url = f"http://127.0.0.1:{port}"
                    return
            await asyncio.sleep(0.25)
        raise RuntimeError(f"chromium never opened a DevTools port: {open(self.work + '/chrome.log').read()[-400:]}")

    async def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            await asyncio.wait_for(self.proc.wait(), timeout=10)
        except Exception:
            self.proc.kill()

    def plan(self):
        class Plan:
            pass

        p = Plan()
        p.slot, p.uid, p.gid = "slot1", os.getuid(), os.getuid()
        p.cdp_port = int(self.cdp_url.rsplit(":", 1)[1])
        p.vnc_port, p.display = 5901, 1
        p.cdp_url = self.cdp_url
        return p

    async def navigate(self, url: str) -> None:
        """Move the tab from OUTSIDE the watcher, through the browser endpoint.

        A test hand, never the watcher's: what the watcher may send is pinned by
        test_screencast.py, and mixing the two would blur the line that matters
        (a watcher that can drive is not a watcher).
        """
        import websockets.asyncio.client as wsc

        async with wsc.connect(sc._browser_ws_url(self.plan()), max_size=8 * 1024 * 1024) as ws:
            n = 0

            async def call(method, params=None, session_id=None):
                nonlocal n
                n += 1
                msg = {"id": n, "method": method, "params": params or {}}
                if session_id:
                    msg["sessionId"] = session_id
                await ws.send(json.dumps(msg))
                while True:
                    r = json.loads(await ws.recv())
                    if r.get("id") == n:
                        return r.get("result") or {}

            tabs = (await call("Target.getTargets"))["targetInfos"]
            page = [t for t in tabs if t["type"] == "page"][-1]
            sid = (await call("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True}))["sessionId"]
            await call("Page.navigate", {"url": url}, session_id=sid)


PAGE2 = """<!doctype html><meta charset=utf-8>
<title>Application submitted — Astranis</title>
<h1>Thank you</h1><p>Your application was submitted.</p>
"""

LIVE = """<!doctype html><meta charset=utf-8>
<title>Technical Deep-dive — scheduling</title>
<canvas id=c width=320 height=200></canvas>
<script>
/* The condition the viewer is actually opened for: a page that keeps repainting
   (a form being typed in, a spinner, a picker still loading). Chrome sends
   screencast frames only while the compositor has new ones AND every frame it
   sent has been acknowledged. */
const g = document.getElementById('c').getContext('2d')
let t = 0
const paint = () => {
  g.fillStyle = '#fff'; g.fillRect(0, 0, 320, 200)
  g.fillStyle = '#111'; g.fillRect((t * 7) % 300, 20, 20, 160)
  g.fillText(String(t++), 4, 16)
  requestAnimationFrame(paint)
}
requestAnimationFrame(paint)
</script>
"""


@pytest.fixture()
async def browser():
    work = tempfile.mkdtemp(prefix="sc-real-")
    page = os.path.join(work, "post.html")
    with open(page, "w") as f:
        f.write(PAGE)
    with open(os.path.join(work, "done.html"), "w") as f:
        f.write(PAGE2)
    b = _RealBrowser(work, page)
    await b.start()
    yield b
    await b.stop()
    shutil.rmtree(work, ignore_errors=True)


async def test_a_viewer_sees_the_tab_immediately_not_when_it_next_paints(browser):
    got = []
    cast = Screencast(browser.plan(), on_frame=got.append)
    await cast.start()
    try:
        deadline = asyncio.get_running_loop().time() + 25
        while not got and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.2)
        assert got, "a watcher that only waits for the compositor shows nothing forever"
        frame = got[0]
        assert frame.title == "Apply — Senior Flight Software Engineer"
        assert frame.url.endswith("post.html")
        assert frame.jpeg[:2] == b"\xff\xd8", "a jpeg, as the header's <img> expects"
        size = jpeg_size(frame.jpeg)
        assert size is not None and size[0] <= FRAME_MAX_W + 2, f"unscaled frame: {size}"
        assert len(frame.jpeg) < 96 * 1024
        assert cast.subject and cast.subject["title"] == frame.title
        assert len(cast._ring) <= FRAME_KEEP
    finally:
        await cast.stop()
    assert cast.frame(got[0].seq) is None and cast.subject is None


async def test_the_stream_keeps_flowing_while_the_page_paints(browser, monkeypatch):
    """The thing no fake can prove, and the failure a fake cannot see: Chrome
    sends three frames and then NOTHING until each is acknowledged, and the ack
    belongs to the page the frame came from. Get either wrong and the watcher
    still gets a frame at load — it takes one itself — and never another: the
    viewer shows a page that looks frozen, and no error surfaces anywhere. So:
    a page that repaints, and frames must keep arriving long past three.
    """
    monkeypatch.setattr(sc, "FRAME_MIN_INTERVAL_SEC", 0.0)  # not what this is about
    live = os.path.join(browser.work, "live.html")
    with open(live, "w") as f:
        f.write(LIVE)

    got: list[tuple[int, float]] = []
    cast = Screencast(browser.plan(), on_frame=lambda fr: got.append((fr.seq, time.monotonic())))
    await cast.start()
    try:
        deadline = time.monotonic() + 25
        while not got and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        assert got, "no frame at all, so the rest of this proves nothing"

        await browser.navigate(f"file://{live}")
        mark = time.monotonic()
        # Collect a fixed window, not "until N frames": a healthy stream does
        # thirty a second, so a count-only check would be satisfied by the first
        # burst and a quota-stalled stream dies three frames in — the span the
        # frames cover is what distinguishes them.
        await asyncio.sleep(3.0)
        stream = [g for g in got if g[1] > mark]
        assert len(stream) >= 8, (
            f"{len(stream)} frames in 3 s from a page repainting at 60 Hz — Chrome is "
            "not being acked, so the screencast stopped at its quota")
        assert stream[-1][1] - stream[0][1] > 1.5, (
            f"{len(stream)} frames inside "
            f"{(stream[-1][1] - stream[0][1]) * 1000:.0f} ms — a burst and then silence "
            "is the unacked signature, not a slow page")
        assert cast.running, "a long-lived screencast is not a watcher that gave up"
    finally:
        await cast.stop()


async def test_the_subject_follows_the_tab_and_the_picture_follows_the_nav(browser):
    """What a viewer needs from a watcher: the caption names the tab the browser
    is really on, and the picture changes when the page does. Measured against a
    chromium that navigates under us: the target-info CHANGE event names the file
    ("done.html") while Target.getTargetInfo already reports the document's own
    title — which is why the caption is read, not remembered.
    """
    got = []
    cast = Screencast(browser.plan(), on_frame=got.append)
    await cast.start()
    try:
        deadline = asyncio.get_running_loop().time() + 25
        while not got and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.2)
        assert got
        assert cast.subject["url"].endswith("post.html")
        first = got[-1].seq

        await browser.navigate(f"file://{os.path.join(browser.work, 'done.html')}")
        deadline = asyncio.get_running_loop().time() + 20
        while asyncio.get_running_loop().time() < deadline:
            if (cast.subject or {}).get("url", "").endswith("done.html"):
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail(f"the watcher kept naming the old tab: {cast.subject}")

        while asyncio.get_running_loop().time() < deadline:
            if got[-1].seq > first and got[-1].title == "Application submitted — Astranis":
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail(
                "the viewer is still looking at the old page, or the caption is "
                f"still the provisional one (frames: {[(f.seq, f.title) for f in got]})"
            )
        assert cast.running, "a navigation is not a reason to stop watching"
    finally:
        await cast.stop()


async def test_the_initial_blank_tab_navigated_by_the_agent_takes_the_watch():
    """The shape the app's browser has: chromium comes up on a single
    about:blank tab, and the agent's first navigation of it is a targetInfo
    CHANGE on a tab the watcher has already seen — blank. Without the follow,
    the viewer sees nothing for the whole session, and no error surfaces:
    the cast is running, the browser is up, the stream is just never there.
    A fake CDP cannot catch this; the endpoint it is tested on starts on a
    page."""
    work = tempfile.mkdtemp(prefix="sc-real-")
    try:
        page = os.path.join(work, "post.html")
        with open(page, "w") as f:
            f.write(PAGE)
        b = _RealBrowser(work, page, initial="about:blank")
        await b.start()
        got = []
        cast = Screencast(b.plan(), on_frame=got.append)
        await cast.start()
        try:
            await asyncio.sleep(2.0)  # let _pick see the empty world
            assert cast.subject is None, "a blank world has no subject"
            assert not got, "nothing to film until the first page lands"

            await b.navigate(f"file://{page}")
            deadline = asyncio.get_running_loop().time() + 25
            while asyncio.get_running_loop().time() < deadline:
                if got and got[-1].title == "Apply — Senior Flight Software Engineer":
                    break
                await asyncio.sleep(0.2)
            else:
                pytest.fail(
                    "the watcher never followed the initial tab's first page "
                    f"(subject: {cast.subject}; frames: {[(f.seq, f.title) for f in got]})"
                )
            assert cast.subject and cast.subject["url"].endswith("post.html")
            assert got[0].jpeg[:2] == b"\xff\xd8"
            assert cast.running
        finally:
            await cast.stop()
    finally:
        await b.stop()
        shutil.rmtree(work, ignore_errors=True)
