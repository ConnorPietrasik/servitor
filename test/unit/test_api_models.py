"""The API's response contract: no route undocumented, and the models tell
the truth about what the producers build.

Three gates, because a response model has two ways to be wrong and only one
of them is about the models.

**Coverage.** A route added without ``responds()`` answers correctly and
appears in the schema with an EMPTY body — a client generator silently
learns nothing, which is the exact failure the models exist to prevent. So
every route in the document must describe its 2xx, and the exemptions are
named: the streams and the byte bodies, which answer a media type and have
no schema to give. And the converse runs over the app itself: a route that
never REACHES the document is invisible to the check above, so every route
the app serves must appear in it — the websocket viewer is the one named
absence, OpenAPI having no medium for it.

**Producer truth.** The models describe payloads built by hand elsewhere and
never run on a response (``responds()`` documents with ``responses``, so the
producer's dict is the wire), so this is the only place the two halves meet:
each model is checked against the function that builds it — a real
``_row_dict`` over a real registry row, the real picker payload, a real
catalogue dict, a real usage walk, a real transcript entry. ``extra="forbid"``
makes the check two-way, so what these catch is a model that has stopped
telling the truth in EITHER direction: a producer that stops emitting a field
the model calls required, emits one of another type, or starts emitting a key
the model has not caught up with. All three are a client breaking on a phone
that nothing on the web UI would notice.

**The wire.** Naming a model next to its producer proves the pair agrees; it
says nothing about whether the ROUTE documents that producer. So the last
section drives real routes over the shared file harness and validates each
body against the model the PUBLISHED document names for its code, resolved
through the ``$ref`` — a route whose ``responds()`` names the wrong shape,
and the 499 that carries a resume handle instead of a reason, are only
catchable this way.

Where the rest of the models meet their producers: the harnesses that own
them. The real queue validates ``Learnings``/``LearningWrite``/``LearningFile``
in ``test_learn_api``; the real pool and lifecycle validate the planned
``BrowserStatus`` (plus handoff and watch) in ``test_browser_api``; the real
naming routes validate ``Named``/``Autonamed`` in ``test_session_name_api``.

What is checked nowhere, and why it is not faked: the bodies only a live pi
process answers — a disposition, a probe result, a fork record, a create's
row, a release verdict — and the browser bodies assembled over a stubbed
process stack. A stub that invented those bodies would prove the model
agrees with the stub, so they are exact by inspection: the models name the
keys the producers emit, and a change to either half is a review finding,
not a red suite.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from app import caps
from app.api import app as app_mod
from app.api import models
from app.api.app import EDGE_KEY_HEADER, build_app
from app.api.content import CONTENT, keeper
from app.api.models import (
    BrowserStatus,
    Capabilities,
    ExtensionDialog,
    Forked,
    ModelSwitch,
    Msg,
    ModelCatalog,
    Payload,
    SessionList,
    SessionRow as SessionView,
    Usage,
)
from app.api.transcript import entry_to_message
from app.delivery.usage import area_usage
from app.iso import browser, configswap
from app.iso.layout import state_paths
from app.iso.models import Catalog, ModelRef
from app.registry import LIVE, Registry
from _filesapp import make_client, upload
from _grants import CAPS, stage_config

KEY = "k"
SID = "model-sess-1"

#: The routes whose 2xx is not a JSON body: they answer a media type, and
#: the media type IS the schema. Naming a route here is a decision about the
#: document, never a way to make the coverage check pass.
STREAMED = {
    ("GET", "/api/v1/sessions/{sid}/events"),
    ("GET", "/api/v1/events"),
}
BYTES = {
    ("GET", "/api/v1/sessions/{sid}/browser/frame/{seq}"),
    ("GET", "/api/v1/sessions/{sid}/files/archive"),
    ("GET", "/api/v1/sessions/{sid}/files/{path}"),
    ("GET", "/api/v1/files/keep/{path}"),
    ("GET", "/api/v1/files/lib/{path}"),
}


def _spec() -> dict:
    """The published document. The app is built over an empty stand-in — the
    trick ``make openapi`` rides: the shapes come from the annotations, so no
    guest, no state volume and no .env are involved in reading them."""
    app = build_app(
        SimpleNamespace(),
        SimpleNamespace(browser_origin=None, edge_key=KEY, heartbeat_secs=15),
    )
    return TestClient(app, headers={EDGE_KEY_HEADER: KEY}).app.openapi()


def test_every_route_documents_its_2xx_body():
    undeclared = []
    for path, ops in _spec()["paths"].items():
        for method, op in ops.items():
            if method == "parameters":
                continue  # the shared-parameter object, not an operation
            route = (method.upper(), path)
            codes = [c for c in op.get("responses", {}) if c.startswith("2")]
            if not codes:
                undeclared.append(f"{route[0]} {route[1]}: no 2xx documented")
                continue
            if route in STREAMED or route in BYTES:
                continue
            for code in codes:
                content = op["responses"][code].get("content") or {}
                for ctype, media in content.items():
                    if ctype == "application/json" and not media.get("schema"):
                        undeclared.append(f"{route[0]} {route[1]} {code}: empty body")
    assert not undeclared, "routes with no response model:\n  " + "\n  ".join(undeclared)


def test_the_exemptions_are_streams_and_bytes_and_nothing_else():
    """A route listed above must really answer a stream or bytes: the
    exemption cannot become a place a forgotten JSON body hides."""
    spec = _spec()["paths"]
    for method, path in sorted(STREAMED | BYTES):
        op = spec[path][method.lower()]
        code = next(c for c in op["responses"] if c.startswith("2"))
        content = op["responses"][code].get("content") or {}
        assert "application/json" not in content, f"{path} still documents JSON"
        assert len(content) == 1, f"{path} documents {sorted(content)}"


def test_the_document_names_every_route_the_app_serves():
    """The coverage check walks the document; this walks the app. The named
    absences are the two that have no JSON body to describe: the SPA fallback
    (a UI surface, ``include_in_schema=False``) and the websocket viewer —
    pinning its path here makes a second WS endpoint a red suite, not a
    silent gap in the contract."""
    app = build_app(
        SimpleNamespace(),
        SimpleNamespace(browser_origin=None, edge_key=KEY, heartbeat_secs=15),
    )
    doc = _spec()["paths"]
    for route in app.routes:
        kind = type(route).__name__
        if kind == "APIWebSocketRoute":
            assert route.path == "/api/v1/sessions/{sid}/browser/ws", (
                f"{route.path}: a websocket endpoint — OpenAPI has no medium "
                "for it; decide its story before shipping one"
            )
            continue
        if kind != "APIRoute" or not route.include_in_schema:
            continue
        # the document spells a path converter away: {path:path} is {path}
        path = re.sub(r"\{(\w+):\w+\}", r"{\1}", route.path)
        assert path in doc, f"{sorted(route.methods)} {route.path}: absent from the document"


# ---------------------------------------------------------------------- #
# the models against the functions that build what they describe           #
# ---------------------------------------------------------------------- #


def _accepts(model: type[BaseModel], payload) -> None:
    try:
        model.model_validate(payload)
    except ValidationError as e:
        raise AssertionError(f"{model.__name__} rejected what it describes:\n{e}")


def test_the_sessions_listing_model_matches_the_row_builder():
    """The phone's home screen: the real ``_row_dict`` over a real row."""
    reg = Registry(":memory:")
    reg.upsert_session(
        SID, display_name="probe", slot="slot1", state=LIVE, capabilities=CAPS
    )
    row = reg.get(SID)
    lc = SimpleNamespace(live={})  # no process: the offline shape
    _accepts(SessionList, {"sessions": [app_mod._row_dict(row, lc, 3, False)]})
    first = SessionList.model_validate(
        {"sessions": [app_mod._row_dict(row, lc, 3, False)]}
    ).sessions[0]
    assert (first.id, first.slot, first.state) == (SID, "slot1", LIVE)
    # null on an offline row, and a live verdict off an absent process: the
    # two claims the field types exist to make
    assert first.model is None and first.busy is False and first.live_process is False
    assert first.learnings_pending == 3


