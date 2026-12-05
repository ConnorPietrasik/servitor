"""The launch line and env allowlist — ONE constant surface per process
class.

CI asserts the exact argv by this builder's golden output, plus the
conformance sentinel tests as a standing regression (an argv check alone
would not catch a future pi default change).

Two closed builders live here, and nothing else may mint a pi argv:

- ``build_launch`` — a SESSION's line (spawn/respawn/probe), the surface
  the agent runs on.
- ``build_namer_launch`` — the title namer (naming.py): a fork of the
  agent, not the session itself — ephemeral (``--no-session``),
  tool-less, extension-less. The session-line rules below (baseline
  extensions, the new-extension warning, the search env) exist to keep a
  SESSION whole; the namer is never whole and never persists, so its
  line is deliberately closed the other way: nothing loads, nothing warns.

Hard rules encoded here (session line):
- ``--no-approve`` always; ``--approve`` NEVER appears.
- ``--no-context-files`` always.
- exactly one session-dir mechanism: ``--session-dir``, identically at
  spawn/respawn/probe; NEVER ``PI_CODING_AGENT_SESSION_DIR``.
- first spawn ``--session-id <minted uuid>``; respawn/probe
  ``--session <recorded sessionFile>`` (captured verbatim from get_state).
- NEVER ``--api-key`` (the key rides env only).
- NEVER ``PI_OFFLINE``; NEVER ``--no-extensions`` (baseline extension
  loading is deliberate; the compensating control is the new-extension
  warning).
- the baseline extensions load by explicit ``-e`` paths — the one surface
  the agent cannot rewrite (search + write-prose; a strict line has none).
- a strict session is a launch-line boundary: ``--tools`` pinned to the
  read-only allowlist, ``--exclude-tools mcp__*``, the replacement
  ``--system-prompt STRICT_SYSTEM.md`` — all three together, no ``-e``
  extension, no EXA/web-cache/gen/browser env. The agent cannot rewrite its own
  argv.
- env is an explicit allowlist, never the app's inherited environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

#: Fixed flags, in order. The order is part of the golden argv.
LAUNCH_FLAGS: tuple[str, ...] = ("--mode", "rpc", "--no-approve", "--no-context-files")

#: Strict sessions: the COMPLETE, closed tool allowlist — the read-only
#: builtins only. A plain --tools list REPLACES the whole selection (it
#: beats settings.json defaultTools, also across /reload), so everything
#: not named here (bash, edit, write, web tools, codemode) is gone.
STRICT_TOOLS: tuple[str, ...] = ("read", "grep", "find", "ls")

#: A plain --tools list does not strip MCP tools (the synced config
#: declares none today); the pattern strips whatever a future mcp.json
#: would add, keeping the strict surface closed.
STRICT_EXCLUDE_TOOLS: tuple[str, ...] = ("mcp__*",)

#: The strict session's replacement system prompt: synced with the config
#: (the versioned lower), delivered by absolute path on argv — the one
#: surface the agent cannot rewrite. --system-prompt REPLACES the
#: agent-dir SYSTEM.md entirely (pi reads it or the file, never both).
STRICT_SYSTEM_NAME = "STRICT_SYSTEM.md"

#: Env keys a strict subprocess never gets: nothing loads them without the
#: search extension (the key stays env-only per subprocess — a strict
#: subprocess does not call search) or bash (the gen CLI is a bash tool; a
#: strict session has none).
STRICT_ENV_DROPS: tuple[str, ...] = (
    "EXA_API_KEY",
    "PI_WEB_ACCESS_CACHE_ROOT",
    "SERVITOR_GEN_BASE_URL",
    "SERVITOR_BROWSER_CDP_URL",
)

#: Env keys that may ever appear in a pi subprocess environment, in order.
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "PI_CODING_AGENT_DIR",
    "OMNISSIAH_API_KEY",
    "EXA_API_KEY",
    "PI_WEB_ACCESS_CACHE_ROOT",
    "SERVITOR_GEN_BASE_URL",
    "SERVITOR_BROWSER_CDP_URL",  # this session's own browser (loopback CDP); absent = no browser
)

#: Values that must never appear in a SESSION's argv (audit helpers for
#: the gates).
SESSION_FORBIDDEN_ARGV: tuple[str, ...] = (
    "--approve",
    "--api-key",
    "--no-extensions",
)

#: Env keys that must never be set for a pi subprocess.
FORBIDDEN_ENV: tuple[str, ...] = (
    "PI_CODING_AGENT_SESSION_DIR",
    "PI_OFFLINE",
)

#: The namer's fixed flags, in order — its own golden. The namer runs in
#: RPC mode and STAYS OPEN across corrective turns (naming.py sends a
#: complaint back when a reply breaks the title contract); no session
#: file is ever written (``--no-session``), so the naming task can never
#: land in a transcript, and no tool, MCP server, extension, skill,
#: prompt template or context file loads — the process is a model call
#: and nothing else (its system prompt is ``NAMER_SYSTEM_PROMPT``,
#: appended after these flags, replacing whatever SYSTEM.md the config
#: lower carries).
NAMER_FLAGS: tuple[str, ...] = (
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
)

#: The word ceiling of the title contract — judge_title enforces the same
#: number, so the prompt and the judge cannot drift.
NAMER_MAX_WORDS = 7

#: The title contract — the ONE statement of what a name must look like.
#: The system prompt below and the per-call prompt (naming.build_prompt)
#: are BOTH built from it, so the two can never drift: a reply that
#: satisfies one satisfies the other.
NAMER_TITLE_RULES = (
    f"at most {NAMER_MAX_WORDS} words on a single line, no quotes, no trailing "
    "punctuation, in the conversation's language"
)

#: The namer's system prompt, delivered by ``--system-prompt`` — which
#: REPLACES the agent-dir SYSTEM.md entirely (pi reads one or the file,
#: never both). Without it the namer would run as the full Servitor agent
#: (the config lower it boots from carries SYSTEM.md), and "a model call
#: and nothing else" would be false: the naming model would carry the
#: inbox/outbox/gen instructions and every path they name. This text is
#: the whole system prompt: nothing else rides the call.
NAMER_SYSTEM_PROMPT = (
    "You name chat sessions. You are given the opening of one conversation "
    "and you reply with ONLY a short title for it: "
    f"{NAMER_TITLE_RULES}. You "
    "have no tools and take no actions; you never explain, never use "
    "markdown, and reply with nothing but the title."
)

#: The namer's env: the session allowlist minus everything a tool-less
#: model call cannot use (no search key, no web cache, no gen surface, no
#: browser). Closed like the session line — nothing else, ever.
NAMER_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "PI_CODING_AGENT_DIR",
    "OMNISSIAH_API_KEY",
)


@dataclass(frozen=True)
class Launch:
    """A fully-resolved launch: argv + env. Immutable; golden-testable."""

    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...]

    @property
    def env_dict(self) -> dict[str, str]:
        return dict(self.env)


#: The default PATH for a session subprocess (the standard system search
#: path). One constant so the browser children and pi see the same PATH.
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def build_launch(
    *,
    node_bin: str,
    cli_js: str,
    session_dir: str,
    session_id: str | None = None,
    session_file: str | None = None,
    extension_paths: tuple[str, ...],
    home: str,
    user: str,
    agent_dir: str,
    omnissiah_api_key: str,
    exa_api_key: str | None,
    web_cache_root: str,
    gen_base_url: str | None = None,
    browser_cdp_url: str | None = None,
    path: str = DEFAULT_PATH,
    lang: str = "C.UTF-8",
    strict: bool = False,
    strict_system_path: str | None = None,
) -> Launch:
    """Build the exact launch line for a spawn, respawn, or probe.
    ``session_id`` (first spawn) and ``session_file`` (respawn/probe) are
    mutually exclusive and exactly one must be given.

    ``strict`` pins the session to the read-only tool allowlist with no
    search extension and no EXA/web-cache/gen/browser env; ``strict_system_path``
    is the absolute path of that config version's STRICT_SYSTEM.md (the
    replacement system prompt). The coupling is fail-closed: strict
    without the prompt path, the path without strict, a path that does not
    name STRICT_SYSTEM.md, or any extension on a strict line is a
    ValueError — the boundary lives here, in one place. ``gen_base_url``
    (the panel machine gen surface) rides the env for the toolkit's gen
    CLI: non-strict only, absent when None (media gen disabled).
    ``browser_cdp_url`` is THIS session's browser endpoint (loopback, per-slot
    port) — the agent's only way to name a browser, so a session can never
    reach another session's. Non-strict only; absent when the session has no
    browser."""
    if (session_id is None) == (session_file is None):
        raise ValueError("exactly one of session_id / session_file is required")
    if strict and strict_system_path is None:
        raise ValueError("a strict launch requires strict_system_path")
    if strict and os.path.basename(strict_system_path) != STRICT_SYSTEM_NAME:
        raise ValueError(
            f"strict_system_path must name {STRICT_SYSTEM_NAME}: {strict_system_path}"
        )
    if not strict and strict_system_path is not None:
        raise ValueError("strict_system_path is a strict-session mechanism")
    if strict and extension_paths:
        raise ValueError(
            f"a strict launch loads no extensions: {extension_paths}"
        )

    argv: list[str] = [node_bin, cli_js, *LAUNCH_FLAGS, "--session-dir", session_dir]
    if session_id is not None:
        argv += ["--session-id", session_id]
    else:
        assert session_file is not None
        argv += ["--session", session_file]
    if strict:
        assert strict_system_path is not None
        argv += ["--tools", ",".join(STRICT_TOOLS)]
        argv += ["--exclude-tools", ",".join(STRICT_EXCLUDE_TOOLS)]
        argv += ["--system-prompt", strict_system_path]
    for ext in extension_paths:
        argv += ["-e", ext]

    env: list[tuple[str, str]] = [
        ("PATH", path),
        ("HOME", home),
        ("USER", user),
        ("LANG", lang),
        ("PI_CODING_AGENT_DIR", agent_dir),
        ("OMNISSIAH_API_KEY", omnissiah_api_key),
    ]
    if not strict:
        if exa_api_key is not None:
            env.append(("EXA_API_KEY", exa_api_key))
        env.append(("PI_WEB_ACCESS_CACHE_ROOT", web_cache_root))
        if gen_base_url is not None:
            env.append(("SERVITOR_GEN_BASE_URL", gen_base_url))
        if browser_cdp_url is not None:
            env.append(("SERVITOR_BROWSER_CDP_URL", browser_cdp_url))

    # the allowlist is closed: nothing else, ever (a strict launch is the
    # allowlist minus the web-extension keys and the gen surface)
    keys = [k for k, _ in env]
    assert all(k in ENV_ALLOWLIST for k in keys), keys
    assert not (set(keys) & set(FORBIDDEN_ENV)), set(keys) & set(FORBIDDEN_ENV)
    if strict:
        assert not (set(keys) & set(STRICT_ENV_DROPS)), keys
    for forbidden in SESSION_FORBIDDEN_ARGV:
        assert forbidden not in argv, forbidden

    return Launch(argv=tuple(argv), env=tuple(env))


def build_namer_launch(
    *,
    node_bin: str,
    cli_js: str,
    home: str,
    user: str,
    agent_dir: str,
    omnissiah_api_key: str,
    path: str = DEFAULT_PATH,
    lang: str = "C.UTF-8",
) -> Launch:
    """The namer's line: ``NAMER_FLAGS`` + the namer's own
    ``--system-prompt`` (the config lower's SYSTEM.md never rides the call)
    + the closed env set, the key env-only like every pi process.
    ``agent_dir`` is the named session's OWN agent dir — the writable
    overlay its process lives in. The namer must get that, never the
    config lower: pi needs a WRITABLE agent dir (the settings lock, the
    catalog-refresh state), and the lower is read-only — pointed at it,
    the models file errors out and the call dies with "no models"."""
    argv: list[str] = [node_bin, cli_js, *NAMER_FLAGS, "--system-prompt", NAMER_SYSTEM_PROMPT]
    # the closed set IS NAMER_ENV_KEYS — the constant names the keys and
    # their order, this mapping only supplies the values; drift between the
    # two is an assert, not a test-only discovery
    values = {
        "PATH": path,
        "HOME": home,
        "USER": user,
        "LANG": lang,
        "PI_CODING_AGENT_DIR": agent_dir,
        "OMNISSIAH_API_KEY": omnissiah_api_key,
    }
    assert set(values) == set(NAMER_ENV_KEYS), set(values) ^ set(NAMER_ENV_KEYS)
    env: list[tuple[str, str]] = [(k, values[k]) for k in NAMER_ENV_KEYS]
    keys = [k for k, _ in env]
    assert all(k in ENV_ALLOWLIST for k in keys), keys
    assert not (set(keys) & set(FORBIDDEN_ENV)), set(keys) & set(FORBIDDEN_ENV)
    assert "--api-key" not in argv
    return Launch(argv=tuple(argv), env=tuple(env))
