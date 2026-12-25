"""The API's response shapes: the wire's contract, written down.

Every model here is a VIEW of a payload some producer builds by hand —
``_row_dict``, ``caps.picker_payload``, a listing, a browser probe. No
route assembles its body out of a model, and no model ever runs on a
response: ``responds()`` documents with ``responses`` and never
``response_model``, so FastAPI does not validate what leaves and the
producer's dict is the wire, key for key. A model that ran would drop a key
nobody enumerated and turn an odd reading into a 500 on a session that did
nothing wrong.

DOCUMENTED, NOT ENFORCED, so a model is only as good as its exactness — and
the tests are where that gets checked, against real producer output where a
real producer is reachable (``test_api_models`` says which is which). Two
rules follow.

* ``extra="forbid"`` makes the check two-way. A producer that starts
  emitting a key this file has not caught up with fails in the suite instead
  of shipping a document that quietly disagrees with the wire. It costs
  nothing on the wire, because nothing validates one. The two routes that
  answer a pi record verbatim (fork, dialogs) are the exception and say
  ``extra="allow"``: pi owns those keys, so this file cannot close them.
* Nothing re-serializes a payload, so a lean row is lean by construction —
  a field the producer did not emit cannot arrive as ``null``. There is no
  ``exclude_unset`` here and there must not grow one: it would mean putting
  a model back on the response path.

Required means the producer always emits it; a defaulted field means the
row carries it only sometimes. A required field that goes missing is a red
test, never a quietly shorter body.

Vocabularies only our own code closes are ``Literal`` (a session's state,
a learning's status, a message's role). One pi or one config version owns
the rest — a disposition, a probe's ``result``, a transcript body — and
those stay open: turning somebody else's vocabulary into a ``Literal`` here
would make this document promise a closed set nobody here controls.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "Payload",
    "Detail",
    "ServerError",
    # health / usage
    "BootReconciled",
    "Health",
    "UsageArea",
    "UsageFs",
    "Usage",
    # capabilities
    "CapabilityGrant",
    "CapabilityAtom",
    "CapabilityGroup",
    "Preset",
    "Capabilities",
    "SessionCapability",
    "SessionTools",
    "SessionCapabilities",
    # sessions
    "SessionRow",
    "SessionList",
    "SessionCreated",
    "Deleted",
    "Ok",
    "Disposition",
    "Released",
    "Named",
    "Autonamed",
    "Alive",
    "Forked",
    "ProbeResult",
    # models
    "ModelSelection",
    "ModelEntry",
    "ModelCatalog",
    "ModelSwitch",
    # transcript
    "ToolCall",
    "MsgBlock",
    "ToolImage",
    "Msg",
    "Messages",
    # browser
    "BrowserCdp",
    "BrowserProfile",
    "BrowserGolden",
    "FrameSubject",
    "BrowserStatus",
    "BrowserWindow",
    "BrowserScreen",
    "BrowserResized",
    "BrowserStarted",
    "BrowserStopped",
    "BrowserWiped",
    "BrowserHandoff",
    "BrowserWatch",
    # files
    "OutboxFile",
    "UploadRow",
    "SessionFileList",
    "Delivered",
    "Removed",
    "Renamed",
    "StagedOpened",
    "StagedRow",
    "StagedList",
    "StagedOffset",
    "StagedCancelled",
    "UploadResumable",
    "KeepRow",
    "Kept",
    "StoredRow",
    "LibRow",
    "Lib",
    # learnings
    "LearningCounts",
    "LearningEntry",
    "Learning",
    "Learnings",
    "LearningFile",
    "LearningWrite",
    # dialogs
    "ExtensionDialog",
    "Dialogs",
    "PanelActionResult",
]


class Payload(BaseModel):
    """A response view: describes a hand-built payload, exactly.

    ``extra="forbid"`` — see the module docstring. It costs nothing on the
    wire, because nothing validates one; it buys a producer that cannot ship
    a key the document has never heard of.
    """

    model_config = ConfigDict(extra="forbid")


class Detail(Payload):
    """The error shape of every refusal: 400/403/404/409/502/503 alike."""

    detail: str


class ServerError(Payload):
    """The unhandled-error body — the reason is surfaced, not swallowed."""

    error: str


# ---------------------------------------------------------------------- #
# health / usage                                                          #
# ---------------------------------------------------------------------- #


class BootReconciled(Payload):
    """One slot as boot reconciliation left it."""

    slot: str
    uid: int
    killed: list[int]
    session: str


class Health(Payload):
    ok: bool
    version: str
    api: str
    boot_reconciled: list[BootReconciled]


class UsageArea(Payload):
    #: inode-deduped across the WHOLE report: a blob two sessions share is
    #: billed once, here, and reported as ``shared_bytes``
    bytes: int
    files: int


class UsageFs(Payload):
    """The volume's own totals — absent as a whole when it cannot be
    stat'd (``{}`` on the wire)."""

    total: int | None = None
    free: int | None = None
    used: int | None = None


