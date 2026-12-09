"""Conformance: the launch line AS EXECUTED.

The unit suite asserts the golden argv from the builder; this asserts
what the kernel actually ran (and what environment the child actually
got) — catching drift between the constant and the spawn path.

Evidence source: the driver's SPAWN-TIME /proc/<pid>/cmdline snapshot
(launched_argv). Node rewrites its own process title to "pi" shortly
after boot, so a late /proc read is not valid launch-line evidence.

- launched_argv == the exact golden argv (node, absolute cli, --mode
  rpc, --no-approve, --no-context-files, --no-extensions, --no-skills,
  --no-prompt-templates, --session-dir, --session-id/--session,
  -e pi-web-access -e pi-write-prose).
- /proc/<pid>/environ == the launch constant (the closed env allowlist,
  optional keys absent when unset) — the child NEVER inherits the app's
  environment (environ is not rewritten by node).
- The key is in the child env and NOWHERE on argv.
- Never --approve / --api-key / PI_OFFLINE / PI_CODING_AGENT_SESSION_DIR.
"""
from __future__ import annotations


def _proc_environ(pid: int) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(f"/proc/{pid}/environ", "rb") as f:
        for item in f.read().split(b"\0"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


async def test_executed_argv_is_the_golden_launch_line(harness):
    live = await harness.start_session()
    pid = live.driver.pid
    assert pid is not None
    argv = list(live.driver.launched_argv)
    expected = list(live.driver.launch.argv)
    assert argv == expected, f"executed argv drifted from the constant:\n{argv}\nvs\n{expected}"
    # the trust flags, exactly as constant (invariant: --no-approve
    # always; --approve never)
    assert "--no-approve" in argv
    assert "--no-context-files" in argv
    assert "--mode" in argv and "rpc" in argv
    assert "--approve" not in argv and "--api-key" not in argv
    for flag in ("--no-extensions", "--no-skills", "--no-prompt-templates"):
        assert flag in argv, flag
    # the two baseline extensions by explicit paths — the one surface the
    # agent cannot rewrite (order: the launch constant's, search first)
    e_flags = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert e_flags and e_flags[0].endswith("pi-web-access"), e_flags
    assert len(e_flags) == 2 and e_flags[1].endswith("pi-write-prose"), e_flags
    # exactly ONE session mechanism
    assert ("--session-id" in argv) ^ ("--session" in argv)
    assert "--session-dir" in argv
    await harness.release(live)


async def test_executed_env_is_the_closed_allowlist(harness):
    live = await harness.start_session()
    pid = live.driver.pid
    assert pid is not None
    env = _proc_environ(pid)
    from app.rpc.launch import ENV_ALLOWLIST, FORBIDDEN_ENV

    # the executed env is exactly the launch constant — the closed
    # allowlist minus the optionals that are unset (the harness launches
    # without the gen surface). Comparing against the constant, not the
    # allowlist, keeps this true when another optional key lands.
    expected = live.driver.launch.env_dict
    assert env == expected, (
        f"executed env drifted from the launch constant: "
        f"extra={ {k: v for k, v in env.items() if expected.get(k) != v} } "
        f"missing={ {k: v for k, v in expected.items() if env.get(k) != v} }"
    )
    assert not (set(env) - set(ENV_ALLOWLIST)), sorted(set(env) - set(ENV_ALLOWLIST))
    for forbidden in FORBIDDEN_ENV:
        assert forbidden not in env
    # the key rode env-only: present in the child env, absent from argv
    assert env["OMNISSIAH_API_KEY"] == harness.config_key
    argv = " ".join(live.driver.launched_argv)
    assert harness.config_key not in argv
    assert harness.exa_key not in argv
    assert "PATH" in env and harness.config_key not in env["PATH"]
    await harness.release(live)


async def test_namer_line_executes_and_answers(harness):
    """The namer AS EXECUTED in its production shape: a real session's
    MOUNTED agent dir (the writable overlay the session's own pi lives in
    — never the read-only config lower: pi needs a writable agent dir or
    the models file errors out and every naming dies), the spawn as the
    slot uid, the excerpt riding the RPC prompt on stdin, and the
    contract-checked title out of the event stream. The model call
    reached the router."""
    from app import naming
    from app.iso.spawn import slot_identity
    from app.rpc.launch import build_namer_launch

    live = await harness.start_session()
    try:
        home = f"/home/{harness.slot_name}"
        launch = build_namer_launch(
            node_bin=harness.pi.node_bin,
            cli_js=str(harness.pi.cli_js),
            home=home,
            user=harness.slot_name,
            agent_dir=live.sp.agent_dir,
            omnissiah_api_key=harness.config_key,
        )
        marker = "NAMER-SENTINEL-EXCERPT"
        prompt = naming.build_prompt(f"<user>\n{marker}\n\n<assistant>\nack")
        # the namer's reply is SCRIPTED, not the router's default tail: the
        # default scenario ends in a tool loop whose final text happens to
        # parse, which would couple this assertion to the mock's shape. The
        # first reply is still a tool call (the namer has no tools, so pi
        # answers "tool not found" and re-asks); the scripted final_text is
        # what the conversation must settle on as the title.
        harness.router.set_script({"final_text": "Flaky Test Fix"})
        title = await naming.run_namer(
            launch,
            prompt,
            ident=slot_identity(harness.slot_name),
            cwd=home,
        )
        assert title == "Flaky Test Fix", (
            f"the namer conversation did not settle on the scripted title: {title!r}"
        )
        reqs = harness.router.requests()
        assert reqs, "the namer never reached the model"
        assert any(
            marker in str(m.get("content"))
            for r in reqs
            for m in r["body"].get("messages", [])
        ), "the stdin excerpt never rode as the prompt"
    finally:
        await harness.release(live)