def test_the_picker_model_matches_the_picker_payload(tmp_path):
    """The create screen's sheet: ONE shape, shared with the stdio door."""
    state = state_paths(str(Path(tmp_path) / "state"))
    stage_config(state)
    lower = configswap.active_dir(str(state.config))
    catalogue = caps.load(lower)
    payload = {
        "config_version": "v-test",
        **caps.picker_payload(catalogue, ["default"], list(catalogue.presets.values())),
    }
    _accepts(Capabilities, payload)
    got = Capabilities.model_validate(payload)
    assert got.presets and got.presets[0].sha and got.groups


def test_the_catalog_model_matches_as_dict():
    payload = Catalog(
        version="v3",
        default=ModelRef(provider="omnissiah", id="m", name="M", input=("text",),
                         context_window=200_000, max_tokens=8_192),
        models=(ModelRef(provider="omnissiah", id="m", name="M", input=("text",),
                         context_window=None, max_tokens=None),),
    ).as_dict()
    _accepts(ModelCatalog, payload)
    got = ModelCatalog.model_validate(payload)
    assert got.default.contextWindow == 200_000 and got.models[0].maxTokens is None


def test_the_usage_model_matches_the_meter(tmp_path):
    """Both branches: the walked volume, and the unreadable one — which
    answers FEWER keys than the report and must still validate."""
    root = Path(tmp_path) / "state"
    (root / "outbox" / SID).mkdir(parents=True)
    (root / "outbox" / SID / "report.md").write_bytes(b"# report\n")
    _accepts(Usage, {**area_usage(str(root)), "gc_idle_days": 14.0})
    # the error branch: the route still appends gc_idle_days to whatever
    # the meter answered
    _accepts(Usage, {**area_usage(str(Path(tmp_path) / "nowhere")),
                     "gc_idle_days": 14.0})


