#!/usr/bin/env python3
"""Venv contract — the record of "which venv this image carries".

The image is the venv; the sync is the app tree. The image's venv is
installed from ``pyproject.toml`` at build (build.sh) and its identity is
recorded in the manifest entry — the python version plus the ``pip freeze``
— so the repo's declared contract and the image's record are comparable
BEFORE the two are composed into a running world:

- build (in-chroot): ``--self --pyproject P`` — the venv's interpreter
  satisfies ``requires-python`` before the image gets a name.
- pre-swap (host): ``--manifest M --image N --pyproject P`` — the kept
  image's record satisfies the CURRENT ``pyproject.toml`` (python and
  every declared dependency). A dep added to the repo, or a raised python
  floor, after the image was built would otherwise surface only as a guest
  crash-loop after the swap.

Fail-closed throughout: an unparseable spec, an unreadable pyproject, a
missing manifest entry, or a record-less image (built before the manifest
recorded the venv) is a refusal, never a pass — a gate that guesses is not
a gate.

Pure: file reads only, no network, no guest. The rule is unit-tested
(test/unit/test_update_venv_contract.py); the CLI is its only input path
(the same ARGV/stdin discipline as resolve_target.py).
"""
from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import tomllib

_OPS = (">=", "<=", "==", "!=", "~=", ">", "<")
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"


def parse_version(s: str) -> tuple[int, ...] | None:
    """'3.14.2' / '0.116' / '6' -> (3, 14, 2) / (0, 116) / (6); else None.

    None is the fail-closed signal: a version the gate cannot compare is a
    refusal, not a pass (prerelease tags, wildcards, local segments).
    """
    m = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", s.strip())
    if not m:
        return None
    return tuple(int(g) for g in m.groups() if g is not None)