class Usage(Payload):
    """State-volume meters: bytes per area, per session, and the
    filesystem's totals. A report, never a limit."""

    areas: dict[str, UsageArea]
    #: per session, the bytes it REFERENCES (a shared blob counts for every
    #: session that references it) plus a ``files`` count
    by_session: dict[str, dict[str, int]] = {}
    #: what dedup saved: bytes referenced more than once, stored once
    shared_bytes: int = 0
    loose_bytes: int = 0
    fs: UsageFs = UsageFs()
    at: float | None = None
    #: the idle-GC threshold running, next to a session's bytes so "pin it
    #: or lose it" is visible before it happens
    gc_idle_days: float
    #: set instead of the rest when the volume cannot be walked
    error: str | None = None


# ---------------------------------------------------------------------- #
# capabilities                                                            #
# ---------------------------------------------------------------------- #


class CapabilityGrant(Payload):
    """A session's recorded grant: the atom closure it implies, the flags
    those atoms decide, and the version's vocabulary it was resolved in."""

    capabilities: list[str]
    #: ``"*"`` — no --tools, so the config's defaultTools own the
    #: selection; null — an explicit allowlist derived from the atoms
    tools: Literal["*"] | None
    prompt: str | None
    browser: bool
    lib: bool
    #: a label of origin, never a constraint
    preset: str | None
    catalogue_sha: str


class CapabilityAtom(Payload):
    """One atom of the ACTIVE config's catalogue, with everything a grant
    of it implies."""

    id: str
    title: str
    doc: str
    tools: list[str]
    requires: list[str]
    skills: list[str]
    #: extension tools plus the built-ins it registers
    extensions: list[str]
    env: list[str]
    browser: bool
    lib: bool


class CapabilityGroup(Payload):
    id: str
    capabilities: list[CapabilityAtom]


class Preset(Payload):
    """A saved capability set: shipped (``origin`` "repo") or human-saved."""

    id: str
    title: str
    doc: str
    tools: Literal["*"] | None
    capabilities: list[str]
    prompt: str | None
    origin: Literal["repo", "human"]
    sha: str


class Capabilities(Payload):
    """The picker: the ACTIVE config version's vocabulary — atoms grouped
    with what a grant implies, the prompt names, the no-choice default,
    and every saved set with its sha."""

    config_version: str | None
    catalogue_sha: str
    #: the set a session with no choice gets
    default_preset: str | None
    prompts: list[str]
    read_only_tools: list[str]
    groups: list[CapabilityGroup]
    presets: list[Preset]


class SessionCapability(Payload):
    id: str
    title: str
    group: str
    doc: str


class SessionTools(Payload):
    mode: Literal["inherit", "allowlist"]
    declared: list[str]
    #: an atom names a built-in tool the config's defaultTools omits, so in
    #: inherit mode it is granted and not declared
    granted_but_not_declared: list[str]


class SessionCapabilities(Payload):
    """What this session was launched with: its grant resolved under the
    config version IT runs, plus the live argv while its process is up."""

    session_id: str
    preset: str | None
    sha: str
    catalogue_sha: str
    capabilities: list[SessionCapability]
    tools: SessionTools
    extensions: list[str]
    skills: list[str]
    prompt: str | None
    env: list[str]
    browser: bool
    lib: bool
    mcp: bool
    missing_extensions: list[str]
    #: null when the process is not up
    argv: list[str] | None = None


# ---------------------------------------------------------------------- #
# sessions                                                                #
# ---------------------------------------------------------------------- #