def test_the_browser_status_model_matches_an_unplannable_session():
    """The 200-with-a-reason branch: a session with no browser is not a 503."""
    payload = browser.absent_status(SID, "slot1", "no browser pool on this host", False)
    _accepts(BrowserStatus, payload)
    got = BrowserStatus.model_validate(payload)
    assert got.up is False and got.problems == ["no browser pool on this host"]


def test_the_message_model_matches_the_transcript_mapper():
    """The reattach base's rows, including the branchiest shape (a tool
    result carrying an image) and the lean projection of it — a withheld body
    must still be describable, or a client cannot tell empty from not-shown.
    The assistant row is the interleaved one: text, a thinking part and a
    tool call, so the order manifest (``blocks``) is exercised rather than
    merely declared."""
    result = entry_to_message({
        "id": "e2", "parentId": "e1", "timestamp": "2026-01-01T00:00:00.000Z",
        "type": "message",
        "message": {"role": "toolResult", "toolCallId": "c1", "toolName": "read",
                    "content": [{"type": "text", "text": "hi"},
                                {"type": "image", "data": "aGk=", "mimeType": "image/png"}],
                    "isError": False},
    })
    user = entry_to_message({
        "id": "e1", "parentId": None, "timestamp": "2026-01-01T00:00:00.000Z",
        "type": "message",
        "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
    })
    asked = entry_to_message({
        "id": "e3", "parentId": "e2", "timestamp": "2026-01-01T00:00:00.001Z",
        "type": "message",
        "message": {"role": "assistant", "model": "omnissiah:default",
                    "usage": {"input": 10, "output": 2}, "api": "messages",
                    "stopReason": "end_turn",
                    "content": [
                        {"type": "thinking", "thinking": "weigh it",
                         "thinkingSignature": "sig"},
                        {"type": "text", "text": "reading that"},
                        {"type": "toolCall", "id": "c1", "name": "read",
                         "arguments": {"path": "outbox/report.md"}},
                    ]},
    })
    for msg in (result, user, asked):
        _accepts(Msg, msg)
    assert [b["kind"] for b in asked["blocks"]] == ["thinking", "text", "tool"]
    assert asked["thinking_signature"] == "sig" and asked["usage"] == {
        "input": 10, "output": 2
    }
    assert result["images"][0]["mime"] == "image/png"
    lean = CONTENT.redact(result, keeper(frozenset()))
    _accepts(Msg, lean)
    assert lean["result"] == "" and lean["result_omitted"] is True


def test_a_model_is_exact_about_what_its_producer_emits():
    """The rule both halves rest on, checked in both directions. Nothing
    validates an outgoing payload, so a model's whole job is to be exact
    about the payload it describes: it must not require more than the
    producer emits, and it must not be silent about less. ``forbid`` is the
    second half — a key the producer invented and this file never heard of
    is a document that disagrees with the wire, and it fails here rather
    than in someone's generated client."""
    assert issubclass(SessionView, Payload)
    assert Payload.model_config["extra"] == "forbid"
    payload = {
        "id": "x", "display_name": "x", "named": False, "slot": "slot1",
        "state": "live", "busy": False, "stable": False,
        "capabilities": CAPS.to_json(), "read_only": False, "browser": False,
        "browser_handoff": None, "interrupted": False,
        "session_file": None, "config_version": None,
        "model": None, "update_waiting": False, "new_extensions": [],
        "learnings_pending": 0, "last_activity": 0.0, "live_process": False,
        "dialogs_pending": 0,
    }
    SessionView.model_validate(payload)  # no more than the producer emits
    with pytest.raises(ValidationError):
        SessionView.model_validate({**payload, "brand_new_field": "kept"})


