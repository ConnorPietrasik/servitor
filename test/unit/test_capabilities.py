"""Unit: the capability library — catalogue, presets, the recorded grant, and
the launch line they become (root-free).

Real registry, a real config swap over the repo's ``agent-config``, and the
real ``build_launch``. Live behavior (the tools on the wire, the executed
argv, the child env) is the conformance suite's job — it needs root and a
real pi.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app import caps
from app.caps import TOOL_INHERIT, Grant, Preset
from app.iso import configswap
from app.iso import mounts as M
from app.iso.browser import BrowserPorts
from app.iso.configswap import ConfigSwapError
from app.iso.layout import SessionMountPaths, state_paths
from app.iso.slots import Slot, SlotPool
from app.lifecycle import Lifecycle, LifecycleConfig, PiInstall
from app.registry import ALLOCATED, LIVE, Registry, RegistryError

import app.iso.slots as slotsmod

REPO_CONFIG = Path(__file__).resolve().parents[2] / "agent-config"
SID = "s1"


def _pool(monkeypatch) -> SlotPool:
    # the unit world has no slot users; the pool is real, the identity is faked
    monkeypatch.setattr(
        slotsmod, "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    return SlotPool(("slot1",))


def _make_lc(tmp_path, monkeypatch, *, browser_pool: bool = False) -> Lifecycle:
    ext = tmp_path / "ext" / "pi-web-access"
    wp = tmp_path / "ext" / "pi-write-prose"
    for d in (ext, wp):
        d.mkdir(parents=True, exist_ok=True)
    return Lifecycle(
        LifecycleConfig(
            state=state_paths(str(tmp_path / "state")),
            pool=_pool(monkeypatch),
            registry=Registry(str(tmp_path / "registry.db")),
            pi=PiInstall(
                node_bin="/usr/bin/node",
                cli_js="/x/cli.js",
                ext_path=str(ext),
                write_prose_path=str(wp),
            ),
            api_key="k",
            exa_key="exa-k",
            # the image's own two extensions: main.py derives this from the env
            # paths, a unit LifecycleConfig has to name them
            baseline_extensions=("pi-web-access", "pi-write-prose"),
            browser_ports=(
                BrowserPorts(cdp_base=9300, vnc_base=5900) if browser_pool else None
            ),
        )
    )


def _stage_config(lc: Lifecycle, *, without: tuple[str, ...] = ()) -> str:
    """A config version from the repo's agent-config (the real catalogue,
    prompts and skills), minus any named file."""
    src = Path(lc.cfg.state.root) / "cfgsrc"
    if src.exists():
        shutil.rmtree(src)
    shutil.copytree(REPO_CONFIG, src)
    for name in without:
        target = src / name
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
    return configswap.stage_and_swap(lc.cfg.state.config, str(src))


def _sp(lc: Lifecycle, sid: str = SID) -> SessionMountPaths:
    return SessionMountPaths.for_session(sid, lc.cfg.state.scratch)


def _row_with(lc: Lifecycle, grant: Grant, sid: str = SID) -> str:
    """A row plus the config version it booted: what a session looks like
    after its first spawn, without spawning anything."""
    version = _stage_config(lc)
    lc.cfg.registry.upsert_session(sid, slot="slot1", state=ALLOCATED,
                                   capabilities=grant)
    lc.cfg.registry.set_config_version(sid, version)
    return version


# --------------------------------------------------------------------------- #
# the shipped catalogue                                                       #
# --------------------------------------------------------------------------- #


def test_shipped_catalogue_reads():
    cat = caps.load(str(REPO_CONFIG))
    assert set(cat.presets) >= {"normal", "browser", "strict"}
    strict = caps.Grant.of(cat, preset=cat.presets["strict"])
    # read-only allowlist with its own prompt, no browser, and the library
    assert strict.tools is None and strict.prompt == "STRICT_SYSTEM.md"
    assert strict.browser is False and strict.lib is True
    assert caps.Grant.of(cat, preset=cat.presets["browser"]).browser is True
    assert caps.Grant.of(cat, preset=cat.presets["normal"]).browser is False


def test_every_shipped_skill_and_prompt_exists():
    """A preset or atom naming a file the config does not ship fails the
    first session started from it."""
    cat = caps.load(str(REPO_CONFIG))
    for atom in cat.capabilities.values():
        for skill in atom.skills:
            assert (REPO_CONFIG / caps.SKILLS_DIR / skill).is_dir(), skill
    for preset in cat.presets.values():
        if preset.prompt:
            assert (REPO_CONFIG / preset.prompt).is_file(), preset.prompt


def test_widest_preset_is_the_probe_line():
    """The doctor's probe runs the widest browserless set."""
    cat = caps.load(str(REPO_CONFIG))
    got = caps.widest_preset(cat)
    assert got is not None
    atoms = cat.closure(got.capabilities)
    assert not any(a.browser for a in atoms)
    assert caps.widest_preset(cat, allow_browser=True) is not None


