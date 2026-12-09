"""Conformance: capability presets AS LAUNCHED (root: real pi + setuid spawn
+ overlay mounts).

What the interpreter promised is what the process got, on first spawn and on
respawn. Plus: an extension planted in the session's writable agent dir is
never loaded.
"""
from __future__ import annotations

import shutil
from pathlib import Path

MARKER = "[servitor-config v1]"
READ_ONLY = {"read", "grep", "find", "ls"}
CLOSED_DISCOVERY = ("--no-extensions", "--no-skills", "--no-prompt-templates",
                    "--no-context-files", "--no-approve")


def _tools_of(reqs) -> list[set[str]]:
    return [
        {t["function"]["name"] for t in r["body"].get("tools", [])} for r in reqs
    ]


def _leading_system_text(reqs) -> str:
    for r in reqs:
        msgs = r["body"].get("messages", [])
        if msgs and msgs[0].get("role") == "system":
            c = msgs[0].get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return "".join(b.get("text", "") for b in c if b.get("type") == "text")
    return ""


def _proc_environ(pid: int) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(f"/proc/{pid}/environ", "rb") as f:
        for item in f.read().split(b"\0"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


async def test_read_only_preset_tools_are_exactly_read_only(harness):
    live = await harness.start_session(preset="strict")
    await harness.prompt_and_settle(live, "list the files you can see")
    reqs = harness.router.requests()
    assert reqs, "no request reached the router"
    for names in _tools_of(reqs):
        assert names == READ_ONLY, f"read-only tool surface drifted: {names}"
    await harness.release(live)


async def test_read_only_preset_prompt_replaces_the_base_prompt(harness):
    live = await harness.start_session(preset="strict")
    await harness.prompt_and_settle(live, "what can you do in this session?")
    sys_text = _leading_system_text(harness.router.requests())
    assert sys_text, "no leading system message on the wire"
    # the replacement prompt reached the model (config gate, read-only half)
    assert MARKER in sys_text, "STRICT_SYSTEM.md did not reach the model"
    assert "STRICT" in sys_text
    # the base prompt's web claims are gone — a replacement, not an append
    assert "search the web" not in sys_text
    await harness.release(live)


async def test_read_only_preset_argv_and_child_env(harness):
    live = await harness.start_session(preset="strict")
    pid = live.driver.pid
    assert pid is not None
    argv = list(live.driver.launched_argv)
    # the kernel ran the constant
    assert argv == list(live.driver.launch.argv)
    assert argv[argv.index("--tools") + 1] == "find,grep,ls,read"
    assert argv[argv.index("--exclude-tools") + 1] == "mcp__*"
    assert argv[argv.index("--system-prompt") + 1].endswith("/STRICT_SYSTEM.md")
    assert "-e" not in argv  # no extension on a read-only line
    for flag in CLOSED_DISCOVERY:
        assert flag in argv, flag
    assert "--approve" not in argv
    # the host has an EXA key; the session never sees it
    env = _proc_environ(pid)
    assert set(env) == {
        "PATH", "HOME", "USER", "LANG", "PI_CODING_AGENT_DIR", "OMNISSIAH_API_KEY"
    }, f"read-only child env drifted: {sorted(env)}"
    assert env["OMNISSIAH_API_KEY"] == harness.config_key
    assert harness.exa_key not in " ".join(argv)
    await harness.release(live)


async def test_respawn_keeps_the_grant(harness):
    live = await harness.start_session(preset="strict")
    await harness.prompt_and_settle(live, "hello")
    live2 = await harness.respawn(live)
    argv = list(live2.driver.launched_argv)
    assert argv[argv.index("--tools") + 1] == "find,grep,ls,read"
    assert argv[argv.index("--system-prompt") + 1].endswith("/STRICT_SYSTEM.md")
    assert "-e" not in argv
    await harness.prompt_and_settle(live2, "still read-only?")
    for names in _tools_of(harness.router.requests()):
        assert names == READ_ONLY, f"post-respawn tool surface drifted: {names}"
    await harness.release(live2)


async def test_a_planted_agent_dir_extension_is_never_loaded(harness, fixture_ext):
    """The agent can write into its own agent dir; discovery is closed, so a
    planted extension is inert."""
    live = await harness.start_session()  # the full-reach preset: bash and all
    ext_dir = Path(live.sp.agent_dir) / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixture_ext, ext_dir / "planted.ts")

    live2 = await harness.respawn(live)
    argv = list(live2.driver.launched_argv)
    assert "--no-extensions" in argv
    assert not any(a.endswith("planted.ts") for a in argv), argv
    disp = await harness.prompt_and_settle(live2, "/svtest")
    assert disp != "handled", "a planted extension consumed the prompt"
    assert harness.router.requests(), "the prompt never reached the model"
    await harness.release(live2)
