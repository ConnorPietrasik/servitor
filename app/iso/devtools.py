"""The slot's DevTools endpoint, shared by the watcher and the driver.

Design contract
---------------
- **The endpoint is never caller-supplied.** Chrome names its own
  websocket URL in ``/json/version``; the host and port are checked
  against the plan the registry row produced before use, so neither
  client can be pointed at another slot's browser by the very endpoint
  it is asking to be driven or watched.
- **Neutral ground.** ``app/iso/screencast.py`` (observation only) and
  ``app/iso/cdp.py`` (window bounds, at a human's request) both resolve
  the endpoint here. Sharing the *address* keeps them apart: neither
  gains the other's verbs by importing the other.
"""
from __future__ import annotations

import json
from urllib import parse as urlparse
from urllib import request as urlrequest

from app.iso.browser import BrowserPlan


def http_json(url: str, timeout: float = 2.0):
    with urlrequest.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def browser_ws_url(plan: BrowserPlan) -> str:
    """The browser-level DevTools socket, and only ever this slot's."""
    doc = http_json(f"{plan.cdp_url}/json/version")
    raw = str(doc.get("webSocketDebuggerUrl") or "")
    got = urlparse.urlsplit(raw)
    want = urlparse.urlsplit(plan.cdp_url)
    if got.scheme != "ws" or got.hostname != want.hostname or got.port != want.port:
        raise RuntimeError(
            f"{plan.slot}: DevTools offered {raw!r}, not this slot's own endpoint"
        )
    return raw