def test_the_mcp_atom_wires_the_builtin():
    """An atom whose meaning is code must turn the code on: granting mcp
    drops --no-mcp and the mcp__* exclusion from the line, and the built-in
    rides the -e set explicitly."""
    cat = caps.load(str(REPO_CONFIG))
    grant = caps.Grant.of(cat, capabilities=["bash", "mcp"])
    plan = caps.materialize(grant, lower=str(REPO_CONFIG))
    assert plan.no_mcp is False
    assert plan.exclude_tools == ()
    assert "builtin:mcp" in plan.builtins


# --------------------------------------------------------------------------- #
# the validation rules                                                        #
# --------------------------------------------------------------------------- #


def _write_catalogue(lower: Path, body: dict) -> None:
    lower.mkdir(parents=True, exist_ok=True)
    (lower / caps.CATALOGUE_NAME).write_text(json.dumps(body))


def _refuses(body: dict, needle: str) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        lower = Path(td) / "v1"
        _write_catalogue(lower, body)
        with pytest.raises(caps.CapabilityError) as e:
            caps.load(str(lower))
        assert needle in str(e.value), str(e.value)


BASE_ATOM = {
    "id": "bash", "title": "Shell", "group": "reach", "doc": "the shell",
    "tools": ["bash"],
}


def _body(**over):
    body = {"capabilities": [dict(BASE_ATOM)], "presets": []}
    body.update(over)
    return body


def test_unknown_field_is_refused():
    """A field the interpreter does not implement would silently drop a gate."""
    atom = dict(BASE_ATOM, toold=["bash"])
    _refuses(_body(capabilities=[atom]), "unknown field")


def test_unknown_extension_or_builtin_is_refused():
    _refuses(_body(capabilities=[dict(BASE_ATOM, extensions=["nope"])]),
             "web-access")
    _refuses(_body(capabilities=[dict(BASE_ATOM, builtins=["builtin:whatever"])]),
             "builtin:mcp")


def test_env_key_outside_the_allowlist_is_refused():
    _refuses(_body(capabilities=[dict(BASE_ATOM, env=["SUDO_ASKPASS"])]),
             "closed allowlist")


def test_a_string_where_a_list_belongs_is_refused():
    """A bare string would read as a selection of single characters."""
    _refuses(_body(capabilities=[dict(BASE_ATOM, tools="bash")]),
             "must be a list of strings")


def test_duplicate_ids_are_refused():
    _refuses(_body(capabilities=[dict(BASE_ATOM), dict(BASE_ATOM)]), "twice")


def test_unmet_requirement_is_a_refusal_not_an_auto_grant():
    lower = REPO_CONFIG
    cat = caps.load(str(lower))
    with pytest.raises(caps.CapabilityError, match="requires"):
        cat.closure(["browser"])


def test_read_only_preset_must_carry_a_prompt():
    """The config's SYSTEM.md promises editing, writing and the web."""
    cat = caps.load(str(REPO_CONFIG))
    strict = cat.presets["strict"]
    naked = caps.Preset(id="naked", title="N", doc="d",
                        capabilities=("read", "grep", "find", "ls"))
    with pytest.raises(caps.CapabilityError, match="prompt"):
        cat.validate_preset(naked)
    cat.validate_preset(strict)  # the shipped one passes the same rule


def test_preset_tools_must_be_null_or_star():
    with pytest.raises(caps.CapabilityError, match="tools"):
        caps.Preset.from_json({
            "id": "x", "title": "X", "doc": "d", "tools": ["read"],
            "capabilities": ["read"],
        })
    assert caps.Preset.from_json({
        "id": "x", "title": "X", "doc": "d", "tools": TOOL_INHERIT,
        "capabilities": ["read"],
    }).tools == TOOL_INHERIT


