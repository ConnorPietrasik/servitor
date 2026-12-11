"""The capability library's HTTP door (root-free).

The picker's body, the save/delete judgement, and what a create request
carries through to the resolution. Real registry and config tree; the
lifecycle is a stub, with the shipped resolve/report methods bound to it.
A refused set is a 400; a shipped id is the config's to own.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import caps
from app.api.app import EDGE_KEY_HEADER, build_app
from app.api.sse import SseHub
from app.iso import configswap
from app.iso.layout import state_paths
from app.lifecycle import EventFeed, Lifecycle
from app.registry import Registry
from _grants import CAPS, stage_config

SID = "cap-sess-1"
KEY = "k"

#: a hand-made set: reach + the web + the library, but no edit/write
HAND = {
    "id": "research",
    "title": "Research",
    "doc": "read the web and the library, write nothing",
    "capabilities": ["read", "grep", "find", "ls", "bash", "web", "search", "lib"],
    "tools": None,
    "prompt": None,
}


def make_app(tmp_path):
    """(client, app_state, layout) over a real registry and a real active config."""
    root = Path(tmp_path) / "state"
    state = state_paths(str(root))
    reg = Registry(root / "registry.db")
    # TestClient answers on its own thread; widen the connection (the shipped
    # app keeps it loop-thread-only — see test_learn_api for the same shape)
    reg.db.close()
    reg.db = sqlite3.connect(reg.path, check_same_thread=False)
    reg.db.row_factory = sqlite3.Row
    version = stage_config(state)
    # what boot_reconcile does: the shipped sets become rows
    reg.seed_presets(caps.shipped_presets(
        configswap.active_dir(str(state.config))))
    reg.upsert_session(SID, slot="slot1", state="live", capabilities=CAPS,
                       config_version=version)

    hubs: dict[str, SseHub] = {}
    hub = lambda s: hubs.setdefault(s, SseHub(s))  # noqa: E731
    lc = SimpleNamespace(
        live={},
        # this host has no extension installs
        cfg=SimpleNamespace(registry=reg, state=state,
                            pi=SimpleNamespace(ext_path=str(root / "ext/absent"),
                                               write_prose_path=str(root / "ext/absent2"))),
        events=EventFeed(hub_getter=hub, global_hub=hub("*")),
        starts=[],
        shutting_down=False,
    )
    # the door's own judgement is the shipped code, bound to this stub
    lc.resolve_grant = MethodType(Lifecycle.resolve_grant, lc)
    lc._vocabulary = MethodType(Lifecycle._vocabulary, lc)
    lc.capabilities_of = MethodType(Lifecycle.capabilities_of, lc)
    lc.read_only_grant = MethodType(Lifecycle.read_only_grant, lc)
    lc._config_lower = MethodType(Lifecycle._config_lower, lc)
    lc._extension_paths = MethodType(Lifecycle._extension_paths, lc)

    async def start_session(display_name=None, *, preset=None, capabilities=None,
                            prompt=None):
        # resolve FIRST, as the shipped order does
        grant = await lc.resolve_grant(preset=preset, capabilities=capabilities,
                                       prompt=prompt)
        lc.starts.append({"preset": preset, "capabilities": capabilities,
                          "prompt": prompt, "grant": grant})
        # the whole create payload the shipped start_session answers, so the
        # route's response contract is exercised here too
        return {"session_id": "new-1", "slot": "slot2", "session_file": None,
                "config_version": version, "capabilities": grant.to_json(),
                "browser": grant.browser}

    lc.start_session = start_session
    app_state = SimpleNamespace(
        registry=reg, lc=lc, delivery=SimpleNamespace(), state=state, boot_report=[]
    )
    client = TestClient(
        build_app(app_state, SimpleNamespace(browser_origin=None, edge_key=KEY,
                                             heartbeat_secs=15)),
        headers={EDGE_KEY_HEADER: KEY},
    )
    return client, app_state, state


def test_the_picker_offers_only_what_the_active_version_ships(tmp_path):
    client, _state, _layout = make_app(tmp_path)
    r = client.get("/api/v1/capabilities")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["config_version"] and body["catalogue_sha"]
    # the atoms, grouped
    atoms = {a["id"]: a for g in body["groups"] for a in g["capabilities"]}
    assert {"bash", "browser", "lib", "web"} <= set(atoms)
    assert atoms["browser"]["requires"] == ["bash"]
    # the prompts a saved set may name, and the read-only test the server uses
    assert "STRICT_SYSTEM.md" in body["prompts"]
    assert body["read_only_tools"] == ["find", "grep", "ls", "read"]
    # which set the no-choice path takes, so the sheet can mark it "default"
    assert body["default_preset"] == "strict"
    assert [p["id"] for p in body["presets"]] == ["normal", "browser", "strict"]
    assert {p["origin"] for p in body["presets"]} == {"repo"}


def test_the_save_door_runs_the_shipped_field_rules(tmp_path):
    """The same field rules a shipped preset passes at catalogue load: an id,
    a tools value, a prompt name, or a title outside the vocabulary is a 400,
    never a stored row."""
    client, _app_state, _layout = make_app(tmp_path)
    for bad in (
        {**HAND, "id": "Bad Id"},              # not a preset id
        {**HAND, "tools": "whatever"},         # null or "*" only
        {**HAND, "tools": "*"},                # a saved set derives its allowlist
        {**HAND, "prompt": "../../SYSTEM.md"},  # not a prompt name
        {**HAND, "prompt": "NOPE.md"},         # not a prompt the version carries
        {**HAND, "prompt": "SYSTEM.md"},       # the base prompt is not a choice
        {**HAND, "title": ""},                 # a title is required
    ):
        r = client.post("/api/v1/presets", json=bad)
        assert r.status_code == 400, (bad, r.text)


def test_a_hand_made_set_is_kept_and_a_shipped_one_is_the_configs(tmp_path):
    client, app_state, _layout = make_app(tmp_path)
    r = client.post("/api/v1/presets", json=HAND)
    assert r.status_code == 200, r.text
    assert r.json()["origin"] == "human"
    listed = {p["id"]: p for p in client.get("/api/v1/capabilities").json()["presets"]}
    assert listed["research"]["capabilities"] == HAND["capabilities"]

    # a shipped id is the config's: a sync would take it back
    over = client.post("/api/v1/presets", json={**HAND, "id": "strict"})
    assert over.status_code == 409 and "ships with the config" in over.json()["detail"]
    assert client.delete("/api/v1/presets/strict").status_code == 409
    assert client.delete("/api/v1/presets/nope").status_code == 404

    # the shipped rules, at the door: a read-only set carries its own prompt
    bad = dict(HAND, id="eyes-only", capabilities=["read", "grep", "find", "ls"])
    assert client.post("/api/v1/presets", json=bad).status_code == 400
    assert client.post("/api/v1/presets",
                       json={**bad, "prompt": "STRICT_SYSTEM.md"}).status_code == 200
    # and an atom the vocabulary does not hold is refused
    assert client.post("/api/v1/presets",
                       json={**HAND, "capabilities": ["read", "teleport"]}).status_code == 400

    assert client.delete("/api/v1/presets/research").status_code == 200
    assert "research" not in {p["id"] for p in
                              client.get("/api/v1/capabilities").json()["presets"]}
    # the row the session carries was never touched by any of this
    assert app_state.registry.get(SID).capabilities == CAPS


@pytest.mark.parametrize(
    "body,expected",
    [
        ({"preset": "strict"}, {"preset": "strict", "capabilities": None,
                                "prompt": None, "preset_of": "strict"}),
        ({"capabilities": ["read", "bash"]},
         {"preset": None, "capabilities": ["read", "bash"], "prompt": None,
          "preset_of": None}),
        ({"capabilities": ["read", "grep", "find", "ls"], "prompt": "STRICT_SYSTEM.md"},
         {"preset": None, "capabilities": ["read", "grep", "find", "ls"],
          "prompt": "STRICT_SYSTEM.md", "preset_of": None}),
    ],
)
def test_create_passes_the_choice_through(tmp_path, body, expected):
    client, app_state, _layout = make_app(tmp_path)
    r = client.post("/api/v1/sessions", json=body)
    assert r.status_code == 200, r.text
    got = app_state.lc.starts[0]
    assert {k: got[k] for k in ("preset", "capabilities", "prompt")} == {
        k: expected[k] for k in ("preset", "capabilities", "prompt")}
    # the row carries the resolution
    assert got["grant"].preset == expected["preset_of"]
    assert app_state.lc.starts == [got]


def test_a_refused_set_is_a_400_and_no_session_is_started(tmp_path):
    client, app_state, _layout = make_app(tmp_path)
    # a dependency nobody granted
    r = client.post("/api/v1/sessions", json={"capabilities": ["browser"]})
    assert r.status_code == 400 and "requires" in r.json()["detail"]
    # read-only tools under the config's own prompt: refused at the door
    r = client.post("/api/v1/sessions", json={"capabilities": ["read", "ls"]})
    assert r.status_code == 400 and "prompt" in r.json()["detail"]
    # a name the vocabulary does not hold
    assert client.post("/api/v1/sessions", json={"preset": "yesterday"}).status_code == 400
    # a prompt shape the vocabulary does not hold, at any choice
    r = client.post("/api/v1/sessions",
                    json={"preset": "strict", "prompt": "../../etc/passwd"})
    assert r.status_code == 400 and "prompt" in r.json()["detail"]
    assert app_state.lc.starts == []


def test_an_explicit_prompt_overrides_a_preset_own(tmp_path):
    """preset + prompt is the human's choice too: the named prompt rides
    over the preset's own — applied, not refused."""
    client, app_state, state = make_app(tmp_path)
    lower = configswap.active_dir(str(state.config))
    Path(lower, "CALM.md").write_text("# calm\n")
    r = client.post("/api/v1/sessions",
                    json={"preset": "strict", "prompt": "CALM.md"})
    assert r.status_code == 200, r.text
    got = app_state.lc.starts[0]
    assert got["preset"] == "strict"
    assert got["grant"].preset == "strict" and got["grant"].prompt == "CALM.md"


