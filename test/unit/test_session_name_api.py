"""The naming routes: the human's name (final) and the leaving-ask.

The HTTP contract on top of the lifecycle: a rename settles the row and
answers with the settled name; the ask schedules the forked namer and
answers only whether a run was scheduled. The status mapping is the
point of these tests — 404 for a session that is not there (or released),
400 for a name that cannot settle, 503 while the app is shutting down —
and the ``named`` flag riding the row dict the UI reads.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import models
from app.api.app import build_app
from app.iso.layout import state_paths
from app.lifecycle import ALLOCATED, FREE, LIVE, Lifecycle, LifecycleConfig, PiInstall
from app.naming import MAX_NAME_LEN
from app.registry import Registry
from _grants import CAPS

SLOT = "slot1"
SID = "s1"


class FakePool:
    def __init__(self, names=(SLOT,)):
        self.slots = {n: SimpleNamespace(name=n) for n in names}

    def get(self, name):
        return SimpleNamespace(name=name)


def _make(tmp_path, monkeypatch):
    """(client, lc): the real Lifecycle over a real registry; the naming
    pump is stubbed to a no-op so the ask's background run never leaves
    a task pending at teardown."""
    reg = Registry(str(tmp_path / "registry.db"))
    # TestClient moves the loop to a portal thread, off this fixture's:
    # widen the connection so the loop-thread registry reads run at all.
    reg.db.close()
    reg.db = sqlite3.connect(reg.path, check_same_thread=False)
    reg.db.row_factory = sqlite3.Row
    cfg = LifecycleConfig(
        state=state_paths(str(tmp_path / "state")),
        pool=FakePool(),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    )
    lc = Lifecycle(cfg)

    async def _no_pump(self):
        return None

    monkeypatch.setattr(Lifecycle, "_autoname_pump", _no_pump)
    app_state = SimpleNamespace(registry=reg, lc=lc, boot_report=[])
    client = TestClient(build_app(
        app_state,
        SimpleNamespace(browser_origin=None, edge_key="", heartbeat_secs=15),
    ))
    return client, lc


def _row(lc, *, state=LIVE, named=False, display_name=None):
    lc.cfg.registry.upsert_session(
        SID, slot=SLOT, state=state, display_name=display_name, capabilities=CAPS)
    if named:
        lc.cfg.registry.set_display_name(SID, "Already mine", user=True)


# --- the human's name ------------------------------------------------------


def test_rename_settles_the_row_and_marks_it_named(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    _row(lc)
    r = client.post(f"/api/v1/sessions/{SID}/name", json={"name": "  Flaky test fix  "})
    assert r.status_code == 200
    body = r.json()
    # the answer carries the SETTLED name (whitespace collapsed), not the raw
    assert body == {"display_name": "Flaky test fix", "named": True}
    models.Named.model_validate(body)
    row = lc.cfg.registry.get(SID)
    assert row.display_name == "Flaky test fix"
    assert row.named is True
    # ... and the row dict the UI reads carries the flag
    listed = client.get("/api/v1/sessions").json()["sessions"]
    assert [s for s in listed if s["id"] == SID][0]["named"] is True


def test_rename_404s_unknown_and_released(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    assert client.post("/api/v1/sessions/nope/name", json={"name": "x"}).status_code == 404
    _row(lc, state=FREE)
    assert client.post(f"/api/v1/sessions/{SID}/name", json={"name": "x"}).status_code == 404


def test_rename_400s_a_name_that_cannot_settle(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    _row(lc)
    # empty (and whitespace-only): not a name
    for bad in ("", "   ", "\t\n"):
        r = client.post(f"/api/v1/sessions/{SID}/name", json={"name": bad})
        assert r.status_code == 400, bad
    # over the length gate
    r = client.post(f"/api/v1/sessions/{SID}/name", json={"name": "x" * (MAX_NAME_LEN + 1)})
    assert r.status_code == 400
    assert "80" in r.json()["detail"]
    # and the row is untouched by every refusal
    assert lc.cfg.registry.get(SID).named is False


# --- the leaving-ask -------------------------------------------------------


def test_autoname_404s_unknown_and_released(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    assert client.post("/api/v1/sessions/nope/autoname").status_code == 404
    _row(lc, state=FREE)
    assert client.post(f"/api/v1/sessions/{SID}/autoname").status_code == 404


def test_autoname_schedules_for_an_unnamed_session(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    _row(lc, state=ALLOCATED)
    r = client.post(f"/api/v1/sessions/{SID}/autoname")
    assert r.status_code == 200
    assert r.json() == {"scheduled": True, "named": False}
    models.Autonamed.model_validate(r.json())


def test_autoname_is_a_noop_once_named(tmp_path, monkeypatch):
    client, lc = _make(tmp_path, monkeypatch)
    _row(lc, named=True)
    r = client.post(f"/api/v1/sessions/{SID}/autoname")
    assert r.status_code == 200
    # the row's named flag settles the ask: no run is scheduled, ever again
    assert r.json() == {"scheduled": False, "named": True}


def test_autoname_503s_while_shutting_down(tmp_path, monkeypatch):
    """The ask is refused, never answered "scheduled" for a pump that
    would drop it."""
    client, lc = _make(tmp_path, monkeypatch)
    _row(lc)
    lc.shutting_down = True
    r = client.post(f"/api/v1/sessions/{SID}/autoname")
    assert r.status_code == 503
    assert lc._namer_queue == {}  # nothing was scheduled on the way out
