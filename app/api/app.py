"""The servitor HTTP/SSE API.

One published port (the container's loopback ingress, edge-only; the
Portcullis panel is the only public front). The front door over the same
Lifecycle the stdio protocol used — lifecycle semantics unchanged.

Routes:

    GET    /healthz
    GET    /api/v1/sessions              (ETag/304: the one list a client
                                          refetches per stream frame)
    POST   /api/v1/sessions              (body: display_name?, preset? xor
                                                     capabilities? (+ prompt?) —
                                                     a create-time capability grant)
    GET    /api/v1/capabilities          (atoms + groups + saved sets + prompt names)
    POST   /api/v1/presets               (save a capability set as a named preset)
    DELETE /api/v1/presets/{id}          (a human's set only)
    GET    /api/v1/sessions/{id}/capabilities (what this session launched with)
    GET    /api/v1/sessions/{id}
    POST   /api/v1/sessions/{id}/prompt
    POST   /api/v1/sessions/{id}/steer
    POST   /api/v1/sessions/{id}/follow-up
    POST   /api/v1/sessions/{id}/abort
    GET    /api/v1/sessions/{id}/probe
    GET    /api/v1/sessions/{id}/messages  (?want=... the same content
                                             projection as the stream —
                                             one ?want= per entry, lean by
                                             default; a category, tool:<id>
                                             per open call, think:<id> per
                                             message whose reasoning is open)
    POST   /api/v1/sessions/{id}/fork
    GET    /api/v1/models                          (catalog of the ACTIVE config version; ETag/304)
    GET    /api/v1/sessions/{id}/models            (catalog of THIS session's own config version; ETag/304)
    POST   /api/v1/sessions/{id}/model             (switch model; mid-run allowed)
    POST   /api/v1/sessions/{id}/name              (the human's name; final — the auto-namer never overrides it)
    POST   /api/v1/sessions/{id}/autoname          (ask the forked namer for an unnamed session: advisory, idempotent, never blocking)
    GET    /api/v1/sessions/{id}/dialogs
    POST   /api/v1/sessions/{id}/dialogs/{dialog_id}/answer
    POST   /api/v1/sessions/{id}/stable
    POST   /api/v1/sessions/{id}/release
    GET    /api/v1/sessions/{id}/browser            (pool status: endpoints, profile, problems)
    POST   /api/v1/sessions/{id}/browser            (raise it — the explicit start)
    POST   /api/v1/sessions/{id}/browser/stop
    POST   /api/v1/sessions/{id}/browser/resize  (window size; grows past the framebuffer by re-raising the stack)
    POST   /api/v1/sessions/{id}/browser/wipe      (human-only: delete the slot's durable profile)
    POST   /api/v1/sessions/{id}/browser/handoff    (a human is needed: row flag + event)
    POST   /api/v1/sessions/{id}/browser/watch      (this viewer wants frames: on/off)
    GET    /api/v1/sessions/{id}/browser/frame/{seq} (one in-RAM frame; 404 once rolled)
    WS     /api/v1/sessions/{id}/browser/ws         (human viewer: RFB bytes to the slot's x11vnc)
    GET    /api/v1/sessions/{id}/events            (SSE; Last-Event-ID resume;
                                                     ?want=... per-subscriber
                                                     content projection —
                                                     one ?want= per entry,
                                                     lean by default; a
                                                     category, or tool:<id>
                                                     per call on screen.
                                                     think:<id> is a
                                                     /messages-only ask)
    GET    /api/v1/events                          (app-wide SSE: session list, no poll;
                                                     ?kinds=a,b is a per-subscription
                                                     view of it — only those kinds
                                                     are delivered)
    GET    /api/v1/sessions/{id}/files             (ETag/304; outbox + uploads)
    POST   /api/v1/sessions/{id}/files/upload      (one-shot; no size cap;
                                                     a mid-body drop answers 499
                                                     and leaves the part resumable)
    POST   /api/v1/sessions/{id}/files/keep        (a hardlink into keep/<sid>/)
    POST   /api/v1/sessions/{id}/files/lib         (save into the shared library, lib/)
    POST   /api/v1/sessions/{id}/files/attach      (another session's file, or "keep")
    GET    /api/v1/sessions/{id}/files/archive     (streamed zip; repeated path=)
    GET    /api/v1/sessions/{id}/files/{path}      (outbox/... | uploads/...)
    GET    /api/v1/sessions/{id}/thumbs/{path}     (a derived JPEG view;
                                                     ETag/304, never pinned;
                                                     406 when there is no
                                                     picture to draw)
    PATCH  /api/v1/sessions/{id}/files/uploads/{path}    (rename, within the inbox)
    PATCH  /api/v1/sessions/{id}/files/outbox/{path}     (rename/move inside outbox)
    DELETE /api/v1/sessions/{id}/files/uploads/{path}
    DELETE /api/v1/sessions/{id}/files/outbox/{path}
    POST   /api/v1/sessions/{id}/staged            (open a resumable upload)
    GET    /api/v1/sessions/{id}/staged            (what is staged — the resume list)
    PUT    /api/v1/sessions/{id}/staged/{uid}/chunk        (append AT offset; 409 carries it)
    POST   /api/v1/sessions/{id}/staged/{uid}/complete     (hash whole, deliver)
    DELETE /api/v1/sessions/{id}/staged/{uid}      (explicit cancel)
    GET    /api/v1/files                           (the kept shelf, across sessions)
    GET    /api/v1/files/keep/{path}               (download a kept file)
    DELETE /api/v1/files/keep/{path}               (un-keep; the only keep deletion)
    GET    /api/v1/files/lib                       (the shared library, ETag/304)
    GET    /api/v1/files/lib/{path}                (download a library file)
    DELETE /api/v1/files/lib/{path}                (delete from the library)
    GET    /api/v1/learnings                       (the review queue + installed ledgers, ETag/304)
    POST   /api/v1/learnings/accept                (install proposals into lib/jobs/apply/learnings/)
    POST   /api/v1/learnings/reject                (refuse proposals; the row stays)
    POST   /api/v1/learnings/restore               (a decision back to pending)
    DELETE /api/v1/learnings/installed/{host}/{learning_id} (prune one installed fact)
    GET    /api/v1/usage                           (state-volume byte meters)
    POST   /panel/sessions/{id}/action             (whitelist)

Rules: authz is per session (released/unknown ⇒ 404, other sessions never
leaked; file paths cannot escape the session dirs, and root reads only the
inodes the session's own uid owns). The static UI fallback
only serves files that RESOLVE inside ui/dist (the app runs as root; a
percent-decoded ``..`` or an escaping symlink must not walk out). The LLM
key is env-only — never in any request or response. SSE: monotonic integer
ids per session; replay from the bounded ring via Last-Event-ID/?after=;
a position past the ring edge — or one this hub never issued (a
reconnect after an app restart) — is a ``gap`` event (client re-syncs
via the API — never partial data). The run NEVER feeds back on
delivery: a slow consumer that falls behind the ring simply gets a gap.
No caps: uploads/downloads stream to/from disk.

Shapes: every JSON body is described by a model in :mod:`app.api.models`,
so the exported document (``make openapi``) carries the responses and not
only the inputs. Those models DESCRIBE the payloads the producers build by
hand and never run on one: ``responds()`` documents with ``responses`` and
never ``response_model``, so the producer's dict is the wire and a model can
neither drop a key nor turn a producer slip into a 500 (that module's
docstring carries the rule). The streams and the byte bodies have a media
type instead of a schema.

Grouping: the document carries one OpenAPI tag per surface — a feature a
client works on, not a URL prefix (:data:`SURFACES`), derived at route
construction and never spelled at a decorator. A session's sub-tree answers
to its own feature (its files are ``files``, its browser ``browser``, its
stream ``events``), so no group is a whole product. ``/panel`` is its own
surface: the whitelist the web panel drives, not the phone's API.

Admission: the edge credential gate is active when ``SERVITOR_EDGE_KEY``
is set — always in production (baked into the image at build, re-injected
by the sync's key slice, certified by the doctor's keyed/keyless probes);
unset in dev/standalone, where the app authenticates nobody and the bind is
the control. When active, EVERY request must carry
``X-Servitor-Edge-Key`` — the value the Traefik ``servitor-edge``
middleware injects after the auth chain, overwriting anything a client
sends. :class:`EdgeKeyMiddleware` (pure-ASGI; wraps the whole app, the
/assets StaticFiles mount included — route-level dependencies never reach
a mount; websocket upgrades are checked the same way) constant-time-
verifies it before any route runs and answers one uniform 403 for missing
vs wrong. Why the credential: the guest firewall admits the port from the
WHOLE edge subnet (the proxy's source IP is indistinguishable from a
neighbor's), and that subnet carries the public gpu fleet — a compromised
neighbor must not drive the agent or read its files directly. It stops no
internet attacker (Authelia 2FA + the admins-only rule stays the human
gate) — its population is unauthenticated in-subnet callers.

Extension dialogs (select/confirm/input/editor) park in the session's
process until the human answers (or aborts): the pending set is listed via
GET .../dialogs and answered via POST .../dialogs/{id}/answer. pi may
resolve one on its own (its timeout, or an abort); the run's settle sweeps
the park and publishes `extension_dialog_resolved`. A dialog dies with its
process; nothing survives a respawn.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
import signal
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.content import THINK_PREFIX, parse_want
from app.api.models import (
    Autonamed,
    BrowserHandoff,
    BrowserResized,
    BrowserStarted,
    BrowserStatus,
    BrowserStopped,
    BrowserWatch,
    BrowserWiped,
    Capabilities,
    Delivered,
    Detail,
    Deleted,
    Dialogs,
    Disposition,
    Forked,
    Health,
    Kept,
    Learnings,
    LearningFile,
    LearningWrite,
    Lib,
    Messages,
    ModelCatalog,
    ModelSwitch,
    Named,
    Ok,
    PanelActionResult,
    Payload,
    Preset,
    ProbeResult,
    Released,
    Renamed,
    Removed,
    ServerError,
    SessionCapabilities,
    SessionCreated,
    SessionFileList,
    SessionList,
    # the registry's own SessionRow is the durable row; this is the API's
    # view of it, and carries the name the UI's types already use for it
    SessionRow as SessionView,
    StagedCancelled,
    StagedList,
    StagedOffset,
    StagedOpened,
    StoredRow,
    UploadResumable,
    Usage,
)
from app.api.sse import HEARTBEAT, stream_events
from app import caps
from app.delivery.archive import ArchiveError, stream_zip
from app.delivery.store import (
    DeliveryError,
    FileNotDelivered,
    mime_cached,
    mime_for,
    safe_relpath,
    sha_cached,
    sniff_mime,
)
from app.delivery.thumbs import ThumbError, TooLarge, thumb_for
from app.delivery.upload import OffsetMismatch, StagedError
from app.iso import browser
from app.iso import mounts as M
from app.iso.configswap import ConfigSwapError
from app.iso.configswap import active_version as config_active_version
from app.iso.configswap import require_active_dir
from app.iso.models import CatalogError, read_catalog
from app.iso.spawn import slot_identity
from app.learn import clean_host
from app.lifecycle import (
    GLOBAL_EVENTS,
    PROBES,
    Lifecycle,
    NoTranscript,
    SessionNotResumable,
)
from app.iso.slots import SlotOutsidePool
from app.registry import (
    ALLOCATED,
    LEARN_ACCEPTED,
    LEARN_PENDING,
    LEARN_REJECTED,
    LIVE,
    SessionRow,
)
from app.rpc.session import ModelSwitchFailed, PromptRejected, SpawnFailure

log = logging.getLogger("servitor.api")

API_VERSION = "v1"
PANEL_ACTIONS = ("start", "steer", "prompt", "abort", "release")

# The edge credential header. The value is injected by Traefik's
# `servitor-edge` headers middleware AFTER the auth chain — customRequestHeaders
# overwrites any client-supplied value, so a neighbor on the edge subnet
# cannot forge it without the secret.
EDGE_KEY_HEADER = "X-Servitor-Edge-Key"

# How long the viewer route waits for the slot's x11vnc to answer before it
# closes the pipe with 4503. x11vnc is the stack member the supervisor brings
# back on its own, so this is the window that respawn rides through; a screen
# that is genuinely down fails at the end of it, not at the first refused
# connect.
VIEWER_VNC_BUDGET_SEC = 8.0

#: The two streams' 200: SSE frames, not a JSON body, so a generated client
#: never tries to decode one. The frames are ``event:``/``data:``/``id:`` lines
#: (``_sse_frame``); their vocabulary is the event names the app publishes,
#: which is DESIGN.md's and the hub's, not a schema this file can close.
SSE_200: dict = {
    "content": {
        "text/event-stream": {
            "schema": {"type": "string"},
            "examples": {
                "frame": {
                    "summary": "one frame: an id to resume from, a kind, a body",
                    "value": "id: 41\nevent: agent_end\ndata: {\"type\":\"agent_end\"}\n\n",
                },
                "heartbeat": {
                    "summary": "a comment line, never an id",
                    "value": ":hb\n\n",
                },
            },
        }
    }
}


class EdgeKeyMiddleware:
    """The edge credential gate — active only when the key is set.

    Configured: every request must carry the value the edge injects;
    the app constant-time-verifies it before any route runs, one uniform
    403 for missing vs wrong (no oracle). Unset or empty: no gate at all
    (dev/standalone — the bind is the control); production is ALWAYS
    keyed, so a keyless production boot is caught, not merely
    discouraged.

    Pure-ASGI on purpose, in both directions: it must wrap the whole app
    (the /assets mount is a separate ASGI app that FastAPI route
    dependencies never see), and it must not buffer or intercept
    ``receive`` (BaseHTTPMiddleware breaks the SSE streaming +
    disconnect contract). ``lifespan`` passes through untouched;
    a websocket upgrade is checked the same way — the app is only ever
    called with a valid key, the consumed ``connect`` is re-delivered —
    and a missing/wrong key closes the upgrade without accepting, which
    the server turns into a 403.
    """

    def __init__(self, app: ASGIApp, key: bytes) -> None:
        self.app = app
        self.key = key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if self.key:
                provided = Headers(scope=scope).get(EDGE_KEY_HEADER, "").encode("latin-1")
                if not secrets.compare_digest(provided, self.key):
                    await JSONResponse({"detail": "forbidden"}, status_code=403)(
                        scope, receive, send
                    )
                    return
            await self.app(scope, receive, send)
            return
        if scope["type"] == "lifespan":
            # middleware stacks sit above the router: lifespan must reach
            # the app untouched
            await self.app(scope, receive, send)
            return
        # Websocket upgrade: the gate covers EVERY request, upgrade
        # included (fail-closed). The upgrade carries the same headers, so
        # the same check applies; the connect message is consumed here and
        # re-delivered once.
        if self.key:
            connect = await receive()
            provided = Headers(scope=scope).get(EDGE_KEY_HEADER, "").encode("latin-1")
            if not secrets.compare_digest(provided, self.key):
                # close WITHOUT accepting: the app is never called, and the
                # server rejects the upgrade (uvicorn answers 403)
                await send({"type": "websocket.close"})
                return
            # capture the transport's receive BEFORE shadowing the name:
            # the wrapper must call the transport, not itself — a closure
            # over the reassigned name resolves its own body on the second
            # message
            inner = receive
            delivered = False

            async def gated_receive() -> Message:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return connect
                return await inner()

            receive = gated_receive
        await self.app(scope, receive, send)


class PromptBody(BaseModel):
    text: str


class SteerBody(BaseModel):
    text: str


class StableBody(BaseModel):
    stable: bool = True


class StartBody(BaseModel):
    display_name: str | None = None
    #: exactly one of preset / capabilities
    preset: str | None = None
    capabilities: list[str] | None = None
    #: the human's explicit prompt: required when a set derives a
    #: read-only allowlist; it overrides the chosen set's own prompt (a
    #: preset's included), and with no choice it replaces the default
    #: set's
    prompt: str | None = None


class PresetBody(BaseModel):
    id: str
    title: str
    doc: str = ""
    capabilities: list[str]
    #: null derives the --tools allowlist — the only value a saved set
    #: carries ("*" is the shipped presets' inheritance, never a save)
    tools: str | None = None
    prompt: str | None = None


class BrowserHandoffBody(BaseModel):
    #: what the human needs to know ("captcha at 2FA", "login expired").
    #: Empty/absent clears the marker.
    note: str | None = None


class BrowserResizeBody(BaseModel):
    #: a new window size (both, or neither — with ``maximized`` instead).
    #: Past the live framebuffer the stack re-raises at the new geometry.
    width: int | None = Field(default=None, ge=browser.SCREEN_MIN[0], le=browser.SCREEN_CEILING[0])
    height: int | None = Field(default=None, ge=browser.SCREEN_MIN[1], le=browser.SCREEN_CEILING[1])
    #: fill the window back to its display, instead of a size.
    maximized: bool = False

    @model_validator(mode="after")
    def _exactly_one_shape(self):
        if self.maximized:
            if self.width is not None or self.height is not None:
                raise ValueError("maximized takes no width/height")
        elif self.width is None or self.height is None:
            raise ValueError("a resize needs both width and height (or maximized)")
        return self


class BrowserWatchBody(BaseModel):
    #: a viewer asking for (or refusing) live frames of the agent's tab. This is
    #: intent; the stream's subscriber count is the fact. Off means no CDP
    #: connection at all, not a slower stream.
    on: bool = True


class ReleaseBody(BaseModel):
    reason: str = "user close"


class DialogAnswerBody(BaseModel):
    value: str | None = None
    confirmed: bool | None = None
    cancelled: bool = False


class ForkBody(BaseModel):
    entry_id: str


class NameBody(BaseModel):
    # the human's name for the session: the row's named flag goes with it,
    # and the auto-namer never overrides a human's word.
    name: str


class ModelBody(BaseModel):
    # mirrors pi's set_model fields: the provider + modelId pair.
    provider: str
    modelId: str


class RenameBody(BaseModel):
    # The target name. A bare name or path (no area prefix, no leading slash)
    # stays in the source's own area — the request URL already says which.
    # A leading slash is the explicit form and must name the source's area.
    # The OTHER area's prefix crosses areas and is refused: a move across
    # areas is a copy (a keep / an upload), not a rename.
    to: str


class KeepBody(BaseModel):
    # "outbox/report.md" or "uploads/photos/dataset.csv" — the same
    # addressing the download route uses, so a keep or a save can only
    # ever name a file the human can already see and download.
    path: str
    # land it under a different path — the shelf's bucket (keep) or the
    # library (save); the safe form of free text, dots and all stripped
    as_name: str | None = None


class AttachBody(BaseModel):
    source: str  # another session id, or "keep" for the kept shelf
    path: str  # "outbox/<path>" / "uploads/<path>" (session), relpath (keep)
    as_name: str | None = None


class LearningsBody(BaseModel):
    # reject/restore carry ids only: a stray ``host`` is a mistake, not a no-op
    model_config = ConfigDict(extra="forbid")
    ids: list[str]  # 12-hex app.learn.entry_id values; a list so "accept this board" is one tap


class LearningsAcceptBody(LearningsBody):
    host: str | None = None  # retarget the host the facts belong to


class PanelActionBody(BaseModel):
    action: str
    text: str | None = None


# ---------------------------------------------------------------------- #
# helpers
# ---------------------------------------------------------------------- #

#: a learning id is a 12-char content hash (app.learn.entry_id)
_LEARNING_ID = re.compile(r"[0-9a-f]{12}")


def responds(
    model: type[Payload] | Any, status: int = 200, *, also: dict[int, dict] | None = None
) -> dict:
    """A route's response contract: ``model`` DESCRIBES its body and never
    runs on it.

    The model rides in ``responses`` and never in ``response_model``, so
    FastAPI does not validate what leaves: the producer's dict IS the wire,
    key for key, and a route that answers with a ``Response`` of its own —
    every ETag'd listing, every download, the streams — is no longer a
    special case, it is the only case. Under ``response_model`` the same
    payload gets validated on the way out, and three ordinary producer slips
    — a declared field left out, one of another type, an explicit null where
    the model says non-Optional — answer 500 on a session that did nothing
    wrong. The models hold the producers to account in the tests that can
    reach a real producer — a drift there is a red suite, not a dead
    endpoint.

    ``model`` is one response model — not a union: a codegen'd client merges
    a union into one class whose required fields no member satisfies, so the
    panel's whitelist route, which answers whichever of four shapes the
    action is, documents one flattened model instead.

    ``status`` names the code the route answers, because the document has to
    name it too: six routes answer 201, and a fixed 200 would document a body
    nobody sends. ``also`` carries the non-2xx codes that are part of a
    contract rather than a refusal.
    """
    return {"responses": {status: {"model": model}, **(also or {})}}


#: ETag'd listings answer 304 on revalidation — no body, and a generated
#: client has to know the code exists.
_304: dict = {304: {"description": "the ETag revalidated: the payload is unchanged"}}


def _session_subtree(*leaves: str) -> tuple[str, ...]:
    """The prefixes of a session's sub-trees, spelled the way the routes
    spell them (``{sid}`` and all): a session's sub-nouns are its features.
    """
    return tuple(f"/api/{API_VERSION}/sessions/{{sid}}/{leaf}" for leaf in leaves)


#: One OpenAPI tag per surface: ``(tag, the URL prefixes that carry it,
#: what the surface is)``. A generated client groups by tag, so a tag is a
#: thing a client developer works on — one screen, one feature — and the
#: URL's own nouns are where those live. The LONGEST prefix claims a route,
#: so a session's sub-tree belongs to its feature (``/sessions/{sid}/files``
#: is files, ``/sessions/{sid}/browser`` is browser).
#:
#: The session tree keeps exactly one default — the session itself: the
#: collection, one session, and the leaves the ``sessions`` row names. A
#: sub-noun no row claims would join that default silently, and
#: ``test_api_tags`` fails on it: every sub-tree the app serves is claimed
#: by name, so a new leaf is a surface decision and not a fall-through.
#:
#: Derived here rather than written at every decorator, so a route is tagged
#: the moment it exists and two routes cannot disagree about which surface
#: they are on.
SURFACES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "sessions",
        (f"/api/{API_VERSION}/sessions",)
        + _session_subtree("name", "autoname", "stable", "fork", "probe", "release"),
        "The session itself: list, create, inspect, name, pin, fork, "
        "probe, release",
    ),
    (
        "chat",
        _session_subtree(
            "messages", "prompt", "steer", "follow-up", "abort", "dialogs"
        ),
        "The conversation and the run behind it: the transcript, the controls, "
        "the dialogs a run parks on",
    ),
    (
        "files",
        (f"/api/{API_VERSION}/files",) + _session_subtree("files", "staged", "thumbs"),
        "Every byte in and out: a session's files and its resumable uploads, "
        "the kept shelf, the shared library",
    ),
    (
        "browser",
        _session_subtree("browser"),
        "A session's browser: start, stop, wipe, hand off, watch, frames",
    ),
    (
        "events",
        (f"/api/{API_VERSION}/events",) + _session_subtree("events"),
        "The two streams — a session's run, and the app-wide session list — "
        "replayable, never a poll",
    ),
    (
        "models",
        (f"/api/{API_VERSION}/models",) + _session_subtree("models", "model"),
        "Which model runs: the catalogue, and a session's choice of it",
    ),
    (
        "capabilities",
        (f"/api/{API_VERSION}/capabilities", f"/api/{API_VERSION}/presets")
        + _session_subtree("capabilities"),
        "What a session may do: the picker's atoms, the saved sets, a "
        "session's grant",
    ),
    (
        "learnings",
        (f"/api/{API_VERSION}/learnings",),
        "Learned facts as proposals: accept, reject, restore, prune",
    ),
    (
        "usage",
        (f"/api/{API_VERSION}/usage",),
        "State-volume byte meters — a report, never a limit",
    ),
    (
        "panel",
        ("/panel",),
        "The web panel's action whitelist — not the phone's API",
    ),
    ("public", ("/healthz",), "Liveness: no session, no state"),
)


def surface_tag(path: str) -> str | None:
    """The tag a URL belongs to — the longest prefix that claims it, so a
    session's sub-tree answers to its feature — or None for a route outside
    every surface (the SPA fallback, the docs): a route this table does not
    know about yet, which the suite reports rather than groups by guess."""
    best: tuple[int, str] | None = None
    for tag, prefixes, _blurb in SURFACES:
        for prefix in prefixes:
            if path == prefix or path.startswith(f"{prefix}/"):
                if best is None or len(prefix) > best[0]:
                    best = (len(prefix), tag)
    return best[1] if best else None


def surface_tags() -> list[dict[str, str]]:
    """The document's top-level tags, in the order the docs page groups
    them — the same table in its plain form, so it cannot name a surface no
    route carries."""
    return [{"name": tag, "description": blurb} for tag, _prefixes, blurb in SURFACES]


class _TaggedRoute(APIRoute):
    """A route wears its surface's tag, decided where the route is made:
    ``route_class`` is the router's own extension point, so a route added
    later — by anyone — is tagged without anybody remembering to."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        tag = surface_tag(self.path)
        if tag and not self.tags:
            self.tags = [tag]