def test_a_session_reports_the_surface_it_boots(tmp_path):
    client, app_state, _layout = make_app(tmp_path)
    r = client.get(f"/api/v1/sessions/{SID}/capabilities")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["preset"] == "normal" and body["capabilities"]
    # full reach inherits the config's default set
    assert body["tools"]["mode"] == "inherit" and "bash" in body["tools"]["declared"]
    assert body["argv"] is None  # no live process: no argv to report
    assert body["lib"] is True and body["browser"] is False
    # an unknown session is a 404, not an empty report
    assert client.get("/api/v1/sessions/nope/capabilities").status_code == 404
    assert app_state.registry.get(SID).capabilities == CAPS


def test_the_row_carries_the_read_only_verdict(tmp_path):
    """The chip's glyph is the server's verdict, not the prompt's presence:
    a derived read-only surface is read-only; an inherit grant never is."""
    client, app_state, state = make_app(tmp_path)
    cat = caps.load(configswap.active_dir(str(state.config)))
    strict = caps.Grant.of(cat, preset=cat.presets["strict"])
    version = stage_config(state)
    app_state.registry.upsert_session("strict-1", slot="slot2", state="live",
                                      capabilities=strict, config_version=version)
    r = client.get(f"/api/v1/sessions/{SID}")
    assert r.status_code == 200 and r.json()["read_only"] is False
    r = client.get("/api/v1/sessions/strict-1")
    assert r.status_code == 200 and r.json()["read_only"] is True


