"""The model catalog: reading a version, and which version a session reads.
The invariant is the resolution: a session's catalog is the version it runs
(config reaches a session only at spawn), never ``active``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.iso import configswap
from app.iso import slots as slotsmod
from app.iso.layout import SessionMountPaths, state_paths
from app.iso.models import CatalogError, PINNED_DEFAULT, read_catalog
from app.iso.slots import Slot, SlotPool
from app.lifecycle import Lifecycle, LifecycleConfig, Live, PiInstall
from app.registry import Registry
from _grants import CAPS


def _config_src(tmp_path, models: list[tuple[str, str]], pin=("provA", "one")) -> Path:
    """A config source dir: models.json with the given (provider, id) models
    plus a settings.json pinning ``pin`` as the default."""
    src = tmp_path / f"src-{len(list(tmp_path.glob('src-*')))}"
    src.mkdir()
    providers: dict = {}
    for provider, model_id in models:
        providers.setdefault(provider, {"baseUrl": "https://x.invalid/v1",
                                       "api": "openai-completions",
                                       "apiKey": "$OMNISSIAH_API_KEY",
                                       "models": []})
        providers[provider]["models"].append(
            {"id": model_id, "name": f"{provider} {model_id}",
             "input": ["text", "image"], "contextWindow": 250000, "maxTokens": 100000}
        )
    (src / "models.json").write_text(json.dumps({"providers": providers}))
    (src / "settings.json").write_text(
        json.dumps({"defaultProvider": pin[0], "defaultModel": pin[1]})
    )
    return src


# --------------------------------------------------------------------- #
# the reader (pure: a config version in, a catalog out)                 #
# --------------------------------------------------------------------- #


def test_read_catalog_names_every_model(tmp_path):
    lower = _config_src(tmp_path, [("provA", "one"), ("provB", "two"), ("provB", "three")])
    cat = read_catalog(str(lower), "v1")
    assert cat.version == "v1"
    assert [m.key for m in cat.models] == ["provA/one", "provB/two", "provB/three"]
    assert cat.default is not None and cat.default.key == "provA/one"
    # entries mirror models.json (id, not modelId) — the shape the UI reads
    entry = cat.as_dict()["models"][0]
    assert entry["id"] == "one" and entry["provider"] == "provA"
    assert entry["contextWindow"] == 250000
    assert cat.find("provB", "three") is not None
    assert cat.find("provA", "three") is None  # the id alone never names a model


def test_read_catalog_needs_both_pin_keys(tmp_path):
    lower = _config_src(tmp_path, [("provA", "one")])
    (lower / "settings.json").write_text(json.dumps({"defaultModel": "one"}))
    with pytest.raises(CatalogError, match="pi needs both or neither"):
        read_catalog(str(lower), "v1")


def test_read_catalog_default_must_be_declared(tmp_path):
    # a pin naming nothing is a CatalogError, not a warning: pi would
    # silently fall back to another model
    lower = _config_src(tmp_path, [("provA", "one")], pin=("provA", "ghost"))
    with pytest.raises(CatalogError, match="does not declare it"):
        read_catalog(str(lower), "v1")


def test_read_catalog_broken_version_is_loud(tmp_path):
    missing = tmp_path / "empty"
    missing.mkdir()
    with pytest.raises(CatalogError):
        read_catalog(str(missing), "v0")
    bad = _config_src(tmp_path, [("provA", "one")])
    (bad / "models.json").write_text('{"providers": ')  # truncated artifact
    with pytest.raises(CatalogError, match="not valid JSON"):
        read_catalog(str(bad), "v1")


def test_pinned_default_is_what_the_repo_declares():
    # the constant the doctor certifies against, checked on the repo's own
    # config: a rename would split the two gates
    repo = Path(__file__).resolve().parents[2] / "agent-config"
    cat = read_catalog(str(repo), "repo")
    assert cat.default is not None
    assert (cat.default.provider, cat.default.id) == PINNED_DEFAULT
    # the writer provider, and the replica rows — one per host
    keys = [m.key for m in cat.models]
    assert "omnissiah-writer/Writer" in keys
    assert len([k for k in keys if k.endswith("/Qwen3.8-27B")]) == 3


# --------------------------------------------------------------------- #
# which version a session reads (the invariant)                         #
# --------------------------------------------------------------------- #


def _lc(tmp_path, monkeypatch) -> Lifecycle:
    monkeypatch.setattr(
        slotsmod, "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    reg = Registry(str(tmp_path / "registry.db"))
    cfg = LifecycleConfig(
        state=state_paths(str(tmp_path / "state")),
        pool=SlotPool(("slot1",)),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    )
    return Lifecycle(cfg)


def _stage(lc: Lifecycle, src: Path) -> str:
    return configswap.stage_and_swap(str(lc.cfg.state.config), str(src))


def test_catalog_for_is_the_rows_version_never_active(tmp_path, monkeypatch):
    lc = _lc(tmp_path, monkeypatch)
    old = _stage(lc, _config_src(tmp_path, [("provA", "one")]))
    new = _stage(lc, _config_src(tmp_path, [("provA", "one"), ("provA", "two")]))
    assert new != old  # a real swap: active moved
    sid = "s" * 32
    # a session that booted the OLD version: "two" does not exist for its
    # process
    lc.cfg.registry.upsert_session(sid, slot="slot1", config_version=old, capabilities=CAPS)
    lc.cfg.registry.set_session_file(sid, f"/x/{sid}.jsonl")
    lower = lc.catalog_lower(sid)
    cat = read_catalog(lower, Path(lower).name)
    assert cat.version == old
    assert [m.id for m in cat.models] == ["one"]
    assert lc.active_catalog().version == new
    assert [m.id for m in lc.active_catalog().models] == ["one", "two"]


def test_catalog_follows_the_live_process(tmp_path, monkeypatch):
    # the live lower wins over the row: the process is what has to be able
    # to make the switch
    lc = _lc(tmp_path, monkeypatch)
    old = _stage(lc, _config_src(tmp_path, [("provA", "one")]))
    _stage(lc, _config_src(tmp_path, [("provA", "one"), ("provA", "two")]))
    sid = "t" * 32
    lc.cfg.registry.upsert_session(sid, slot="slot1", config_version=old, capabilities=CAPS)
    sp = SessionMountPaths.for_session(sid, str(lc.cfg.state.scratch))
    lc.live[sid] = Live(
        session_id=sid, sp=sp, driver=None,
        config_version="v9", config_lower=f"{lc.cfg.state.config}/{old}",
    )
    lower = lc.catalog_lower(sid)
    assert [m.id for m in read_catalog(lower, Path(lower).name).models] == ["one"]


# --------------------------------------------------------------------- #
# the model in effect: one shape, two sources                           #
# --------------------------------------------------------------------- #


def test_model_ref_normalizes_both_sources():
    # the two sources: get_state's Model object, a transcript model_change
    # entry; the UI sees one shape
    from_process = {"provider": "p", "id": "m", "name": "M", "contextWindow": 1}
    from_file = {"type": "model_change", "provider": "p", "modelId": "m"}
    a = Lifecycle._model_ref(from_process)
    b = Lifecycle._model_ref(from_file)
    assert a == {"provider": "p", "modelId": "m", "name": "M"}
    assert b == {"provider": "p", "modelId": "m", "name": None}
    assert Lifecycle._model_ref(None) is None
    assert Lifecycle._model_ref({"provider": "p"}) is None  # half an answer


def test_branch_model_is_the_last_switch_on_the_branch():
    branch = [
        {"type": "message"},
        {"type": "model_change", "provider": "a", "modelId": "one"},
        {"type": "message"},
        {"type": "model_change", "provider": "b", "modelId": "two"},
    ]
    assert Lifecycle._branch_model(branch) == {
        "provider": "b", "modelId": "two", "name": None
    }
    assert Lifecycle._branch_model([{"type": "message"}]) is None
    back = branch[:2] + [{"type": "model_change", "provider": "a", "modelId": "one"}]
    assert Lifecycle._branch_model(back)["provider"] == "a"
