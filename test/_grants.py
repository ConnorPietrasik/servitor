"""Capability grants for registry rows that are not the test's subject,
resolved from the real catalogue."""
from __future__ import annotations

import shutil
from pathlib import Path

from app import caps
from app.iso import configswap

REPO_CONFIG = Path(__file__).resolve().parents[1] / "agent-config"

_CATALOGUE = caps.load(str(REPO_CONFIG))
CAPS: caps.Grant = caps.Grant.of(_CATALOGUE, preset=_CATALOGUE.presets["normal"])
#: the same reach plus a browser
BROWSER_CAPS: caps.Grant = caps.Grant.of(_CATALOGUE, preset=_CATALOGUE.presets["browser"])


def stage_config(state) -> str:
    """Stage + swap the repo's ``agent-config`` as an active version; returns
    the version name."""
    src = Path(state.root) / "unit-config-src"
    if src.exists():
        shutil.rmtree(src)
    shutil.copytree(REPO_CONFIG, src)
    return configswap.stage_and_swap(str(state.config), str(src))