def test_the_read_only_verdict_resolves_the_rows_own_version(tmp_path):
    """The verdict follows the version the session RUNS, not the active
    pointer: after a config swap moves the catalogue, an old row's glyph is
    still computed from its own version's bytes."""
    client, app_state, state = make_app(tmp_path)
    cat = caps.load(configswap.active_dir(str(state.config)))
    strict = caps.Grant.of(cat, preset=cat.presets["strict"])
    v1 = configswap.active_version(str(state.config))
    app_state.registry.upsert_session("strict-1", slot="slot2", state="live",
                                      capabilities=strict, config_version=v1)
    assert client.get("/api/v1/sessions/strict-1").json()["read_only"] is True
    # a newer active version, and v1's own catalogue rewritten so the same
    # grant is no longer read-only there
    stage_config(state)
    v1_dir = Path(state.config) / v1
    body = json.loads((v1_dir / "capabilities.json").read_text())
    for atom in body["capabilities"]:
        if atom["id"] == "read":
            atom["tools"].append("bash")
    (v1_dir / "capabilities.json").write_text(json.dumps(body))
    assert client.get("/api/v1/sessions/strict-1").json()["read_only"] is False
    # a fresh row on the NEW active version still reads read-only
    v2 = configswap.active_version(str(state.config))
    app_state.registry.upsert_session("strict-2", slot="slot3", state="live",
                                      capabilities=strict, config_version=v2)
    assert client.get("/api/v1/sessions/strict-2").json()["read_only"] is True


def test_a_broken_catalogue_is_503_not_400(tmp_path):
    """A config version that cannot carry a catalogue is the server's gap —
    never the client's 400, at any door."""
    client, _app_state, state = make_app(tmp_path)
    active = configswap.active_dir(str(state.config))
    # a truncated catalogue: the stat key moves, so the cache cannot serve
    # the old bytes' catalogue for it
    Path(active, "capabilities.json").write_text("{")
    assert client.get("/api/v1/capabilities").status_code == 503
    r = client.post("/api/v1/sessions", json={"preset": "strict"})
    assert r.status_code == 503, r.text
    r = client.post("/api/v1/presets", json=HAND)
    assert r.status_code == 503, r.text
    r = client.get(f"/api/v1/sessions/{SID}/capabilities")
    assert r.status_code == 503, r.text
