"""Unit: the committed resume toolchain builds from the committed *examples*.

A fresh checkout has no ``profile.yaml`` (personal, git-ignored), so the example
pair is the only reproducible proof that ``build.mjs``, ``verify.mjs``, the
template and the fonts still work together — and the verifier's invariants have
to be derived from the profile it checks, since literal names could never be
satisfied by any other profile. Skips when node, chromium, or the vendored
``yaml`` dependency is missing (it travels in ``make sync``; no network in the
guest), so absence is an environment fact, not a broken tree.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

APPLY = Path(__file__).resolve().parents[2] / "lib" / "jobs" / "apply"
RESUME = APPLY / "resume"
EXAMPLE_PROFILE = APPLY / "profile.example.yaml"
EXAMPLE_JOB = RESUME / "jobs" / "example.yaml"

CHROME = (
    shutil.which("chromium")
    or shutil.which("chromium-browser")
    or shutil.which("google-chrome")
    or shutil.which("google-chrome-stable")
)

needs_toolchain = pytest.mark.skipif(
    not (
        shutil.which("node")
        and CHROME
        and (RESUME / "node_modules" / "yaml").is_dir()
        and EXAMPLE_PROFILE.is_file()
        and EXAMPLE_JOB.is_file()
    ),
    reason="needs node, chromium, and the vendored yaml dependency",
)


@pytest.fixture()
def staged(tmp_path: Path) -> Path:
    """A private `lib/jobs/apply` holding only the examples.

    Real per-job files are deliberately not copied in: they select ids from a
    profile this tree does not have, and they are someone's application history.
    """
    root = tmp_path / "apply"
    shutil.copytree(
        RESUME,
        root / "resume",
        ignore=shutil.ignore_patterns("node_modules", "jobs", "used-pdfs", "out-*.html"),
    )
    (root / "resume" / "jobs").mkdir()
    shutil.copy2(EXAMPLE_JOB, root / "resume" / "jobs" / "example.yaml")
    shutil.copy2(EXAMPLE_PROFILE, root / "profile.yaml")
    os.symlink(RESUME / "node_modules", root / "resume" / "node_modules")
    return root


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["node", *args],
        cwd=root / "resume",
        capture_output=True,
        text=True,
        timeout=180,
    )


@needs_toolchain
def test_the_examples_build_and_verify_end_to_end(staged: Path) -> None:
    pdf = staged / "example.pdf"
    build = _run(staged, "build.mjs", "example", str(pdf))
    assert build.returncode == 0, build.stdout + build.stderr
    assert pdf.is_file() and pdf.stat().st_size > 10_000, build.stdout

    verify = _run(staged, "verify.mjs", "example", str(pdf))
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "PASS" in verify.stdout
    # the degree-pool invariant must be derived, not remembered: the example's
    # institution is not the builder's author's, and it still passes.
    assert "Community College of Example" in verify.stdout


@needs_toolchain
def test_the_pdf_is_titled_from_the_profile_not_the_template(staged: Path) -> None:
    """The template carries {{NAME}}, so the committed tree holds nobody's name
    and every built PDF carries the right one."""
    template = (staged / "resume" / "template.html").read_text()
    title_line = next(ln for ln in template.splitlines() if "<title>" in ln)
    assert "{{NAME}}" in title_line

    pdf = staged / "example.pdf"
    assert _run(staged, "build.mjs", "example", str(pdf)).returncode == 0
    assert b"Ada Exampleton - Resume" in pdf.read_bytes()


@needs_toolchain
def test_the_verifier_notices_a_mangled_contact_line(staged: Path) -> None:
    """The header renders xxx-xxx-xxxx when the profile holds ten digits and
    the phone as written otherwise; corrupt the built header into the chopped
    form a naive truncating formatter would produce and the verifier says so."""
    pdf = staged / "mangled.pdf"
    assert _run(staged, "build.mjs", "example", str(pdf)).returncode == 0
    html = staged / "resume" / "out-example.html"
    text = html.read_text()
    assert "216-555-0142" in text, "the example profile's phone is not in the header"
    html.write_text(text.replace("216-555-0142", "216-555-014-2"))

    verify = _run(staged, "verify.mjs", "example", str(pdf))
    assert verify.returncode != 0
    assert "phone" in verify.stdout + verify.stderr


@needs_toolchain
def test_an_omitted_always_bullet_is_a_build_failure(staged: Path) -> None:
    """The guard is live: dropping an `always: true` bullet from the selection is
    rejected rather than silently printed on fewer resumes."""
    job = staged / "resume" / "jobs" / "example.yaml"
    kept = [
        ln for ln in job.read_text().splitlines()
        if not ln.strip().startswith("- acme-ci")
    ]
    job.write_text("\n".join(kept) + "\n")
    out = _run(staged, "build.mjs", "example", str(staged / "x.pdf"))
    assert out.returncode != 0
    assert "always bullet" in out.stdout + out.stderr