class SessionRow(Payload):
    """One registry row as the API shows it: the durable row plus the live
    process's own verdicts (``busy``, ``model``, ``dialogs_pending``)."""

    id: str
    display_name: str
    #: settled — a human's at create/rename, or the one the auto-namer
    #: landed. False = still on the minted default, which it may name once.
    named: bool
    slot: str
    state: Literal["allocated", "live", "draining", "cleaning", "free"]
    #: a run is in flight
    busy: bool
    stable: bool
    capabilities: CapabilityGrant
    #: the server's verdict on the grant: its derived tool surface is the
    #: read-only built-ins only (never true for a "*" inherit grant)
    read_only: bool
    #: derived from the grant
    browser: bool
    #: the agent asked for a human on the browser (a captcha, a login)
    browser_handoff: str | None
    interrupted: bool
    session_file: str | None
    config_version: str | None
    #: the live process's own model; null on an offline row — naming one
    #: would cost a spawn or a transcript read per row
    model: ModelSelection | None
    update_waiting: bool
    new_extensions: list[str]
    #: this session's unanswered field notes
    learnings_pending: int
    last_activity: float
    live_process: bool
    #: extension dialogs waiting on the human
    dialogs_pending: int


class SessionList(Payload):
    #: most recent first: last_activity descending, created_at tiebreak
    sessions: list[SessionRow]


class SessionCreated(Payload):
    """A create's answer: the row's identity and the version it pinned.
    The browser, when granted, comes up behind this response."""

    session_id: str
    slot: str
    session_file: str | None
    config_version: str | None
    capabilities: CapabilityGrant
    browser: bool


class Deleted(Payload):
    deleted: str


class Ok(Payload):
    ok: bool


class Disposition(Payload):
    """What a write did. ``handled`` means no run started, so there is no
    ``agent_settled`` to wait for; anything else queued one. The vocabulary
    is pi's, passed through."""

    disposition: str


class Released(Payload):
    released: bool
    #: the slot is held, not free: a cleanup step failed and a retry cannot
    #: win it — a human's problem
    quarantined: bool
    errors: list[str]
    #: config versions this release reclaimed
    config_pruned: list[str]


class Named(Payload):
    display_name: str
    #: the human's word settles the row: the auto-namer never overrides it
    named: bool


class Autonamed(Payload):
    #: whether a naming run was scheduled (false when the row was already
    #: named, or a namer is already on it)
    scheduled: bool
    named: bool


class Alive(Payload):
    alive: bool
    respawned: bool
    #: no transcript yet, so there is nothing to respawn from (the
    #: first-touch rule) — a prompt is what starts one
    idle_no_transcript: bool | None = None


class Forked(Payload):
    """A fork from a previous user message. An extension can cancel one:
    then ``forked`` is false, ``cancelled`` is true, and nothing changed.
    The route passes the rest of pi's fork record through verbatim."""

    model_config = ConfigDict(extra="allow")

    forked: bool
    cancelled: bool | None = None


class ProbeResult(Payload):
    """A read of a session with no live process: a short-lived RPC spawn,
    briefly cached. ``result`` is pi's own answer (the messages, or the
    session's stats) or null when there is no transcript to read."""

    result: Any
    #: a run is in flight, so a waiter has somewhere to wait
    busy: bool


# ---------------------------------------------------------------------- #
# models: a catalog per config version; one selection per session          #
# ---------------------------------------------------------------------- #


class ModelSelection(Payload):
    """One model, named the way pi names it: provider + modelId. This is
    what a switch posts back."""

    provider: str
    modelId: str
    name: str | None


class ModelEntry(Payload):
    """One catalog entry, in models.json's own field names."""

    provider: str
    id: str
    name: str
    input: list[str]
    contextWindow: int | None
    maxTokens: int | None


class ModelCatalog(Payload):
    #: the config version this catalog belongs to — never ``active``, for a
    #: session's own catalog (config reaches a session only at spawn)
    version: str
    #: what a new session boots among
    default: ModelEntry | None
    models: list[ModelEntry]


class ModelSwitch(Payload):
    model: ModelSelection


# ---------------------------------------------------------------------- #
# transcript (the reattach base)                                          #
# ---------------------------------------------------------------------- #


class ToolCall(Payload):
    id: str
    name: str
    arguments: dict[str, Any]
    #: projected away for a subscriber that did not ask for tool bodies:
    #: the size is here, the body is one expand away
    arguments_chars: int | None = None
    arguments_omitted: bool | None = None


class MsgBlock(Payload):
    """One content part's slot in an assistant message's real order:
    ``chars`` is the part's size, so a client slices each part out of its
    kind's accumulator at the cumulative offset. A tool block carries no
    id — the k-th tool block IS the k-th tool call."""

    kind: Literal["text", "thinking", "tool"]
    #: absent on a tool block (it has no body to size)
    chars: int | None = None


