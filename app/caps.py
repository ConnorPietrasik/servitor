"""The capability catalogue — where a capability becomes a mechanism.

``Capability`` (atom): one entry of ``capabilities.json``. ``Preset``: a
saved set of atom ids. ``Grant``: the resolution a registry row carries —
``materialize`` turns a grant + a config lower into a ``CapabilityPlan``,
and ``build_launch`` (:mod:`app.rpc.launch`) turns the plan into the line.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from app.rpc.launch import GRANTABLE_ENV_KEYS, MCP_EXCLUDE, TOOL_INHERIT

CATALOGUE_NAME = "capabilities.json"
#: skills live here under the config lower (the settings.json "skills" path)
SKILLS_DIR = "skills"

READ_ONLY_TOOLS: frozenset[str] = frozenset({"read", "grep", "find", "ls"})

#: catalogue extension names; the install dirs come from env
EXTENSION_KEYS: tuple[str, ...] = ("web-access", "write-prose")
BUILTIN_EXTENSIONS: tuple[str, ...] = (
    "builtin:mcp",
    "builtin:codemode",
    "builtin:tool-search",
)

_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_PRESET_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
#: an uppercase .md name at the config root
_PROMPT_RE = re.compile(r"^[A-Z][A-Z0-9_]*\.md$")
_SKILL_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

_ATOM_KEYS = frozenset(
    {"id", "title", "group", "doc", "tools", "extensions", "builtins",
     "skills", "env", "requires", "browser", "mount_lib"}
)
_PRESET_KEYS = frozenset(
    {"id", "title", "doc", "tools", "capabilities", "prompt", "origin"}
)
GROUPS: tuple[str, ...] = ("reach", "network", "knowledge")


def shipped_presets(lower: str) -> list[Preset]:
    """The shipped sets of ONE config version, in catalogue order."""
    return list(load(lower).presets.values())


def prompt_names(lower: str) -> list[str]:
    """The prompt file names this config version carries — the only ones a
    preset may name. SYSTEM.md is the config's own base prompt (what the
    null choice runs), never a prompt a set names on top of it."""
    try:
        with os.scandir(lower) as entries:
            names = [e.name for e in entries if e.is_file()]
    except OSError:
        return []
    return sorted(n for n in names
                  if _PROMPT_RE.match(n) and n != "SYSTEM.md")


def narrowest_read_only(catalogue: "Catalogue") -> Preset | None:
    """The least-granting shipped read-only preset, or None. Ranked by the
    CLOSURE size: a preset that declares fewer atoms but pulls in more via
    requires is not narrow."""
    best: Preset | None = None
    best_n = -1
    for p in catalogue.presets.values():
        try:
            atoms = catalogue.closure(p.capabilities)
        except CapabilityError:
            continue
        tools = {t for a in atoms for t in a.tools}
        if not tools or not tools <= READ_ONLY_TOOLS:
            continue
        if best is None or len(atoms) < best_n:
            best, best_n = p, len(atoms)
    return best


def widest_preset(catalogue: Catalogue, *, allow_browser: bool = False) -> Preset | None:
    """The widest shipped preset; browser-granting ones are skipped
    unless asked."""
    best: Preset | None = None
    best_n = -1
    for preset in catalogue.presets.values():
        atoms = catalogue.closure(preset.capabilities)
        if any(a.browser for a in atoms) and not allow_browser:
            continue
        if len(atoms) > best_n:
            best, best_n = preset, len(atoms)
    return best


class CapabilityError(ValueError):
    """A catalogue, preset, or grant that cannot be honoured."""


class ConfigUnavailable(CapabilityError):
    """The config version itself cannot honour the grant — catalogue missing
    or malformed, a named prompt or skill absent, no preset to fall back on.
    A server-side gap: the API maps it to 503, never to a client's 400."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:12]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _strings(raw: dict, key: str, where: str, *, allow_empty: bool = True) -> tuple[str, ...]:
    """One list-of-strings field."""
    if key not in raw:
        return ()
    value = raw[key]
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise CapabilityError(f"{where}: {key} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise CapabilityError(f"{where}: {key} holds a non-string entry")
        out.append(item)
    if not out and not allow_empty:
        raise CapabilityError(f"{where}: {key} is empty")
    return tuple(out)


def _flag(raw: dict, key: str, where: str) -> bool:
    value = raw.get(key, False)
    if not isinstance(value, bool):
        raise CapabilityError(f"{where}: {key} must be true or false")
    return value


@dataclass(frozen=True)
class Capability:
    id: str
    title: str
    group: str
    doc: str
    tools: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    builtins: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    browser: bool = False
    mount_lib: bool = False

    @staticmethod
    def from_json(raw: dict) -> "Capability":
        where = f"capability {raw.get('id')!r}"
        unknown = set(raw) - _ATOM_KEYS
        if unknown:
            raise CapabilityError(f"{where}: unknown field(s) {sorted(unknown)}")
        cid = raw.get("id")
        if not isinstance(cid, str) or not _ID_RE.match(cid):
            raise CapabilityError(f"{where}: id must match {_ID_RE.pattern}")
        group = raw.get("group")
        if group not in GROUPS:
            raise CapabilityError(f"{where}: group must be one of {GROUPS}")
        for key in ("title", "doc"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise CapabilityError(f"{where}: {key} is required")
        for key, allowed in (
            ("extensions", EXTENSION_KEYS),
            ("builtins", BUILTIN_EXTENSIONS),
        ):
            for name in _strings(raw, key, where):
                if name not in allowed:
                    raise CapabilityError(
                        f"{where}: {key} names {name!r}; this build implements "
                        f"{sorted(allowed)}"
                    )
        for name in _strings(raw, "skills", where):
            if not _SKILL_RE.match(name):
                raise CapabilityError(f"{where}: skill name {name!r} is not a dir name")
        env = _strings(raw, "env", where)
        for key in env:
            if key not in GRANTABLE_ENV_KEYS:
                raise CapabilityError(
                    f"{where}: env key {key!r} is outside the closed allowlist"
                )
        for tool in _strings(raw, "tools", where):
            if not re.match(r"^[A-Za-z0-9_]+$", tool):
                raise CapabilityError(f"{where}: tool name {tool!r} is malformed")
        requires = _strings(raw, "requires", where)
        if cid in requires:
            raise CapabilityError(f"{where}: requires itself")
        return Capability(
            id=cid,
            title=raw["title"],
            group=group,
            doc=raw["doc"],
            tools=_strings(raw, "tools", where),
            extensions=_strings(raw, "extensions", where),
            builtins=_strings(raw, "builtins", where),
            skills=_strings(raw, "skills", where),
            env=env,
            requires=requires,
            browser=_flag(raw, "browser", where),
            mount_lib=_flag(raw, "mount_lib", where),
        )


@dataclass(frozen=True)
class Preset:
    """A saved combination of atom ids."""

    id: str
    title: str
    doc: str
    capabilities: tuple[str, ...]
    tools: str | None = None  # TOOL_INHERIT, or None = derive the allowlist
    prompt: str | None = None
    origin: str = "repo"

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "doc": self.doc,
            "tools": self.tools,
            "capabilities": list(self.capabilities),
            "prompt": self.prompt,
            "origin": self.origin,
        }

    @staticmethod
    def from_json(raw: dict) -> "Preset":
        where = f"preset {raw.get('id')!r}"
        unknown = set(raw) - _PRESET_KEYS
        if unknown:
            raise CapabilityError(f"{where}: unknown field(s) {sorted(unknown)}")
        pid = raw.get("id")
        if not isinstance(pid, str) or not _PRESET_ID_RE.match(pid):
            raise CapabilityError(f"{where}: id must match {_PRESET_ID_RE.pattern}")
        for key in ("title", "doc"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise CapabilityError(f"{where}: {key} is required")
        caps = _strings(raw, "capabilities", where, allow_empty=False)
        tools = raw.get("tools")
        if tools is not None and tools != TOOL_INHERIT:
            raise CapabilityError(
                f"{where}: tools must be null or {TOOL_INHERIT!r}"
            )
        prompt = raw.get("prompt")
        if prompt is not None and (
            not isinstance(prompt, str) or not _PROMPT_RE.match(prompt)
        ):
            raise CapabilityError(
                f"{where}: prompt must be null or a name matching {_PROMPT_RE.pattern}"
            )
        origin = raw.get("origin", "repo")
        if origin not in ("repo", "human"):
            raise CapabilityError(f"{where}: origin must be 'repo' or 'human'")
        return Preset(
            id=pid, title=raw["title"], doc=raw["doc"], capabilities=caps,
            tools=tools, prompt=prompt, origin=origin,
        )

    @property
    def sha(self) -> str:
        body = self.to_json()
        body.pop("origin")
        return _digest(_canonical(body))


@dataclass(frozen=True)
class Catalogue:
    """One config version's vocabulary + shipped presets."""

    sha: str
    capabilities: dict[str, Capability]
    presets: dict[str, Preset]

    def require(self, cap_id: str) -> Capability:
        try:
            return self.capabilities[cap_id]
        except KeyError:
            raise CapabilityError(
                f"capability {cap_id!r} is not in this config version's catalogue"
            ) from None

    def closure(self, ids: Iterable[str]) -> tuple[Capability, ...]:
        """The named atoms, in catalogue order. Every ``requires`` entry
        must itself be named: closure VERIFIES the set is complete, it
        never expands — a missing dependency is a refusal, not an
        auto-grant."""
        wanted = set(ids)
        for cid in sorted(wanted):
            atom = self.require(cid)
            for dep in atom.requires:
                if dep not in wanted:
                    raise CapabilityError(
                        f"capability {cid!r} requires {dep!r}: add it to the set"
                    )
        return tuple(a for cid, a in self.capabilities.items() if cid in wanted)

    def validate_preset(self, preset: Preset) -> None:
        """The preset rules against this catalogue's atoms."""
        check_preset(self.capabilities, preset)

    def groups(self) -> list[tuple[str, list[Capability]]]:
        return [(g, [a for a in self.capabilities.values() if a.group == g])
                for g in GROUPS]


def check_preset(atoms: Mapping[str, Capability], preset: Preset) -> None:
    """The preset rules, over any atom table."""
    wanted = set(preset.capabilities)
    for cid in sorted(wanted):
        if cid not in atoms:
            raise CapabilityError(
                f"preset {preset.id!r}: capability {cid!r} is not in this config "
                "version's catalogue"
            )
        for dep in atoms[cid].requires:
            if dep not in wanted:
                raise CapabilityError(
                    f"preset {preset.id!r}: capability {cid!r} requires {dep!r}"
                )
    fake_atoms = {cid: atoms[cid] for cid in wanted}
    check_surface(fake_atoms, preset.tools, preset.prompt, f"preset {preset.id!r}")


def check_surface(
    atoms: Mapping[str, Capability],
    tools: str | None,
    prompt: str | None,
    where: str,
) -> None:
    """A read-only allowlist carries its own prompt; a browser comes with the
    shell that drives it."""
    derived = sorted({t for a in atoms.values() for t in a.tools})
    if tools != TOOL_INHERIT:
        if not derived:
            raise CapabilityError(
                f"{where} derives an empty --tools allowlist: grant a "
                "capability that declares a tool"
            )
        if set(derived) <= READ_ONLY_TOOLS and not prompt:
            raise CapabilityError(
                f"{where} is read-only ({derived}) but carries no prompt: the "
                "config's SYSTEM.md describes editing, writing, and the web, "
                "which this session cannot do"
            )
    # the shell rule is about the TOOL, not an atom's id: any atom in the
    # closure that declares bash satisfies it
    if any(a.browser for a in atoms.values()) and not any(
        "bash" in a.tools for a in atoms.values()
    ):
        raise CapabilityError(f"{where} grants a browser without the shell that drives it")


#: path -> ((mtime_ns, ctime_ns, size), catalogue). ctime is in the key
#: because it moves on ANY write — a same-size, same-mtime replacement
#: (the cache must not serve the old bytes' catalogue for it). The lock
#: guards the dict AND the load: callers come from concurrent threads
#: (the API reads catalogues via to_thread), and an unguarded prune can
#: race an insert mid-iteration.
_CACHE: dict[str, tuple[tuple[int, int, int], Catalogue]] = {}
_CACHE_LOCK = threading.Lock()


def _prune_cache() -> None:
    """Drop cached catalogues whose config version is gone — version pruning
    deletes the dirs, and the cache must not hold their bytes forever."""
    for path in [p for p in _CACHE if not os.path.isdir(os.path.dirname(p))]:
        del _CACHE[path]


def load(lower: str) -> Catalogue:
    """The catalogue of ONE config version. Every failure here is the
    config version's own gap (ConfigUnavailable), never a caller's choice."""
    with _CACHE_LOCK:
        return _load_locked(lower)


def _load_locked(lower: str) -> Catalogue:
    _prune_cache()
    path = os.path.join(lower, CATALOGUE_NAME)
    try:
        st = os.stat(path)
    except OSError:
        raise ConfigUnavailable(
            f"{path} missing — the config version carries no capability catalogue "
            "(sync the agent config, then retry)"
        ) from None
    key = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    hit = _CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, "rb") as f:
            data = f.read()
        raw = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigUnavailable(f"{path} is unreadable: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigUnavailable(f"{path} must hold an object")
    try:
        atoms: dict[str, Capability] = {}
        for entry in raw.get("capabilities") or []:
            if not isinstance(entry, dict):
                raise CapabilityError(f"{path}: a capability entry is not an object")
            atom = Capability.from_json(entry)
            if atom.id in atoms:
                raise CapabilityError(f"{path}: capability {atom.id!r} is declared twice")
            atoms[atom.id] = atom
        # every requires entry must name a declared atom: a typo would
        # otherwise surface only at grant time, as a confusing "add it to
        # the set" refusal for a set that DID name it
        for atom in atoms.values():
            for dep in atom.requires:
                if dep not in atoms:
                    raise CapabilityError(
                        f"{path}: capability {atom.id!r} requires {dep!r}, "
                        "which the catalogue does not declare"
                    )
        presets: dict[str, Preset] = {}
        for entry in raw.get("presets") or []:
            if not isinstance(entry, dict):
                raise CapabilityError(f"{path}: a preset entry is not an object")
            preset = Preset.from_json(entry)
            if preset.id in presets:
                raise CapabilityError(f"{path}: preset {preset.id!r} is declared twice")
            check_preset(atoms, preset)
            presets[preset.id] = preset
    except CapabilityError as exc:
        raise ConfigUnavailable(f"{path}: {exc}") from None
    if not atoms:
        raise ConfigUnavailable(f"{path}: declares no capabilities")
    cat = Catalogue(
        sha=_digest(os.path.basename(lower), data.decode("utf-8")),
        capabilities=atoms,
        presets=presets,
    )
    _CACHE[path] = (key, cat)
    return cat


_GRANT_KEYS = frozenset(
    {"capabilities", "tools", "prompt", "browser", "lib", "preset", "catalogue_sha"}
)


@dataclass(frozen=True)
class Grant:
    """A session's recorded capability set: ids, a prompt name, the flags the
    atoms imply. ``preset`` is a label of origin."""

    capabilities: tuple[str, ...]
    tools: str | None = None
    prompt: str | None = None
    browser: bool = False
    lib: bool = False
    preset: str | None = None
    catalogue_sha: str = ""

    @staticmethod
    def of(
        catalogue: "Catalogue",
        *,
        preset: Preset | None = None,
        capabilities: Iterable[str] | None = None,
        prompt: str | None = None,
    ) -> "Grant":
        """Resolve a choice (exactly one of ``preset`` / ``capabilities``)
        into the grant. An explicit ``prompt`` overrides the preset's own
        (an explicit set has none of its own, so it simply carries it)."""
        if (preset is None) == (capabilities is None):
            raise CapabilityError(
                "resolve exactly one of a preset or an explicit capability set"
            )
        if prompt is not None and not _PROMPT_RE.match(prompt):
            raise CapabilityError(
                f"prompt must be null or a name matching {_PROMPT_RE.pattern}, "
                f"got {prompt!r}"
            )
        if preset is not None:
            catalogue.validate_preset(preset)
            ids: tuple[str, ...] = tuple(preset.capabilities)
            tools, name = preset.tools, preset.id
            # an override replaces the preset's prompt, never removes it
            # (null keeps the preset's own)
            prompt = prompt if prompt is not None else preset.prompt
        else:
            ids, tools, name = tuple(dict.fromkeys(capabilities or ())), None, None
            if not ids:
                raise CapabilityError("a session must be granted at least one capability")
        atoms = catalogue.closure(ids)
        if preset is None:
            check_surface(
                {a.id: a for a in atoms}, tools, prompt,
                f"capability set {list(ids)}",
            )
        return Grant(
            capabilities=tuple(a.id for a in atoms),
            tools=tools,
            prompt=prompt,
            browser=any(a.browser for a in atoms),
            lib=any(a.mount_lib for a in atoms),
            preset=name,
            catalogue_sha=catalogue.sha,
        )

    def to_json(self) -> dict:
        return {
            "capabilities": list(self.capabilities),
            "tools": self.tools,
            "prompt": self.prompt,
            "browser": self.browser,
            "lib": self.lib,
            "preset": self.preset,
            "catalogue_sha": self.catalogue_sha,
        }

    @property
    def sha(self) -> str:
        return _digest(_canonical(self.to_json()))

    @staticmethod
    def from_json(raw: dict | str) -> "Grant":
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                raise CapabilityError("the row's capability grant is not JSON") from None
        if not isinstance(raw, dict):
            raise CapabilityError("the row's capability grant is not an object")
        unknown = set(raw) - _GRANT_KEYS
        if unknown:
            raise CapabilityError(
                f"the row's capability grant holds unknown field(s) {sorted(unknown)}"
            )
        ids = _strings(raw, "capabilities", "grant", allow_empty=False)
        tools = raw.get("tools")
        if tools is not None and tools != TOOL_INHERIT:
            raise CapabilityError(f"grant tools must be null or {TOOL_INHERIT!r}")
        prompt = raw.get("prompt")
        if prompt is not None and (
            not isinstance(prompt, str) or not _PROMPT_RE.match(prompt)
        ):
            raise CapabilityError(f"grant prompt {prompt!r} is not a prompt name")
        preset = raw.get("preset")
        if preset is not None and (
            not isinstance(preset, str) or not _PRESET_ID_RE.match(preset)
        ):
            raise CapabilityError("the row's preset label is not a preset id")
        catalogue_sha = raw.get("catalogue_sha")
        if catalogue_sha is not None and not isinstance(catalogue_sha, str):
            raise CapabilityError("the row's catalogue_sha is not a string")
        return Grant(
            capabilities=ids,
            tools=tools,
            prompt=prompt,
            browser=_flag(raw, "browser", "grant"),
            lib=_flag(raw, "lib", "grant"),
            preset=preset,
            catalogue_sha=catalogue_sha or "",
        )


@dataclass(frozen=True)
class CapabilityPlan:
    """A grant materialized against one config lower: absolute paths, argv,
    env keys, mount decisions."""

    tools: tuple[str, ...] | None
    exclude_tools: tuple[str, ...]
    extensions: tuple[str, ...]
    builtins: tuple[str, ...]
    skills: tuple[str, ...]
    no_mcp: bool
    prompt_path: str | None
    env_grants: tuple[str, ...]
    browser: bool
    lib: bool
    names: tuple[str, ...]
    #: granted extension names the guest does not have installed (a deploy
    #: gap, reported)
    missing: tuple[str, ...] = ()

    @property
    def extension_names(self) -> tuple[str, ...]:
        return tuple(os.path.basename(p.rstrip("/")) for p in self.extensions) + self.builtins


def materialize(
    grant: Grant,
    *,
    lower: str,
    extension_paths: Mapping[str, str | None] = {},
) -> CapabilityPlan:
    """Resolve a recorded grant against the session's own config lower. A
    prompt or skill the version does not carry is a spawn failure; an
    extension the guest lacks is recorded as ``missing``."""
    catalogue = load(lower)
    atoms = catalogue.closure(grant.capabilities)
    tools: tuple[str, ...] | None = None
    if grant.tools != TOOL_INHERIT:
        tools = tuple(sorted({t for a in atoms for t in a.tools}))
        if not tools:
            raise CapabilityError(
                f"grant derives an empty --tools allowlist: {list(grant.capabilities)}"
            )
    mcp_granted = any("builtin:mcp" in a.builtins for a in atoms)

    exts: list[str] = []
    missing: list[str] = []
    for atom in atoms:
        for name in atom.extensions:
            path = extension_paths.get(name)
            if path and os.path.isdir(path):
                if path not in exts:
                    exts.append(path)
            elif name not in missing:
                missing.append(name)
    builtins = tuple(
        sorted({b for a in atoms for b in a.builtins})
    )

    skills: list[str] = []
    for atom in atoms:
        for name in atom.skills:
            path = f"{lower}/{SKILLS_DIR}/{name}"
            if not os.path.isdir(path):
                raise ConfigUnavailable(
                    f"{path} missing — the session's config version carries no skill "
                    f"{name!r} that its grant names (sync the agent config, retry)"
                )
            if path not in skills:
                skills.append(path)

    prompt_path = None
    if grant.prompt:
        prompt_path = f"{lower}/{grant.prompt}"
        if not os.path.isfile(prompt_path):
            raise ConfigUnavailable(
                f"{prompt_path} missing — the session's config version carries no "
                f"{grant.prompt} that its grant names (sync the agent config, retry)"
            )

    env_keys = {k for a in atoms for k in a.env}
    browser = any(a.browser for a in atoms)
    lib = any(a.mount_lib for a in atoms)
    return CapabilityPlan(
        tools=tools,
        exclude_tools=() if mcp_granted else (MCP_EXCLUDE,),
        extensions=tuple(exts),
        builtins=builtins,
        skills=tuple(skills),
        no_mcp=not mcp_granted,
        prompt_path=prompt_path,
        env_grants=tuple(k for k in GRANTABLE_ENV_KEYS if k in env_keys),
        browser=browser,
        lib=lib,
        names=tuple(a.id for a in atoms),
        missing=tuple(missing),
    )


def picker_payload(
    catalogue: Catalogue, prompts: list[str], presets: list[Preset]
) -> dict:
    """The picker's body — ONE shape for both doors (HTTP and the stdio
    command), so a stdio consumer can build the same sheet the UI does:
    the atoms grouped with everything a grant implies, the prompt
    vocabulary, the no-choice default, and every saved set with its sha."""
    fallback = narrowest_read_only(catalogue)
    return {
        "catalogue_sha": catalogue.sha,
        "default_preset": fallback.id if fallback is not None else None,
        "prompts": prompts,
        "read_only_tools": sorted(READ_ONLY_TOOLS),
        "groups": [
            {
                "id": group,
                "capabilities": [
                    {
                        "id": a.id, "title": a.title, "doc": a.doc,
                        "tools": list(a.tools), "requires": list(a.requires),
                        "skills": list(a.skills),
                        "extensions": list(a.extensions) + list(a.builtins),
                        "env": list(a.env),
                        "browser": a.browser, "lib": a.mount_lib,
                    }
                    for a in atoms
                ],
            }
            for group, atoms in catalogue.groups()
        ],
        "presets": [{**p.to_json(), "sha": p.sha} for p in presets],
    }


def explain(grant: Grant, plan: CapabilityPlan, lower: str) -> dict:
    """What a session actually has, for the UI and the doctor."""
    catalogue = load(lower)
    atoms = [catalogue.require(cid) for cid in plan.names]
    try:
        with open(f"{lower}/settings.json", "rb") as f:
            default_tools = json.loads(f.read().decode("utf-8")).get("defaultTools")
    except (OSError, json.JSONDecodeError):
        default_tools = None
    inherited = set(default_tools) if isinstance(default_tools, list) else set()
    # defaultTools governs BUILT-IN tools only: extension tools register
    # ACTIVE and ride the model regardless, while a built-in tool an atom
    # names but defaultTools omits is genuinely not declared in inherit
    # mode. In allowlist mode the allowlist IS the selection — nothing is
    # missing from it.
    ext_tools = {t for a in atoms if a.extensions for t in a.tools}
    if plan.tools is not None:
        declared = sorted(plan.tools)
        not_declared: list[str] = []
    else:
        declared = sorted(inherited | ext_tools)
        not_declared = sorted(
            {t for a in atoms if not a.extensions for t in a.tools} - inherited
        )
    return {
        "preset": grant.preset,
        "sha": grant.sha,
        "catalogue_sha": grant.catalogue_sha,
        "capabilities": [
            {"id": a.id, "title": a.title, "group": a.group, "doc": a.doc}
            for a in atoms
        ],
        "tools": {"mode": "inherit" if plan.tools is None else "allowlist",
                  "declared": declared,
                  "granted_but_not_declared": not_declared},
        "extensions": list(plan.extension_names),
        "skills": [os.path.basename(p) for p in plan.skills],
        "prompt": grant.prompt,
        "env": list(plan.env_grants),
        "browser": plan.browser,
        "lib": plan.lib,
        "mcp": not plan.no_mcp,
        "missing_extensions": list(plan.missing),
    }
