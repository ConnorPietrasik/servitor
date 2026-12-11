"""The model routes: a catalog per config version, the mid-session switch,
and where the model shows up (row for a live process, transcript for a dead
one). The invariant: a session's catalog is the version it runs, never
``active``.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api.app import build_app
from app.iso import configswap
from app.iso.layout import SessionMountPaths, state_paths
from app.lifecycle import (
    DRAINING,
    LIVE,
    Lifecycle,
    LifecycleConfig,
    Live,
    PiInstall,
)
from app.registry import Registry
from app.rpc.session import ModelSwitchFailed
from app.iso.models import read_catalog
from _grants import CAPS

SLOT = "slot1"
SID = "s1"


class FakePool:
    def __init__(self, names=(SLOT,)):
        self.slots = {n: SimpleNamespace(name=n) for n in names}

    def get(self, name):
        return SimpleNamespace(name=name)


class FakeDriver:
    """Answers set_model with pi's Model object, or refuses a pair outside
    its available set."""

    def __init__(self, *, error=None, exited=False):
        self.error = error
        self.exited = exited
        self.run_active = False
        self.pending_dialogs: dict = {}
        self.calls: list[tuple[str, str]] = []

    async def set_model(self, provider, model_id):
        self.calls.append((provider, model_id))
        if self.error is not None:
            raise self.error
        return {
            "provider": provider, "id": model_id, "name": f"{provider} {model_id}",
            "contextWindow": 250000,
        }


# ---------------------------------------------------------------------- #
# fixture                                                                 #
# ---------------------------------------------------------------------- #


def _config_src(root, models, pin=("provA", "one")):
    src = root
    src.mkdir(parents=True, exist_ok=True)
    providers: dict = {}
    for provider, model_id in models:
        providers.setdefault(provider, {
            "baseUrl": "https://x.invalid/v1", "api": "openai-completions",
            "apiKey": "$OMNISSIAH_API_KEY", "models": []})
        providers[provider]["models"].append(
            {"id": model_id, "name": f"{provider} {model_id}",
             "input": ["text", "image"],
             "contextWindow": 250000, "maxTokens": 100000})
    (src / "models.json").write_text(json.dumps({"providers": providers}))
    (src / "settings.json").write_text(
        json.dumps({"defaultProvider": pin[0], "defaultModel": pin[1]}))
    return src


def _make(tmp_path, models=[("provA", "one"), ("provB", "two")], pin=("provA", "one")):
    """(client, lc, active_version); one config version by default —
    ``_stage2`` swaps in a second, newer active one."""
    reg = Registry(str(tmp_path / "registry.db"))
    # TestClient moves the loop to a portal thread, off this fixture's:
    # widen the connection so the loop-thread registry reads run at all.
    # The PRODUCTION shape (connection created on the loop thread, never
    # widened) is reproduced by test_catalog_route_under_production_threading.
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
    v1 = configswap.stage_and_swap(
        str(lc.cfg.state.config),
        str(_config_src(tmp_path / "src1", models, pin)))
    app_state = SimpleNamespace(
        registry=reg, lc=lc, state=state_paths(str(tmp_path / "state")),
        boot_report=[],
    )
    client = TestClient(build_app(
        app_state,
        SimpleNamespace(browser_origin=None, edge_key="", heartbeat_secs=15),
    ))
    return client, lc, v1


def _stage2(lc: Lifecycle, tmp_path, models) -> str:
    """A second, ACTIVE config version (the config swap a session predates)."""
    return configswap.stage_and_swap(
        str(lc.cfg.state.config), str(_config_src(tmp_path / "src2", models)))


def _row(lc, *, state=LIVE, session_file=f"/x/{SID}.jsonl", config_version=None):
    lc.cfg.registry.upsert_session(
        SID, slot=SLOT, state=state, config_version=config_version, capabilities=CAPS)
    if session_file:
        lc.cfg.registry.set_session_file(SID, session_file)


def _attach(lc: Lifecycle, driver=None, *, config_version="v1", model=None):
    sp = SessionMountPaths.for_session(SID, str(lc.cfg.state.scratch))
    lower = f"{lc.cfg.state.config}/{config_version}"
    live = Live(session_id=SID, sp=sp, driver=driver,
                config_version=config_version, config_lower=lower)
    live.model = model
    lc.live[SID] = live
    return live


# ---------------------------------------------------------------------- #
# the catalog routes                                                      #
# ---------------------------------------------------------------------- #


def test_active_catalog_route(tmp_path):
    client, lc, v1 = _make(tmp_path)
    r = client.get("/api/v1/models")
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == v1
    assert [m["id"] for m in body["models"]] == ["one", "two"]
    assert body["default"]["provider"] == "provA"
    etag = r.headers["etag"]
    assert client.get("/api/v1/models", headers={"if-none-match": etag}).status_code == 304


def test_session_catalog_is_its_own_version_not_active(tmp_path):
    """A session that predates the swap gets the catalog it can actually be
    switched to, and the swap does not move it."""
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, config_version=v1)
    v2 = _stage2(lc, tmp_path, [("provA", "one"), ("provA", "two"), ("provA", "three")])
    assert v2 != v1

    mine = client.get(f"/api/v1/sessions/{SID}/models").json()
    assert mine["version"] == v1
    assert [m["id"] for m in mine["models"]] == ["one", "two"]
    # and the fresh-session view moved on
    assert client.get("/api/v1/models").json()["version"] == v2

    # a model only the new version declares is refused client-side, before
    # the process is asked
    bad = client.post(f"/api/v1/sessions/{SID}/model",
                      json={"provider": "provA", "modelId": "three"})
    assert bad.status_code == 400
    assert "not in this session's catalog" in bad.json()["detail"]


def test_catalog_route_404s_unknown_and_released(tmp_path):
    client, lc, v1 = _make(tmp_path)
    assert client.get("/api/v1/sessions/nope/models").status_code == 404
    _row(lc, state="free")
    assert client.get(f"/api/v1/sessions/{SID}/models").status_code == 404


def test_active_catalog_route_503s_without_an_active_pointer(tmp_path):
    """A missing active pointer is a ConfigSwapError, not a CatalogError:
    the route must still map it to 503, never the untyped 500."""
    client, lc, v1 = _make(tmp_path)
    os.unlink(f"{lc.cfg.state.config}/active")
    r = client.get("/api/v1/models")
    assert r.status_code == 503


def test_catalog_route_under_production_threading(tmp_path):
    """The guest's 500: the registry connection is loop-thread-bound (the
    sqlite default — production creates it on the loop thread, and the app
    never widens it; the shared fixture does, only because TestClient moves
    the loop off this thread). The route resolves the lower on the loop
    thread and offloads just the file read to an executor worker; a
    registry read inside the offload is a ProgrammingError the route cannot
    map — the untyped 500. That threading is reproduced here: the registry
    is created on a real second thread, and its event loop drives the route's
    two phases in the route's order, via asyncio.to_thread as the route does."""
    state = state_paths(str(tmp_path / "state"))
    box: dict = {}

    def on_loop_thread() -> None:
        try:
            reg = Registry(str(tmp_path / "registry.db"))  # thread-bound
            lc = Lifecycle(
                LifecycleConfig(
                    state=state,
                    pool=FakePool(),
                    registry=reg,
                    pi=PiInstall(node_bin="/usr/bin/node",
                                 cli_js="/x/cli.js", ext_path=None),
                    api_key="k",
                ))
            v = configswap.stage_and_swap(
                str(state.config),
                str(_config_src(tmp_path / "src",
                                [("provA", "one"), ("provB", "two")])))
            lc.cfg.registry.upsert_session(
                SID, slot=SLOT, state=LIVE, config_version=v, capabilities=CAPS)

            async def drive() -> None:
                # the route's two phases, in the route's order
                lower = lc.catalog_lower(SID)  # loop thread
                box["catalog"] = await asyncio.to_thread(
                    read_catalog, lower, Path(lower).name)  # worker

            asyncio.run(drive())
            box["version"] = v
        except BaseException as e:  # the assert needs the real exception
            box["error"] = e

    t = threading.Thread(target=on_loop_thread)
    t.start()
    t.join()
    assert "error" not in box, \
        f"a registry read on the worker thread: {box['error']!r}"
    assert box["catalog"].version == box["version"]