def test_a_prompt_name_is_never_a_path():
    with pytest.raises(caps.CapabilityError, match="prompt"):
        caps.Preset.from_json({
            "id": "x", "title": "X", "doc": "d", "tools": None,
            "capabilities": ["read"], "prompt": "../../etc/passwd",
        })


# --------------------------------------------------------------------------- #
# the recorded grant: the registry's fact                                     #
# --------------------------------------------------------------------------- #


def test_grant_roundtrip_and_create_time_immutability(tmp_path):
    reg = Registry(str(tmp_path / "registry.db"))
    cat = caps.load(str(REPO_CONFIG))
    grant = caps.Grant.of(cat, preset=cat.presets["strict"])
    reg.upsert_session("a", slot="slot1", state=ALLOCATED, capabilities=grant)
    plain = caps.Grant.of(cat, preset=cat.presets["normal"])
    # a respawn is the update branch: it never touches the grant
    reg.upsert_session("a", slot="slot1", state=LIVE, capabilities=plain)
    assert reg.get("a").capabilities == grant
    # and a session's browser is the grant's, derived
    assert reg.get("a").browser is False
    reg.upsert_session("b", slot="slot1", state=ALLOCATED,
                       capabilities=caps.Grant.of(cat, preset=cat.presets["browser"]))
    assert reg.get("b").browser is True
    reg.close()


# --------------------------------------------------------------------------- #
# the presets table: seeded from the config, edited by a human                #
# --------------------------------------------------------------------------- #


def test_presets_seed_keeps_human_sets_and_takes_back_stale_repo_ids(tmp_path):
    reg = Registry(str(tmp_path / "registry.db"))
    shipped = caps.shipped_presets(str(REPO_CONFIG))
    assert reg.seed_presets(shipped)["seeded"] == [p.id for p in shipped]
    human = caps.Preset(id="mine", title="Mine", doc="d",
                        capabilities=("read", "bash"), tools=None, origin="human")
    reg.upsert_preset(human)
    # a deploy that ships two fewer presets: the repo ones go, the human's stay
    reg.seed_presets([p for p in shipped if p.id in ("normal", "strict")])
    got = {p.id: p for p in reg.list_presets()}
    assert set(got) == {"normal", "strict", "mine"}
    assert got["mine"].origin == "human"
    assert got["normal"].origin == "repo"
    # a session row holds its own resolution, so deleting a preset changes
    # nothing already launched
    assert reg.delete_preset("mine") is True and reg.get_preset("mine") is None
    # an empty shipped list retires EVERY repo row — a NOT IN () clause is a
    # syntax error and NOT IN (NULL) matches nothing, so the empty case is
    # its own plain delete
    out = reg.seed_presets([])
    assert out["seeded"] == [] and set(out["removed"]) == {"normal", "strict"}
    assert reg.list_presets() == []
    reg.close()


def test_saved_preset_passes_the_shipped_rules():
    """The save route runs the same validator the shipped set passes at load."""
    cat = caps.load(str(REPO_CONFIG))
    with pytest.raises(caps.CapabilityError, match="requires"):
        caps.check_preset(cat.capabilities, caps.Preset(
            id="oops", title="O", doc="d", capabilities=("browser",)))
    caps.check_preset(cat.capabilities, caps.Preset(
        id="ok", title="O", doc="d", capabilities=("bash", "browser")))


# --------------------------------------------------------------------------- #
# materialize: the grant against one config version                           #
# --------------------------------------------------------------------------- #


def test_plan_of_a_read_only_grant(tmp_path, monkeypatch):
    """The read-only grant's plan, under the session's own version."""
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["strict"]))
    plan = lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))
    assert plan.tools == ("find", "grep", "ls", "read")
    assert plan.no_mcp and plan.exclude_tools == ("mcp__*",)
    assert plan.extensions == () and plan.skills == ()
    assert plan.prompt_path.endswith("STRICT_SYSTEM.md")
    assert plan.env_grants == ()


