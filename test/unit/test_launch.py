"""Unit: the launch line constant (CI asserts the exact argv).

The golden argv is the contract: any change to the launch line is a
deliberate, reviewed change (plus the sentinel conformance tests as a
standing regression, since an argv check alone would not catch a future
pi default change).

These tests hand the builder plans directly; the catalogue's resolution
is test_capabilities.py's job.
"""
from __future__ import annotations

import pytest

from app.caps import CapabilityPlan
from app.rpc.launch import (
    ENV_ALLOWLIST,
    NAMER_ENV_KEYS,
    NAMER_SYSTEM_PROMPT,
    NAMER_TITLE_RULES,
    SESSION_FORBIDDEN_ARGV,
    build_launch,
    build_namer_launch,
)

CLI = "/opt/servitor/pi/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
EXT = "/opt/pi-ext/pi-web-access"
WP = "/opt/pi-ext/pi-write-prose"
PROMPT = "/var/lib/servitor/config/v3/STRICT_SYSTEM.md"
CACHE = "/var/lib/servitor/scratch/s1/web-cache"

#: full reach: default tools, both baseline extensions, web env, MCP off
FULL = CapabilityPlan(
    tools=None,
    exclude_tools=("mcp__*",),
    extensions=(EXT, WP),
    builtins=(),
    skills=(),
    no_mcp=True,
    prompt_path=None,
    env_grants=("EXA_API_KEY", "PI_WEB_ACCESS_CACHE_ROOT"),
    browser=False,
    lib=True,
    names=("read", "bash", "edit", "write", "web", "search", "write_prose"),
)

#: read-only: an allowlist and the replacement prompt
READ_ONLY = CapabilityPlan(
    tools=("find", "grep", "ls", "read"),
    exclude_tools=("mcp__*",),
    extensions=(),
    builtins=(),
    skills=(),
    no_mcp=True,
    prompt_path=PROMPT,
    env_grants=(),
    browser=False,
    lib=True,
    names=("read", "grep", "find", "ls", "lib"),
)


def _launch(plan: CapabilityPlan = FULL, **kw):
    base = dict(
        node_bin="/usr/bin/node",
        cli_js=CLI,
        session_dir="/var/lib/servitor/sessions/s1",
        home="/home/slot1",
        user="slot1",
        agent_dir="/var/lib/servitor/scratch/s1/agent-dir",
        omnissiah_api_key="key-value",
        exa_api_key="exa-value",
        web_cache_root=CACHE,
    )
    base.update(kw)
    return build_launch(plan=plan, **base)


def test_golden_argv_first_spawn():
    l = _launch(session_id="11111111-2222-3333-4444-555555555555")
    assert list(l.argv) == [
        "/usr/bin/node",
        CLI,
        "--mode", "rpc",
        "--no-approve",
        "--no-context-files",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--session-dir", "/var/lib/servitor/sessions/s1",
        "--session-id", "11111111-2222-3333-4444-555555555555",
        "--exclude-tools", "mcp__*",
        "--no-mcp",
        "-e", EXT,
        "-e", WP,
    ]


def test_golden_argv_respawn_uses_recorded_session_path():
    l = _launch(session_file="/var/lib/servitor/sessions/s1/1111.jsonl")
    tail = list(l.argv)[list(l.argv).index("--session"):]
    assert tail == [
        "--session", "/var/lib/servitor/sessions/s1/1111.jsonl",
        "--exclude-tools", "mcp__*",
        "--no-mcp",
        "-e", EXT,
        "-e", WP,
    ]
    assert "--session-id" not in l.argv


def test_exactly_one_session_mechanism():
    with pytest.raises(ValueError):
        _launch(session_id="abc", session_file="/x")
    with pytest.raises(ValueError):
        _launch()


def test_discovery_is_always_closed():
    for plan in (FULL, READ_ONLY):
        argv = _launch(plan=plan, session_id="abc").argv
        for flag in ("--no-extensions", "--no-skills", "--no-prompt-templates",
                     "--no-context-files", "--no-approve"):
            assert flag in argv, flag