# ---------------------------------------------------------------------- #
# the switch                                                              #
# ---------------------------------------------------------------------- #


def test_switch_on_a_live_process(tmp_path):
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, config_version=v1)
    driver = FakeDriver()
    live = _attach(lc, driver, config_version=v1,
                   model={"provider": "provA", "modelId": "one", "name": "provA one"})
    hub = lc.hub(SID)

    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provB", "modelId": "two"})
    assert r.status_code == 200
    assert r.json()["model"] == {
        "provider": "provB", "modelId": "two", "name": "provB two"}
    assert driver.calls == [("provB", "two")]
    # the live process's state is what the row reports next
    assert live.model == {"provider": "provB", "modelId": "two", "name": "provB two"}
    assert client.get(f"/api/v1/sessions/{SID}").json()["model"] == live.model

    # exactly one session event; the app-wide stream carries no model_changed
    kinds = [e.name for e in hub.events_after(0)]
    assert kinds == ["model_changed"]
    assert lc.global_hub.events_after(0) == []


def test_switch_refused_by_pi_is_502_with_the_reason(tmp_path):
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, config_version=v1)
    _attach(lc, FakeDriver(error=ModelSwitchFailed("provB/two", "No API key for provB")),
            config_version=v1)
    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provB", "modelId": "two"})
    assert r.status_code == 502
    assert "No API key" in r.json()["detail"]


