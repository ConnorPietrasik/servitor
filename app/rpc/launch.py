"""The launch line and env allowlist — ONE constant surface per process
class.

CI asserts the exact argv by this builder's golden output, plus the
conformance sentinel tests as a standing regression (an argv check alone
would not catch a future pi default change).

Two closed builders live here, and nothing else may mint a pi argv:

- ``build_launch`` — a SESSION's line (spawn/respawn/probe), the surface
  the agent runs on. It takes a ``CapabilityPlan`` (:mod:`app.caps`).
- ``build_namer_launch`` — the title namer (naming.py): a fork of the agent,
  not the session itself — ephemeral (``--no-session``), tool-less,
  extension-less. The session-line rules below exist to keep a SESSION
  whole; the namer is never whole and never persists, so its line is
  deliberately closed the other way: nothing loads, nothing warns.

Hard rules encoded here (session line):
- ``--no-approve`` always; ``--approve`` NEVER appears.
- exactly one session-dir mechanism: ``--session-dir``, identically at
  spawn/respawn/probe; NEVER ``PI_CODING_AGENT_SESSION_DIR``.
- first spawn ``--session-id <minted uuid>``; respawn/probe
  ``--session <recorded sessionFile>`` (captured verbatim from get_state).
- NEVER ``--api-key`` (the key rides env only), NEVER ``PI_OFFLINE``.
- MCP is off unless the plan grants it: ``--no-mcp`` plus the ``mcp__*``
  exclusion.
- env is an explicit allowlist: the plan names which keys ride.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.caps import CapabilityPlan

#: Fixed flags, in order (the order is part of the golden argv).
LAUNCH_FLAGS: tuple[str, ...] = (
    "--mode",
    "rpc",
    "--no-approve",
    "--no-context-files",
    "--no-extensions",
    "--no-skills",
    "--no-prompt-templates",
)

#: The preset value that means "emit no --tools at all": the config's
#: defaultTools then own the selection.
TOOL_INHERIT = "*"

MCP_EXCLUDE = "mcp__*"

#: Values that must never appear in a SESSION's argv (audit helpers for the
#: gates).
SESSION_FORBIDDEN_ARGV: tuple[str, ...] = (
    "--approve",
    "--api-key",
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

#: The env keys a capability atom may grant — the optional subset of the
#: allowlist that ``build_launch`` has a value slot for. The fixed keys
#: (PATH, HOME, …) ride every line and are never grantable; an atom naming
#: anything else is refused at catalogue load, not silently dropped here.
GRANTABLE_ENV_KEYS: tuple[str, ...] = (
    "EXA_API_KEY",
    "PI_WEB_ACCESS_CACHE_ROOT",
    "SERVITOR_GEN_BASE_URL",
    "SERVITOR_BROWSER_CDP_URL",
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
    plan: "CapabilityPlan",
    home: str,
    user: str,
    agent_dir: str,
    omnissiah_api_key: str,
    exa_api_key: str | None = None,
    web_cache_root: str | None = None,
    gen_base_url: str | None = None,
    browser_cdp_url: str | None = None,
    path: str = DEFAULT_PATH,
    lang: str = "C.UTF-8",
) -> Launch:
    """Build the exact launch line for a spawn, respawn, or probe.
    ``session_id`` (first spawn) and ``session_file`` (respawn/probe) are
    mutually exclusive and exactly one must be given.

    ``plan`` is the session's grant materialized against the config version
    it runs (:func:`app.caps.materialize`). The remaining values are what the
    granted env keys carry: a granted key with no value is absent."""
    if (session_id is None) == (session_file is None):
        raise ValueError("exactly one of session_id / session_file is required")
    if plan.tools is not None and not plan.tools:
        raise ValueError("an empty --tools allowlist would declare nothing; inherit instead")

    argv: list[str] = [node_bin, cli_js, *LAUNCH_FLAGS, "--session-dir", session_dir]
    if session_id is not None:
        argv += ["--session-id", session_id]
    else:
        assert session_file is not None
        argv += ["--session", session_file]
    if plan.tools is not None:
        argv += ["--tools", ",".join(plan.tools)]
    if plan.exclude_tools:
        argv += ["--exclude-tools", ",".join(plan.exclude_tools)]
    if plan.no_mcp:
        argv.append("--no-mcp")
    if plan.prompt_path:
        argv += ["--system-prompt", plan.prompt_path]
    for ext in plan.extensions:
        argv += ["-e", ext]
    for builtin in plan.builtins:
        argv += ["-e", builtin]
    for skill in plan.skills:
        argv += ["--skill", skill]

    env: list[tuple[str, str]] = [
        ("PATH", path),
        ("HOME", home),
        ("USER", user),
        ("LANG", lang),
        ("PI_CODING_AGENT_DIR", agent_dir),
        ("OMNISSIAH_API_KEY", omnissiah_api_key),
    ]
    # granted keys, in allowlist order — every granted key must have a
    # value slot here (GRANTABLE_ENV_KEYS closes the set at catalogue load)
    assert set(plan.env_grants) <= set(GRANTABLE_ENV_KEYS), plan.env_grants
    values = {
        "EXA_API_KEY": exa_api_key,
        "PI_WEB_ACCESS_CACHE_ROOT": web_cache_root,
        "SERVITOR_GEN_BASE_URL": gen_base_url,
        "SERVITOR_BROWSER_CDP_URL": browser_cdp_url,
    }
    for key in plan.env_grants:
        value = values.get(key)
        if value is not None:
            env.append((key, value))

    # the allowlist is closed
    keys = [k for k, _ in env]
    assert all(k in ENV_ALLOWLIST for k in keys), keys
    assert not (set(keys) & set(FORBIDDEN_ENV)), set(keys) & set(FORBIDDEN_ENV)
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
