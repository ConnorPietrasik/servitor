"""Unit: the session name's provenance (registry).

The name is the human's when they give one: the row carries the fact, and
the auto-namer's write (user=False) is refused once it is set.
"""
from __future__ import annotations

import pytest

from app import naming
from app.registry import Registry
from _grants import CAPS


def _reg(tmp_path) -> Registry:
    return Registry(tmp_path / "registry.db")


def test_create_time_name_is_named(tmp_path):
    reg = _reg(tmp_path)
    reg.upsert_session("aaaaaaaa-1111", display_name="Deploy drill", slot="slot1", capabilities=CAPS)
    assert reg.get("aaaaaaaa-1111").named is True
    reg.upsert_session("bbbbbbbb-2222", slot="slot2", capabilities=CAPS)
    row = reg.get("bbbbbbbb-2222")
    assert row.named is False
    assert row.display_name == "bbbbbbbb"  # the minted-id default
    reg.close()


def test_human_rename_wins_and_blocks_the_namer(tmp_path):
    reg = _reg(tmp_path)
    reg.upsert_session("cccccccc-3333", slot="slot1", capabilities=CAPS)
    assert reg.set_display_name("cccccccc-3333", "Flaky test fix", user=False)
    assert reg.get("cccccccc-3333").display_name == "Flaky test fix"
    # the human's word replaces the auto name — and marks the row named
    assert reg.set_display_name("cccccccc-3333", "Mine", user=True)
    assert reg.get("cccccccc-3333").named is True
    # ... and the namer can no longer touch it
    assert not reg.set_display_name("cccccccc-3333", "Theirs", user=False)
    assert reg.get("cccccccc-3333").display_name == "Mine"
    reg.close()


def test_auto_name_lands_once(tmp_path):
    """The landed auto-name settles the row: the namer names a session
    exactly once, however many leave-asks arrive afterwards — and the human
    may still override it."""
    reg = _reg(tmp_path)
    reg.upsert_session("ffffffff-6666", slot="slot1", capabilities=CAPS)
    assert reg.set_display_name("ffffffff-6666", "First auto", user=False)
    assert reg.get("ffffffff-6666").named is True
    # a second ask (the user left again) is refused, not a re-roll
    assert not reg.set_display_name("ffffffff-6666", "Second auto", user=False)
    assert reg.get("ffffffff-6666").display_name == "First auto"
    # the human's word still replaces it
    assert reg.set_display_name("ffffffff-6666", "Mine", user=True)
    assert reg.get("ffffffff-6666").display_name == "Mine"
    reg.close()


def test_every_write_normalizes_the_name(tmp_path):
    """The name's shape is settled at the write, on BOTH paths: control
    characters and stray whitespace never reach the row (the human's word
    and the auto-namer's alike), so neither can carry one into the
    registry or an SSE event."""
    reg = _reg(tmp_path)
    reg.upsert_session("aaaaaaaa-1111", slot="slot1", capabilities=CAPS)
    reg.upsert_session("bbbbbbbb-2222", slot="slot2", capabilities=CAPS)
    assert reg.set_display_name("aaaaaaaa-1111", "  Flaky\x00\ttest\nfix  ", user=True)
    assert reg.get("aaaaaaaa-1111").display_name == "Flaky test fix"
    assert reg.set_display_name("bbbbbbbb-2222", "Auto\x1bname\x7f", user=False)
    assert reg.get("bbbbbbbb-2222").display_name == "Auto name"
    reg.close()


def test_create_time_name_settles_on_the_one_shape(tmp_path):
    """The INSERT is a write path too: the create-time name goes through
    normalize_name like every other — control characters and stray
    whitespace never reach the row, and a name that normalizes to nothing
    IS no name (the mint default stands, the row stays unnamed)."""
    reg = _reg(tmp_path)
    reg.upsert_session("gggggggg-7777", display_name="  Deploy\x00drill  ", slot="slot1", capabilities=CAPS)
    row = reg.get("gggggggg-7777")
    assert row.display_name == "Deploy drill"
    assert row.named is True
    reg.upsert_session("hhhhhhhh-8888", display_name="   \t ", slot="slot2", capabilities=CAPS)
    row = reg.get("hhhhhhhh-8888")
    assert row.display_name == "hhhhhhhh"  # the minted-id default
    assert row.named is False
    reg.close()


def test_settled_name_gates_both_human_paths():
    """The rename and the create-time name settle through ONE gate: the
    same shape and the same length, so neither path can store a name the
    other would reject."""
    from app.naming import settled_name

    assert settled_name("  Flaky\x00test  ") == "Flaky test"
    assert settled_name("x" * naming.MAX_NAME_LEN) == "x" * naming.MAX_NAME_LEN
    with pytest.raises(ValueError):
        settled_name("   ")
    with pytest.raises(ValueError):
        settled_name("x" * (naming.MAX_NAME_LEN + 1))