class ToolImage(Payload):
    """A picture a tool output carried — what the agent looked at."""

    mime: str
    #: the DECODED size, measured without decoding
    bytes: int
    #: the base64 body: it rides only for a subscriber that asked for tool
    #: bodies. A row with no ``data`` is a withheld one — the meter rode,
    #: the bytes are one expand away.
    data: str | None = None


class Msg(Payload):
    """One active-branch row: a message, or a compaction marker between
    messages. Bodies arrive whole only for a body a subscriber asked for —
    ``?want=`` takes one entry per ask: a category (``thinking``, ``tools``,
    ``compaction``), one ``tool:<toolCallId>`` per call it is showing, or
    one ``think:<id>`` per message whose reasoning it is showing — and a
    withheld one is empty with its size left behind."""

    id: str
    parent_id: str | None
    timestamp: str | None
    role: Literal["user", "assistant", "tool_result", "compaction"]
    #: a tool result's text is withheld unless the tools category is wanted,
    #: or the call this row answers is named
    text: str
    #: an assistant row's reasoning: withheld unless the thinking category
    #: is wanted, or THIS row's id is named (``think:<id>``)
    thinking: str
    thinking_signature: str
    thinking_chars: int | None = None
    thinking_omitted: bool | None = None
    tool_calls: list[ToolCall]
    #: assistant rows only: the content parts in pi's order
    blocks: list[MsgBlock] | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool | None = None
    result: str | None = None
    result_chars: int | None = None
    result_omitted: bool | None = None
    images: list[ToolImage] | None = None
    images_omitted: bool | None = None
    #: a compaction row: the branch's position marker
    summary: str | None = None
    summary_chars: int | None = None
    summary_omitted: bool | None = None
    tokens_before: int | None = None
    # the assistant row's own bookkeeping, verbatim from pi's message
    model: str | None = None
    usage: dict[str, Any] | None = None
    api: Any = None
    stopReason: Any = None


class Messages(Payload):
    """The authoritative active-branch rows: the client's reattach base.
    The stream is the LIVE TAIL only — fetch here, then follow events from
    ``cursor``; it never replays."""

    leaf_id: str | None
    #: the hub position at snapshot time — where to subscribe from
    cursor: int
    messages: list[Msg]
    #: the live process's own model, else the branch's last switch; null =
    #: the config default runs
    model: ModelSelection | None


# ---------------------------------------------------------------------- #
# browser (the session's own chromium)                                    #
# ---------------------------------------------------------------------- #


class BrowserCdp(Payload):
    answering: bool
    browser: str | None


class BrowserProfile(Payload):
    path: str
    exists: bool
    files: int
    bytes: int
    #: how stale the slot's logins look (the profile's mtime) — the
    #: hand-over-versus-wipe meter
    age_days: float | None
    #: durable: ``release()`` spares it and a human wipe is the only
    #: deletion — it is this slot's accumulated logins
    durable: bool


class BrowserGolden(Payload):
    path: str
    exists: bool
    #: the TOP-LEVEL count. The seed directory exists on any guest that
    #: ships the browser user, so ``exists`` says nothing about whether it
    #: holds logins.
    entries: int
    mode: int | None
    owner: str | None


class FrameSubject(Payload):
    """Which tab the frames come from. Chrome has no "front tab" answer:
    this is the newest page tab, and it is named on every frame for that
    reason."""

    targetId: str
    url: str
    title: str


class BrowserWindow(Payload):
    width: int
    height: int
    windowState: str


class BrowserScreen(Payload):
    #: the framebuffer this stack runs on: recorded at spawn, or read
    #: back from the Xvfb of an adopted stack (absent only when neither
    #: is readable)
    width: int
    height: int


class BrowserStatus(Payload):
    """What a human needs to decide whether to tap in. Every field is
    derived from the live slot — ports, sockets, the profile on disk — so
    one fetch on open plus one per browser event is the whole cost."""

    session_id: str
    #: the session was created with a browser
    wanted: bool
    #: chromium is answering on its CDP port
    up: bool
    slot: str
    display: int
    cdp_port: int
    vnc_port: int
    #: loopback-only; the firewall pins this port to the slot uid
    cdp_url: str
    cdp: BrowserCdp
    #: the main window's live bounds, when CDP answers
    window: BrowserWindow | None
    #: the framebuffer this stack was started at, when known
    screen: BrowserScreen | None
    vnc_port_open: bool
    xvfb_socket: bool
    #: every process running as the slot on this slot's stack — chromium's own
    #: children included, the set ``stop`` signals. Counted the same way
    #: whether or not this process started the stack.
    processes: int
    profile: BrowserProfile
    golden: BrowserGolden
    log: str
    #: the agent's "I need a human" note, or null
    handoff: str | None
    #: a viewer is being fed frames of the agent's tab right now
    watching: bool
    subject: FrameSubject | None
    #: what is wrong, in words, when it is not up
    problems: list[str]