def _read_only_flags(lc: Lifecycle, rows: list[SessionRow]) -> dict[str, bool]:
    """The listing's read-only verdicts, computed off the loop thread: a
    verdict reads the mount table and the config catalogue, and a proc/table
    scan never blocks the loop (the respawn path's rule, applied to the
    listing). ONE mount-table read for the whole listing — never one per
    row."""
    lower_map = M.overlay_lower_map()
    return {r.id: lc.read_only_grant(r, lower_map=lower_map) for r in rows}


def _row_dict(
    r: SessionRow, lc: Lifecycle, learnings_pending: int, read_only: bool
) -> dict:
    live = lc.live.get(r.id)
    live_process = (
        live is not None and live.driver is not None and not live.driver.exited
    )
    busy = bool(live_process and live.driver.run_active)
    dialogs_pending = len(live.driver.pending_dialogs) if live_process else 0
    return {
        "id": r.id,
        "display_name": r.display_name,
        "named": r.named,
        "slot": r.slot,
        "state": r.state,
        "busy": busy,
        "stable": r.stable,
        "capabilities": r.capabilities.to_json(),
        "read_only": read_only,
        "browser": r.browser,
        "browser_handoff": r.browser_handoff,
        "interrupted": r.interrupted,
        "session_file": r.session_file,
        "config_version": r.config_version,
        # the live process's model (held on the Live, so free here); offline
        # rows are null — naming one would cost a spawn or transcript read
        # per row
        "model": live.model if live_process else None,
        "update_waiting": r.update_waiting,
        "new_extensions": list(r.new_extensions),
        "learnings_pending": learnings_pending,
        "last_activity": r.last_activity,
        "live_process": live_process,
        "dialogs_pending": dialogs_pending,
    }


