"""Guest layout constants and state-volume layout.

Two distinct kinds of path live here, and only here:

1. **Image-baked guest paths** — defined by the guest image build
   (``deploy/guest/``); these constants mirror it. ``/opt/toolkit`` and
   the session tree roots must stay free of every name in
   :data:`CONTEXT_FILE_NAMES` and :data:`SYSTEM_PROMPT_NAMES`, and of
   any :data:`PROJECT_DIR_NAME` directory (they are overlay lowers /
   cwd ancestors of every session, so a stray file there is a prompt
   injection into every session).
2. **State-volume areas** — relative to the state-volume root (the
   CLI's ``--state``). Computed by :func:`state_paths`; never hardcoded
   elsewhere. Every per-session area is one directory named by session id:
   ``inbox/`` and ``outbox/`` are two of the three BIND SOURCES the agent
   sees as ``./inbox`` (read-only: root-owned, in a root-owned directory)
   and ``./outbox`` (its handoff area); ``lib/`` is the third — the shared
   library, root-owned, mounted read-only as ``./lib`` in every session;
   ``blobs/`` holds one copy of every
   delivered file's bytes, hardlinked into whichever sessions need them;
   ``keep/`` holds the bytes a human chose to keep, outside every session
   area so ``release()`` cannot reach them.

Nothing in this module is an address or a port.
"""
from __future__ import annotations

from dataclasses import dataclass

# --- image-baked guest paths -----------------------------------------------

# Baked toolkit — overlay lower of every session workdir. Root-owned 0755,
# a plain directory, never a mount. Must contain no context files (image gate
# asserts).
TOOLKIT_DIR = "/opt/toolkit"

# Extension install root. Created by the sync pipeline (stage + rename),
# never baked into the image. Two packages, one per -e surface:
# pi-web-access (the search extension) and pi-write-prose (the write_prose
# tool; its writer model rides the catalog, keyed by the same env-only key).
PI_EXT_DIR = "/opt/pi-ext/pi-web-access"
PI_WRITE_PROSE_DIR = "/opt/pi-ext/pi-write-prose"

# App install (baked into the image; sync updates only agent-config/ + lib/).
APP_HOME = "/opt/servitor/app"

# 0600 env file consumed by the systemd unit (the key slice).
ENV_FILE = "/etc/servitor/servitor.env"

# --- slots ------------------------------------------------------------------

# 16 static slot uids, one per live session. Fixed uids, real passwd homes,
# created at image build; uids are discovered from passwd at runtime.
SLOT_NAMES: tuple[str, ...] = tuple(f"slot{i}" for i in range(1, 17))
SLOT_HOME = "/home/{slot}"

# The DOCTOR PROBE slot — the one slot OUTSIDE the app's pool. The doctor's
# no-prompt spawn check owns it exclusively, so the app's uid-gated kills
# (boot reconciliation, respawn, release strays) can never SIGTERM the
# probe's pi child. Created at image build (uid 9000).
PROBE_SLOT = "slot0"

# --- state volume -----------------------------------------------------------

#: The state-volume area names. The image creates the whole set at build
#: time (build.sh derives it from this tuple), and the service creates each
#: area on first use as well — a new area added here is therefore never
#: missing from an image or a first boot. No boot pass walks this tuple.
# staging: upload parts in flight — one-shot AND resumable, per session
#          (swept by TTL; a released session's parts are deleted with the
#          session — a released session's upload has no API left to resume it).
# blobs: content-addressed store (one copy of every upload's bytes).
# keep:    human-kept artifacts/uploads — outside every session area, so
#          release() cannot reach them and the owner sweep excludes them.
# browser: the per-slot browser areas — browser/golden (the human's own
#          profile used as an optional seed, owned by the `browser` user, mode
#          0700) and browser/<slot> (that slot's real, durable Chrome profile,
#          owned by the slot uid: release() stops the browser and EXCLUDES the
#          area from the sweep, so logins survive; a human wipe is the only
#          deletion).
STATE_AREAS: tuple[str, ...] = (
    "config",
    "lib",
    "inbox",
    "outbox",
    "staging",
    "blobs",
    "keep",
    "browser",
    "scratch",
    "sessions",
)
#: pi's context-file surface — the exact names pi loads as instructions
#: from the agent dir, the cwd, and every cwd ancestor (all case
#: variants; the set --no-context-files disables). The session trees
#: and the toolkit lower must stay free of them: the launch flag is the
#: control, the doctor and the contract lint are the belt.
CONTEXT_FILE_NAMES: tuple[str, ...] = (
    "AGENTS.override.md",
    "AGENTS.md",
    "AGENTS.MD",
    "CLAUDE.md",
    "CLAUDE.MD",
)