def test_switch_is_409_with_no_transcript_and_no_process(tmp_path):
    """Nothing to append to and no process to ask: 409, not a server fault."""
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, session_file=None, config_version=v1)
    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provA", "modelId": "one"})
    assert r.status_code == 409
    assert "send a prompt first" in r.json()["detail"]


def test_switch_is_409_on_a_terminal_row(tmp_path):
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=DRAINING, config_version=v1)
    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provA", "modelId": "one"})
    # the terminal row is refused before any side effect; no spawn task
    # is left behind
    assert r.status_code == 409
    assert lc._spawn_tasks == {}


def test_switch_is_409_on_a_terminal_row_even_with_a_gone_catalog(tmp_path):
    """The terminal refusal precedes the catalog read: a pruned version
    (and a dangling active pointer) must not 503 what is a 409."""
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=DRAINING, config_version=v1)
    shutil.rmtree(f"{lc.cfg.state.config}/{v1}")
    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provA", "modelId": "one"})
    assert r.status_code == 409
    assert lc._spawn_tasks == {}


def test_switch_is_404_when_released_during_the_call(tmp_path):
    """A release landing after the route's catalog read is a typed 404,
    not the catch-all 500 a mid-call KeyError would be."""
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, config_version=v1)
    _attach(lc, FakeDriver(), config_version=v1)
    real = lc.set_model

    async def released_first(session_id, ref):
        # the release lands after the route's catalog read
        lc.cfg.registry.delete(session_id)
        return await real(session_id, ref)

    lc.set_model = released_first
    r = client.post(f"/api/v1/sessions/{SID}/model",
                    json={"provider": "provB", "modelId": "two"})
    assert r.status_code == 404
    assert "no such session" in r.json()["detail"]


# ---------------------------------------------------------------------- #
# where the model is reported                                             #
# ---------------------------------------------------------------------- #


def test_row_model_lives_only_while_the_process_lives(tmp_path):
    client, lc, v1 = _make(tmp_path)
    _row(lc, state=LIVE, config_version=v1)
    model = {"provider": "provB", "modelId": "two", "name": "provB two"}
    live = _attach(lc, FakeDriver(), config_version=v1, model=model)
    assert client.get(f"/api/v1/sessions/{SID}").json()["model"] == model
    assert client.get("/api/v1/sessions").json()["sessions"][0]["model"] == model

    # idle-killed: no process, so no read to name the model (that would be
    # a spawn or file read per row)
    live.driver = None
    offline = client.get(f"/api/v1/sessions/{SID}").json()
    assert offline["model"] is None and offline["live_process"] is False


