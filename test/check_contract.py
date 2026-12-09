#!/usr/bin/env python3
"""Contract lint.

Asserts the interface contract before any runtime code exists:

1. **Env contract** — every env var the app reads is named in
   `.env.example`; the file is the complete record of the host `.env`,
   so its name set equals ``app.env.ENV_NAMES`` plus
   ``HOST_DEPLOY_ENV_NAMES`` (host deploy scripts + image build —
   never the app; asserted disjoint). App code reads env only through
   ``app/env.py`` (AST scan). Test code reads only contracted names
   plus ``app.env.TEST_SCOPED_ENV_NAMES`` (suite-internal state; asserted
   disjoint from the contracted set) — AST scan, so an off-contract
   read in ``test/`` (e.g. a renamed ghost name) goes RED, not silent.
2. **Nothing hardcodes an address/port/path** — no IPv4 literals
   anywhere in ``app/`` or ``deploy/`` code; no loopback/any-address
   literal in ``app/`` (the bind comes from env even for loopback dev);
   the portcullis route file references the VM via placeholders, no
   literal port.
3. **Deploy heredoc safety** — an unquoted ``<<WORD`` body is expanded
   by the WRITING shell, so it must carry no command substitution (a
   backtick or an unescaped ``$( ``): a bare interpreter at write time
   inherits the operator's tty and hangs the build behind an
   interactive prompt. Quoted ``<<'WORD'`` bodies are literal.
4. **Contract file parses** — the portcullis
   route yml loads as YAML with the expected shape (one router, the
   servitor hostname, the auth-chain middleware, the servitor-edge
   credential middleware, the SSE flush
   setting, and the absence of the dead readTimeout key).
5. **Agent-config sanity** — models.json: literal baseUrl (``$VAR`` is
   NOT interpolated), ``apiKey: "$OMNISSIAH_API_KEY"`` (env-only key),
   image-capable model declared, every model declares its token limits,
   and settings.json pins the default model to ``omnissiah:default`` (an
   unpinned default would move with the file's order); no ``auth.json``/``models-store.json``
   (a stale stored credential would silently beat the env var); no
   context-file names; SYSTEM.md carries the config-gate marker.
6. **Global event contract** — the app-wide stream carries exactly
   ``GLOBAL_EVENTS`` (``app/lifecycle.py``), and the UI's ``subscribeGlobal``
   names list (``ui/src/api.ts``) is its other half: every emitted kind is
   subscribed, and the UI subscribes to no kind that is never emitted (the
   transport's ``gap`` resync signal excepted). The halves live in different
   languages — a rename is a silent "the list lags" bug without this.

Exit 0 = green. Run: `make check` (stdlib + PyYAML from the venv).
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

FAILURES: list[str] = []
CHECKS = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {label}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)
    if not ok:
        FAILURES.append(label + (f" — {detail}" if detail else ""))


def fail(label: str, detail: str = "") -> None:
    check(False, label, detail)


def env_example_names() -> list[str]:
    names = []
    for line in (REPO / ".env.example").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m:
            names.append(m.group(1))
    return names


def env_read_sites(paths: list[Path]) -> tuple[set[str], dict[str, list[str]]]:
    """AST-scan ``paths`` for env var reads; return (names, name -> locations).

    Catches ``os.environ["X"]``, ``os.getenv("X")``, ``os.environ.get("X")``
    with a constant name. Non-constant reads are invisible to the scan — the
    only ones are the operator-named credential envs (the CLI's
    ``--api-key-env`` / ``--exa-key-env``) read in ``app/main.py`` and
    ``app/doctor.py``: their names are passed in at invocation, so they are
    deliberately not contracted here.
    """
    names: set[str] = set()
    sites: dict[str, list[str]] = {}

    def add(name: str, path: Path, lineno: int) -> None:
        names.add(name)
        sites.setdefault(name, []).append(f"{path.relative_to(REPO)}:{lineno}")

    for path in paths:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Subscript):
                # os.environ["X"]
                v = node.value
                if (
                    isinstance(v, ast.Attribute)
                    and v.attr == "environ"
                    and isinstance(v.value, ast.Name)
                    and v.value.id == "os"
                    and isinstance(node.slice, ast.Constant)
                ):
                    add(str(node.slice.value), path, node.lineno)
            elif isinstance(node, ast.Call):
                func = node.func
                # os.getenv("X") / os.environ.get("X")
                target = None
                if isinstance(func, ast.Attribute) and func.attr == "getenv":
                    target = (
                        isinstance(func.value, ast.Name) and func.value.id == "os"
                    )
                elif (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "environ"
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "os"
                ):
                    target = True
                if target and node.args and isinstance(node.args[0], ast.Constant):
                    add(str(node.args[0].value), path, node.lineno)
    return names, sites


def env_reads_in_app() -> set[str]:
    """AST-scan app/ for env var reads; return the set of names read."""
    names, sites = env_read_sites(sorted((REPO / "app").rglob("*.py")))
    # app/env.py is the one sanctioned reader; anywhere else is a violation
    direct_env_files = sorted(
        site
        for site_list in sites.values()
        for site in site_list
        if not site.startswith("app/env.py:")
    )
    if direct_env_files:
        fail(
            "no env reads outside app/env.py",
            "found in " + ", ".join(direct_env_files),
        )
    return names


def code_files() -> list[Path]:
    out = []
    for d in ("app", "deploy"):
        base = REPO / d
        for pattern in ("*.py", "*.sh", "*.yml", "*.yaml", "*.go"):
            out.extend(base.rglob(pattern))
    return sorted(out)


IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
HEREDOC_START_RE = re.compile(r"<<(-?)(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def unquoted_heredoc_bodies(path: Path) -> list[list[tuple[int, str]]]:
    """Bodies of UNQUOTED-delimiter heredocs in a shell script, as
    (lineno, line) lists. An unquoted ``<<WORD`` body is expanded by the
    writing shell (parameter + command substitution, as in double quotes);
    a quoted ``<<'WORD'`` body is literal. Comment lines never start a
    heredoc in this repo's style — the scripts keep them clear of ``<<``."""
    bodies: list[list[tuple[int, str]]] = []
    lines = path.read_text().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = HEREDOC_START_RE.search(line)
        if m and not m.group(2) and not line.lstrip().startswith("#"):
            dash, delim = m.group(1), m.group(3)
            i += 1
            body: list[tuple[int, str]] = []
            while i < len(lines):
                candidate = lines[i].lstrip("\t") if dash else lines[i]
                if candidate.strip() == delim:
                    break
                body.append((i + 1, lines[i]))
                i += 1
            bodies.append(body)
        i += 1
    return bodies