def test_plan_of_the_full_reach_grant(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    lc.cfg.registry.upsert_session(
        SID, slot="slot1", state=ALLOCATED,
        capabilities=caps.Grant.of(cat, preset=cat.presets["normal"]))
    lc.cfg.registry.set_config_version(SID, _stage_config(lc))
    plan = lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))
    assert plan.tools is None  # tools: '*' — the config's defaultTools own it
    assert plan.extension_names == ("pi-web-access", "pi-write-prose")
    assert plan.env_grants == ("EXA_API_KEY", "PI_WEB_ACCESS_CACHE_ROOT",
                               "SERVITOR_GEN_BASE_URL")
    assert plan.prompt_path is None
    assert plan.lib is True and plan.browser is False
    # the skills the atoms name are declared explicitly (discovery is closed)
    assert {p.rsplit("/", 1)[1] for p in plan.skills} == {"media-gen", "job-apply"}


def test_a_missing_extension_is_recorded_not_silently_claimed(tmp_path, monkeypatch):
    """A guest without the extension is narrower than the row claims; the
    plan records that."""
    lc = _make_lc(tmp_path, monkeypatch)
    lc.cfg.pi = PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js",
                          ext_path=None, write_prose_path=None)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["normal"]))
    plan = lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))
    assert plan.extensions == ()
    assert set(plan.missing) == {"web-access", "write-prose"}


def test_a_prompt_or_skill_the_version_lacks_fails_the_spawn(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["strict"]))
    lc.cfg.registry.set_config_version(
        SID, _stage_config(lc, without=("STRICT_SYSTEM.md",)))
    with pytest.raises(caps.CapabilityError, match="STRICT_SYSTEM.md"):
        lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))

    # a version without the browser skill cannot declare the grant
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["browser"]), sid="s2")
    lc.cfg.registry.set_config_version(
        "s2", _stage_config(lc, without=("skills/browser",)))
    with pytest.raises(caps.CapabilityError, match="skill"):
        lc._plan(lc.cfg.registry.get("s2"), None, _sp(lc, "s2"))


def test_a_session_resolves_its_own_boot_version(tmp_path, monkeypatch):
    """A session that booted v1 materializes against v1 — the same lower its
    model catalog resolves against, not the active pointer."""
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    strict = caps.Grant.of(cat, preset=cat.presets["strict"])
    lc.cfg.registry.upsert_session(SID, slot="slot1", state=ALLOCATED,
                                   capabilities=strict)
    v1 = _stage_config(lc)
    lc.cfg.registry.set_config_version(SID, v1)
    v2 = _stage_config(lc, without=("STRICT_SYSTEM.md",))
    assert v2 != v1
    assert configswap.active_version(str(lc.cfg.state.config)) == v2
    plan = lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))
    assert plan.prompt_path == f"{lc.cfg.state.config}/{v1}/STRICT_SYSTEM.md"


def test_library_grant_is_a_mount_decision(tmp_path, monkeypatch):
    """A set without lib gets no bind — and no slot-writable directory named
    lib to mistake for the library."""
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    lc.cfg.registry.upsert_session(
        SID, slot="slot1", state=ALLOCATED,
        capabilities=caps.Grant.of(cat, capabilities=["read", "bash"]))
    lc.cfg.registry.set_config_version(SID, _stage_config(lc))
    plan = lc._plan(lc.cfg.registry.get(SID), None, _sp(lc))
    assert plan.lib is False
    ops = M.plan_session_mounts(
        _sp(lc), str(REPO_CONFIG), lc.cfg.state,
        toolkit_dir=str(tmp_path / "toolkit"), lib=plan.lib,
    )
    assert not [op for op in ops if op.target.endswith("/lib")]
    assert ops[0].target == _sp(lc).workdir  # the workdir overlay still leads


# --------------------------------------------------------------------------- #
# the line the plan becomes, and what the row reports                         #
# --------------------------------------------------------------------------- #


def test_launch_argv_and_env_per_preset(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch, browser_pool=True)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["strict"]))
    argv = list(lc._launch(SID, None, _sp(lc)).argv)
    assert argv[argv.index("--tools") + 1] == "find,grep,ls,read"
    assert argv[argv.index("--exclude-tools") + 1] == "mcp__*"
    assert argv[argv.index("--system-prompt") + 1].endswith("STRICT_SYSTEM.md")
    assert "-e" not in argv and "--skill" not in argv
    env = lc._launch(SID, None, _sp(lc)).env_dict
    assert env["OMNISSIAH_API_KEY"] == "k"
    assert "EXA_API_KEY" not in env and "PI_WEB_ACCESS_CACHE_ROOT" not in env
    assert "SERVITOR_BROWSER_CDP_URL" not in env

    # the browser set: this session's own endpoint in the env, never on argv
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["browser"]), sid="s2")
    line = lc._launch("s2", None, _sp(lc, "s2"))
    assert line.env_dict["SERVITOR_BROWSER_CDP_URL"].endswith(":9301")
    assert "9301" not in " ".join(line.argv)
    assert any(p.endswith("/skills/browser") for p in line.argv)