def test_forbidden_flags_never_appear():
    l = _launch(session_id="abc")
    argv = " ".join(l.argv)
    for forbidden in SESSION_FORBIDDEN_ARGV:
        assert forbidden not in argv, forbidden
    assert "--approve" not in argv  # not even as a substring of anything
    assert "PI_OFFLINE" not in l.env_dict
    assert "PI_CODING_AGENT_SESSION_DIR" not in l.env_dict


def test_env_is_the_closed_allowlist():
    l = _launch(session_id="abc")
    # full reach grants the web keys; the rest are granted by other
    # capabilities — exact set AND order
    assert list(l.env_dict.keys()) == [
        "PATH", "HOME", "USER", "LANG", "PI_CODING_AGENT_DIR",
        "OMNISSIAH_API_KEY", "EXA_API_KEY", "PI_WEB_ACCESS_CACHE_ROOT",
    ]
    # the key is in the env — and nowhere in the argv
    assert l.env_dict["OMNISSIAH_API_KEY"] == "key-value"
    assert "key-value" not in " ".join(l.argv)
    assert "exa-value" not in " ".join(l.argv)
    # never inherit the app's environment: HOME/USER are explicit
    assert l.env_dict["HOME"] == "/home/slot1"
    assert l.env_dict["USER"] == "slot1"
    # $HOME follows the uid: the home matches the slot
    assert l.env_dict["HOME"].startswith("/home/slot")


def test_only_granted_env_keys_ride():
    gen = "http://127.0.0.1:8010/machine/gen"
    cdp = "http://127.0.0.1:9301"
    l = _launch(session_id="abc", gen_base_url=gen, browser_cdp_url=cdp)
    assert "SERVITOR_GEN_BASE_URL" not in l.env_dict
    assert "SERVITOR_BROWSER_CDP_URL" not in l.env_dict
    for value in (gen, cdp):
        assert value not in " ".join(l.argv)


def test_granted_env_keys_carry_their_values_and_stay_off_argv():
    gen = "http://127.0.0.1:8010/machine/gen"
    cdp = "http://127.0.0.1:9301"
    plan = CapabilityPlan(
        tools=None, exclude_tools=(), extensions=(), builtins=(), skills=(),
        no_mcp=False, prompt_path=None,
        env_grants=("SERVITOR_GEN_BASE_URL", "SERVITOR_BROWSER_CDP_URL"),
        browser=True, lib=False, names=("gen", "browser"),
    )
    l = _launch(plan=plan, session_id="abc", gen_base_url=gen, browser_cdp_url=cdp)
    assert l.env_dict["SERVITOR_GEN_BASE_URL"] == gen
    assert l.env_dict["SERVITOR_BROWSER_CDP_URL"] == cdp
    # ungranted keys stay absent even though the caller passed a value
    assert "EXA_API_KEY" not in l.env_dict
    for value in (gen, cdp):
        assert value not in " ".join(l.argv)
    # MCP granted: neither the flag nor the exclusion appears
    assert "--no-mcp" not in l.argv
    assert "--exclude-tools" not in l.argv


def test_granted_key_with_no_value_is_absent_never_empty():
    l = _launch(session_id="abc", exa_api_key=None, web_cache_root=None)
    assert "EXA_API_KEY" not in l.env_dict
    assert "PI_WEB_ACCESS_CACHE_ROOT" not in l.env_dict
    assert all(k in ENV_ALLOWLIST for k in l.env_dict)


def test_read_only_golden_argv():
    l = _launch(READ_ONLY, session_id="11111111-2222-3333-4444-555555555555")
    assert list(l.argv) == [
        "/usr/bin/node",
        CLI,
        "--mode", "rpc",
        "--no-approve",
        "--no-context-files",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--session-dir", "/var/lib/servitor/sessions/s1",
        "--session-id", "11111111-2222-3333-4444-555555555555",
        "--tools", "find,grep,ls,read",
        "--exclude-tools", "mcp__*",
        "--no-mcp",
        "--system-prompt", PROMPT,
    ]
    assert "-e" not in l.argv
    assert "--skill" not in l.argv
    assert list(l.env_dict.keys()) == [
        "PATH", "HOME", "USER", "LANG", "PI_CODING_AGENT_DIR",
        "OMNISSIAH_API_KEY",
    ]
    assert "exa-value" not in " ".join(l.argv)