def test_the_switch_model_matches_the_ref_normalizer():
    """The switch's answer names the model the way the lifecycle's own
    normalizer does — the one function both sources of a model ride."""
    from app.lifecycle import Lifecycle

    _accepts(ModelSwitch, {"model": Lifecycle._model_ref(
        {"provider": "omnissiah", "id": "m", "name": "M"})})


def test_the_pass_through_models_leave_pi_keys_open():
    """Fork and dialogs answer a pi record verbatim (``**out`` / the raw
    ``extension_ui_request``): the model declares the keys our code reads
    and forbids nothing pi owns — the wire's ``text``/``type`` must validate."""
    Forked.model_validate({"forked": True, "cancelled": False, "text": "hi"})
    ExtensionDialog.model_validate(
        {"type": "extension_ui_request", "id": "d-1", "method": "confirm",
         "title": "Clear session?"}
    )


# ---------------------------------------------------------------------- #
# the wire against the document                                           #
# ---------------------------------------------------------------------- #
#
# The producer-truth checks above name each model and the function that builds
# it. These drive real routes instead and resolve the model THROUGH the
# published document, so the two halves are checked against each other rather
# than against a name typed in a test: a route whose ``responds()`` names the
# wrong shape, or a producer that starts emitting a key its model never heard
# of, fails here — and ``extra="forbid"`` is what makes the second half true.


def _documented(client, template: str, method: str, code: str) -> type[Payload]:
    """The model the PUBLISHED document names for this operation's ``code``.

    Resolved through the ``$ref`` on purpose: the check compares a live
    producer's bytes against the contract a generated client is built from."""
    op = client.app.openapi()["paths"][template][method.lower()]
    schema = op["responses"][code]["content"]["application/json"]["schema"]
    ref = schema.get("$ref")
    assert ref, f"{method} {template} {code} documents no single model: {schema}"
    return getattr(models, ref.rsplit("/", 1)[-1])


def _wire(client, response, template: str, method: str, code: str) -> None:
    """A real body must satisfy the document's model for that code."""
    assert response.status_code == int(code), (
        f"{method} {template}: wanted {code}, got {response.status_code}: "
        f"{response.text[:200]}"
    )
    _accepts(_documented(client, template, method, code), response.json())


UPLOAD_T = "/api/v1/sessions/{sid}/files/upload"
FILES_T = "/api/v1/sessions/{sid}/files"
UPLOADED_T = "/api/v1/sessions/{sid}/files/uploads/{name}"
STAGED_T = "/api/v1/sessions/{sid}/staged"
CHUNK_T = "/api/v1/sessions/{sid}/staged/{upload_id}/chunk"
ONE_STAGED_T = "/api/v1/sessions/{sid}/staged/{upload_id}"
COMPLETE_T = "/api/v1/sessions/{sid}/staged/{upload_id}/complete"
KEEP_T = "/api/v1/sessions/{sid}/files/keep"
LIB_T = "/api/v1/sessions/{sid}/files/lib"
ATTACH_T = "/api/v1/sessions/{sid}/files/attach"
KEPT_T = "/api/v1/files"
KEPT_ONE_T = "/api/v1/files/keep/{path}"
LIB_ALL_T = "/api/v1/files/lib"
DIALOGS_T = "/api/v1/sessions/{sid}/dialogs"
MESSAGES_T = "/api/v1/sessions/{sid}/messages"


def test_the_upload_flow_answers_what_the_document_promises(tmp_path):
    """The one-shot, the listing that shows it, and its removal."""
    client, _, _root = make_client(tmp_path)
    _wire(client, upload(client, "notes.md", b"# notes"), UPLOAD_T, "POST", "201")
    _wire(client, client.get("/api/v1/sessions/s1/files"), FILES_T, "GET", "200")
    _wire(
        client,
        client.patch(
            "/api/v1/sessions/s1/files/uploads/notes.md", json={"to": "memo.md"}
        ),
        UPLOADED_T,
        "PATCH",
        "200",
    )
    _wire(
        client,
        client.delete("/api/v1/sessions/s1/files/uploads/memo.md"),
        UPLOADED_T,
        "DELETE",
        "200",
    )


