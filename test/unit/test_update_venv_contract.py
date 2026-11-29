"""deploy/venv_contract.py — the image's venv record vs the repo's pyproject.

The image is the venv, the sync is the app tree; the composed world must be
one the repo's contract describes. Pinned:

- satisfies(): the plain comparison clauses, ~= (PEP 440), a bare version
  as ==, and unparseable -> None (the caller fails closed, never passes);
- dep parsing: PEP 503 name normalization, extras and markers stripped;
- check_python / check_deps: floors met, floors violated, missing deps,
  unrecorded versions — all refused;
- the CLI: --self against the running interpreter (the build's in-chroot
  check) and the --manifest pre-swap (pass, missing dep, stale floor, a
  record-less image, a missing entry, an unreadable pyproject — fail-closed,
  the one-time rebuild remedy on the line). The rule is pure; the CLI is its
  only input path.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTRACT = REPO / "deploy" / "venv_contract.py"


def _load():
    spec = importlib.util.spec_from_file_location("venv_contract", CONTRACT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


vc = _load()


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CONTRACT), *args], capture_output=True, text=True)


# --- satisfies ------------------------------------------------------------

def test_ge_floor_met_and_violated():
    assert vc.satisfies("3.14.2", ">=3.14") is True
    assert vc.satisfies("0.116.1", ">=0.115") is True
    assert vc.satisfies("3.13.9", ">=3.14") is False
    assert vc.satisfies("0.114.9", ">=0.115") is False


def test_padding_compares_release_segments():
    # '>=6' must mean >=6.0: 5.4 fails, 6.0.2 passes
    assert vc.satisfies("5.4", ">=6") is False
    assert vc.satisfies("6.0.2", ">=6") is True


def test_exact_neq_gt_lt_le():
    assert vc.satisfies("1.2.3", "1.2.3") is True          # bare == exact
    assert vc.satisfies("1.2.4", "1.2.3") is False
    assert vc.satisfies("2.0", "!=2.0") is False
    assert vc.satisfies("2.1", "!=2.0") is True
    assert vc.satisfies("1.2.4", ">1.2.3") is True
    assert vc.satisfies("1.2.3", ">1.2.3") is False
    assert vc.satisfies("1.2.3", "<=1.2.3") is True
    assert vc.satisfies("1.2.4", "<1.2.3") is False


def test_tilde_compatible_release():
    assert vc.satisfies("1.4.2", "~=1.4.0") is True
    assert vc.satisfies("1.4.9", "~=1.4.0") is True
    assert vc.satisfies("1.5.0", "~=1.4.0") is False
    assert vc.satisfies("1.3.9", "~=1.4.0") is False
    assert vc.satisfies("3", "~=3") is None                # needs >=2 segments


def test_unparseable_is_none_not_false():
    assert vc.satisfies("1.2.3rc1", ">=1.2.0") is None
    assert vc.satisfies("1.2.3", ">=1.2.*") is None
    assert vc.parse_version("1.2.3.4") is None
    assert vc.parse_version("3.14") == (3, 14)


# --- dep parsing -----------------------------------------------------------

def test_dep_name_pep503_normalization():
    assert vc.dep_name("PyYAML>=6") == "pyyaml"
    assert vc.dep_name("python-magic>=0.4") == "python-magic"
    assert vc.dep_name("uvicorn[standard]>=0.30") == "uvicorn"
    assert vc.dep_name("fastapi ; python_version >= \"3.12\"") == "fastapi"


def test_dep_clauses_strip_name_extras_marker():
    assert vc.dep_clauses("fastapi>=0.115") == [">=0.115"]
    assert vc.dep_clauses("uvicorn[standard]>=0.30") == [">=0.30"]
    assert vc.dep_clauses("httpx>=0.27,<0.28") == [">=0.27", "<0.28"]
    assert vc.dep_clauses("PyYAML") == []
    assert vc.dep_clauses("fastapi>=0.115 ; sys_platform != 'win32'") == [">=0.115"]


# --- check_python / check_deps ---------------------------------------------

def test_check_python_ok_and_violated():
    assert vc.check_python("3.14.2", ">=3.14") == []
    assert vc.check_python("3.14.2", "") == []
    assert vc.check_python("3.13.5", ">=3.14")
    assert vc.check_python("3.14.2", ">=3.14,<4") == []
    assert vc.check_python("4.0.0", ">=3.14,<4")


def test_check_deps_met_missing_stale():
    freeze = ["fastapi==0.116.1", "PyYAML==6.0.2", "uvicorn==0.30.6"]
    assert vc.check_deps(freeze, ["fastapi>=0.115", "PyYAML>=6"]) == []
    assert vc.check_deps(freeze, ["pyyaml>=6"]) == []          # normalized
    assert vc.check_deps(freeze, ["httpx>=0.27"])              # missing
    assert vc.check_deps(freeze, ["fastapi>=0.117"])           # stale floor
    assert vc.check_deps(freeze, ["uvicorn[standard]>=0.30"]) == []


def test_check_deps_unrecorded_version_is_refused():
    # '@ file://' style freeze: installed, no version — a versioned clause
    # cannot be certified against it
    problems = vc.check_deps(["weird @ file:///x"], ["weird>=1"])
    assert problems and "no version" in problems[0]


# --- the CLI ----------------------------------------------------------------

def _pyproject(tmp: Path, requires: str, deps: list[str]) -> Path:
    p = tmp / "pyproject.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "[project]\n"
        'name = "t"\n'
        f'requires-python = "{requires}"\n'
        "dependencies = [\n"
        + "".join(f'  "{d}",\n' for d in deps)
        + "]\n")
    return p


def test_cli_self_pass_and_fail(tmp_path: Path):
    p = _pyproject(tmp_path, f">={sys.version_info.major}.{sys.version_info.minor}", [])
    r = run_cli("--self", "--pyproject", str(p))
    assert r.returncode == 0 and "PASS" in r.stdout
    p2 = _pyproject(tmp_path, "<3", [])
    r2 = run_cli("--self", "--pyproject", str(p2))
    assert r2.returncode == 1 and "FAIL" in r2.stderr


def test_cli_manifest_pass_and_fail(tmp_path: Path):
    py = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    freeze = ["fastapi==0.116.1", "uvicorn==0.30.6"]
    manifest = {"images": {"img.qcow2": {"python": py, "venv": freeze}}}
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps(manifest))
    p = _pyproject(tmp_path, f">={sys.version_info.major}.{sys.version_info.minor}",
                   ["fastapi>=0.115"])

    r = run_cli("--manifest", str(m), "--image", "img.qcow2", "--pyproject", str(p))
    assert r.returncode == 0 and "PASS" in r.stdout

    p_stale = _pyproject(tmp_path / "stale", ">=3", ["fastapi>=0.117"])
    r2 = run_cli("--manifest", str(m), "--image", "img.qcow2", "--pyproject", str(p_stale))
    assert r2.returncode == 1 and "not met" in r2.stderr

    p_missing = _pyproject(tmp_path / "miss", ">=3", ["httpx>=0.27"])
    r3 = run_cli("--manifest", str(m), "--image", "img.qcow2", "--pyproject", str(p_missing))
    assert r3.returncode == 1 and "not in the image's venv" in r3.stderr


def test_cli_record_less_image_and_missing_entry_refused(tmp_path: Path):
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps({"images": {"old.qcow2": {"built_at": "x"}}}))
    p = _pyproject(tmp_path, ">=3", [])
    r = run_cli("--manifest", str(m), "--image", "old.qcow2", "--pyproject", str(p))
    assert r.returncode == 1
    assert "predates the venv-contract record" in r.stderr
    assert "FORCE_IMAGE_REBUILD=1" in r.stderr

    r2 = run_cli("--manifest", str(m), "--image", "nope.qcow2", "--pyproject", str(p))
    assert r2.returncode == 1 and "no manifest entry" in r2.stderr


def test_cli_unreadable_pyproject_refused(tmp_path: Path):
    m = tmp_path / "manifest.json"
    m.write_text(json.dumps({"images": {"i.qcow2": {"python": "3.14.2", "venv": []}}}))
    # no file at all
    r = run_cli("--manifest", str(m), "--image", "i.qcow2",
                "--pyproject", str(tmp_path / "absent.toml"))
    assert r.returncode == 1
    assert "cannot read the pyproject contract" in r.stderr
    # malformed TOML
    bad = tmp_path / "bad.toml"
    bad.write_text("[project\ndefines no table\n")
    r2 = run_cli("--manifest", str(m), "--image", "i.qcow2", "--pyproject", str(bad))
    assert r2.returncode == 1
    assert "cannot read the pyproject contract" in r2.stderr


def test_cli_usage(tmp_path: Path):
    p = _pyproject(tmp_path, ">=3", [])
    r = run_cli("--pyproject", str(p))
    assert r.returncode == 2
    r2 = run_cli("--self", "--manifest", "x", "--pyproject", str(p))
    assert r2.returncode == 2
    # half of --manifest+--image is not a mode either
    r3 = run_cli("--manifest", "x", "--pyproject", str(p))
    assert r3.returncode == 2
    r4 = run_cli("--image", "x", "--pyproject", str(p))
    assert r4.returncode == 2