#: The system-prompt names. pi reads them only from the agent dir and a
#: trusted project :data:`PROJECT_DIR_NAME`; the workdir ancestor chains
#: stay free of them anyway, so a flag or resolution change cannot turn a
#: stray file into a prompt override. (The synced agent-config carries
#: SYSTEM.md BY DESIGN — inside each session's agent-dir, a subtree no
#: gate walks.)
SYSTEM_PROMPT_NAMES: tuple[str, ...] = ("SYSTEM.md", "APPEND_SYSTEM.md")

#: The project config directory (trusted working dirs only; the launch
#: line's --no-approve ignores it — the session trees stay free of it
#: as well).
PROJECT_DIR_NAME = ".pi"


@dataclass(frozen=True)
class StatePaths:
    """Absolute state-volume paths derived from the state-volume root."""

    root: str
    config: str  # versioned dirs config/v<N>/ + active pointer
    lib: str  # durable, human-curated; never GC'd; the RO bind source for ./lib
    inbox: str  # inbox/<session>/ (bind source; root-owned, agent read-only)
    outbox: str  # outbox/<session>/ (bind source; the agent's handoff area)
    staging: str  # staging/<session>/ (resumable uploads in flight)
    blobs: str  # blobs/<sha[0:2]>/<sha> — one copy of every delivered file
    keep: str  # keep/<session>/<name> — human-kept bytes, never GC'd
    scratch: str  # scratch/<session>/ (overlay uppers, venv, web cache)
    sessions: str  # sessions/<session>/ (pi transcripts, flat)
    browser: str  # browser/golden + browser/<slot> (per-slot browser profile)

    def inbox_for(self, session_id: str) -> str:
        return f"{self.inbox}/{session_id}"

    def outbox_for(self, session_id: str) -> str:
        return f"{self.outbox}/{session_id}"

    def staging_for(self, session_id: str) -> str:
        return f"{self.staging}/{session_id}"

    def scratch_for(self, session_id: str) -> str:
        return f"{self.scratch}/{session_id}"

    def sessions_for(self, session_id: str) -> str:
        return f"{self.sessions}/{session_id}"

    def keep_for(self, session_id: str) -> str:
        """The kept bytes a human chose FROM this session: the FULL session
        id is the bucket, so two sessions can never share one (an 8-char
        prefix would eventually collide, and the path IS the provenance).
        Names inside cannot collide across sessions either way.
        """
        return f"{self.keep}/{session_id}"

    def blob_for(self, sha256: str) -> str:
        """The blob path for a sha256 (two-level fanout: one directory per
        256 prefixes keeps a large store listable)."""
        return f"{self.blobs}/{sha256[:2]}/{sha256}"

    @property
    def browser_golden(self) -> str:
        """The human's own profile, used only to *seed* a slot that has never
        had one. Written only by a human, as the `browser` user; read by root
        to copy. Nothing ever writes back into it."""
        return f"{self.browser}/golden"

    def browser_for(self, slot: str) -> str:
        """One slot's browser area: its real, durable Chrome profile (plus its
        log and xauth), owned by the slot uid. Excluded from release()'s owner
        sweep — a slot's logins are what make it that slot — and removed only by
        an explicit human wipe."""
        return f"{self.browser}/{slot}"


def state_paths(root: str) -> StatePaths:
    root = root.rstrip("/")
    return StatePaths(
        root=root,
        config=f"{root}/config",
        lib=f"{root}/lib",
        inbox=f"{root}/inbox",
        outbox=f"{root}/outbox",
        staging=f"{root}/staging",
        blobs=f"{root}/blobs",
        keep=f"{root}/keep",
        scratch=f"{root}/scratch",
        sessions=f"{root}/sessions",
        browser=f"{root}/browser",
    )


@dataclass(frozen=True)
class SessionMountPaths:
    """Per-session scratch layout (paths under ``scratch/<s>/``)."""

    session_id: str
    scratch: str  # scratch/<s>/
    workdir: str  # merged workdir (the recorded cwd)
    upper: str  # workdir overlay upper
    work: str  # workdir overlay workdir
    agent_dir: str  # merged agent dir (PI_CODING_AGENT_DIR)
    agent_upper: str
    agent_work: str
    web_cache: str  # PI_WEB_ACCESS_CACHE_ROOT

    @classmethod
    def for_session(cls, session_id: str, scratch_root: str) -> "SessionMountPaths":
        scratch = f"{scratch_root}/{session_id}"
        return cls(
            session_id=session_id,
            scratch=scratch,
            workdir=f"{scratch}/workdir",
            upper=f"{scratch}/upper",
            work=f"{scratch}/work",
            agent_dir=f"{scratch}/agent-dir",
            agent_upper=f"{scratch}/agent-upper",
            agent_work=f"{scratch}/agent-work",
            web_cache=f"{scratch}/web-cache",
        )