def test_messages_carry_the_model_of_the_branch(tmp_path):
    """Dead process: the transcript is the source, and the LAST switch on the
    branch is the one in effect."""
    client, lc, v1 = _make(tmp_path)
    session_file = tmp_path / "state" / "sessions" / SID / f"{SID}.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("".join(json.dumps(e) + "\n" for e in [
        {"id": "1", "parentId": None, "type": "message",
         "message": {"role": "user", "content": "hi"}},
        {"id": "2", "parentId": "1", "type": "model_change",
         "provider": "provA", "modelId": "one"},
        {"id": "3", "parentId": "2", "type": "model_change",
         "provider": "provB", "modelId": "two"},
    ]))
    _row(lc, state=LIVE, session_file=str(session_file), config_version=v1)
    out = client.get(f"/api/v1/sessions/{SID}/messages").json()
    assert out["model"] == {"provider": "provB", "modelId": "two", "name": None}
    assert out["messages"], "the branch still renders"


def test_the_live_process_answers_for_its_own_model(tmp_path):
    """The live process is the transcript's authority: its get_state wins
    over the branch's last model_change (a resume pi could not honor fell
    back, so the file may name a model that does not run)."""
    lc = _make(tmp_path)[1]
    _row(lc, state=LIVE, config_version="v1")
    state_calls = []

    class Driver:
        exited = False
        run_active = False
        pending_dialogs: dict = {}

        async def get_entries(self, since=None):
            return {"leafId": "2", "entries": [
                {"id": "1", "parentId": None, "type": "message",
                 "message": {"role": "user", "content": "hi"}},
                {"id": "2", "parentId": "1", "type": "model_change",
                 "provider": "provZ", "modelId": "nine"},
            ]}

        async def get_state(self):
            state_calls.append(1)
            return {"sessionId": SID, "model": {
                "provider": "provA", "id": "one", "name": "One"}}

    live = _attach(lc, Driver(), config_version="v1", model=None)
    lc._live_sync_file = lambda sid, driver, state=None: asyncio.sleep(0)
    out = asyncio.new_event_loop().run_until_complete(lc.fetch_messages(SID))
    assert out["model"] == {"provider": "provA", "modelId": "one", "name": "One"}
    # the row will report it without another read
    assert live.model == out["model"]
    # the snapshot reads the process's state ONCE: the fork's file sync
    # and the model ride the same get_state
    assert len(state_calls) == 1


def test_a_dead_process_reports_the_transcripts_switch(tmp_path):
    lc = _make(tmp_path)[1]
    session_file = tmp_path / "state" / "sessions" / SID / f"{SID}.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(
        json.dumps({"id": "1", "parentId": None, "type": "model_change",
                    "provider": "provB", "modelId": "two"}) + "\n"
    )
    _row(lc, state=LIVE, session_file=str(session_file), config_version="v1")
    out = asyncio.new_event_loop().run_until_complete(lc.fetch_messages(SID))
    assert out["model"] == {"provider": "provB", "modelId": "two", "name": None}


def test_a_modelless_snapshot_keeps_the_rows_model(tmp_path):
    """A degenerate read (no model in get_state, none on the branch)
    answers null in the snapshot but must not clobber the row's known
    model."""
    lc = _make(tmp_path)[1]
    _row(lc, state=LIVE, config_version="v1")

    class Driver:
        exited = False
        run_active = False
        pending_dialogs: dict = {}

        async def get_entries(self, since=None):
            return {"leafId": "1", "entries": [
                {"id": "1", "parentId": None, "type": "message",
                 "message": {"role": "user", "content": "hi"}},
            ]}

        async def get_state(self):
            return {"sessionId": SID}  # no model key

    known = {"provider": "provA", "modelId": "one", "name": "One"}
    live = _attach(lc, Driver(), config_version="v1", model=known)
    lc._live_sync_file = lambda sid, driver, state=None: asyncio.sleep(0)
    out = asyncio.new_event_loop().run_until_complete(lc.fetch_messages(SID))
    assert out["model"] is None
    assert live.model == known