def test_record_extensions_reports_granted_not_planted(tmp_path, monkeypatch):
    """A file in the agent dir's extensions dir is an attempt, not a load
    (--no-extensions is on every line), so it never appears as loaded."""
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["normal"]))
    sp = _sp(lc)
    planted = Path(sp.scratch) / "agent-dir" / "extensions"
    planted.mkdir(parents=True, exist_ok=True)
    (planted / "my-own.ts").write_text("export default () => {}")
    lc._record_extensions(SID, sp, lc._plan(lc.cfg.registry.get(SID), None, sp))
    row = lc.cfg.registry.get(SID)
    assert row.loaded_extensions == ("pi-web-access", "pi-write-prose")
    assert "agent:my-own.ts" not in row.loaded_extensions
    # neither is baseline drift here: they are the image's own two extensions
    assert row.new_extensions == ()


def test_builtin_extensions_are_not_baseline_drift(tmp_path, monkeypatch):
    """pi's own built-ins ride the -e set too, but they are the build, not
    drift: recorded as loaded, never a new_extension event or a warning."""
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, capabilities=["read", "bash", "codemode"]))
    sp = _sp(lc)
    lc._record_extensions(SID, sp, lc._plan(lc.cfg.registry.get(SID), None, sp))
    row = lc.cfg.registry.get(SID)
    assert "builtin:codemode" in row.loaded_extensions
    assert row.new_extensions == ()