class BrowserResized(Payload):
    width: int
    height: int
    windowState: str
    #: the framebuffer the window now lives on (None when the resize was
    #: live and the stack's geometry is unknown)
    screen: BrowserScreen | None
    #: the display was too small for the request, so the stack was
    #: re-raised at the new geometry (tabs closed; the profile kept)
    restarted: bool


class BrowserStarted(Payload):
    started: bool
    #: already answering on the slot's port: the browser, never re-spawned
    already: bool
    #: a VNC endpoint came up with it
    viewer: bool | None = None
    note: str | None = None


class BrowserStopped(Payload):
    #: processes signalled — a headcount of what was told to die, TERM
    #: first, not a promise about every child the browser forks
    stopped: int


class BrowserWiped(Payload):
    wiped: bool
    files: int
    bytes: int
    path: str
    stopped: int


class BrowserHandoff(Payload):
    #: the note now on the row; null when the marker was cleared
    handoff: str | None


class BrowserWatch(Payload):
    watching: bool
    subject: FrameSubject | None = None


# ---------------------------------------------------------------------- #
# files (delivery)                                                        #
# ---------------------------------------------------------------------- #


class OutboxFile(Payload):
    """An artifact the agent wrote."""

    path: str
    size: int
    mtime: float
    #: null until the background hash pass lands
    sha256: str | None
    #: null until the same pass lands
    mime: str | None
    #: false while the agent is probably still writing it — a meter, never
    #: a gate: an unstable file downloads exactly the same
    stable: bool | None


class UploadRow(Payload):
    """A file the human put in the session's inbox."""

    #: the path it LANDED under: a folder upload keeps its tree
    #: ("photos/a.jpg"), a single file is its name
    name: str
    sha256: str
    size: int
    mime: str
    ts: float


class SessionFileList(Payload):
    """The session's files: artifacts plus the human's uploads."""

    outbox: list[OutboxFile]
    uploads: list[UploadRow]


class Delivered(Payload):
    """What a finished upload is: content-addressed, so the same bytes
    landing twice are one row."""

    name: str
    sha256: str
    size: int
    mime: str


class Removed(Payload):
    """A delete's answer: what went away, and the bytes it gave back."""

    #: area-prefixed, the way the download routes address it
    deleted: str
    size: int


class Renamed(Payload):
    #: both sides are paths WITHIN the area — the request URL already names
    #: the area, so re-prefixing them would be the shape callers
    #: special-case
    source: str = Field(alias="from")
    to: str
    size: int


class StagedOpened(Payload):
    #: ``offset`` is where the part already stands: a resume starts there
    upload_id: str
    offset: int


class StagedRow(Payload):
    """A half-finished upload, offered back so it is finished, not repeated."""

    upload_id: str
    name: str
    created: float
    updated: float
    #: the PART's on-disk size — its meta has none until the first chunk
    #: lands, and a resume offered one must start at 0
    size: int


class StagedList(Payload):
    staged: list[StagedRow]


class StagedOffset(Payload):
    #: where the part stands now
    offset: int


class StagedCancelled(Payload):
    cancelled: str


class UploadResumable(Payload):
    """The client closed mid-body. What landed is fsynced and staged until
    its TTL — an expected interruption on a bad link, not a fault."""

    detail: str
    upload_id: str
    offset: int
    #: the exact request that continues it
    resume: str


class KeepRow(Payload):
    """One kept file: bytes a human chose to keep past the session."""

    #: relpath under the shelf: "<source session>/<path>"
    path: str
    size: int
    mtime: float
    #: the store's name for the bytes; null while the background hash runs
    sha256: str | None
    mime: str


class Kept(Payload):
    #: newest first
    keep: list[KeepRow]


class StoredRow(Payload):
    """A keep's or a library save's answer: the row as it now stands in the
    durable area."""

    path: str
    sha256: str
    size: int
    mtime: float
    mime: str
    ts: float


class LibRow(Payload):
    """One library file: human-curated, mounted read-only into every
    session granted the library."""

    path: str
    size: int
    mtime: float
    #: a save addresses its bytes by the store's name; a repo-pushed file
    #: has none — null, never a read
    sha256: str | None
    mime: str