def _compare(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    return (a > b) - (a < b)


def satisfies(version: str, clause: str) -> bool | None:
    """One plain specifier clause vs an installed version; None = unparseable.

    Supports >=, <=, ==, !=, >, < and ~= (PEP 440 compatible release);
    a bare version means ==. Comma-separated clauses are split by the
    caller (requires-python / a dependency spec are comma lists).
    """
    clause = clause.strip()
    for op in _OPS:
        if clause.startswith(op):
            want = clause[len(op):].strip()
            break
    else:
        op, want = "==", clause
    got, need = parse_version(version), parse_version(want)
    if got is None or need is None:
        return None
    if op == "~=":
        # ~=X.Y.Z  <=>  >=X.Y.Z and <X.(Y+1).0  (PEP 440; needs >=2 segments)
        if len(need) < 2:
            return None
        if _compare(got, need) < 0:
            return False
        return _compare(got, need[:-2] + (need[-2] + 1,)) < 0
    c = _compare(got, need)
    return {">=": c >= 0, "<=": c <= 0, "==": c == 0,
            "!=": c != 0, ">": c > 0, "<": c < 0}[op]


def dep_name(spec: str) -> str:
    """'PyYAML[foo]>=6 ; py>=3' -> 'pyyaml' (PEP 503 normalization)."""
    m = re.match(_NAME, spec.strip())
    if not m:
        return ""
    return re.sub(r"[-_.]+", "-", m.group(0)).lower()


def dep_clauses(spec: str) -> list[str]:
    """The version clauses of a dependency line (name, extras, marker gone)."""
    rest = re.sub(f"^{_NAME}", "", spec.strip())
    rest = re.sub(r"\[[^\]]*\]", "", rest)
    rest = rest.split(";", 1)[0]
    return [c.strip() for c in rest.split(",") if c.strip()]


def freeze_map(freeze_lines: list[str]) -> dict[str, str | None]:
    """pip freeze lines -> normalized name -> version (None = unrecorded)."""
    out: dict[str, str | None] = {}
    for line in freeze_lines:
        line = line.strip()
        if not line:
            continue
        if "==" in line:
            name, ver = line.split("==", 1)
            out[dep_name(name)] = ver.strip()
        elif " @ " in line:
            out[dep_name(line.split(" @ ", 1)[0])] = None
        else:
            out[dep_name(line)] = None
    return out


def check_python(python: str, requires_python: str) -> list[str]:
    """Problems (empty = OK) for one interpreter vs the requires-python spec."""
    if not requires_python:
        return []
    problems = []
    for clause in requires_python.split(","):
        if not clause.strip():
            continue
        ok = satisfies(python, clause)
        if ok is None:
            problems.append(f"requires-python clause '{clause}' is not a plain comparison")
        elif not ok:
            problems.append(f"python {python} violates requires-python '{clause}'")
    return problems


def check_deps(freeze_lines: list[str], deps: list[str]) -> list[str]:
    """Problems (empty = OK) for the declared deps vs the recorded freeze."""
    have = freeze_map(freeze_lines)
    problems = []
    for spec in deps:
        name = dep_name(spec)
        if name not in have:
            problems.append(f"declared dep '{spec}' is not in the image's venv (no '{name}')")
            continue
        ver = have[name]
        for clause in dep_clauses(spec):
            if ver is None:
                problems.append(
                    f"declared dep '{spec}' has a version clause but the image's "
                    f"venv records no version for '{name}'")
                break
            ok = satisfies(ver, clause)
            if ok is None:
                problems.append(f"declared dep clause '{clause}' (of '{spec}') is not a plain comparison")
            elif not ok:
                problems.append(f"image venv has {name}=={ver}; declared clause '{clause}' not met")
    return problems


def _pyproject(path: str) -> tuple[str, list[str]] | None:
    """(requires-python, dependencies) of the declared contract.

    None = unreadable (no file, malformed TOML, no [project], or a
    non-list dependencies): the gate cannot compare against a contract it
    cannot read — a refusal, never a pass.
    """
    try:
        meta = tomllib.load(open(path, "rb"))["project"]
        deps = meta.get("dependencies", [])
        if not isinstance(deps, list):
            return None
        return str(meta.get("requires-python", "")), list(deps)
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
        return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="image venv record vs the repo's pyproject")
    ap.add_argument("--pyproject", required=True)
    ap.add_argument("--self", action="store_true",
                    help="check the running interpreter (the build, in-chroot)")
    ap.add_argument("--manifest", help="image manifest (with --image)")
    ap.add_argument("--image", help="manifest image name")
    a = ap.parse_args(argv)
    if a.self and (a.manifest or a.image):
        print("usage: exactly one of --self or --manifest+--image", file=sys.stderr)
        return 2
    if not a.self and (not a.manifest or not a.image):
        print("usage: exactly one of --self or --manifest+--image", file=sys.stderr)
        return 2
    contract = _pyproject(a.pyproject)
    if contract is None:
        print(f"FAIL  cannot read the pyproject contract at {a.pyproject} "
              "(missing file, malformed TOML, or no [project] with a "
              "list dependencies) — refuse", file=sys.stderr)
        return 1
    requires, deps = contract
    if a.self:
        py = platform.python_version()
        problems = check_python(py, requires)
        if problems:
            for p in problems:
                print(f"FAIL  {p}", file=sys.stderr)
            return 1
        print(f"PASS  venv-contract.python — interpreter {py} satisfies requires-python {requires!r}")
        return 0
    # pre-swap: the manifest's record for the image vs the current pyproject
    try:
        entry = json.load(open(a.manifest))["images"][a.image]
    except Exception as e:
        print(f"FAIL  no manifest entry for image '{a.image}' "
              f"({e.__class__.__name__}) — refuse", file=sys.stderr)
        return 1
    py, venv = entry.get("python"), entry.get("venv")
    if py is None or venv is None:
        print(f"FAIL  image '{a.image}' predates the venv-contract record (no "
              "python/venv in its manifest entry) — the world it composes is "
              "uncertified; rebuild once: FORCE_IMAGE_REBUILD=1 make update "
              "(an age floor cannot force it — a same-day image has age 0, "
              "within every floor; on a same-day running image that rebuild "
              "shuts the VM down first — its file is replaced in place, "
              "downtime)",
              file=sys.stderr)
        return 1
    problems = [f"python: {p}" for p in check_python(py, requires)]
    problems += [f"venv: {p}" for p in check_deps(venv, deps)]
    if problems:
        for p in problems:
            print(f"FAIL  {p}", file=sys.stderr)
        return 1
    print(f"PASS  venv-contract — image '{a.image}' (python {py}, {len(venv)} "
          "dists) carries the repo's pyproject contract")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