def test_skill_and_builtin_paths_are_explicit():
    plan = CapabilityPlan(
        tools=("bash",), exclude_tools=(), extensions=(),
        builtins=("builtin:codemode", "builtin:mcp"),
        skills=("/var/lib/servitor/config/v3/skills/browser",),
        no_mcp=False, prompt_path=None, env_grants=(), browser=True, lib=False,
        names=("bash", "codemode", "mcp", "browser"),
    )
    l = _launch(plan, session_id="abc")
    tail = list(l.argv)[list(l.argv).index("--session-id") + 2:]
    assert tail == [
        "--tools", "bash",
        "-e", "builtin:codemode",
        "-e", "builtin:mcp",
        "--skill", "/var/lib/servitor/config/v3/skills/browser",
    ]


def test_empty_tool_allowlist_is_refused():
    with pytest.raises(ValueError):
        _launch(
            CapabilityPlan(
                tools=(), exclude_tools=(), extensions=(), builtins=(), skills=(),
                no_mcp=True, prompt_path=None, env_grants=(), browser=False,
                lib=False, names=("lib",),
            ),
            session_id="abc",
        )


def test_an_env_key_without_a_value_slot_is_refused():
    """GRANTABLE_ENV_KEYS closes the set at catalogue load; this assert is
    the belt — a hand-made plan naming a key the builder cannot carry fails
    loudly instead of dropping the key silently."""
    plan = CapabilityPlan(
        tools=None, exclude_tools=(), extensions=(), builtins=(), skills=(),
        no_mcp=True, prompt_path=None,
        env_grants=("PATH",),  # in ENV_ALLOWLIST, but never grantable
        browser=False, lib=False, names=("read",),
    )
    with pytest.raises(AssertionError):
        _launch(plan=plan, session_id="abc")


# --- the namer's line: a fork of the agent, never the session itself -------


def _namer():
    return build_namer_launch(
        node_bin="/usr/bin/node",
        cli_js=CLI,
        home="/home/slot1",
        user="slot1",
        agent_dir="/var/lib/servitor/config/v3",
        omnissiah_api_key="key-value",
    )


def test_namer_golden_argv():
    l = _namer()
    assert list(l.argv) == [
        "/usr/bin/node",
        CLI,
        # RPC mode: the namer STAYS OPEN across corrective turns — a reply
        # that breaks the title contract goes back with the complaint
        # instead of being mangled into a name
        "--mode",
        "rpc",
        "--no-session",
        "--no-tools",
        "--no-extensions",
        "--no-context-files",
        "--no-mcp",
        "--no-skills",
        "--no-prompt-templates",
        "--no-approve",
        # the namer's OWN system prompt: it replaces the config lower's
        # SYSTEM.md entirely, so the Servitor persona never rides the call
        "--system-prompt",
        NAMER_SYSTEM_PROMPT,
    ]
    # the system prompt is the namer's instruction, not the agent's world:
    # no paths, no inbox/outbox/gen surface
    for forbidden in ("inbox", "outbox", "gen ", "/home", "/var"):
        assert forbidden not in NAMER_SYSTEM_PROMPT


def test_namer_title_contract_is_stated_once():
    """The system prompt and the per-call prompt are BUILT from
    NAMER_TITLE_RULES: the contract has one statement, so the two can
    never drift into disagreeing about what a name must look like."""
    from app.naming import build_prompt

    assert NAMER_TITLE_RULES in NAMER_SYSTEM_PROMPT
    assert NAMER_TITLE_RULES in build_prompt("<user>\nhi\n\n<assistant>\nho")


def test_namer_env_is_closed_and_keyless_on_argv():
    l = _namer()
    # the session allowlist minus every tool surface: exact set AND order
    assert list(l.env_dict.keys()) == list(NAMER_ENV_KEYS)
    assert all(k in ENV_ALLOWLIST for k in l.env_dict)
    assert l.env_dict["OMNISSIAH_API_KEY"] == "key-value"
    assert "key-value" not in " ".join(l.argv)
    assert "--api-key" not in " ".join(l.argv)
    # no session mechanism at all: the naming task can never reach a
    # transcript through the launch line
    for flag in ("--session", "--session-dir", "--session-id", "--fork"):
        assert flag not in l.argv, flag
