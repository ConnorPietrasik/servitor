"""The sessions list revalidates.

The invariant this pins (DESIGN.md, "The UI pays for change, not for
waiting"): every listing is ETag'd, and this is the one a client refetches
on every app-wide stream frame. Between frames the body is unchanged, so a
304 — not the bytes — is the answer a metered client should get.

The body itself is untouched by the change: no parameter, one shape, and a
200 answers with exactly what it answered before. The tests that matter
here are therefore the boring ones — the ETag moves when the rows move, and
it holds when they do not.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api import models
from app.api.app import _read_only_flags, build_app
from app.iso.layout import state_paths
from app.lifecycle import (
    CLEANING,
    FREE,
    LIVE,
    Lifecycle,
    LifecycleConfig,
    PiInstall,
)
from app.registry import Registry
from _grants import CAPS

SLOTS = tuple(f"slot{i}" for i in range(1, 5))
URL = "/api/v1/sessions"


class FakePool:
    def __init__(self, names=SLOTS):
        self.slots = {n: SimpleNamespace(name=n) for n in names}

    def get(self, name):
        return SimpleNamespace(name=name)


def _make(tmp_path, monkeypatch):
    """(client, lc): the real Lifecycle over a real registry, the way every
    other API test builds one — the naming pump stubbed to a no-op so no
    background task outlives the test."""
    reg = Registry(str(tmp_path / "registry.db"))
    # TestClient moves the loop to a portal thread, off this fixture's:
    # widen the connection so the loop-thread registry reads run at all.
    reg.db.close()
    reg.db = sqlite3.connect(reg.path, check_same_thread=False)
    reg.db.row_factory = sqlite3.Row
    lc = Lifecycle(LifecycleConfig(
        state=state_paths(str(tmp_path / "state")),
        pool=FakePool(),
        registry=reg,
        pi=PiInstall(node_bin="/usr/bin/node", cli_js="/x/cli.js", ext_path=None),
        api_key="k",
    ))

    async def _no_pump(self):
        return None

    monkeypatch.setattr(Lifecycle, "_autoname_pump", _no_pump)
    app_state = SimpleNamespace(registry=reg, lc=lc, boot_report=[])
    return TestClient(build_app(
        app_state,
        SimpleNamespace(browser_origin=None, edge_key="", heartbeat_secs=15),
    )), lc


def _rows(lc, n: int) -> None:
    """n held rows on distinct slots — a realistic pool for the listing."""
    for i in range(n):
        lc.cfg.registry.upsert_session(
            f"s{i}", slot=SLOTS[i], state=LIVE,
            display_name=f"Session {i}", capabilities=CAPS)


def _etag(r) -> str:
    etag = r.headers.get("etag")
    assert etag, f"no ETag on a {r.status_code} answer"
    return etag


# --- the validator exists, and it is honest --------------------------------


def test_an_unheld_list_answers_with_an_etag(tmp_path, monkeypatch):
    client, _ = _make(tmp_path, monkeypatch)
    r = client.get(URL)
    assert r.status_code == 200
    assert _etag(r)
    # no-cache, never a shared cache holding a stale list: the client may
    # keep the body and must revalidate before using it
    assert r.headers["cache-control"] == "no-cache"


def test_a_row_the_client_already_holds_is_a_304(tmp_path, monkeypatch):
    """The whole point: the list a phone refetches per stream frame costs
    headers when nothing moved."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 4)
    first = client.get(URL)
    again = client.get(URL, headers={"If-None-Match": _etag(first)})
    assert again.status_code == 304
    assert again.content == b""
    assert _etag(again) == _etag(first)


def test_the_etag_moves_when_a_row_moves(tmp_path, monkeypatch):
    """A revalidation that cannot see a change would be worse than none:
    the validator is the body's own digest, so it tracks the rows."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 2)
    before = _etag(client.get(URL))
    lc.cfg.registry.upsert_session(
        "s9", slot=SLOTS[2], state=LIVE, display_name="Late",
        capabilities=CAPS)
    after = client.get(URL)
    assert _etag(after) != before
    assert len(after.json()["sessions"]) == 3
    # ... and the old validator is now stale in the other direction
    assert client.get(URL, headers={"If-None-Match": before}).status_code == 200


def test_a_released_row_moves_the_etag_too(tmp_path, monkeypatch):
    """Released rows are GONE from the listing, so a release has to revalidate
    — walked the way release() walks it, one state at a time."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 2)
    before = _etag(client.get(URL))
    for state in (CLEANING, FREE):
        lc.cfg.registry.set_state("s0", state)
    after = client.get(URL)
    assert _etag(after) != before
    assert [r["id"] for r in after.json()["sessions"]] == ["s1"]


# --- what the client sends is the client's business ------------------------


def test_a_weak_or_listed_validator_revalidates(tmp_path, monkeypatch):
    """_revalidates is shared with every other listing; a proxy in front is
    free to weaken the validator it passes on, so the weak form must count.
    ``*`` is the wildcard alone — RFC 9110 gives it no list form."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 1)
    etag = _etag(client.get(URL))
    for header in (etag, f"W/{etag}", f"other, {etag}"):
        assert client.get(URL, headers={"If-None-Match": header}).status_code == 304, header
    assert client.get(URL, headers={"If-None-Match": "*"}).status_code == 304
    assert client.get(URL, headers={"If-None-Match": '"deadbeef"'}).status_code == 200


# --- the body is the body ---------------------------------------------------


def test_no_parameter_leaves_the_body_byte_for_byte_alone(tmp_path, monkeypatch):
    """The revalidation is an addition, not a rewrite: a client that sends
    no If-None-Match gets exactly the rows it always got."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 3)
    r = client.get(URL)
    assert r.status_code == 200
    body = r.json()
    assert sorted(s["id"] for s in body["sessions"]) == ["s0", "s1", "s2"]
    # every row still carries the FULL contract: no field was traded away
    # for the 304, which is the whole case against a projection
    for row in body["sessions"]:
        assert set(row) == set(models.SessionRow.model_fields)
        models.SessionRow.model_validate(row)


def test_the_read_only_pass_still_runs_for_the_full_body(tmp_path, monkeypatch):
    """The listing's verdict pass is what fills ``read_only``; it is not
    something a cheaper path may skip, because the full body is still the
    default answer."""
    client, lc = _make(tmp_path, monkeypatch)
    _rows(lc, 2)
    rows = lc.cfg.registry.list_sessions(include_released=False)
    assert set(_read_only_flags(lc, rows)) == {"s0", "s1"}
    listed = {s["id"]: s["read_only"] for s in client.get(URL).json()["sessions"]}
    assert listed == {"s0": False, "s1": False}
