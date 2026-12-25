"""The learning routes: the queue's body, the human's answers, the badges.

The registry, the delivery service and the ledger engine are the real ones;
only the lifecycle is a stub.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import MethodType, SimpleNamespace

import httpx2
from fastapi.testclient import TestClient

from app.api import models
from app.api.app import EDGE_KEY_HEADER, build_app
from app.api.sse import SseHub
from app.delivery.service import Delivery
from app.delivery.usage import UsageMeter
from app.iso.layout import state_paths
from app.learn import LEDGER_DIR, LEDGER_FILE, Learnings, entry_id
from app.lifecycle import EventFeed
from app.registry import Registry
from _grants import CAPS

SID = "s1"
KEY = "k"

FACT = {
    "host": "careers.example.com",
    "board": "workday-cxs",
    "job": "acme-swe",
    "url": "https://careers.example.com/job/1",
    "seen": "2026-01-02",
    "title": "Experience picker commits on Enter",
    "verified": 'eval "() => window.__wdAddExperience(role, company)"',
    "because": "plain li.click() leaves the row empty; only Enter commits",
}
OTHER = {
    **FACT,
    "host": "jobs.other.example",
    "verified": "fill #postal-code 95131",
    "because": "type races",
}


def fact(**over) -> dict:
    e = {**FACT, **over}
    e["id"] = entry_id(e["verified"], e["because"])
    return e


def make_state(tmp_path, *, widen=True):
    """(app_state, layout). Real registry/delivery/ledger engine; the lifecycle
    is a stub bound to the real :meth:`Lifecycle.ingest_learnings`, so the
    badge event is the production one."""
    root = Path(tmp_path) / "state"
    state = state_paths(str(root))
    reg = Registry(root / "registry.db")
    # TestClient answers on its own thread; widen the connection (the
    # loop-thread shape is covered by test_the_queue_is_loop_thread_work).
    if widen:
        reg.db.close()
        reg.db = sqlite3.connect(reg.path, check_same_thread=False)
        reg.db.row_factory = sqlite3.Row
    delivery = Delivery(root)
    for s in (SID, "s2"):
        reg.upsert_session(s, slot="slot1", state="live", capabilities=CAPS)
        Path(state.outbox_for(s)).mkdir(parents=True, exist_ok=True)
    hubs: dict[str, SseHub] = {}
    hub = lambda s: hubs.setdefault(s, SseHub(s))  # noqa: E731
    lc = SimpleNamespace(
        live={},
        cfg=SimpleNamespace(registry=reg, gc_idle_days=14.0, state=state),
        events=EventFeed(hub_getter=hub, global_hub=hub("*")),
        files=SimpleNamespace(sweep=lambda *_a, **_k: None),
        usage=UsageMeter(str(root)),
        hub=hub,
        hub_if_present=lambda s: hubs.get(s),
        learnings=Learnings(reg, state, delivery, str(root / "config")),
        shutting_down=False,
    )
    # the badge event is the production ingest, bound to this stub
    from app.lifecycle import Lifecycle

    lc.ingest_learnings = MethodType(Lifecycle.ingest_learnings, lc)
    # the row's read-only glyph is the shipped derivation, bound to this stub
    lc.read_only_grant = MethodType(Lifecycle.read_only_grant, lc)
    app_state = SimpleNamespace(
        registry=reg, lc=lc, delivery=delivery, state=state, boot_report=[]
    )
    return app_state, state


def make_app(tmp_path, *, widen=True):
    """(client, app_state, layout)."""
    app_state, state = make_state(tmp_path, widen=widen)
    client = TestClient(
        build_app(
            app_state,
            SimpleNamespace(browser_origin=None, edge_key=KEY, heartbeat_secs=15),
        ),
        headers={EDGE_KEY_HEADER: KEY},
    )
    return client, app_state, state


def stage(state, *entries: dict, sid: str = SID) -> list[dict]:
    """Write a session's staged ledger the way the agent's writer does."""
    out = Path(state.outbox_for(sid)) / LEDGER_DIR
    out.mkdir(parents=True, exist_ok=True)
    (out / LEDGER_FILE).write_text(
        "".join(json.dumps({k: v for k, v in e.items()}) + "\n" for e in entries)
    )
    return list(entries)


def feed(app_state) -> list[tuple[str, object]]:
    """(kind, parsed detail) for every event the feed holds."""
    out = []
    for e in app_state.lc.events._items:
        try:
            out.append((e["kind"], json.loads(e["detail"])))
        except ValueError:
            out.append((e["kind"], e["detail"]))
    return out


def test_the_body_holds_the_queue_and_the_installed_store(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact())
    app_state.lc.learnings.record(SID, entries)
    got = client.get("/api/v1/learnings")
    assert got.status_code == 200
    body = got.json()
    # the body is the contract's shape, checked against the real queue: the
    # models never run on a response, so this is where their exactness lives
    models.Learnings.model_validate(body)
    assert body["counts"] == {"pending": 1, "accepted": 0, "rejected": 0}
    row = body["learnings"][0]
    assert row["id"] == entries[0]["id"] and row["sid"] == SID
    assert row["status"] == "pending" and row["host"] == FACT["host"]
    assert row["session_live"] is True  # the session that reported it still has a page
    assert body["installed"] == {}
    # ETag'd: the queue's body is immutable until something changes
    etag = got.headers["etag"]
    assert client.get("/api/v1/learnings", headers={"if-none-match": etag}).status_code == 304
    # a filtered view is the server's, over the same body: the rows are the
    # registry's filter, the counts stay global
    filtered = client.get("/api/v1/learnings?status=pending").json()
    assert [r["id"] for r in filtered["learnings"]] == [entries[0]["id"]]
    assert filtered["counts"] == {"pending": 1, "accepted": 0, "rejected": 0}
    assert client.get("/api/v1/learnings?status=rejected").json()["learnings"] == []
    assert client.get("/api/v1/learnings?status=bogus").status_code == 400


def test_accept_installs_and_the_badges_move(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact(), fact(**OTHER))
    app_state.lc.learnings.record(SID, entries)
    ids = [e["id"] for e in entries]
    def badge(url=f"/api/v1/sessions/{SID}"):
        return client.get(url).json()["learnings_pending"]

    assert badge() == 2
    got = client.post("/api/v1/learnings/accept", json={"ids": ids})
    assert got.status_code == 200
    body = got.json()
    models.LearningWrite.model_validate(body)
    assert sorted(body["accepted"]) == sorted(ids)
    assert body["counts"]["accepted"] == 2 and body["counts"]["pending"] == 0
    # one write per host, into the library (not the skill tree), however many
    # facts the tap covered
    assert sorted((f["path"], f["entries"]) for f in body["files"]) == [
        ("jobs/apply/learnings/careers.example.com.jsonl", 1),
        ("jobs/apply/learnings/jobs.other.example.jsonl", 1),
    ]
    for f in body["files"]:
        path = Path(state.lib) / f["path"]
        assert path.is_file() and path.read_text().count("\n") == 1
    # the installed store now rides in the body, and the badge is empty
    installed = client.get("/api/v1/learnings").json()["installed"]
    assert {h: len(rows) for h, rows in installed.items()} == {FACT["host"]: 1, OTHER["host"]: 1}
    assert badge() == 0
    rows = client.get("/api/v1/sessions").json()["sessions"]
    assert {r["id"]: r["learnings_pending"] for r in rows} == {SID: 0, "s2": 0}
    # a global event carries the new badge state (no poll, no per-row fetch)
    kinds = feed(app_state)
    changed = [d for k, d in kinds if k == "learnings_changed"]
    assert changed[-1] == {"action": "accept", "total": 0, "sessions": {}}


def test_the_staged_read_fires_the_badge_event(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact())
    # what the tick and the release call: the gated read's findings, ingested
    assert app_state.lc.ingest_learnings(SID, entries) is True
    assert (
        "learnings_staged",
        {"new": 1, "pending": 1, "pending_total": 1},
    ) in feed(app_state)
    # re-reading the same file is not news: no event, no second row
    assert app_state.lc.ingest_learnings(SID, entries) is False
    assert sum(1 for k, _ in feed(app_state) if k == "learnings_staged") == 1
    assert client.get(f"/api/v1/sessions/{SID}").json()["learnings_pending"] == 1


def test_reject_and_restore_are_answers_too(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact())
    app_state.lc.learnings.record(SID, entries)
    i = entries[0]["id"]
    rejected = client.post("/api/v1/learnings/reject", json={"ids": [i]})
    assert rejected.json() == {
        "rejected": [i],
        "counts": {"pending": 0, "accepted": 0, "rejected": 1},
    }
    models.LearningWrite.model_validate(rejected.json())
    # refusing installs nothing
    assert not Path(state.lib, "jobs").exists()
    restored = client.post("/api/v1/learnings/restore", json={"ids": [i]})
    assert restored.json()["pending"] == [i]
    models.LearningWrite.model_validate(restored.json())
    assert client.get("/api/v1/learnings").json()["counts"]["pending"] == 1
    # a decision on an unknown id is a 404, not a silent no-op
    assert client.post("/api/v1/learnings/reject", json={"ids": ["0" * 12]}).status_code == 404
    # and reject/restore carry ids only: a stray host is a mistake, not a no-op
    assert client.post("/api/v1/learnings/restore", json={"ids": [i], "host": "x.example"}).status_code == 422


def test_a_retarget_moves_where_the_fact_lands(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact())
    app_state.lc.learnings.record(SID, entries)
    i = entries[0]["id"]
    got = client.post(
        "/api/v1/learnings/accept", json={"ids": [i], "host": "icims.com"}
    ).json()
    models.LearningWrite.model_validate(got)
    assert got["files"] == [
        {
            "path": "jobs/apply/learnings/icims.com.jsonl",
            "entries": 1,
            "wrote": True,
            "sha256": got["files"][0]["sha256"],
            "size": got["files"][0]["size"],
            "freed": 0,  # a fresh file grows the library; nothing came back
        }
    ]
    assert list(client.get("/api/v1/learnings").json()["installed"]) == ["icims.com"]
    # a host that survives no host-shaped cleanup is a 400, not a stray file
    assert client.post(
        "/api/v1/learnings/accept", json={"ids": [i], "host": "///"}
    ).status_code == 400
    # an all-dots host cleans to nothing — a 400, never a traversal-shaped path
    assert client.post(
        "/api/v1/learnings/accept", json={"ids": [i], "host": ".."}
    ).status_code == 400


def test_garbage_ids_are_refused_before_the_query(tmp_path):
    client, _app_state, _state = make_app(tmp_path)
    for body in ({"ids": []}, {"ids": [""]}, {"ids": ["../../etc/passwd"]},
                 {"ids": ["ABCDEF012345"]}, {"ids": ["a" * 11]}):
        assert client.post("/api/v1/learnings/accept", json=body).status_code == 400, body
    assert client.delete("/api/v1/learnings/installed/x.example/zz").status_code == 400


def test_prune_takes_a_fact_back_out_of_the_library(tmp_path):
    client, app_state, state = make_app(tmp_path)
    entries = stage(state, fact(), fact(**OTHER))
    app_state.lc.learnings.record(SID, entries)
    client.post("/api/v1/learnings/accept", json={"ids": [e["id"] for e in entries]})
    host = FACT["host"]
    installed = client.get("/api/v1/learnings").json()["installed"][host]
    victim = installed[0]["id"]
    got = client.delete(f"/api/v1/learnings/installed/{host}/{victim}")
    assert got.status_code == 200 and got.json()["pruned"] == 1
    models.LearningFile.model_validate(got.json())
    body = client.get("/api/v1/learnings").json()
    # that host held one fact, and an empty ledger is not a file: the host
    # leaves the listing. The other host's file is untouched.
    assert list(body["installed"]) == [OTHER["host"]]
    # the row that claimed this fact is answered, not left claiming a knowledge
    # the store no longer holds
    assert {r["id"]: r["status"] for r in body["learnings"]}[victim] == "rejected"
    # a second prune of the same fact is the 404 the human should see
    assert client.delete(f"/api/v1/learnings/installed/{host}/{victim}").status_code == 404
    assert client.delete(f"/api/v1/learnings/installed/nope.example/{victim}").status_code == 404


def test_no_uid_means_no_read(tmp_path):
    # the background-sweep rule: without a slot uid there is no read
    client, app_state, state = make_app(tmp_path)
    stage(state, fact())
    assert app_state.lc.learnings.read_staged(SID, None) is None
    assert app_state.lc.learnings.read_staged(SID, os.getuid())


async def test_the_queue_is_loop_thread_work(tmp_path):
    """The production shape: a registry connection opened on the loop thread
    and never widened, so a route that moves its registry work to a worker
    thread fails here."""
    app_state, state = make_state(tmp_path, widen=False)
    app = build_app(
        app_state, SimpleNamespace(browser_origin=None, edge_key=KEY, heartbeat_secs=15)
    )
    entries = stage(state, fact())
    app_state.lc.learnings.record(SID, entries)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers={EDGE_KEY_HEADER: KEY},
    ) as raw:
        got = await raw.get("/api/v1/learnings")
        assert got.status_code == 200
        assert got.json()["counts"]["pending"] == 1
        answered = await raw.post(
            "/api/v1/learnings/accept", json={"ids": [entries[0]["id"]]}
        )
        assert answered.status_code == 200
        assert answered.json()["counts"]["accepted"] == 1