def test_the_staged_flow_answers_what_the_document_promises(tmp_path):
    """Open, chunk, finish — plus a cancel, whose shape no completed upload
    ever answers."""
    client, _, _root = make_client(tmp_path)
    opened = client.post("/api/v1/sessions/s1/staged?name=big.bin")
    _wire(client, opened, STAGED_T, "POST", "201")
    uid = opened.json()["upload_id"]
    _wire(
        client,
        client.put(
            f"/api/v1/sessions/s1/staged/{uid}/chunk?offset=0",
            content=b"payload",
            headers={"content-type": "application/octet-stream"},
        ),
        CHUNK_T,
        "PUT",
        "200",
    )
    # a chunk that is not at the standing size is the resume handle: the
    # server's size and nothing else
    _wire(
        client,
        client.put(
            f"/api/v1/sessions/s1/staged/{uid}/chunk?offset=0",
            content=b"again",
            headers={"content-type": "application/octet-stream"},
        ),
        CHUNK_T,
        "PUT",
        "409",
    )
    _wire(client, client.get("/api/v1/sessions/s1/staged"), STAGED_T, "GET", "200")
    _wire(
        client,
        client.post(f"/api/v1/sessions/s1/staged/{uid}/complete"),
        COMPLETE_T,
        "POST",
        "201",
    )
    other = client.post("/api/v1/sessions/s1/staged?name=spare.bin")
    _wire(client, other, STAGED_T, "POST", "201")
    _wire(
        client,
        client.delete(f"/api/v1/sessions/s1/staged/{other.json()['upload_id']}"),
        ONE_STAGED_T,
        "DELETE",
        "200",
    )


def test_the_keep_library_and_attach_flows_match_their_documents(tmp_path):
    """The shelf, the library, and a file crossing between sessions — the
    three destinations a delivered file can take."""
    client, _, _root = make_client(tmp_path)
    upload(client, "dataset.csv", b"a,b\n1,2\n")
    _wire(
        client,
        client.post(
            "/api/v1/sessions/s1/files/keep", json={"path": "uploads/dataset.csv"}
        ),
        KEEP_T,
        "POST",
        "201",
    )
    _wire(client, client.get("/api/v1/files"), KEPT_T, "GET", "200")
    _wire(
        client,
        client.post(
            "/api/v1/sessions/s1/files/lib", json={"path": "uploads/dataset.csv"}
        ),
        LIB_T,
        "POST",
        "201",
    )
    _wire(client, client.get("/api/v1/files/lib"), LIB_ALL_T, "GET", "200")
    _wire(
        client,
        client.post(
            "/api/v1/sessions/s2/files/attach",
            json={"source": "s1", "path": "uploads/dataset.csv"},
        ),
        ATTACH_T,
        "POST",
        "201",
    )
    _wire(
        client,
        client.delete("/api/v1/files/keep/s1/dataset.csv"),
        KEPT_ONE_T,
        "DELETE",
        "200",
    )


def test_the_read_only_endpoints_match_their_documents(tmp_path):
    """The two every client touches before anything else: the probe and the
    meters."""
    client, _, _root = make_client(tmp_path)
    _wire(client, client.get("/healthz"), "/healthz", "GET", "200")
    _wire(client, client.get("/api/v1/usage"), "/api/v1/usage", "GET", "200")


def test_a_refusal_is_the_documented_shape(tmp_path):
    """``Detail`` is the most-documented model in the contract — every route
    names it on 400/403/404/409 — and no producer builds it by hand: the
    refusal IS the producer. One of each family, checked against the document
    a client generates from."""
    client, _, _root = make_client(tmp_path)
    cases = (
        (UPLOADED_T, "DELETE", "404",
         lambda: client.delete("/api/v1/sessions/s1/files/uploads/nothing-here")),
        (DIALOGS_T, "GET", "409", lambda: client.get("/api/v1/sessions/s1/dialogs")),
        (MESSAGES_T, "GET", "400",
         lambda: client.get("/api/v1/sessions/s1/messages", params={"want": "nope"})),
    )
    for template, method, code, call in cases:
        response = call()
        assert response.status_code == int(code), (
            f"{method} {template}: wanted {code}, got {response.status_code}: "
            f"{response.text[:200]}"
        )
        _accepts(_documented(client, template, method, code), response.json())


def test_the_dropped_upload_hands_back_the_documented_resume_handle(tmp_path, monkeypatch):
    """The 499 — the one non-2xx code a route documents through
    ``responds()``'s ``also`` rather than the app's error block, because it
    carries a handle instead of a reason. Nothing else in the suite reads its
    body against the contract."""
    from starlette.requests import ClientDisconnect

    from app.delivery.upload import Staged

    async def _drop(self, upload_id, offset, aiter):
        raise ClientDisconnect()

    monkeypatch.setattr(Staged, "append_stream", _drop)
    client, _, _root = make_client(tmp_path)
    _wire(
        client,
        upload(client, "drops.txt", b"half"),
        UPLOAD_T,
        "POST",
        "499",
    )