class Lib(Payload):
    #: newest first
    lib: list[LibRow]


# ---------------------------------------------------------------------- #
# learnings (the agent proposes; a human's accept installs)                #
# ---------------------------------------------------------------------- #


class LearningCounts(Payload):
    pending: int
    accepted: int
    rejected: int


class LearningEntry(Payload):
    """One verified field note. ``verified`` is a runnable command or
    selector and ``because`` the failure it avoids — the pair IS the fact,
    and its hash is the id, so a repeat is evidence and not a second row."""

    id: str
    host: str
    title: str
    verified: str
    because: str
    board: str
    job: str
    url: str
    seen: str


class Learning(LearningEntry):
    """A queue row: the fact plus its evidence and the reviewer's word."""

    #: the session that reported it last (open it for context)
    sid: str
    ts: float
    last_seen: float
    #: DISTINCT sessions that reported this fact
    hits: int
    status: Literal["pending", "accepted", "rejected"]
    decided_at: float | None
    #: the row outlives the session that found it; a gone session has no
    #: page, so the row says so instead of linking to a 404
    session_live: bool
    # flags computed for a pending row: already installed, a re-phrasing of
    # an installed note, or already said by the board notes
    already: str | None = None
    duplicate_of: str | None = None
    known_from: str | None = None


class Learnings(Payload):
    learnings: list[Learning]
    #: the installed store, per host: what an accept merges into
    installed: dict[str, list[LearningEntry]]
    counts: LearningCounts


class LearningFile(Payload):
    """One host's ledger as a write left it. ``wrote`` false means the
    decision changed nothing on disk."""

    path: str
    entries: int
    wrote: bool
    sha256: str | None = None
    size: int | None = None
    #: bytes the library gave back — a prune shrinks or removes the file, an
    #: accept grows it and frees nothing
    freed: int
    #: a retarget: entries the old host gave up
    moved_out: int | None = None
    #: a prune: the installed fact it dropped
    pruned: int | None = None
    #: a prune: whether its queue row went rejected with it
    answered: bool | None = None


class LearningWrite(Payload):
    """What a decision answered — exactly one of the three lists is what
    happened, and ``missing`` names the ids that were not there."""

    accepted: list[str] | None = None
    rejected: list[str] | None = None
    pending: list[str] | None = None
    notes: list[str] | None = None
    missing: list[str] | None = None
    files: list[LearningFile] | None = None
    counts: LearningCounts | None = None


# ---------------------------------------------------------------------- #
# extension dialogs (the run waits on the human)                          #
# ---------------------------------------------------------------------- #


class ExtensionDialog(Payload):
    """A parked dialog. The full record (options, prefill) is here; the SSE
    event is only the notification. It dies with its process. The wire is
    pi's ``extension_ui_request`` record verbatim, keys and all."""

    model_config = ConfigDict(extra="allow")

    id: str
    method: Literal["select", "confirm", "input", "editor"]
    title: str | None = None
    message: str | None = None
    options: list[str] | None = None
    placeholder: str | None = None
    prefill: str | None = None
    #: ms — pi auto-resolves with undefined when it elapses
    timeout: int | None = None


class Dialogs(Payload):
    dialogs: list[ExtensionDialog]


class PanelActionResult(Payload):
    """The panel's whitelist answers whichever of four shapes the action is,
    and the sets are disjoint by the keys they require: ``alive`` and
    ``respawned`` (and possibly ``idle_no_transcript``) for a start,
    ``disposition`` for a steer or prompt, ``ok`` for an abort, and
    ``released``, ``quarantined``, ``errors`` and ``config_pruned`` for a
    release.

    Documented as one flattened model rather than a union of the four:
    a codegen'd client merges a union into a single class whose required
    fields no member ever satisfies, so the union decodes as nothing on
    every client. Every field optional keeps the document decodable
    against all four shapes; the disjointness is the route's to guarantee
    and the tests that exercise it to check.
    """

    alive: bool | None = None
    respawned: bool | None = None
    #: no transcript yet, so there is nothing to respawn from (the
    #: first-touch rule) — a prompt is what starts one
    idle_no_transcript: bool | None = None
    disposition: str | None = None
    ok: bool | None = None
    released: bool | None = None
    #: the slot is held, not free: a cleanup step failed and a retry cannot
    #: win it — a human's problem
    quarantined: bool | None = None
    errors: list[str] | None = None
    #: config versions this release reclaimed
    config_pruned: list[str] | None = None