def test_capabilities_of_reports_the_actual_surface(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    _row_with(lc, caps.Grant.of(cat, preset=cat.presets["normal"]))
    out = lc.capabilities_of(lc.cfg.registry.get(SID))
    assert out["preset"] == "normal"
    assert {"bash", "web", "search", "gen"} <= {c["id"] for c in out["capabilities"]}
    # tools:'*' inherits the config's defaultTools; the atoms' tools are
    # then only labels
    assert out["tools"]["mode"] == "inherit"
    assert {"read", "bash", "edit", "write", "web_search", "write_prose"} \
        <= set(out["tools"]["declared"])
    assert out["tools"]["granted_but_not_declared"] == []
    # extension tools register ACTIVE: defaultTools does not withhold them,
    # so nothing the grant names is omitted from the line
    assert out["browser"] is False and out["lib"] is True and out["mcp"] is False
    assert out["prompt"] is None
    assert out["argv"] is None  # no live process: the row and the mount answer it


async def test_resolve_grant_is_against_the_active_version(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    # no active version raises ConfigSwapError ("the app is not ready")
    with pytest.raises(ConfigSwapError):
        await lc.resolve_grant(preset="nope")
    version = _stage_config(lc)
    lc.cfg.registry.seed_presets(caps.shipped_presets(
        configswap.active_dir(str(lc.cfg.state.config))))
    with pytest.raises(caps.CapabilityError, match="no capability preset"):
        await lc.resolve_grant(preset="nope")
    with pytest.raises(caps.CapabilityError, match="requires"):
        await lc.resolve_grant(capabilities=["browser"])
    grant = await lc.resolve_grant(preset="strict")
    assert grant.prompt == "STRICT_SYSTEM.md" and grant.preset == "strict"
    assert grant.catalogue_sha == caps.load(
        configswap.active_dir(str(lc.cfg.state.config))).sha
    with pytest.raises(caps.CapabilityError, match="exactly one"):
        await lc.resolve_grant(preset="strict", capabilities=["read"])
    # an explicit prompt overrides the preset's own — applied, not refused
    lower = configswap.active_dir(str(lc.cfg.state.config))
    Path(lower, "CALM.md").write_text("# calm\n")
    calm = await lc.resolve_grant(preset="strict", prompt="CALM.md")
    assert calm.prompt == "CALM.md" and calm.preset == "strict"
    assert calm.capabilities == grant.capabilities and calm.tools == grant.tools
    assert grant.catalogue_sha == caps.load(
        configswap.active_dir(str(lc.cfg.state.config))).sha
    assert version


async def test_a_read_only_capability_set_must_name_a_prompt(tmp_path, monkeypatch):
    """Read-only tools under the config's own SYSTEM.md would tell the model
    it can edit, write, and reach the web."""
    lc = _make_lc(tmp_path, monkeypatch)
    _stage_config(lc)
    with pytest.raises(caps.CapabilityError, match="no prompt"):
        await lc.resolve_grant(capabilities=["read", "grep", "find", "ls"])
    grant = await lc.resolve_grant(
        capabilities=["read", "grep", "find", "ls", "lib"],
        prompt="STRICT_SYSTEM.md",
    )
    assert grant.prompt == "STRICT_SYSTEM.md" and grant.preset is None
    # a name the vocabulary does not accept is refused before anything is spent
    with pytest.raises(caps.CapabilityError, match="prompt"):
        await lc.resolve_grant(capabilities=["read", "bash"], prompt="../../etc/passwd")
    # and a set that is NOT read-only needs no prompt (it runs the config's own)
    assert (await lc.resolve_grant(capabilities=["read", "bash"])).prompt is None
    # the name must be one the ACTIVE VERSION carries: the base SYSTEM.md
    # (excluded from the vocabulary on purpose) and a name the version does
    # not ship are refusals here, never a spawn-time 503
    for bad in ("SYSTEM.md", "NOPE.md"):
        with pytest.raises(caps.CapabilityError,
                           match="not a prompt this config version"):
            await lc.resolve_grant(capabilities=["read", "grep", "find", "ls"], prompt=bad)


async def test_an_explicit_prompt_overrides_the_no_choice_default(tmp_path, monkeypatch):
    """A prompt with no set is the human's choice: it rides over the
    default set's own prompt — applied, not dropped, not refused."""
    lc = _make_lc(tmp_path, monkeypatch)
    _stage_config(lc)
    lower = configswap.active_dir(str(lc.cfg.state.config))
    Path(lower, "CALM.md").write_text("# calm\n")
    default = await lc.resolve_grant()
    grant = await lc.resolve_grant(prompt="CALM.md")
    # the no-choice atoms and flags, the human's prompt in place of the
    # default set's own
    assert grant.capabilities == default.capabilities
    assert grant.tools == default.tools and grant.preset == default.preset
    assert grant.prompt == "CALM.md" and default.prompt == "STRICT_SYSTEM.md"


async def test_the_no_choice_default_is_the_configs_read_only_set(tmp_path, monkeypatch):
    """No choice resolves this config's narrowest read-only set; a config
    that ships none refuses."""
    lc = _make_lc(tmp_path, monkeypatch)
    _stage_config(lc)
    lower = configswap.active_dir(str(lc.cfg.state.config))
    cat = caps.load(lower)
    assert caps.narrowest_read_only(cat).id == "strict"
    default = await lc.resolve_grant()
    assert default == caps.Grant.of(cat, preset=cat.presets["strict"])
    assert default.browser is False and default.lib is True

    only_wide = cat.presets["normal"]
    body = json.loads(Path(f"{lower}/capabilities.json").read_text())
    body["presets"] = [p for p in body["presets"] if p["id"] == only_wide.id]
    Path(f"{lower}/capabilities.json").write_text(json.dumps(body))
    with pytest.raises(caps.CapabilityError, match="no read-only set"):
        await lc.resolve_grant()


async def test_an_explicit_empty_set_is_a_refusal_not_the_default(tmp_path, monkeypatch):
    """``capabilities: []`` is a choice the client MADE — the refusal of an
    empty set, not a silent fall-through to the config's default."""
    lc = _make_lc(tmp_path, monkeypatch)
    _stage_config(lc)
    with pytest.raises(caps.CapabilityError, match="at least one"):
        await lc.resolve_grant(capabilities=[])


# --------------------------------------------------------------------------- #
# the catalogue's own gaps                                                    #
# --------------------------------------------------------------------------- #


def test_a_requires_entry_the_catalogue_does_not_declare_is_refused():
    """A typo'd requires would otherwise surface only at grant time, as a
    confusing 'add it to the set' for a set that DID name it."""
    _refuses(_body(capabilities=[dict(BASE_ATOM, requires=["nonexistent"])]),
             "does not declare")


def test_narrowest_read_only_ranks_by_the_closure_not_the_declaration():
    """The ranking counts what a session ACTUALLY gets: a duplicated
    declaration is the same set, not a wider one (closure tie → catalogue
    order decides, deterministically)."""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        lower = Path(td) / "v1"
        ro = [
            {"id": t, "title": t, "group": "reach", "doc": "d", "tools": [t]}
            for t in ("read", "grep", "find", "ls")
        ]
        presets = [
            # five declarations, four atoms — not wider than "bare"
            {"id": "dup", "title": "D", "doc": "d", "tools": None,
             "capabilities": ["read", "read", "grep", "find", "ls"],
             "prompt": "RO.md"},
            {"id": "bare", "title": "B", "doc": "d", "tools": None,
             "capabilities": ["read", "grep", "find", "ls"], "prompt": "RO.md"},
        ]
        _write_catalogue(lower, {"capabilities": ro, "presets": presets})
        cat = caps.load(str(lower))
        assert caps.narrowest_read_only(cat).id == "dup"


def test_a_row_grant_cannot_carry_a_bad_preset_label_or_sha():
    grant = caps.Grant.of(
        caps.load(str(REPO_CONFIG)), capabilities=["read", "bash"]).to_json()
    assert caps.Grant.from_json(json.dumps(grant)).capabilities == ("read", "bash")
    for bad, needle in (
        ({**grant, "preset": 7}, "preset"),
        ({**grant, "preset": "Bad Id"}, "preset"),
        ({**grant, "catalogue_sha": 12}, "catalogue_sha"),
        ({**grant, "surprise": 1}, "unknown field"),
    ):
        with pytest.raises(caps.CapabilityError, match=needle):
            caps.Grant.from_json(bad)


def test_prompt_names_skip_the_base_prompt():
    """SYSTEM.md is what the null choice runs — never a prompt a set names
    on top of it."""
    names = caps.prompt_names(str(REPO_CONFIG))
    assert "STRICT_SYSTEM.md" in names and "SYSTEM.md" not in names


def test_explain_reports_only_what_the_line_truly_omits(tmp_path, monkeypatch):
    lc = _make_lc(tmp_path, monkeypatch)
    cat = caps.load(str(REPO_CONFIG))
    # allowlist mode: the allowlist IS the selection — nothing is omitted
    _row_with(lc, caps.Grant.of(
        cat, capabilities=["read", "grep", "find", "ls", "lib"],
        prompt="STRICT_SYSTEM.md"))
    out = lc.capabilities_of(lc.cfg.registry.get(SID))
    assert out["tools"]["mode"] == "allowlist"
    assert out["tools"]["granted_but_not_declared"] == []
    # inherit mode: a "*" grant — extension tools ride active; a
    # built-in-extension tool the config's defaultTools does not name is
    # genuinely not declared
    lc.cfg.registry.upsert_session(
        "s3", slot="slot1", state=ALLOCATED,
        capabilities=Grant(capabilities=("read", "bash", "codemode"),
                           tools=TOOL_INHERIT, catalogue_sha=cat.sha))
    lc.cfg.registry.set_config_version("s3", _stage_config(lc))
    out3 = lc.capabilities_of(lc.cfg.registry.get("s3"))
    assert out3["tools"]["mode"] == "inherit"
    assert out3["tools"]["granted_but_not_declared"] == ["codemode"]
    assert "codemode" not in out3["tools"]["declared"]
    assert {"read", "bash"} <= set(out3["tools"]["declared"])


# --------------------------------------------------------------------------- #
# the presets table's boot churn, and the pre-grant refusal                    #
# --------------------------------------------------------------------------- #


def test_reseeding_an_unchanged_catalogue_does_not_churn_ts(tmp_path):
    reg = Registry(str(tmp_path / "r.db"))
    shipped = caps.shipped_presets(str(REPO_CONFIG))
    first = reg.seed_presets(shipped)
    assert first["seeded"] == [p.id for p in shipped]
    assert first["unchanged"] == [] and first["skipped"] == []
    before = dict(reg.db.execute("SELECT id, ts FROM presets").fetchall())
    # a second boot: identical shipped sets must not rewrite the rows, and
    # the report says "unchanged" for them — never "seeded"
    again = reg.seed_presets(shipped)
    assert again["seeded"] == []
    assert again["unchanged"] == [p.id for p in shipped]
    assert dict(reg.db.execute("SELECT id, ts FROM presets").fetchall()) == before
    # a changed shipped set does move ts
    changed = [Preset(**{**p.__dict__, "title": p.title + "!"}) for p in shipped]
    reg.seed_presets(changed)
    assert dict(reg.db.execute("SELECT id, ts FROM presets").fetchall()) != before
    reg.close()


def _pre_grant_db(path: str) -> None:
    """A registry volume from before capability grants: strict/browser
    columns, no capabilities column."""
    import sqlite3
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, display_name TEXT NOT NULL,"
        " slot TEXT NOT NULL, state TEXT NOT NULL, stable INTEGER NOT NULL DEFAULT 0,"
        " interrupted INTEGER NOT NULL DEFAULT 0, session_file TEXT,"
        " config_version TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,"
        " last_activity REAL NOT NULL, update_waiting INTEGER NOT NULL DEFAULT 0,"
        " loaded_extensions TEXT NOT NULL DEFAULT '[]', new_extensions TEXT NOT NULL"
        " DEFAULT '[]', strict INTEGER NOT NULL DEFAULT 0,"
        " browser INTEGER NOT NULL DEFAULT 0)"
    )
    db.commit()
    db.close()


def test_a_pre_grant_registry_is_refused_at_open(tmp_path):
    """No legacy sessions exist to translate: a volume whose rows record no
    grant is a named refusal at open, never a bare sqlite error and never
    an invented grant."""
    path = str(tmp_path / "old.db")
    _pre_grant_db(path)
    with pytest.raises(RegistryError, match="predates capability grants"):
        Registry(path)


def test_a_shipped_id_a_human_set_owns_is_never_overwritten(tmp_path):
    """A future config release may start shipping an id a human set already
    owns: the seed skips it — the human's save is not taken back by a sync."""
    reg = Registry(str(tmp_path / "r.db"))
    shipped = caps.shipped_presets(str(REPO_CONFIG))
    human = Preset(id="normal", title="My normal", doc="mine", capabilities=("read",),
                   origin="human")
    reg.upsert_preset(human)
    out = reg.seed_presets(shipped)
    assert "normal" in out["skipped"]
    got = reg.get_preset("normal")
    assert got.origin == "human" and got.title == "My normal"
    # the other shipped sets still seed, and a second boot skips the same
    out2 = reg.seed_presets(shipped)
    assert "normal" in out2["skipped"]
    reg.close()


async def test_the_stdio_picker_carries_the_same_vocabulary(tmp_path, monkeypatch):
    """The stdio door's ``list_capabilities`` carries the SAME picker body
    the HTTP door ships (:func:`app.caps.picker_payload`): the grouped atoms
    with everything a grant implies, the prompt names, the no-choice
    default, and the read-only test — a stdio consumer can build the same
    sheet."""

    from app.main import App, parse_args

    monkeypatch.setattr(
        slotsmod, "discover_slot",
        lambda name: Slot(name=name, uid=1000, gid=1000, home=f"/home/{name}"),
    )
    args = parse_args([
        "--state", str(tmp_path / "state"),
        "--pi-node", "/usr/bin/node", "--pi-cli", "/x/cli.js",
        "--config-src", str(REPO_CONFIG), "--slots", "slot1",
    ])
    app = App(args)
    await app.lc.seed_presets()  # what boot_reconcile does on a real boot
    res = await app.handle("list_capabilities", {})
    assert res["config_version"]
    assert res["default_preset"] == "strict"
    assert "STRICT_SYSTEM.md" in res["prompts"] and "SYSTEM.md" not in res["prompts"]
    assert res["read_only_tools"] == sorted(caps.READ_ONLY_TOOLS)
    assert res["catalogue_sha"]
    assert [p["id"] for p in res["presets"]] == ["normal", "browser", "strict"]
    # the atom detail the HTTP picker ships, on this door too
    grouped = {a["id"]: a for g in res["groups"] for a in g["capabilities"]}
    assert grouped["browser"]["requires"] == ["bash"]
    assert grouped["browser"]["browser"] is True
    assert grouped["web"]["extensions"] == ["web-access"]
    assert grouped["lib"]["lib"] is True and grouped["lib"]["tools"] == []