def str_tuple(tree: ast.Module, name: str) -> tuple[str, ...]:
    """A module-level ``NAME: tuple[str, ...] = (...)`` of string literals, read
    as AST — this lint never imports runtime code."""
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and isinstance(node.value, (ast.Tuple, ast.List))
        ):
            targets = (
                [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            )
            if any(
                isinstance(t, ast.Name) and t.id == name for t in targets
            ):
                return tuple(
                    el.value
                    for el in node.value.elts
                    if isinstance(el, ast.Constant) and isinstance(el.value, str)
                )
    return ()


def main() -> int:
    import yaml  # PyYAML — in the venv (`make venv`)

    print("servitor contract check")

    # --- 1. env contract -------------------------------------------------
    print("\n[1] env contract")
    example_names = env_example_names()
    dupes = {n for n in example_names if example_names.count(n) > 1}
    check(not dupes, "no duplicate names in .env.example", str(sorted(dupes)))

    from app.env import (  # noqa: E402
        ENV_NAMES,
        HOST_DEPLOY_ENV_NAMES,
        TEST_SCOPED_ENV_NAMES,
    )
    from app.iso.layout import CONTEXT_FILE_NAMES  # noqa: E402

    deploy_only = set(HOST_DEPLOY_ENV_NAMES)
    check(
        set(ENV_NAMES) & deploy_only == set(),
        "app.env.HOST_DEPLOY_ENV_NAMES is disjoint from ENV_NAMES",
        str(sorted(set(ENV_NAMES) & deploy_only)),
    )
    contracted = set(ENV_NAMES) | deploy_only
    check(
        contracted == set(example_names),
        "app.env.ENV_NAMES + HOST_DEPLOY_ENV_NAMES == .env.example names",
        f"only-in-code={sorted(contracted - set(example_names))} "
        f"only-in-example={sorted(set(example_names) - contracted)}",
    )

    read_names = env_reads_in_app()
    check(
        read_names <= set(ENV_NAMES),
        "every env var read in app/ is in the contract",
        str(sorted(read_names - set(ENV_NAMES))),
    )

    # test/ may read contracted names plus the suite-scoped set — anything
    # else is an off-contract (ghost) name: a renamed .env line would be
    # silently ignored by the suites, exactly like a renamed app read would
    test_scoped = set(TEST_SCOPED_ENV_NAMES)
    check(
        test_scoped & (set(ENV_NAMES) | deploy_only) == set(),
        "app.env.TEST_SCOPED_ENV_NAMES is disjoint from the contracted set",
        str(sorted(test_scoped & (set(ENV_NAMES) | deploy_only))),
    )
    test_read_names, test_read_sites = env_read_sites(
        sorted((REPO / "test").rglob("*.py"))
    )
    ghost = test_read_names - contracted - test_scoped
    check(
        not ghost,
        "every env var read in test/ is contracted or test-scoped",
        "; ".join(
            f"{n} ({', '.join(test_read_sites[n][:3])})" for n in sorted(ghost)
        ),
    )

    # --- 2. no hardcoded address/port/path --------------------------------
    print("\n[2] no hardcoded address/port/path")
    ip_hits = []
    for path in code_files():
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if IPV4_RE.search(line):
                ip_hits.append(f"{path.relative_to(REPO)}:{i}: {line.strip()[:80]}")
    check(not ip_hits, "no IPv4 literals in app/ or deploy/", "; ".join(ip_hits[:5]))

    app_blob = "\n".join(
        p.read_text() for p in sorted((REPO / "app").rglob("*.py"))
    )
    for bad in ("127.0.0.1", "0.0.0.0", "localhost", "/var/lib/servitor"):
        check(
            bad not in app_blob,
            f"app/ contains no {bad!r} literal (env-only)",
        )

    # route file: placeholders only, no literal port
    route_raw = (REPO / "deploy" / "portcullis" / "traefik-dynamic" / "servitor.yml").read_text()
    route = yaml.safe_load(route_raw)
    routers = route["http"]["routers"]
    check(len(routers) == 1, "route file: exactly one router")
    router = next(iter(routers.values()))
    check(
        "Host(`servitor.pietrasik.top`)" in router.get("rule", ""),
        "route rule is the servitor hostname",
    )
    check(
        "auth-chain@file" in router.get("middlewares", []),
        "route uses the auth-chain middleware (the user gate)",
    )
    check(
        "servitor-edge@file" in router.get("middlewares", []),
        "route uses the servitor-edge credential middleware "
        "(the app re-verifies X-Servitor-Edge-Key on every route)",
    )
    lb = route["http"]["services"]["servitor"]["loadBalancer"]
    urls = [s["url"] for s in lb.get("servers", [])]
    check(
        len(urls) == 1 and "VM_INGRESS_IP" in urls[0],
        "route targets the VM via placeholder (substituted at merge)",
        str(urls),
    )
    check(
        not re.search(r":\d+", urls[0] if urls else ""),
        "route URL has no literal port",
        urls[0] if urls else "",
    )
    check(
        lb.get("responseForwarding", {}).get("flushInterval") in ("100ms", 100),
        "route sets responseForwarding.flushInterval (SSE, no buffering)",
    )
    check(
        "readTimeout" not in lb,
        "route has no readTimeout key (not a Traefik v3 loadBalancer field — "
        "silently ignored; the no-cut contract rides the v3 defaults)",
    )

    # --- 3. deploy heredoc safety ------------------------------------------
    print("\n[3] deploy heredoc safety")
    # Unquoted <<WORD bodies are expanded by the WRITING shell (that is how
    # ${SERVITOR_PI_VERSION} reaches chroot-setup.sh): a backtick or an
    # unescaped $( ) in the body runs a command at cat-time. A bare
    # interpreter there inherits the operator's tty and hangs the build
    # behind an interactive prompt (2026-11: `python` in a comment). The
    # contract for literal shell text in those bodies is escaping (\$(, \`)
    # — the chroot-setup script's own variables already ride it.
    heredoc_hits: list[str] = []
    for path in sorted((REPO / "deploy").rglob("*.sh")):
        for body in unquoted_heredoc_bodies(path):
            for lineno, line in body:
                for k, ch in enumerate(line):
                    if ch == "`" and (k == 0 or line[k - 1] != "\\"):
                        heredoc_hits.append(
                            f"{path.relative_to(REPO)}:{lineno}: {line.strip()[:80]}"
                        )
                    if line[k : k + 2] == "$(" and (k == 0 or line[k - 1] != "\\"):
                        heredoc_hits.append(
                            f"{path.relative_to(REPO)}:{lineno}: {line.strip()[:80]}"
                        )
    check(
        not heredoc_hits,
        "unquoted heredoc bodies in deploy/ carry no command substitution "
        "(a bare interpreter at write time hangs the build on the operator's tty)",
        "; ".join(sorted(set(heredoc_hits))[:5]),
    )

    # --- 4. contract file + agent-config sanity -----------------------------
    print("\n[4] agent-config sanity")
    ac = REPO / "agent-config"
    models = json.loads((ac / "models.json").read_text())
    providers = models.get("providers", {})
    check(len(providers) >= 1, "models.json declares at least one provider")
    for pid, prov in providers.items():
        base = prov.get("baseUrl", "")
        check(
            "$" not in base,
            f"provider {pid}: baseUrl is literal ($VAR is NOT interpolated)",
            base,
        )
        check(
            prov.get("api") == "openai-completions",
            f"provider {pid}: api is openai-completions",
        )
        check(
            prov.get("apiKey") == "$OMNISSIAH_API_KEY",
            f"provider {pid}: apiKey is $OMNISSIAH_API_KEY (env-only, never on disk)",
            str(prov.get("apiKey")),
        )
        model_ids = [m["id"] for m in prov.get("models", [])]
        image_models = [
            m["id"] for m in prov.get("models", []) if "image" in m.get("input", [])
        ]
        check(bool(model_ids), f"provider {pid}: declares models", str(model_ids))
        check(
            bool(image_models),
            f"provider {pid}: an image-capable model is declared (binder workflow)",
            str(image_models),
        )

    bad_files = [
        p for p in ac.rglob("*") if p.name in ("auth.json", "models-store.json")
    ]
    check(
        not bad_files,
        "no auth.json / models-store.json in agent-config (stored creds would "
        "silently beat the env var)",
        str(bad_files),
    )
    ctx_files = [
        p
        for p in list(ac.rglob("*")) + list((REPO / "app").rglob("*"))
        if p.name in CONTEXT_FILE_NAMES
    ]
    check(
        not ctx_files,
        f"no context-file names in agent-config/ or app/ ({', '.join(CONTEXT_FILE_NAMES)})",
        str(ctx_files),
    )
    system_md = (ac / "SYSTEM.md").read_text()
    check(
        "[servitor-config v1]" in system_md,
        "SYSTEM.md carries the config-gate marker [servitor-config v1]",
    )
    check(
        "outbox/" in system_md and "inbox/" in system_md and "lib/" in system_md,
        "SYSTEM.md documents the inbox/outbox/lib layout",
    )
    # --- the capability catalogue ---------------------------------------- #
    launch_tree = ast.parse((REPO / "app" / "rpc" / "launch.py").read_text())
    env_grantable = set(str_tuple(launch_tree, "GRANTABLE_ENV_KEYS"))
    flags = str_tuple(launch_tree, "LAUNCH_FLAGS")
    forbidden = str_tuple(launch_tree, "SESSION_FORBIDDEN_ARGV")
    check(
        {"--no-approve", "--no-context-files", "--no-extensions",
         "--no-skills", "--no-prompt-templates"} <= set(flags),
        "LAUNCH_FLAGS closes discovery on every session line",
        str(flags),
    )
    check(
        {"--approve", "--api-key"} <= set(forbidden),
        "SESSION_FORBIDDEN_ARGV forbids --approve/--api-key",
        str(forbidden),
    )

    caps_path = ac / "capabilities.json"
    check(
        caps_path.is_file(),
        "capabilities.json present — the catalogue ships with the config",
    )
    READ_ONLY_BUILTINS = {"read", "grep", "find", "ls"}
    ATOM_KEYS = {"id", "title", "group", "doc", "tools", "extensions",
                 "builtins", "skills", "env", "requires", "browser", "mount_lib"}
    PRESET_KEYS = {"id", "title", "doc", "tools", "capabilities", "prompt",
                   "origin"}
    EXTENSION_KEYS = {"web-access", "write-prose"}
    BUILTINS = {"builtin:mcp", "builtin:codemode", "builtin:tool-search"}
    if caps_path.is_file():
        cat = json.loads(caps_path.read_text())
        atoms = {a.get("id"): a for a in cat.get("capabilities", [])}
        check(
            "builtin:mcp" in (atoms.get("mcp", {}).get("builtins") or []),
            "the mcp atom wires builtin:mcp — an atom whose meaning is "
            "code must declare the code it turns on",
            str(atoms.get("mcp", {}).get("builtins")),
        )
        check(
            len(atoms) == len(cat.get("capabilities", [])) and atoms
            and all(atoms),
            "capability ids are unique and non-empty",
            f"{len(cat.get('capabilities', []))} declared, {len(atoms)} unique",
        )
        bad = sorted({k for a in atoms.values() for k in a} - ATOM_KEYS)
        check(
            not bad,
            "every capability field is one the interpreter implements",
            str(bad),
        )
        bad_env = sorted({k for a in atoms.values() for k in a.get("env", [])}
                         - env_grantable)
        check(
            not bad_env,
            "no capability names an env key outside launch.GRANTABLE_ENV_KEYS",
            str(bad_env),
        )
        bad_req = sorted(
            f"{a.get('id')}->{d}"
            for a in atoms.values()
            for d in a.get("requires", [])
            if d not in atoms
        )
        check(
            not bad_req,
            "every requires entry names a capability the catalogue declares",
            str(bad_req),
        )
        bad_ext = sorted({e for a in atoms.values() for e in a.get("extensions", [])}
                         - EXTENSION_KEYS)
        bad_bin = sorted({b for a in atoms.values() for b in a.get("builtins", [])}
                         - BUILTINS)
        check(not bad_ext and not bad_bin,
              "every named extension is one the install paths feed (-e) or a "
              "pi built-in the flag can name",
              f"ext={bad_ext} builtin={bad_bin}")
        bad_tools = sorted(
            [cid for cid, a in atoms.items()
             if not isinstance(a.get("tools", []), list)]
            + [f"{cid}: {t!r}" for cid, a in atoms.items()
               if isinstance(a.get("tools", []), list)
               for t in a.get("tools", []) if not isinstance(t, str)]
        )
        check(not bad_tools, "every tool list is a list of strings",
              str(bad_tools))
        skills = sorted({s for a in atoms.values() for s in a.get("skills", [])})
        missing = [s for s in skills
                   if s != Path(s).name or not (ac / "skills" / s).is_dir()]
        check(
            not missing,
            "every skill a capability names is a directory the config ships",
            str(missing),
        )
        prompts = sorted({p.get("prompt") for p in cat.get("presets", [])
                          if p.get("prompt")})
        no_marker = [p for p in prompts
                     if not (ac / p).is_file() or "[servitor-config v1]"
                     not in (ac / p).read_text()]
        check(
            not no_marker,
            "every preset prompt ships with the config and carries the "
            "config-gate marker",
            str(no_marker),
        )
        presets = {p.get("id"): p for p in cat.get("presets", [])}
        check(len(presets) == len(cat.get("presets", [])) and {"normal", "strict"} <= set(presets),
              "preset ids are unique and the shipped set has normal + strict",
              str(sorted(presets)))
        unknown = sorted({c for p in presets.values()
                          for c in p.get("capabilities", []) if c not in atoms})
        check(not unknown, "every preset capability exists in the catalogue",
              str(unknown))
        bad_shape = sorted(
            p["id"] for p in cat.get("presets", [])
            if set(p) - PRESET_KEYS or p.get("tools", None) not in (None, "*")
            or not isinstance(p.get("capabilities"), list)
        )
        check(
            not bad_shape,
            "preset shape: known fields only, and tools is null (derive) or "
            "'*' (inherit the config's defaultTools)",
            str(bad_shape),
        )

        def closure(ids: list[str]) -> set[str]:
            seen: set[str] = set()
            stack = list(ids)
            while stack:
                cid = stack.pop()
                if cid in seen or cid not in atoms:
                    continue
                seen.add(cid)
                stack.extend(atoms[cid].get("requires", []))
            return seen

        broken = []
        for pid, p in presets.items():
            got = closure(p.get("capabilities", []))
            tools = {t for c in got for t in atoms[c].get("tools", [])}
            wants_browser = any(atoms[c].get("browser") for c in got)
            if wants_browser and not any(
                "bash" in atoms[c].get("tools", []) for c in got
            ):
                broken.append(f"{pid}: browser without bash")
            if tools and tools <= READ_ONLY_BUILTINS and not p.get("prompt"):
                broken.append(f"{pid}: read-only without a prompt")
        check(
            not broken,
            "a preset that drives a browser has the shell it needs, and a "
            "read-only preset carries its own prompt",
            str(broken),
        )
        strict = presets.get("strict", {})
        strict_tools = {t for c in closure(strict.get("capabilities", []))
                        for t in atoms[c].get("tools", [])}
        check(
            bool(strict_tools) and strict_tools <= READ_ONLY_BUILTINS
            and strict.get("prompt") == "STRICT_SYSTEM.md",
            "the shipped strict preset is a non-empty subset of the read-only "
            "pi builtins with STRICT_SYSTEM.md as its replacement prompt",
            f"{sorted(strict_tools)} prompt={strict.get('prompt')!r}",
        )

    strict_md_path = ac / "STRICT_SYSTEM.md"
    check(
        strict_md_path.is_file(),
        "STRICT_SYSTEM.md present (the strict session's replacement prompt, "
        "synced with the config)",
    )
    if strict_md_path.is_file():
        check(
            "[servitor-config v1]" in strict_md_path.read_text(),
            "STRICT_SYSTEM.md carries the config-gate marker [servitor-config v1]",
        )

    settings = json.loads((ac / "settings.json").read_text())
    check(
        settings.get("defaultTools") == ["read", "bash", "edit", "write"],
        "settings.json: default tools only (codemode off)",
        str(settings.get("defaultTools")),
    )
    check(
        settings.get("compaction", {}).get("enabled") is True,
        "settings.json: compaction on",
    )

    dprov, did = settings.get("defaultProvider"), settings.get("defaultModel")
    check(
        dprov == "omnissiah" and did == "default",
        "settings.json pins the default model to omnissiah:default",
        f"defaultProvider={dprov!r} defaultModel={did!r}",
    )
    # pi needs both keys, and a pin naming nothing declared makes it fall
    # back to another model silently — this catches it
    pinned = [
        m.get("id")
        for m in providers.get(dprov, {}).get("models", [])
        if isinstance(m, dict)
    ]
    check(
        bool(dprov) and bool(did) and did in pinned,
        "the pinned default exists in models.json",
        f"{dprov}/{did} not declared (models: {pinned})",
    )
    # compaction reads each model's contextWindow; an omitted one gets pi's
    # 128k default and mis-compacts on a 250k endpoint. type() is int, not
    # isinstance: bool is an int subclass, and true would read as 1 token
    no_ctx = [
        f"{pid}/{m.get('id')}"
        for pid, prov in providers.items()
        for m in prov.get("models", [])
        if isinstance(m, dict)
        and (type(m.get("contextWindow")) is not int
             or type(m.get("maxTokens")) is not int)
    ]
    check(
        not no_ctx,
        "every model declares contextWindow + maxTokens (compaction math)",
        str(no_ctx),
    )

    # --- 5. global event contract (python <-> ui) ---------------------------
    print("\n[5] global event contract")
    # The app-wide stream carries exactly GLOBAL_EVENTS, and the UI's
    # subscribeGlobal list is the other half of the same contract — in a
    # second language, so nothing else would notice a rename: an emitted
    # kind nobody subscribes to is bytes burned on a metered phone, and a
    # subscribed name the backend never emits shows up only as "the list
    # lags". "gap" is the transport's resync signal (the ring evicted past
    # Last-Event-ID), not a feed kind — the one allowed extra.
    lc_tree = ast.parse((REPO / "app" / "lifecycle.py").read_text())
    kinds: set[str] = set()
    for node in ast.walk(lc_tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "GLOBAL_EVENTS" for t in node.targets
        ):
            kinds = {
                el.value
                for el in node.value.elts
                if isinstance(el, ast.Constant) and isinstance(el.value, str)
            }
    check(bool(kinds), "lifecycle.py: GLOBAL_EVENTS is a literal tuple of names")
    ui_src = (REPO / "ui" / "src" / "api.ts").read_text()
    fn = re.search(r"export function subscribeGlobal", ui_src)
    check(bool(fn), "ui/src/api.ts: subscribeGlobal found")
    names_block = (
        re.search(r"const names = \[(.*?)\];", ui_src[fn.start():], re.S) if fn else None
    )
    check(bool(names_block), "ui/src/api.ts: the subscribeGlobal names list")
    ui_names = (
        set(re.findall(r'"([A-Za-z0-9_]+)"', names_block.group(1)))
        if names_block
        else set()
    )
    check(
        kinds <= ui_names,
        "every GLOBAL_EVENTS kind is subscribed by the UI",
        "never received by the list: " + str(sorted(kinds - ui_names)),
    )
    extra = ui_names - kinds
    check(
        extra <= {"gap"},
        "the UI subscribes to no kind the backend never emits (gap excepted)",
        "dead or renamed: " + str(sorted(extra - {"gap"})),
    )

    # --- 6. the learning ledger ----------------------------------------------
    # The chain crosses languages (Node writer, Python reader), so names are
    # checked against the engine's own constants — a rename would slip past
    # any single test.
    print("\n[6] the learning ledger")
    from app.learn import LEDGER_DIR, LIB_DIR  # noqa: E402

    skill = REPO / "agent-config" / "skills" / "job-apply"
    writer = (skill / "scripts" / "learn.mjs").read_text()
    learn_doc = (skill / "references" / "learning.md").read_text()
    skill_doc = (skill / "SKILL.md").read_text()
    section = re.search(r"^## Learning\n(.*?)(?=^## )", skill_doc, re.S | re.M)
    check(bool(section), "SKILL.md has a Learning section")
    learning_prose = learn_doc + (section.group(1) if section else "")

    check(
        not (REPO / "lib" / "jobs" / "apply" / "learnings").exists(),
        "the repo ships no installed ledger (lib/jobs/apply/learnings is the app's)",
        "a repo-pushed file there collides with a live ledger on the next sync",
    )
    check(
        "merge" not in writer.lower() and "git " not in writer.lower(),
        "learn.mjs offers no promotion command (a human's tap is the only one)",
    )
    for bad in ("git commit", "make sync", "make pull", "learn.mjs merge", "references/learnings"):
        check(
            bad not in learning_prose,
            f"the learning docs never tell the agent to {bad!r}",
            "the learning loop has no human-side command: the Findings screen is the gate",
        )
    check(
        f"outbox/{LEDGER_DIR}" in writer,
        f"learn.mjs stages where the app reads (outbox/{LEDGER_DIR})",
    )
    check(
        LIB_DIR in writer and LIB_DIR in learning_prose,
        f"the installed ledger's path ({LIB_DIR}) is one name in the writer, the docs, and the app",
    )
    check(
        "learn.mjs add" in learning_prose and "STAGED" in writer,
        "the docs teach the one command, and the writer marks unaccepted facts",
    )
    learn_src = (REPO / "app" / "learn.py").read_text()
    check(
        'f"{self.state.lib}/{LIB_DIR}"' in learn_src,
        "the installed ledger is published into the library"
        " (the read-only bind every session sees)",
    )
    # the lib push is ADDITIVE: a repo deletion must not kill the store's link,
    # or every accepted note dies on the next sync
    push = (REPO / "deploy" / "sync.sh").read_text()
    check(
        "st.st_nlink <= 1" in push and "-type d -empty -delete" in push,
        "the lib push stays additive and spares a link the repo does not hold",
    )

    # --- summary ------------------------------------------------------------
    print(f"\n{CHECKS} checks, {len(FAILURES)} failures")
    if FAILURES:
        print("RED:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("make check: GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