def _revalidates(request: Request, etag: str) -> bool:
    """Does this request's ``If-None-Match`` cover ``etag``?

    Not a string compare: a client may lawfully send ``*``, a weak ``W/``-
    prefixed validator, or a comma-separated list, and any of those naming
    this entity is a revalidation rather than a fresh fetch. A proxy in front
    is free to weaken the validator it passes on, so both sides are compared
    as strong.
    """
    asked = request.headers.get("if-none-match")
    if not asked:
        return False
    if asked.strip() == "*":
        return True
    want = etag[2:] if etag.startswith("W/") else etag
    return any(
        (part.strip()[2:] if part.strip().startswith("W/") else part.strip()) == want
        for part in asked.split(",")
    )


def _json_etag_response(payload: dict, request: Request) -> Response:
    """Serialize + ETag/304 a payload, so a client holding the body can ask
    whether it still holds the answer instead of paying for it again.

    The validator is DERIVED from the body on every call, so it cannot go
    stale: that is what makes one helper serve both a version's content (a
    catalogue, immutable for the version) and a live listing (the sessions
    list, which changes) — neither needs invalidating."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    etag = '"' + hashlib.blake2b(body, digest_size=16).hexdigest() + '"'
    if _revalidates(request, etag):
        return Response(status_code=304, headers={"ETag": etag})
    return Response(
        content=body,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


def _get_row(app_state, sid: str) -> SessionRow:
    row = app_state.registry.get(sid)
    if row is None or row.state == "free":
        raise HTTPException(status_code=404, detail="no such session")
    return row


def _is_handoff_path(path: str) -> bool:
    """Whether an outbox-relative path names the root ``HANDOFF.md``, however
    spelled: ``sub/../HANDOFF.md`` and ``./HANDOFF.md`` are the marker,
    ``sub/HANDOFF.md`` is not. Raw request strings are not identities."""
    return posixpath.normpath(path.replace("\\", "/")) == browser.HANDOFF_FILE


def _live_driver(app_state, sid: str):
    live = app_state.lc.live.get(sid)
    if live is None or live.driver is None or live.driver.exited:
        raise HTTPException(status_code=409, detail="no live process for this session")
    return live.driver


def _spawn_fault(app_state, sid: str, e: SpawnFailure, what: str) -> None:
    """SpawnFailure from a spawn path (prompt/fork/probe/panel start):
    502 only while the row is still resumable — a fault a retry can
    win. A row that went terminal in the same window (a release won the
    race — the fatal-spawn path releases) is the typed 409, never a 502
    that tells a client to retry a session a retry cannot win."""
    row = app_state.registry.get(sid)
    if row is not None and row.state in (ALLOCATED, LIVE):
        raise HTTPException(status_code=502, detail=f"{what}: {e.reason}")
    raise SessionNotResumable(sid, row.state if row else "GONE")


def _start_pos(hub, after: int | None, last_event_id: str | None, head: bool) -> int:
    """Where a stream begins.

    A position past the ring edge is a ``gap`` (the client re-syncs via the
    API). ``head`` starts at the newest event with NO replay — the app-wide
    stream is a "something changed, refetch" notifier, and replaying its ring
    to a phone that just opened the app is the exact waste this exists to
    remove.

    Precedence: ``Last-Event-ID`` > ``after`` > ``head`` > 0. The browser
    reconnects to the SAME url — ``after`` is a constant of that url (the
    first-connect position), while ``Last-Event-ID`` is the client's
    progressed position; letting ``after`` win would replay everything the
    client already consumed on every radio blip (the UI dedups completed
    messages, not tool rows or a message still in flight), not resume where
    it stopped. A new stream object sends no header, so ``after`` still
    governs the first connect.
    """
    if last_event_id is not None:
        try:
            return int(last_event_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad Last-Event-ID")
    if after is not None:
        return after
    if head:
        return hub.latest_id
    return 0


def _sse_frame(name: str, data: str, eid: int | None = None) -> str:
    out = []
    if eid is not None:
        out.append(f"id: {eid}")
    out.append(f"event: {name}")
    for line in data.split("\n"):
        out.append(f"data: {line}")
    out.append("")
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------- #
# app factory
# ---------------------------------------------------------------------- #


def _install_http_stop_handler(app_state) -> None:
    """Replace uvicorn's SIGTERM with the app's stop path, called from the
    ASGI lifespan startup (by then uvicorn's own handler is in place).

    uvicorn's handler only sets ``should_exit``: in-flight SSE streams keep
    the 'waiting for connections' phase open (uvicorn does not cancel an
    in-flight streaming response), so the stop would run to the unit's
    TimeoutStopSec SIGKILL with the abort-then-drain never running and
    ``shutting_down`` never set. The app's handler: ``shutting_down`` now,
    close every stream, only then let uvicorn exit — the connection wait
    ends at once and the lifespan shutdown runs the drain (bounded <
    TimeoutStopSec). No-op outside the HTTP front door (no ``http_server``).
    """
    server = getattr(app_state, "http_server", None)
    if server is None:
        return

    def _on_term(_sig, _frame):
        app_state.lc.shutting_down = True
        app_state.lc.close_streams()
        server.should_exit = True

    signal.signal(signal.SIGTERM, _on_term)


def _ui_dist() -> Path:
    """The built static UI (ui/dist) at the repo root. Indirected so a
    test can point the SPA fallback at a scratch dist."""
    return Path(__file__).resolve().parents[2] / "ui" / "dist"


async def _restore_browsers(app_state) -> None:
    """Re-raise the browsers of the sessions that own one, off the startup
    path. Failures are logged per session inside ``restore_browsers``; this
    only keeps a raise from becoming an unhandled task exception."""
    try:
        restored = await app_state.lc.restore_browsers()
        if restored:
            log.info("browser restore: %s", restored)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("browser restore failed (a session can still start its own)")


def build_app(app_state, cfg) -> FastAPI:
    """Build the FastAPI app over the App core (registry + lifecycle +
    delivery). ``cfg`` is the validated env Config."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        app_state.lc.start_gc()
        # the outbox sweep (file deltas for the UI). Only the HTTP front door
        # starts it: a delta with no SSE consumer anywhere is waste, and the
        # stdio front door has none.
        app_state.lc.start_files()
        # settled-process reclaim: a run in flight is never touched, a
        # settled process dies after cfg.idle_kill_sec (the next pickup
        # respawns). The eviction filters are correct with or without
        # it; this is what returns idle processes to the host.
        app_state.lc.start_idle_kill()
        # the browsers of the sessions that own one are re-raised after the
        # restart, as a task, never an await: uvicorn binds the port only
        # after startup returns, and a slow Chrome would hold it through the
        # deploy's readiness window.
        app_state.browser_restore = asyncio.create_task(_restore_browsers(app_state))
        _install_http_stop_handler(app_state)
        yield
        restore = getattr(app_state, "browser_restore", None)
        if restore is not None:
            # the cancel is awaited (suppressed): an un-awaited one leaves the
            # task to be destroyed mid-ensure, and a destroy is a log line the
            # restart's operator cannot act on
            restore.cancel()
            with suppress(Exception):
                await restore
        await app_state.lc.shutdown(cause="app stop")

    app = FastAPI(
        title="servitor",
        version="0.1.0",
        lifespan=lifespan,
        openapi_tags=surface_tags(),
        # every refusal this API makes is one shape, and the unhandled
        # handler answers the other; documented once here rather than six
        # times per route
        responses={
            400: {"model": Detail},
            403: {"model": Detail},
            404: {"model": Detail},
            409: {"model": Detail},
            500: {"model": ServerError},
            502: {"model": Detail},
            503: {"model": Detail},
        },
    )

    # set before the first decorator below, so the routes declared under it
    # are tagged by their URL and no decorator says so twice
    app.router.route_class = _TaggedRoute

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception):
        # log + surface the reason (a bare 500 body is not debuggable over the one published port)
        log.exception("unhandled error in %s", _request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": f"{type(exc).__name__}: {exc}"},
        )

    @app.exception_handler(SessionNotResumable)
    async def _not_resumable(_request: Request, exc: SessionNotResumable):
        # a respawn-on-pickup route (prompt, panel start, fork) met a
        # terminal row: a conflict with the session's state — the client
        # stops, it does not retry into a session that is gone
        log.info("respawn refused for %s (state %s)", exc.session_id, exc.state)
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(NoTranscript)
    async def _no_transcript(_request: Request, exc: NoTranscript):
        # no transcript yet: the choice has nowhere to ride — 409,
        # retryable once a prompt has written one
        log.info("model switch refused for %s: no transcript", exc.session_id)
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(SlotOutsidePool)
    async def _slot_outside_pool(_request: Request, exc: SlotOutsidePool):
        # the row's slot name is not in the pool: a config-vs-registry
        # conflict — 409 with the remedy, not a server fault
        log.info("release refused: %s", exc)
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # Edge credential gate — registered BEFORE the CORS middleware below:
    # last-added is outermost, and a CORS preflight (OPTIONS, no key) must
    # reach CORSMiddleware first. The credential is injected server-side by
    # the proxy, so the browser never sees or sends it.
    app.add_middleware(
        EdgeKeyMiddleware,
        key=(getattr(cfg, "edge_key", "") or "").encode("latin-1"),
    )

    if cfg.browser_origin:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[cfg.browser_origin],  # exact match; never *
            allow_methods=["GET", "POST", "DELETE", "PATCH", "OPTIONS"],
            allow_headers=["*"],
            allow_credentials=False,
        )

    # ------------------------------------------------------------------ #
    # health / list
    # ------------------------------------------------------------------ #

    @app.get("/healthz", **responds(Health))
    async def healthz():
        return {
            "ok": True,
            "version": "0.1.0",
            "api": API_VERSION,
            "boot_reconciled": app_state.boot_report,
        }

    @app.get(f"/api/{API_VERSION}/usage", **responds(Usage))
    async def usage():
        """State-volume meters: bytes per area, per session, and the
        filesystem totals. A report, never a limit."""
        report = dict(await asyncio.to_thread(app_state.lc.usage.report))
        report["gc_idle_days"] = app_state.lc.cfg.gc_idle_days
        return report

    @app.get(f"/api/{API_VERSION}/sessions", **responds(SessionList, also=_304))
    async def list_sessions(request: Request):
        """Every held session, most recent first.

        ETag'd like every other listing — the UI pays for change, not for
        waiting. The app-wide stream is coarse (GLOBAL_EVENTS carries no
        per-token type), so between frames the body is unchanged and a
        revalidation costs headers, not rows.

        One shape, no projection parameter: a subset could only be
        documented as a union, and no single response model says that
        honestly. A client that wants less holds what it has.
        """
        # released sessions are GONE (404 everywhere); most recent first:
        # last_activity descending, created_at as the tiebreak (mint order)
        rows = app_state.registry.list_sessions(include_released=False)
        rows.sort(key=lambda r: (r.last_activity, r.created_at), reverse=True)
        pending = app_state.registry.pending_learning_counts()
        flags = await asyncio.to_thread(_read_only_flags, app_state.lc, rows)
        return _json_etag_response(
            {
                "sessions": [
                    _row_dict(r, app_state.lc, pending.get(r.id, 0),
                              flags.get(r.id, False))
                    for r in rows
                ]
            },
            request,
        )

    @app.post(f"/api/{API_VERSION}/sessions", **responds(SessionCreated))
    async def create_session(body: StartBody):
        try:
            res = await app_state.lc.start_session(
                body.display_name, preset=body.preset,
                capabilities=body.capabilities, prompt=body.prompt,
            )
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except caps.ConfigUnavailable as e:
            # the config version's own gap (catalogue, prompt, skill) — a
            # server problem, never the client's 400
            raise HTTPException(status_code=503, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return res

    # ------------------------------------------------------------------ #
    # the capability library (app.caps)                                   #
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/capabilities", **responds(Capabilities))
    async def capabilities():
        """The picker: the atoms and saved sets of the ACTIVE config version,
        and the prompt names it carries."""
        # every version read is file I/O — it rides a worker thread (the
        # loop never touches the config tree)
        try:
            lower = await asyncio.to_thread(
                require_active_dir, str(app_state.lc.cfg.state.config))
        except ConfigSwapError as e:
            raise HTTPException(status_code=503, detail=str(e))
        try:
            cat, prompts, version = await asyncio.gather(
                asyncio.to_thread(caps.load, lower),
                asyncio.to_thread(caps.prompt_names, lower),
                asyncio.to_thread(
                    config_active_version, str(app_state.lc.cfg.state.config)),
            )
        except (caps.CapabilityError, ConfigSwapError) as e:
            raise HTTPException(status_code=503, detail=str(e))
        # the ONE picker shape, shared with the stdio door (caps.picker_payload)
        return {
            "config_version": version,
            **caps.picker_payload(cat, prompts, app_state.registry.list_presets()),
        }

    @app.post(f"/api/{API_VERSION}/presets", **responds(Preset))
    async def save_preset(body: PresetBody):
        """Save a capability set, validated against the ACTIVE catalogue."""
        try:
            lower = await asyncio.to_thread(
                require_active_dir, str(app_state.lc.cfg.state.config))
        except ConfigSwapError as e:
            raise HTTPException(status_code=503, detail=str(e))
        try:
            cat = await asyncio.to_thread(caps.load, lower)
            # through from_json: the SAME field rules a shipped preset passes
            # at load (id shape, non-empty title, tools null-or-"*", the
            # prompt-name regex) — the constructor alone checks none of them
            preset = caps.Preset.from_json({
                **body.model_dump(),
                "doc": body.doc or body.title,
                "origin": "human",
            })
            if preset.tools == caps.TOOL_INHERIT:
                raise caps.CapabilityError(
                    "a saved set always derives its --tools allowlist — "
                    'tools must be null ("*" is the shipped presets\' '
                    "inheritance, not a save)"
                )
            caps.check_preset(cat.capabilities, preset)
            # the version's own vocabulary: a prompt name it does not carry
            # (the base SYSTEM.md included) would be a spawn-time 503 later
            if preset.prompt is not None:
                prompts = await asyncio.to_thread(caps.prompt_names, lower)
                if preset.prompt not in prompts:
                    raise caps.CapabilityError(
                        f"prompt {preset.prompt!r} is not a prompt this config "
                        "version carries"
                    )
        except caps.ConfigUnavailable as e:
            raise HTTPException(status_code=503, detail=str(e))
        except caps.CapabilityError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if preset.id in cat.presets:
            raise HTTPException(
                status_code=409,
                detail=f"{preset.id} ships with the config (agent-config/"
                       f"capabilities.json) — save your own id",
            )
        existing = app_state.registry.get_preset(preset.id)
        if existing is not None and existing.origin == "repo":
            raise HTTPException(
                status_code=409,
                detail=f"{preset.id} was seeded from the config — a sync would "
                       "take it back; save your own id",
            )
        saved = app_state.registry.upsert_preset(preset)
        return {**saved.to_json(), "sha": saved.sha}

    @app.delete(f"/api/{API_VERSION}/presets/{{preset_id}}", **responds(Deleted))
    async def delete_preset(preset_id: str):
        """Drop a human's set; a shipped one is the config's to remove."""
        preset = app_state.registry.get_preset(preset_id)
        if preset is None:
            raise HTTPException(status_code=404, detail=f"no preset {preset_id}")
        if preset.origin == "repo":
            raise HTTPException(
                status_code=409,
                detail=f"{preset_id} ships with the config (agent-config/"
                       f"capabilities.json) — remove it there",
            )
        app_state.registry.delete_preset(preset_id)
        return {"deleted": preset_id}

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/capabilities",
        **responds(SessionCapabilities),
    )
    async def session_capabilities(sid: str):
        """What this session was launched with."""
        row = _get_row(app_state, sid)
        try:
            return await asyncio.to_thread(app_state.lc.capabilities_of, row)
        except (ConfigSwapError, caps.ConfigUnavailable) as e:
            raise HTTPException(status_code=503, detail=str(e))
        except caps.CapabilityError as e:
            raise HTTPException(status_code=409, detail=str(e))

    # ------------------------------------------------------------------ #
    # per-session
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}", **responds(SessionView))
    async def get_session(sid: str):
        row = _get_row(app_state, sid)
        read_only = await asyncio.to_thread(app_state.lc.read_only_grant, row)
        return _row_dict(
            row,
            app_state.lc,
            app_state.registry.pending_learning_count(sid),
            read_only,
        )

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/prompt", **responds(Disposition))
    async def prompt(sid: str, body: PromptBody):
        _get_row(app_state, sid)
        try:
            disposition = await app_state.lc.prompt(sid, body.text)
        except PromptRejected as e:
            raise HTTPException(status_code=502, detail=e.reason)
        except SpawnFailure as e:
            _spawn_fault(app_state, sid, e, "spawn")
        return {"disposition": disposition}

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/steer", **responds(Disposition))
    async def steer(sid: str, body: SteerBody):
        _get_row(app_state, sid)
        driver = _live_driver(app_state, sid)
        try:
            disposition = await driver.steer(body.text)
        except PromptRejected as e:
            raise HTTPException(status_code=502, detail=e.reason)
        if disposition != "handled":
            await app_state.lc.retire_after_write(sid, driver)
        return {"disposition": disposition}

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/follow-up", **responds(Disposition)
    )
    async def follow_up(sid: str, body: SteerBody):
        _get_row(app_state, sid)
        driver = _live_driver(app_state, sid)
        try:
            disposition = await driver.follow_up(body.text)
        except PromptRejected as e:
            raise HTTPException(status_code=502, detail=e.reason)
        if disposition != "handled":
            await app_state.lc.retire_after_write(sid, driver)
        return {"disposition": disposition}

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/abort", **responds(Ok))
    async def abort(sid: str):
        _get_row(app_state, sid)
        driver = _live_driver(app_state, sid)
        try:
            await driver.abort()
        except PromptRejected as e:
            raise HTTPException(status_code=502, detail=e.reason)
        return {"ok": True}

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}/probe", **responds(ProbeResult))
    async def probe(sid: str, which: str = "messages"):
        _get_row(app_state, sid)
        if which not in PROBES:
            raise HTTPException(status_code=400, detail=f"unknown probe: {which!r}")
        live = app_state.lc.live.get(sid)
        busy = (
            live is not None
            and live.driver is not None
            and not live.driver.exited
            and live.driver.run_active
        )
        try:
            result = await app_state.lc.probe(sid, which)
        except ValueError:
            # fresh session, no transcript yet (the first-touch rule):
            # busy is all a waiter needs
            return {"result": None, "busy": busy}
        except SpawnFailure as e:
            _spawn_fault(app_state, sid, e, "probe")
        return {"result": result, "busy": busy}

    # ------------------------------------------------------------------ #
    # transcript fetch + fork/branch
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}/messages", **responds(Messages))
    async def messages(
        sid: str,
        want: list[str] = Query(
            default_factory=list,
            description=(
                "One entry per ask, and every one is honored here: a "
                "category (``thinking``, ``tools``, ``compaction``), one "
                "``tool:<toolCallId>`` per call whose bodies are on screen, "
                "or one ``think:<entryId>`` per message whose reasoning is."
            ),
        ),
    ):
        """Authoritative active-branch rows (messages plus the compaction
        markers between them): the UI's reattach base.
        The SSE stream is the LIVE TAIL only — on load the client fetches
        here and then follows events from the leaf; it never replays.

        ``?want=`` projects the same bodies the stream projects, one
        parameter per entry: the categories ``thinking``, ``tools``,
        ``compaction``, one ``tool:<id>`` per call whose bodies the caller
        is showing, and one ``think:<entryId>`` per message whose reasoning
        it is showing (an unknown category or a malformed entry is a
        400, not a silent omission). A tool body rides when its category is
        wanted OR its call is named; a thinking body when its category is
        wanted OR its message is — everything else arrives with its size.
        """
        _get_row(app_state, sid)  # 404 before 400: the same order as /events
        try:
            asked = parse_want(want)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        try:
            return await app_state.lc.fetch_messages(sid, asked)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such session")

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/fork", **responds(Forked))
    async def fork(sid: str, body: ForkBody):
        """Fork from a previous user message ('edit that message').
        Dead process ⇒ respawn first. An extension can cancel the fork:
        then `forked` is false, `cancelled` is true, and nothing changed."""
        _get_row(app_state, sid)
        try:
            out = await app_state.lc.fork(sid, body.entry_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such session")
        except SessionNotResumable:
            raise  # the app-level handler maps it to 409, not the 503 below
        except SpawnFailure as e:
            _spawn_fault(app_state, sid, e, "fork")
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"fork: {e}")
        return {"forked": not out.get("cancelled", False), **out}

    # ------------------------------------------------------------------ #
    # model (a catalog per config version; the mid-session switch)
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/models", **responds(ModelCatalog, also=_304))
    async def models_active(request: Request):
        """The active config version's catalog — what new sessions boot
        among."""
        try:
            catalog = await asyncio.to_thread(app_state.lc.active_catalog)
        except (CatalogError, ConfigSwapError) as e:
            # a broken version or a missing active pointer: same refusal
            # class — 503, never the untyped 500
            raise HTTPException(status_code=503, detail=str(e))
        return _json_etag_response(catalog.as_dict(), request)

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/models",
        **responds(ModelCatalog, also=_304),
    )
    async def models_for(sid: str, request: Request):
        """The catalog this session may be switched to — the config version
        it runs, never ``active`` (config reaches a session only at spawn).
        The lower resolves on the loop thread (the registry is loop-bound);
        only the file read is offloaded."""
        _get_row(app_state, sid)
        try:
            lower = app_state.lc.catalog_lower(sid)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such session")
        try:
            catalog = await asyncio.to_thread(read_catalog, lower, Path(lower).name)
        except (CatalogError, ConfigSwapError) as e:
            raise HTTPException(status_code=503, detail=str(e))
        return _json_etag_response(catalog.as_dict(), request)

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/model", **responds(ModelSwitch))
    async def set_model(sid: str, body: ModelBody):
        """Switch this session's model: the pair is checked against the
        session's own catalog before the process is touched; a run in flight
        is not interrupted — pi applies the switch from the next request."""
        row = _get_row(app_state, sid)
        if row.state not in (ALLOCATED, LIVE):
            # terminal BEFORE the catalog read: the typed 409, never the
            # 503 a pruned version dir would give after release pruned it
            raise SessionNotResumable(sid, row.state)
        try:
            lower = app_state.lc.catalog_lower(sid)
        except KeyError:
            # the row was released between the two reads
            raise HTTPException(status_code=404, detail="no such session")
        try:
            catalog = await asyncio.to_thread(read_catalog, lower, Path(lower).name)
        except (CatalogError, ConfigSwapError) as e:
            raise HTTPException(status_code=503, detail=str(e))
        ref = catalog.find(body.provider, body.modelId)
        if ref is None:
            raise HTTPException(
                status_code=400,
                detail=f"{body.provider}/{body.modelId} is not in this session's "
                f"catalog (config {catalog.version})",
            )
        try:
            model = await app_state.lc.set_model(sid, ref)
        except (SessionNotResumable, NoTranscript):
            raise  # the app-level handlers map these to 409, not the 503 below
        except KeyError:
            # the row was released between the catalog read and the switch
            raise HTTPException(status_code=404, detail="no such session")
        except ModelSwitchFailed as e:
            raise HTTPException(status_code=502, detail=e.reason)
        except SpawnFailure as e:
            _spawn_fault(app_state, sid, e, "model switch")
        except RuntimeError as e:
            raise HTTPException(status_code=503, detail=str(e))
        return {"model": model}

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/stable", **responds(Ok))
    async def set_stable(sid: str, body: StableBody):
        _get_row(app_state, sid)
        app_state.registry.set_stable(sid, body.stable)
        return {"ok": True}

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/name", **responds(Named))
    async def set_name(sid: str, body: NameBody):
        """The human's name — final: it marks the row named, and the
        auto-namer never overrides it."""
        try:
            return app_state.lc.set_display_name(sid, body.name)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such session")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/autoname", **responds(Autonamed))
    async def autoname(sid: str):
        """The user left a session they never named: schedule the forked
        namer. Fire-and-forget by design — the answer says only whether a
        run was scheduled, and a naming failure is a log line, never an
        error here."""
        try:
            return await app_state.lc.request_autoname(sid)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such session")
        except RuntimeError as e:
            # the app is shutting down: the ask is refused, never answered
            # "scheduled" for a pump that would drop it
            raise HTTPException(status_code=503, detail=str(e))

    @app.post(f"/api/{API_VERSION}/sessions/{{sid}}/release", **responds(Released))
    async def release(sid: str, body: ReleaseBody):
        _get_row(app_state, sid)
        out = await app_state.lc.release(sid, reason=body.reason)
        return {
            "released": out.released,
            "quarantined": out.quarantined,
            "errors": out.errors,
            "config_pruned": out.config_pruned,
        }

    # ------------------------------------------------------------------ #
    # browser (this session's own chromium: status, handoff, viewer pipe)
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}/browser", **responds(BrowserStatus))
    async def browser_status(sid: str):
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_status(row.id)
        except browser.BrowserError as e:
            raise HTTPException(status_code=503, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser", **responds(BrowserStarted)
    )
    async def browser_ensure(sid: str):
        """Bring the session's browser up (idempotent: a browser already
        answering on the slot's port is the browser, never re-spawned)."""
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_ensure(row.id)
        except browser.BrowserError as e:
            raise HTTPException(status_code=503, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/stop", **responds(BrowserStopped)
    )
    async def browser_stop(sid: str):
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_stop(row.id)
        except browser.BrowserError as e:
            raise HTTPException(status_code=503, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/resize", **responds(BrowserResized)
    )
    async def browser_resize(sid: str, body: BrowserResizeBody):
        """Resize the session's window — live inside the framebuffer, by
        re-raising the stack at the new geometry past it."""
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_resize(
                row.id, body.width, body.height, body.maximized
            )
        except browser.BrowserError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/wipe", **responds(BrowserWiped)
    )
    async def browser_wipe(sid: str):
        """Stop the browser and delete this slot's durable profile — its saved
        logins and credentials. The only path that removes a profile; a human
        act, for the day one of them rots."""
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_wipe(row.id)
        except browser.BrowserError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/handoff",
        **responds(BrowserHandoff),
    )
    async def browser_handoff(sid: str, body: BrowserHandoffBody):
        """The agent (or the UI) marks the browser as needing a human. It is a
        row flag plus one app-wide event: a badge, not a queue — nothing here
        pauses the run, and only a human clears it."""
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_handoff(row.id, body.note)
        except browser.BrowserError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/watch", **responds(BrowserWatch)
    )
    async def browser_watch(sid: str, body: BrowserWatchBody):
        """Start or stop the frames of the agent's tab. The ask is a viewer's
        preference; the stream is the session's — and there is no viewer
        identity, so an off (which the UI sends only for the viewer's own
        toggle) stops it for all, and off tears the DevTools connection down.
        Mounting, hiding and unmounting send no off: a viewer that leaves is
        not a viewer that refused, and the stream ends when its last
        subscriber's stream closes."""
        row = _get_row(app_state, sid)
        try:
            return await app_state.lc.browser_watch(row.id, body.on)
        except browser.BrowserError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/browser/frame/{{seq}}",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/jpeg": {"schema": {"type": "string", "format": "binary"}}
                }
            }
        },
    )
    async def browser_frame(sid: str, seq: int):
        """One frame, by the sequence a ``browser_frame`` event named. Two
        frames in RAM, never disk — a rolled-over seq is a 404 and the next
        pointer is under a second away."""
        row = _get_row(app_state, sid)
        jpeg = app_state.lc.browser_frame(row.id, seq)
        if jpeg is None:
            raise HTTPException(status_code=404, detail="frame gone")
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            # in RAM, two deep, and the subject changes as fast as the page:
            # caching would show a stale tab and buy nothing
            headers={"Cache-Control": "private, no-store"},
        )

    @app.websocket(f"/api/{API_VERSION}/sessions/{{sid}}/browser/ws")
    async def browser_viewer(ws: WebSocket, sid: str):
        """The human's pipe to the slot's x11vnc: raw RFB bytes both ways, to
        the loopback port this slot owns. Nothing new is published — the upgrade
        carries the edge credential (the middleware checks upgrades too,
        fail-closed); x11vnc is loopback-only, and the firewall pins that port
        to the slot uid besides. A dropped viewer never touches the run, as a
        dropped SSE doesn't."""
        # the same gate the HTTP routes use: a released row is a 404 there,
        # and its slot may already belong to another session — whose screen
        # this pipe must not become
        try:
            row = _get_row(app_state, sid)
        except HTTPException:
            await ws.close(code=4404)
            return
        if not row.browser:
            await ws.close(code=4404)
            return
        try:
            plan = app_state.lc.browser_plan(row)
        except browser.BrowserError:
            await ws.close(code=4409)
            return
        offered = ws.scope.get("subprotocols") or []
        await ws.accept(subprotocol=offered[0] if offered else None)
        # x11vnc may be a second behind: it is the one stack member the
        # supervisor respawns on its own (a death, a just-finished start), so
        # a refused connect is retried through that window instead of closing
        # the viewer the human just asked for. The budget is the last word —
        # past it the screen is simply not there, and the close reason says
        # so (the UI turns it into the right note).
        reader = writer = None
        deadline = time.monotonic() + VIEWER_VNC_BUDGET_SEC
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(browser.LOOPBACK, plan.vnc_port), 2.0
                )
                break
            except (OSError, asyncio.TimeoutError):
                if time.monotonic() >= deadline:
                    await ws.close(code=4503, reason="browser viewer is not answering")
                    return
                await asyncio.sleep(1.0)

        async def to_viewer() -> None:
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                try:
                    await ws.send_bytes(data)
                except Exception as exc:
                    # the send half fails when the HUMAN side goes: the
                    # transport's reaction to a closed client (close frame, an
                    # RST) surfaces in the in-flight send, and its type varies
                    # by server implementation, so it is not classified by
                    # class. That is the normal end, not a broken pipe —
                    # to_screen finishes it with the disconnect message
                    log.debug("viewer send ended: %r", exc)
                    return

        async def to_screen() -> None:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                data = msg.get("bytes") or (msg.get("text") or "").encode()
                if data:
                    writer.write(data)
                    await writer.drain()

        tasks = [
            asyncio.create_task(to_viewer(), name="to_viewer"),
            asyncio.create_task(to_screen(), name="to_screen"),
        ]
        try:
            done, _pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            # one side ending is the normal end (the human closed the viewer,
            # x11vnc hung up, the gone viewer's last send failed — each task
            # returns quietly in its own case). A task that RAISED instead
            # died on the screen's socket: a broken pipe — log it, and close
            # the upgrade with 1011 so the UI sees a failure instead of a
            # bare "viewer closed".
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is None or isinstance(exc, WebSocketDisconnect):
                    continue
                log.error("viewer pipe task %s died: %r", t.get_name(), exc)
                try:
                    await ws.close(code=1011, reason="browser viewer pipe failure")
                except Exception:  # the other side may already be gone
                    pass
                break
        finally:
            for t in tasks:
                t.cancel()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # SSE events
    # ------------------------------------------------------------------ #

    def _stream(
        hub, request: Request, after: int | None, head: bool = False,
        kinds: frozenset[str] | None = None,
        want: frozenset[str] = frozenset(),
    ) -> StreamingResponse:
        """One SSE subscription: replay from the ring, then the live tail.
        Shared by the per-session stream and the app-wide one: the resume
        contract (Last-Event-ID / ?after=, gap on eviction, 503 while the
        stop path drains) must be identical on both.

        ``want`` is this subscriber's content projection (see
        ``app.api.content``); the app-wide hub carries no projection, so
        there ``want`` never changes the bytes.
        """
        if hub is None:
            # no hub: the row is released or stuck mid-release (quarantine)
            # — terminal either way, every further request 404s too
            raise HTTPException(status_code=404, detail="no such session")
        if hub.closed:
            # per-hub terminal (shutting_down always precedes close_streams)
            raise HTTPException(status_code=503, detail="shutting down")
        last_event_id = request.headers.get("last-event-id")
        start = _start_pos(hub, after, last_event_id, head)
        sub, replay, gap = hub.subscribe(start)

        async def gen():
            try:
                yield ":servitor\n\n"
                async for name, data, eid in stream_events(
                    hub, sub, start, replay, gap,
                    request.is_disconnected, cfg.heartbeat_secs, kinds, want,
                ):
                    if name == HEARTBEAT:
                        yield ":hb\n\n"
                    else:
                        yield _sse_frame(name, data, eid)
            finally:
                hub.unsubscribe(sub)

        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            "X-Sub-Id": str(sub),
        }
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/events",
        response_class=StreamingResponse,
        responses={
            200: {
                **SSE_200,
                "description": (
                    "One session's stream — its run and lifecycle events, the "
                    "``gap`` resync frame and the heartbeat. Resume with "
                    "?after= or Last-Event-ID."
                ),
            }
        },
    )
    async def events(
        sid: str,
        request: Request,
        after: int | None = Query(default=None, ge=0),
        want: list[str] = Query(
            default_factory=list,
            description=(
                "One entry per ask: a category (``thinking``, ``tools``, "
                "``compaction``) or one ``tool:<toolCallId>`` per call whose "
                "bodies are on screen. ``think:<entryId>`` is a 400 here — a "
                "streamed frame names no message, so only ``/messages`` can "
                "honor one."
            ),
        ),
    ):
        """The session's live tail. Default lean: thinking, tool, and
        compaction-summary bodies arrive only for a subscriber that asked
        (``?want=`` — one parameter per entry: the categories ``thinking``,
        ``tools``, ``compaction``, plus one ``tool:<id>`` per call whose
        bodies are on screen). Naming a call buys that call's bodies alone.
        A ``think:<entryId>`` entry is a 400 here: a frame names no message,
        so the reasoning of a row still being written is the ``thinking``
        category's. A repeated delta carrying none of the wanted bodies is
        not sent at all (the cursor still advances). Expanding a panel
        re-subscribes; the ring keeps the full events."""
        _get_row(app_state, sid)
        if app_state.lc.shutting_down:
            # the stop path is draining: gate BEFORE hub() — hub() is lazy,
            # and a hub minted here would never be closed by the stop path
            raise HTTPException(status_code=503, detail="shutting down")
        try:
            asked = parse_want(want)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if any(w.startswith(THINK_PREFIX) for w in asked):
            # a frame names no message, so an entry only the snapshot can
            # honor is a 400 here rather than an ask that silently buys none
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{THINK_PREFIX}<entryId> names a message and a frame "
                    "carries no message id — only /messages honors one"
                ),
            )
        return _stream(app_state.lc.hub(sid), request, after, want=asked)

    @app.get(
        f"/api/{API_VERSION}/events",
        response_class=StreamingResponse,
        responses={
            200: {
                **SSE_200,
                "description": (
                    "App-wide lifecycle and run state for every session — a "
                    "'something changed, refetch' notifier. One SSE frame per "
                    "event: the kinds are "
                    + ", ".join(GLOBAL_EVENTS)
                    + ", plus the stream's own ``gap`` resync frame."
                ),
            }
        },
    )
    async def global_events(
        request: Request,
        after: int | None = Query(default=None, ge=0),
        head: bool = Query(default=False),
        kinds: str | None = Query(default=None),
    ):
        """App-wide stream: lifecycle transitions and run state for every
        session — what lets the sessions list follow reality on its own
        without polling.

        ``?head=1`` (what the list screen uses) takes no replay: it wants
        "did anything change?"; a reconnect with Last-Event-ID resumes
        exactly where it stopped either way.

        ``?kinds=a,b`` is a per-subscription view: this subscriber is
        delivered only the named kinds (``gap`` rides whatever the view is
        — it is the stream's own resync frame, not a kind). The stream
        still carries exactly GLOBAL_EVENTS — the view is a subset of the
        contract, and an unknown kind is a 400 — ``gap`` excepted. A
        comma-joined list is enough here because the kinds are a closed set
        this app names; ``?want=`` takes one parameter per entry because
        its entries are ids a provider minted.
        """
        if app_state.lc.shutting_down:
            raise HTTPException(status_code=503, detail="shutting down")
        kindset: frozenset[str] | None = None
        if kinds:
            asked = {k.strip() for k in kinds.split(",") if k.strip()}
            # gap is the stream's own resync frame, not a GLOBAL_EVENTS kind
            unknown = asked - set(GLOBAL_EVENTS) - {"gap"}
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"unknown kind(s): {', '.join(sorted(unknown))}",
                )
            if asked:
                kindset = frozenset(asked)
        return _stream(
            app_state.lc.global_hub, request, after, head=head, kinds=kindset
        )

    # ------------------------------------------------------------------ #
    # files (delivery)
    # ------------------------------------------------------------------ #

    def _session_files(sid: str):
        row = _get_row(app_state, sid)
        try:
            slot = slot_identity(row.slot)
        except Exception:
            slot = None
        return row, app_state.delivery.files(app_state.state, sid, slot)

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/files",
        **responds(SessionFileList, also=_304),
    )
    async def list_files(sid: str, request: Request):
        """The session's files: outbox artifacts + the human's uploads.

        ETag/304 on the whole payload: an unchanged listing must not cost a
        phone the whole body again. The sweep also stamps `stable` and seeds
        the server-side snapshot the deltas diff against.
        """
        row, sfiles = _session_files(sid)
        uploads, (outbox, delta) = await asyncio.to_thread(
            lambda: (sfiles.list_uploads(), app_state.lc.files.sweep(sid, sfiles))
        )
        if delta is not None and not app_state.lc.shutting_down:
            # the fetch is a sweep driver: its delta lands on the session's
            # hub only while the hub has a watcher — a later subscriber
            # starts from a full listing, not a replay. The lookup must not
            # MINT.
            hub = app_state.lc.hub_if_present(sid)
            if hub is not None and not hub.closed and hub.consumer_count > 0:
                hub.publish("files_changed", delta)
        body = json.dumps(
            {"outbox": outbox, "uploads": uploads},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        etag = '"' + hashlib.blake2b(body, digest_size=16).hexdigest() + '"'
        if _revalidates(request, etag):
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            content=body,
            media_type="application/json",
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/upload",
        status_code=201,
        # the 499 is not a refusal: it carries the resume handle
        **responds(Delivered, 201, also={499: {"model": UploadResumable}}),
    )
    async def upload(sid: str, request: Request, name: str = Query(...)):
        """The one-shot: one stream, one part. Driven here, in the route,
        so the upload_id is at hand when it matters: a mid-body drop is not
        an abort — what landed is staged until its TTL. The 499 and its
        resume handle are best-effort; the resume path that never depends
        on this response is the staged list (GET /staged).
        """
        row, sfiles = _session_files(sid)
        staged = app_state.delivery.staged(sid)
        try:
            uid, _offset = await asyncio.to_thread(staged.create, name)
        except StagedError as e:
            # a name the store will refuse to land (a NUL, an all-dot name):
            # refused at create, before any byte is on disk
            raise HTTPException(status_code=400, detail=str(e))
        try:
            await staged.append_stream(uid, 0, request.stream())
        except FileNotFoundError:
            # the part vanished under a concurrent cancel or TTL sweep
            raise HTTPException(status_code=404, detail="no such staged upload")
        except ClientDisconnect:
            # the radio gave up mid-body: what landed is on disk and
            # resumable until its TTL — an expected interruption, not a
            # server fault. The 499 and its resume handle are best-effort;
            # the log always lands
            try:
                size = await asyncio.to_thread(staged.size, uid)
            except (StagedError, OSError):
                size = 0  # the part was swept under us; the handle is stale either way
            log.info("upload %s aborted by client disconnect at offset %d", name, size)
            app_state.lc.usage.invalidate()
            return JSONResponse(
                status_code=499,
                content={
                    "detail": "client closed the request",
                    "upload_id": uid,
                    "offset": size,
                    "resume": f"PUT /api/v1/sessions/{sid}/staged/{uid}/chunk?offset={size}",
                },
            )
        except StagedError as e:
            # the id resolved, then the upload directory vanished (a
            # concurrent cancel or TTL sweep): the resolved path's own 404
            raise HTTPException(status_code=404, detail=str(e) or "no such staged upload")
        try:
            f = await app_state.delivery.complete_staged(staged, uid, sfiles)
        except StagedError:
            raise HTTPException(status_code=404, detail="no such staged upload")
        except DeliveryError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError:
            # the part vanished under a concurrent cancel or TTL sweep
            raise HTTPException(status_code=404, detail="no such staged upload")
        app_state.lc.events.add(sid, "file_uploaded", f"{f.name} {f.size}B {f.mime}")
        app_state.lc.usage.invalidate()
        return JSONResponse(
            status_code=201,
            content={"name": f.name, "sha256": f.sha256, "size": f.size, "mime": f.mime},
        )

    @app.delete(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/uploads/{{name:path}}",
        **responds(Removed),
    )
    async def delete_upload(sid: str, name: str):
        """Delete one upload (the human's own file, their call).

        Resolution is the download's — escape-gated, symlink-gated, and
        bound to inodes the session's uid owns — so a delete can never reach
        a byte a download could not. The manifest entry goes with it.
        """
        _row, sfiles = _session_files(sid)
        try:
            gone = await asyncio.to_thread(sfiles.delete_upload, name)
        except (FileNotDelivered, DeliveryError):
            raise HTTPException(status_code=404, detail="no such upload")
        app_state.lc.events.add(sid, "file_deleted", f"uploads/{gone['name']}")
        app_state.lc.usage.invalidate()
        return {"deleted": f"uploads/{gone['name']}", "size": gone["size"]}

    @app.delete(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/outbox/{{path:path}}",
        **responds(Removed),
    )
    async def delete_outbox(sid: str, path: str):
        """Delete one artifact. Same resolution rules as its download."""
        _row, sfiles = _session_files(sid)
        try:
            gone = await asyncio.to_thread(sfiles.delete_outbox, path)
        except (FileNotDelivered, DeliveryError):
            raise HTTPException(status_code=404, detail="no such file")
        app_state.lc.events.add(sid, "file_deleted", f"outbox/{gone['path']}")
        app_state.lc.usage.invalidate()
        if _is_handoff_path(gone["path"]) and getattr(_row, "browser", False):
            # deleting the marker is withdrawing the call it made, the
            # same as the clear button: retire the flag (and a
            # process-less browser) now, not on the next sweep. The
            # delete already landed — a failure here is housekeeping,
            # logged, never a failed delete.
            try:
                await app_state.lc.handoff_marker_gone(sid)
            except Exception:
                log.warning("handoff retire after delete for %s failed", sid,
                            exc_info=True)
        return {"deleted": f"outbox/{gone['path']}", "size": gone["size"]}

    @app.patch(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/uploads/{{name:path}}",
        **responds(Renamed),
    )
    async def rename_upload_route(sid: str, name: str, body: RenameBody):
        """Rename or move an upload, within the inbox (contained both ways,
        no symlink on either path, destination must not exist). ``to`` is a
        bare name or path, or ``uploads/<path>``; a leading slash or the
        outbox prefix is refused. The manifest entry moves with the file —
        it is what proves the inode is the app's blob, so the two cannot
        diverge."""
        _row, sfiles = _session_files(sid)
        try:
            moved = await asyncio.to_thread(
                app_state.delivery.rename, sfiles, f"uploads/{name}", body.to
            )
        except (FileNotDelivered, DeliveryError) as e:
            raise HTTPException(status_code=404, detail=str(e) or "no such upload")
        app_state.lc.events.add(sid, "file_renamed", f"uploads/{name} -> {moved['to']}")
        return moved

    @app.patch(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/outbox/{{path:path}}",
        **responds(Renamed),
    )
    async def rename_outbox_route(sid: str, path: str, body: RenameBody):
        """Rename or move an artifact inside the outbox (contained both
        ways, no symlink on either path, destination must not exist).
        ``to`` is a bare name or path (stays in the outbox) or
        ``outbox/<path>``; a leading slash or the uploads prefix is refused."""
        _row, sfiles = _session_files(sid)
        try:
            moved = await asyncio.to_thread(
                app_state.delivery.rename, sfiles, f"outbox/{path}", body.to
            )
        except (FileNotDelivered, DeliveryError) as e:
            raise HTTPException(status_code=404, detail=str(e) or "no such file")
        app_state.lc.events.add(sid, "file_renamed", f"outbox/{path} -> {moved['to']}")
        if (
            getattr(_row, "browser", False)
            and _is_handoff_path(moved["from"])
            and not _is_handoff_path(moved["to"])
        ):
            # the marker no longer sits at its summoning path: same
            # withdrawal as deleting it (the sweep backstops this too). A
            # rename to itself is a no-op — the marker is still there — and
            # a rename INTO the marker path creates a call, not a withdrawal
            try:
                await app_state.lc.handoff_marker_gone(sid)
            except Exception:
                log.warning("handoff retire after rename for %s failed", sid,
                            exc_info=True)
        # no usage.invalidate(): a rename moves no bytes — the meter's cache
        # is still exactly right
        return moved

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/archive",
        response_class=StreamingResponse,
        responses={
            200: {
                "content": {
                    "application/zip": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                }
            }
        },
    )
    async def archive_files(sid: str, path: list[str] = Query(...)):
        """One file, a folder, a whole area, or an explicit list of any of
        those (repeated ``path=`` — a multi-select download) as a ZIP,
        streamed.

        Built from the gated listing and re-gated per entry, so it is exactly
        what the human can see — and nothing is written to disk first: an
        archive of a tree on a nearly full volume must not need room for the
        archive.
        """
        _row, sfiles = _session_files(sid)
        try:
            name, entries = await asyncio.to_thread(
                app_state.delivery.archive_entries, sfiles, path
            )
        except DeliveryError as e:
            raise HTTPException(status_code=404, detail=str(e))
        safe = name.replace('"', "").replace("/", "_")

        def gen():
            # a sync generator: Starlette iterates it in a thread, so hashing
            # and deflating a big tree never blocks the loop. An entry that
            # grows past the 32-bit fields its header promised aborts the
            # stream mid-way; the log says why, instead of an opaque
            # truncation.
            try:
                yield from stream_zip(entries)
            except ArchiveError as e:
                log.warning("archive %s aborted mid-stream: %s", name, e)
                raise

        return StreamingResponse(
            gen(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{safe}"'},
        )

    # ---- staged (resumable) uploads: a phone on a bad link finishes -------- #

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/staged",
        status_code=201,
        **responds(StagedOpened, 201),
    )
    async def staged_create(sid: str, name: str = Query(...)):
        """Open a staged upload. The bytes may arrive over several requests —
        or none of them, in which case the TTL sweep is the only thing that
        removes it (a dropped socket is never an abort)."""
        _session_files(sid)
        staged = app_state.delivery.staged(sid)
        try:
            upload_id, offset = await asyncio.to_thread(staged.create, name)
        except StagedError as e:
            # a name the store will refuse to land (a NUL, an all-dot name):
            # the refusal happens before a part or a meta exists to be swept
            raise HTTPException(status_code=400, detail=str(e))
        app_state.lc.usage.invalidate()
        return {"upload_id": upload_id, "offset": offset}

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}/staged", **responds(StagedList))
    async def staged_list(sid: str):
        """What is staged right now — the resume list after a reload or a
        restart, so a half-finished upload is finished, not repeated."""
        _session_files(sid)
        staged = app_state.delivery.staged(sid)
        return {"staged": await asyncio.to_thread(staged.list)}

    @app.put(
        f"/api/{API_VERSION}/sessions/{{sid}}/staged/{{upload_id}}/chunk",
        response_class=JSONResponse,
        # the 409 here is the resume handle, not a refusal: it carries the
        # server's size and nothing else
        **responds(
            StagedOffset,
            200,
            also={409: {"model": StagedOffset}, 499: {"model": UploadResumable}},
        ),
    )
    async def staged_chunk(sid: str, upload_id: str, request: Request, offset: int = Query(..., ge=0)):
        """Append the body AT ``offset``.

        A 409 carries the server's size: the client resumes from there. It is
        never a re-upload, and it is never a silent overwrite of bytes that
        already landed.
        """
        _session_files(sid)
        staged = app_state.delivery.staged(sid)
        try:
            size = await staged.append_stream(upload_id, offset, request.stream())
        except OffsetMismatch as e:
            return JSONResponse(status_code=409, content={"offset": e.size})
        except FileNotFoundError:
            # the part went away between the id resolving and the offset
            # check: the same 404 the resolved path gives, not a 500
            raise HTTPException(status_code=404, detail="no such staged upload")
        except ClientDisconnect:
            # what landed is fsynced and stays staged: the client resumes
            # from the server's size — the designed path, not a fault. The
            # log always lands; the 499 with its resume handle is
            # best-effort
            try:
                size = await asyncio.to_thread(staged.size, upload_id)
            except (StagedError, OSError):
                size = 0
            log.info("chunk for %s aborted by client disconnect at offset %d", upload_id, size)
            app_state.lc.usage.invalidate()
            return JSONResponse(
                status_code=499,
                content={
                    "detail": "client closed the request",
                    "upload_id": upload_id,
                    "offset": size,
                    "resume": f"PUT /api/v1/sessions/{sid}/staged/{upload_id}/chunk?offset={size}",
                },
            )
        except StagedError:
            raise HTTPException(status_code=404, detail="no such staged upload")
        # a landed chunk is a meter change, but one re-walk per MiB is not the
        # meter's job: the TTL bound covers the upload, and complete/cancel/
        # disconnect settle the number
        return {"offset": size}

    @app.delete(
        f"/api/{API_VERSION}/sessions/{{sid}}/staged/{{upload_id}}",
        **responds(StagedCancelled),
    )
    async def staged_cancel(sid: str, upload_id: str):
        """Cancel — explicit, the only way a staged upload dies before its TTL."""
        _session_files(sid)
        staged = app_state.delivery.staged(sid)
        try:
            await asyncio.to_thread(staged.cancel, upload_id)
        except StagedError:
            raise HTTPException(status_code=404, detail="no such staged upload")
        app_state.lc.usage.invalidate()
        return {"cancelled": upload_id}

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/staged/{{upload_id}}/complete",
        status_code=201,
        **responds(Delivered, 201),
    )
    async def staged_complete(sid: str, upload_id: str):
        """Finish: hash what actually landed (over the whole file, never per
        chunk — see :mod:`app.delivery.upload`), then deliver it like any
        upload. The whole verify → deliver → drop runs under the part's
        append lock (a chunk landing between the hash and the move would
        break the store's content address)."""
        _row, sfiles = _session_files(sid)
        staged = app_state.delivery.staged(sid)
        try:
            f = await app_state.delivery.complete_staged(staged, upload_id, sfiles)
        except StagedError:
            raise HTTPException(status_code=404, detail="no such staged upload")
        except DeliveryError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except FileNotFoundError:
            # the part vanished under a concurrent cancel or TTL sweep
            raise HTTPException(status_code=404, detail="no such staged upload")
        app_state.lc.events.add(sid, "file_uploaded", f"{f.name} {f.size}B {f.mime}")
        app_state.lc.usage.invalidate()
        return JSONResponse(
            status_code=201,
            content={"name": f.name, "sha256": f.sha256, "size": f.size, "mime": f.mime},
        )

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/{{path:path}}",
        response_class=FileResponse,
        responses={
            200: {
                "content": {
                    "*/*": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                }
            }
        },
    )
    async def download(sid: str, path: str):
        row, sfiles = _session_files(sid)
        try:
            if path.startswith("outbox/"):
                rel = path[len("outbox/") :]
                p = sfiles.outbox_path(rel)
                filename = p.name
                try:
                    st = os.lstat(p)
                except FileNotFoundError:
                    # the artifact is gone (the agent owns the outbox):
                    # the gate's 404 shape, never a 500
                    raise FileNotDelivered(path) from None
                # the listing's per-version cache: a listed file is not
                # sniffed a second time
                mime = await asyncio.to_thread(
                    mime_for, (sid, rel, st.st_size, st.st_mtime), str(p), st.st_size
                )
            elif path.startswith("uploads/"):
                name = path[len("uploads/") :]
                p = sfiles.upload_path(name)
                filename = p.name
                # sniffed once, at upload time, and recorded in the manifest;
                # the inbox file is immutable, so that is its MIME
                mime = sfiles.manifest_mime(name)
                if not mime:
                    mime = await asyncio.to_thread(sniff_mime, str(p))
            else:
                raise FileNotDelivered(path)
        except FileNotDelivered:
            raise HTTPException(status_code=404, detail="no such file")
        return FileResponse(str(p), media_type=mime, filename=filename)

    @app.get(
        f"/api/{API_VERSION}/sessions/{{sid}}/thumbs/{{path:path}}",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/jpeg": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            406: {
                "model": Detail,
                "description": "the file is there but has no JPEG view: not a "
                "picture, one this build cannot decode, or one past the decode "
                "ceiling",
            },
            **_304,
        },
    )
    async def thumb(sid: str, path: str, request: Request):
        """An image's thumbnail: drawn on this request, remembered in this
        process, never stored (the contract is :mod:`app.delivery.thumbs`).

        A separate leaf and not ``files/...`` because the download's
        ``{path:path}`` would swallow any sibling — this route answers whatever
        order the file block is written in.

        The gate is the download's, unchanged: the same resolve, the same uid
        proof, so a thumbnail can never reach a byte the download refuses.

        A 406 and not a 415: 415 is about the REQUEST's payload, and this
        request has none. The file exists and downloads whole; the server just
        has no JPEG rendition of it to send.

        Nothing is pinned. The ETag names the bytes — the sha when the app has
        it, the version's own size+mtime while that hash is in flight — and
        BOTH names revalidate, so a client that already drew the version pays
        nothing when the sha lands. (A rewrite holding both size and mtime is
        invisible to the alias; the download route's validator and the
        ``stable`` meter already make that trade.) A revalidating client
        learns nothing changed for ~200 bytes, but a view of another session's
        bytes must not outlive that session on a disk it cannot be told to
        drop.
        """
        _row, sfiles = _session_files(sid)

        def _stat(p: Path) -> os.stat_result:
            # the file can vanish between the gate's resolve and here (the
            # agent owns the outbox): the gate's 404 shape, never a 500
            try:
                return os.lstat(p)
            except OSError:
                raise FileNotDelivered(path) from None

        try:
            if path.startswith("outbox/"):
                rel = path[len("outbox/") :]
                p = sfiles.outbox_path(rel)
                st = _stat(p)
                key = (sid, rel, st.st_size, st.st_mtime)
                # the listing's per-version caches: a listed file is not
                # hashed or sniffed a second time, and while its sha is still
                # in flight the version's own size+mtime names it
                sha = sha_cached(key)
                mime = mime_cached(key) or await asyncio.to_thread(
                    mime_for, key, str(p), st.st_size
                )
            elif path.startswith("uploads/"):
                name = path[len("uploads/") :]
                p = sfiles.upload_path(name)
                st = _stat(p)
                # an upload's sha and MIME are the manifest's, computed when it
                # landed; the inbox file is immutable, so they are forever.
                # ONE read: the two single-field lookups would each re-read
                # and re-parse files.json
                sha, mime = sfiles.manifest_sha_and_mime(name)
                if not mime:
                    mime = await asyncio.to_thread(sniff_mime, str(p))
            else:
                raise FileNotDelivered(path)
        except FileNotDelivered:
            raise HTTPException(status_code=404, detail="no such file")
        if not mime.startswith("image/"):
            # not a picture: the row keeps its meters. A refusal, not a 404 —
            # the file is there and the human can still download it
            raise HTTPException(status_code=406, detail="not a picture")
        # what names these bytes: the sha when the app knows it, else the
        # version's own size+mtime — namespaced by session and path, so two
        # files can never share one name
        ver = f"{sid}:{path}:{st.st_size}-{st.st_mtime}"
        ident = sha or ver
        etag = '"' + ident + '"'
        # One version, two lawful names: a version drawn while its sha was
        # still in flight is filed under `ver`, and the sha landing must not
        # turn that cache entry into a second full picture. Scoped here and
        # not to `_revalidates`, whose other bodies describe one immutable
        # thing and take one name. The 304 answers with the CURRENT etag, so
        # the client converges on the sha and the alias stops mattering.
        if _revalidates(request, etag) or _revalidates(request, '"' + ver + '"'):
            return Response(status_code=304, headers={"ETag": etag})
        # `ver` rides along as the alias: a version drawn while its sha was
        # still in flight sits under the size+mtime name, and the sha landing
        # must not redraw the same bytes (thumb_for re-files the hit)
        try:
            hit = await asyncio.to_thread(thumb_for, str(p), ident, ver)
        except TooLarge as e:
            # a real picture, past this process's decode ceiling — its own
            # detail, so the row's absence is not mistaken for a corrupt file
            log.info("picture past the decode ceiling, %s: %s", path, e)
            raise HTTPException(
                status_code=406, detail="picture is too large to draw"
            ) from None
        except ThumbError as e:
            log.info("no thumbnail for %s: %s", path, e)
            raise HTTPException(status_code=406, detail="no picture to draw") from None
        return Response(
            content=hit,
            media_type="image/jpeg",
            headers={
                "ETag": etag,
                # `private`, not `public`: one session's bytes, and no shared
                # cache may keep them. `no-cache`, never a max-age: the client
                # must ask before showing it, or a released session's view
                # outlives the only thing that could tell it is stale
                "Cache-Control": "private, no-cache",
            },
        )

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/keep",
        status_code=201,
        **responds(StoredRow, 201),
    )
    async def keep_file(sid: str, body: KeepBody):
        """Keep a file beyond the session (the store-hop rationale is in
        :meth:`app.delivery.service.Delivery.keep`). ``body.path`` is addressed
        exactly like a download — a keep can only ever name a file the human
        can already see and download — and the sha rides the file's own
        inode, looked up, never taken from the body."""
        _row, sfiles = _session_files(sid)
        try:
            if body.path.startswith("outbox/"):
                rel = body.path[len("outbox/") :]
                src = sfiles.outbox_path(rel)
                # the sha is the keep's address in the store; an upload's is
                # already recorded — otherwise the keep pass computes it once
                sha = sfiles.sha_for_outbox(rel)
                # the default name is the gated relpath: already safe as-is
                # (a dot file keeps its dots); only a typed as_name gets the
                # safe form
                keep_name = safe_relpath(body.as_name) if body.as_name else rel
            elif body.path.startswith("uploads/"):
                name = body.path[len("uploads/") :]
                src = sfiles.upload_path(name)
                sha = sfiles.manifest_sha(name)
                # the path the file LANDED under (already its safe form):
                # keeping keeps the folder it arrived in
                keep_name = (
                    safe_relpath(body.as_name)
                    if body.as_name
                    else src.relative_to(sfiles.inbox.resolve()).as_posix()
                )
            else:
                raise FileNotDelivered(body.path)
            row = await asyncio.to_thread(
                app_state.delivery.keep, sfiles, str(src), keep_name, sha
            )
        except (FileNotDelivered, DeliveryError) as e:
            raise HTTPException(status_code=404, detail=f"no such file: {e}")
        # the event carries the source→shelf mapping: a keep from another
        # tab sets the kept badge there with no fetch (the shelf listing
        # cannot map a shelf path back to its source)
        app_state.lc.events.add(
            sid,
            "file_kept",
            json.dumps({"source": body.path, "path": row["path"]}, ensure_ascii=False, separators=(",", ":")),
        )
        app_state.lc.usage.invalidate()
        return JSONResponse(status_code=201, content=row)

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/lib",
        status_code=201,
        **responds(StoredRow, 201),
    )
    async def save_to_lib_file(sid: str, body: KeepBody):
        """Save a file into the shared library (the store-hop rationale is in
        :meth:`app.delivery.service.Delivery.save_to_lib`). ``body.path`` is
        addressed exactly like a download — a save can only ever name a file
        the human can already see and download. The bytes land under the
        store's inode: the library-granted sessions' RO ``lib/`` mounts
        show them the moment the link exists."""
        _row, sfiles = _session_files(sid)
        try:
            if body.path.startswith("outbox/"):
                rel = body.path[len("outbox/") :]
                src = sfiles.outbox_path(rel)
                # the sha is the save's address in the store; an upload's is
                # already recorded — otherwise the save pass computes it once
                sha = sfiles.sha_for_outbox(rel)
                # the default name is the gated relpath: already safe as-is
                # (a dot file keeps its dots); only a typed as_name gets the
                # safe form
                save_name = safe_relpath(body.as_name) if body.as_name else rel
            elif body.path.startswith("uploads/"):
                name = body.path[len("uploads/") :]
                src = sfiles.upload_path(name)
                sha = sfiles.manifest_sha(name)
                # the path the file LANDED under (already its safe form): a
                # save keeps the folder it arrived in
                save_name = (
                    safe_relpath(body.as_name)
                    if body.as_name
                    else src.relative_to(sfiles.inbox.resolve()).as_posix()
                )
            else:
                raise FileNotDelivered(body.path)
            row = await asyncio.to_thread(
                app_state.delivery.save_to_lib, str(src), save_name, sha
            )
        except (FileNotDelivered, DeliveryError) as e:
            raise HTTPException(status_code=404, detail=f"no such file: {e}")
        # the event carries the source→library mapping: a save from another
        # tab sets the in-lib badge here with no fetch (the library listing
        # cannot map a lib path back to its source)
        app_state.lc.events.add(
            sid,
            "lib_saved",
            json.dumps({"source": body.path, "path": row["path"]}, ensure_ascii=False, separators=(",", ":")),
        )
        app_state.lc.usage.invalidate()
        return JSONResponse(status_code=201, content=row)

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/files/attach",
        status_code=201,
        **responds(Delivered, 201),
    )
    async def attach_file(sid: str, body: AttachBody):
        """Give this session a file another session already has, or one the
        human kept (``from: "keep"``).

        The target's inbox gets a link to the stored bytes and a manifest
        entry, so the agent finds it in ``./inbox`` exactly like an upload
        (see :meth:`app.delivery.service.Delivery.attach` for the store-hop
        accounting). The source is resolved through ITS OWN download gates.
        """
        _row, target = _session_files(sid)
        att_mime: str | None = None
        att_key: tuple | None = None
        att_name: str | None = None
        try:
            if body.source == "keep":
                src = app_state.delivery.keep_path(body.path)
                # the shelf's listing hashed this row in the background: with
                # its sha the attach is a free link (the keep IS the store's
                # inode), without, a re-hash of the same bytes. The MIME falls
                # to the shelf's own cache key.
                sha = await asyncio.to_thread(
                    app_state.delivery.keep_sha, body.path
                )
                # the shelf's path is <source session>/<path>: the bucket is
                # the source session's prefix, not the file's shape
                att_name = (
                    body.as_name
                    or (body.path.split("/", 1)[1] if "/" in body.path else body.path)
                )
            else:
                src_row, src_files = _session_files(body.source)
                if body.path.startswith("outbox/"):
                    rel = body.path[len("outbox/") :]
                    src = src_files.outbox_path(rel)
                    sha = src_files.sha_for_outbox(rel)
                    # the source's own listing key: a listed file is not
                    # sniffed a second time
                    att_key = (body.source, rel)
                    # an attach keeps the folder its source lived in
                    att_name = body.as_name or rel
                elif body.path.startswith("uploads/"):
                    name = body.path[len("uploads/") :]
                    src = src_files.upload_path(name)
                    sha = src_files.manifest_sha(name)
                    # sniffed once, at upload time, and recorded in the
                    # source's manifest: the inbox file is immutable, so that
                    # record is the MIME — no sniff of any kind
                    att_mime = src_files.manifest_mime(name) or None
                    # the path the file LANDED under (a raw-dot ask resolves
                    # to its safe form): an attach keeps its folder
                    att_name = body.as_name or src.relative_to(
                        src_files.inbox.resolve()
                    ).as_posix()
                else:
                    raise FileNotDelivered(body.path)
            f = await asyncio.to_thread(
                app_state.delivery.attach,
                target,
                str(src),
                sha256=sha,
                name=att_name,
                mime=att_mime,
                mime_key=att_key,
            )
        except (FileNotDelivered, DeliveryError) as e:
            raise HTTPException(status_code=404, detail=f"cannot attach: {e}")
        app_state.lc.events.add(sid, "file_uploaded", f"{f.name} {f.size}B (attached)")
        app_state.lc.usage.invalidate()
        return JSONResponse(
            status_code=201,
            content={"name": f.name, "sha256": f.sha256, "size": f.size, "mime": f.mime},
        )

    @app.get(f"/api/{API_VERSION}/files", **responds(Kept, also=_304))
    async def list_kept(request: Request):
        """Everything the human has kept, newest first — the durable shelf,
        across sessions (this is what ``make pull`` mirrors host-side).

        ETag/304 like the session's file listing: a revalidation that comes
        back unchanged costs ~200 bytes, not the whole shelf."""
        rows = await asyncio.to_thread(app_state.delivery.list_keep)
        body = (
            json.dumps({"keep": rows}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        etag = '"' + hashlib.blake2b(body, digest_size=16).hexdigest() + '"'
        if _revalidates(request, etag):
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            content=body,
            media_type="application/json",
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )

    @app.get(
        f"/api/{API_VERSION}/files/keep/{{path:path}}",
        response_class=FileResponse,
        responses={
            200: {
                "content": {
                    "*/*": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                }
            }
        },
    )
    async def download_kept(path: str):
        try:
            p = app_state.delivery.keep_path(path)
            st = os.lstat(p)
        except (FileNotFoundError, FileNotDelivered, DeliveryError):
            # an un-keep landing after the gate is the gate's own 404 shape,
            # never a 500 off the vanished path
            raise HTTPException(status_code=404, detail="no such kept file")
        # the shelf listing's per-version cache: a listed file is not
        # sniffed a second time
        mime = await asyncio.to_thread(
            mime_for, ("keep", p, st.st_size, st.st_mtime), p, st.st_size
        )
        return FileResponse(p, media_type=mime, filename=os.path.basename(p))

    @app.delete(
        f"/api/{API_VERSION}/files/keep/{{path:path}}", **responds(Removed)
    )
    async def delete_kept(path: str):
        """Un-keep. The only way kept bytes are ever removed (nothing here
        expires on its own)."""
        try:
            size = await asyncio.to_thread(app_state.delivery.delete_keep, path)
        except (FileNotDelivered, DeliveryError):
            raise HTTPException(status_code=404, detail="no such kept file")
        app_state.lc.events.add(None, "keep_deleted", path)
        app_state.lc.usage.invalidate()
        return {"deleted": f"keep/{path}", "size": size}

    @app.get(f"/api/{API_VERSION}/files/lib", **responds(Lib, also=_304))
    async def list_lib(request: Request):
        """The shared library (``lib/``), newest first. ETag/304 like the
        kept shelf."""
        rows = await asyncio.to_thread(app_state.delivery.list_lib)
        body = (
            json.dumps({"lib": rows}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        etag = '"' + hashlib.blake2b(body, digest_size=16).hexdigest() + '"'
        if _revalidates(request, etag):
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            content=body,
            media_type="application/json",
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )

    @app.get(
        f"/api/{API_VERSION}/files/lib/{{path:path}}",
        response_class=FileResponse,
        responses={
            200: {
                "content": {
                    "*/*": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                }
            }
        },
    )
    async def download_lib_file(path: str):
        try:
            p = app_state.delivery.lib_path(path)
            st = os.lstat(p)
        except (FileNotFoundError, FileNotDelivered, DeliveryError):
            # a delete landing after the gate is the gate's own 404 shape,
            # never a 500 off the vanished path
            raise HTTPException(status_code=404, detail="no such library file")
        # the library listing's per-version cache: a listed file is not
        # sniffed a second time
        mime = await asyncio.to_thread(
            mime_for, ("lib", p, st.st_size, st.st_mtime), p, st.st_size
        )
        return FileResponse(p, media_type=mime, filename=os.path.basename(p))

    @app.delete(
        f"/api/{API_VERSION}/files/lib/{{path:path}}", **responds(Removed)
    )
    async def delete_lib_file(path: str):
        """Delete from the library. Repo-pushed files re-land on the next
        sync (the push is additive over UI saves); a file saved from the UI
        is gone for good."""
        try:
            size = await asyncio.to_thread(app_state.delivery.delete_lib, path)
        except (FileNotDelivered, DeliveryError):
            raise HTTPException(status_code=404, detail="no such library file")
        app_state.lc.events.add(None, "lib_deleted", path)
        app_state.lc.usage.invalidate()
        return {"deleted": f"lib/{path}", "size": size}

    # ------------------------------------------------------------------ #
    # learning queue                                                       #
    # ------------------------------------------------------------------ #

    def _learnings_changed(action: str) -> None:
        """One app-wide event carrying the badge state, so views patch
        without a fetch."""
        reg = app_state.registry
        app_state.lc.events.add(
            None,
            "learnings_changed",
            json.dumps(
                {
                    "action": action,
                    "total": reg.learning_counts()["pending"],
                    "sessions": reg.pending_learning_counts(),
                },
                separators=(",", ":"),
            ),
        )
        # an accept or a prune moves library bytes, so the meters are stale
        app_state.lc.usage.invalidate()

    def _learning_host(body: LearningsAcceptBody) -> str | None:
        """The optional retarget host; a value that cleans to nothing is a 400."""
        if body.host is None:
            return None
        target = clean_host(body.host)
        if not target:
            raise HTTPException(status_code=400, detail="the host to file under is not a host")
        return target

    def _learning_ids(body: LearningsBody) -> list[str]:
        ids: list[str] = []
        for i in body.ids:
            if not isinstance(i, str) or not _LEARNING_ID.fullmatch(i):
                raise HTTPException(
                    status_code=400, detail=f"not a learning id: {str(i)[:40]!r}"
                )
            if i not in ids:
                ids.append(i)
        if not ids:
            raise HTTPException(status_code=400, detail="ids is empty")
        return ids

    @app.get(f"/api/{API_VERSION}/learnings", **responds(Learnings, also=_304))
    async def list_learnings(
        request: Request, status: str | None = Query(default=None)
    ):
        """The queue and the installed ledgers, in one ETag'd fetch."""
        if status is not None and status not in (
            LEARN_PENDING,
            LEARN_ACCEPTED,
            LEARN_REJECTED,
        ):
            raise HTTPException(
                status_code=400,
                detail="status must be "
                + "|".join((LEARN_PENDING, LEARN_ACCEPTED, LEARN_REJECTED)),
            )
        got = await app_state.lc.learnings.listing(status=status)
        return _json_etag_response(got, request)

    @app.post(f"/api/{API_VERSION}/learnings/accept", **responds(LearningWrite))
    async def accept_learnings(body: LearningsAcceptBody):
        """Install proposals into the library."""
        ids = _learning_ids(body)
        got = await app_state.lc.learnings.accept(ids, host=_learning_host(body))
        if not got["accepted"]:
            raise HTTPException(status_code=404, detail="no such learning(s)")
        _learnings_changed("accept")
        return JSONResponse(status_code=200, content=got)

    @app.post(
        f"/api/{API_VERSION}/learnings/reject", **responds(LearningWrite)
    )
    async def reject_learnings(body: LearningsBody):
        """Refuse proposals; the rows stay decided."""
        ids = _learning_ids(body)
        got = app_state.lc.learnings.reject(ids)
        if not got["rejected"]:
            raise HTTPException(status_code=404, detail="no such learning(s)")
        _learnings_changed("reject")
        return got

    @app.post(
        f"/api/{API_VERSION}/learnings/restore", **responds(LearningWrite)
    )
    async def restore_learnings(body: LearningsBody):
        """A decision back to pending; undoing a published accept is prune."""
        ids = _learning_ids(body)
        got = app_state.lc.learnings.restore(ids)
        if not got["pending"]:
            raise HTTPException(status_code=404, detail="no such learning(s)")
        _learnings_changed("restore")
        return got

    @app.delete(
        f"/api/{API_VERSION}/learnings/installed/{{host}}/{{learning_id}}",
        # the answer is the ledger file's own row, not a decision summary
        **responds(LearningFile),
    )
    async def prune_installed_learning(host: str, learning_id: str):
        """Drop one installed fact."""
        if not _LEARNING_ID.fullmatch(learning_id or ""):
            raise HTTPException(status_code=400, detail="not a learning id")
        try:
            got = await app_state.lc.learnings.prune_installed(host, learning_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such installed learning")
        _learnings_changed("prune")
        return got

    # ------------------------------------------------------------------ #
    # extension dialogs (the run waits on the human; the dialog dies with
    # the process)
    # ------------------------------------------------------------------ #

    @app.get(f"/api/{API_VERSION}/sessions/{{sid}}/dialogs", **responds(Dialogs))
    async def list_dialogs(sid: str):
        """Pending extension dialogs (select/confirm/input/editor). The full
        record (title/options/prefill) is here; the SSE event is only the
        notification. 409 when the process is dead — a dialog cannot
        outlive its child, so an empty list is the only answer."""
        _get_row(app_state, sid)
        driver = _live_driver(app_state, sid)
        return {"dialogs": list(driver.pending_dialogs.values())}

    @app.post(
        f"/api/{API_VERSION}/sessions/{{sid}}/dialogs/{{dialog_id}}/answer",
        **responds(Ok),
    )
    async def answer_dialog(sid: str, dialog_id: str, body: DialogAnswerBody):
        """Answer a parked dialog: value (select/input/editor) or confirmed
        (confirm) or cancelled — the child unblocks and the run resumes.
        Unknown id ⇒ 404 (already answered, or resolved by the pi-side
        timeout/abort and swept at the run's settle)."""
        _get_row(app_state, sid)
        driver = _live_driver(app_state, sid)
        try:
            await driver.answer_dialog(
                dialog_id, value=body.value, confirmed=body.confirmed,
                cancelled=body.cancelled,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="no pending dialog with that id")
        app_state.lc.events.add(sid, "extension_dialog_answered", dialog_id)
        return {"ok": True}

    # ------------------------------------------------------------------ #
    # panel (Portcullis) — the exact whitelist, nothing else
    # ------------------------------------------------------------------ #

    @app.post(
        "/panel/sessions/{sid}/action", **responds(PanelActionResult)
    )
    async def panel_action(sid: str, body: PanelActionBody):
        _get_row(app_state, sid)
        if body.action not in PANEL_ACTIONS:
            raise HTTPException(
                status_code=400,
                detail=f"unknown action (whitelist: {', '.join(PANEL_ACTIONS)})",
            )
        lc = app_state.lc
        if body.action == "start":
            try:
                return await lc.ensure_alive(sid)
            except SpawnFailure as e:
                _spawn_fault(app_state, sid, e, "spawn")
        if body.action == "steer":
            if not body.text:
                raise HTTPException(status_code=400, detail="steer needs text")
            driver = _live_driver(app_state, sid)
            try:
                disposition = await driver.steer(body.text)
            except PromptRejected as e:
                raise HTTPException(status_code=502, detail=e.reason)
            if disposition != "handled":
                await lc.retire_after_write(sid, driver)
            return {"disposition": disposition}
        if body.action == "prompt":
            if not body.text:
                raise HTTPException(status_code=400, detail="prompt needs text")
            try:
                return {"disposition": await lc.prompt(sid, body.text)}
            except PromptRejected as e:
                raise HTTPException(status_code=502, detail=e.reason)
            except SpawnFailure as e:
                _spawn_fault(app_state, sid, e, "spawn")
        if body.action == "abort":
            driver = _live_driver(app_state, sid)
            try:
                await driver.abort()
            except PromptRejected as e:
                raise HTTPException(status_code=502, detail=e.reason)
            return {"ok": True}
        if body.action == "release":
            out = await lc.release(sid, reason="panel release")
            return {
                "released": out.released,
                "quarantined": out.quarantined,
                "errors": out.errors,
                "config_pruned": out.config_pruned,
            }
        raise HTTPException(status_code=400, detail="unreachable")

    # ------------------------------------------------------------------ #
    # static UI (served by the app, same port). Built to ui/dist; absent
    # in dev checkouts — the API alone keeps working.
    # ------------------------------------------------------------------ #
    ui_dist = _ui_dist()
    if ui_dist.is_dir() and (ui_dist / "index.html").is_file():
        ui_root = ui_dist.resolve()
        assets = ui_dist / "assets"
        if assets.is_dir():
            from fastapi.staticfiles import StaticFiles

            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str):
            # the SPA fallback: client-side routing (a /s/<id> is a UI route,
            # not a server one). Unknown API-ish prefixes 404.
            if path.startswith(("api/", "panel/", "healthz", "openapi", "docs")):
                raise HTTPException(status_code=404, detail="not found")
            # the separate desktop console lives beside the phone UI in the
            # dist: /desktop serves its page (its own hashed assets live under
            # /assets), and desktop.html resolves through the same containment
            # check as every other served file
            if path in ("desktop", "desktop/") and (ui_dist / "desktop.html").is_file():
                desktop_candidate = ui_dist / "desktop.html"
                try:
                    if desktop_candidate.resolve().is_relative_to(ui_root):
                        return FileResponse(str(desktop_candidate))
                except OSError:
                    pass
            candidate = (ui_dist / path) if path else ui_dist / "index.html"
            try:
                # the path arrives percent-decoded (%2f == /), so a name that
                # is lexically inside ui/dist can still walk out via ..; the
                # app runs as root, so only serve files that RESOLVE inside
                # ui/dist (an escaping symlink fails the check too). Anything
                # else falls back to the SPA index.
                if (
                    path
                    and candidate.is_file()
                    and candidate.resolve().is_relative_to(ui_root)
                ):
                    return FileResponse(str(candidate))
            except OSError:
                pass
            return FileResponse(str(ui_dist / "index.html"))

    return app
