"""The session registry — SQLite, the ONLY source of session truth.

State machine (validated — a crash mid-release must not hand out an
unswept slot):

    allocated ── spawn ok ──▶ live ── release step 1 ──▶ draining
    live ─────────────────────────────────────────────────▶ cleaning*
    draining ──────────────────────────────────────────▶ cleaning
    cleaning ── sweep verified empty ──▶ free
    cleaning ── sweep failed ──▶ (slot quarantined; row stays draining)

    * live→cleaning: release of a never-spawned allocated row.

The `free` row is a DEAD row: slot released, transcript areas deleted.
The API treats released sessions as gone (the list excludes them, the
detail 404s) — the row lingers only so operators/doctor can see what
recently ran on a slot — until a registry GC deletes it (Lifecycle.gc_tick
→ delete_released, after the retention window).

The `learnings` table is the job-apply review queue (:mod:`app.learn`).
Its rows are never GC'd with their session: a fact outlives the session
that found it, and the queue IS the record — the doctor meters it.

The `presets` table holds the capability sets (:mod:`app.caps`): the shipped
sets (``origin='repo'``, seeded from the active config version) plus the
``origin='human'`` sets saved from the UI. A registry volume that predates
capability grants is refused at open — a grant is create-time, and nothing
may invent or translate one.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from app.caps import Grant, Preset

# registry states
ALLOCATED = "allocated"
LIVE = "live"
DRAINING = "draining"
CLEANING = "cleaning"
FREE = "free"

_STATES = (ALLOCATED, LIVE, DRAINING, CLEANING, FREE)

# learning-queue states: a decided id stays decided; a re-sweep does not
# reopen a human's answer
LEARN_PENDING = "pending"
LEARN_ACCEPTED = "accepted"
LEARN_REJECTED = "rejected"

_LEARN_STATES = (LEARN_PENDING, LEARN_ACCEPTED, LEARN_REJECTED)

# allowed transitions (from, to)
_ALLOWED: tuple[tuple[str, str], ...] = (
    (ALLOCATED, LIVE),
    (ALLOCATED, DRAINING),  # release before the first spawn ever succeeded
    (LIVE, DRAINING),
    (DRAINING, CLEANING),
    (LIVE, CLEANING),       # release of a live row whose process is already dead
    (CLEANING, FREE),
)


_NAME_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalize_name(name: str) -> str:
    """A session name's ONE shape: control characters become spaces and
    whitespace collapses. Every write path goes through it — the human's
    name and the auto-namer's alike — so neither can settle a name the
    other would reject, and none can carry a control character into the
    registry or an SSE event."""
    return " ".join(_NAME_CONTROL.sub(" ", name).split())


class RegistryError(RuntimeError):
    pass


class InvalidTransition(RegistryError):
    pass


@dataclass
class SessionRow:
    id: str
    display_name: str
    slot: str
    state: str
    #: the resolved capability grant (app.caps)
    capabilities: Grant
    stable: bool = False
    interrupted: bool = False
    session_file: Optional[str] = None
    config_version: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    update_waiting: bool = False
    loaded_extensions: tuple[str, ...] = ()
    new_extensions: tuple[str, ...] = ()
    #: the agent's "I need a human" marker (a captcha, a login, an irreversible
    #: submit). None = nothing pending.
    browser_handoff: Optional[str] = None
    #: the display name is settled: a human's (at create or by a rename) or
    #: the one the auto-namer landed. False = still on the minted-id default,
    #: which the auto-namer may name exactly once (naming.py).
    named: bool = False

    @property
    def browser(self) -> bool:
        return self.capabilities.browser

    def is_running_or_awaiting_release(self) -> bool:
        """'16 slots = 16 live sessions (running OR awaiting release)'."""
        return self.state in (ALLOCATED, LIVE, DRAINING, CLEANING)


class Registry:
    def __init__(self, path: str | Path):
        self.path = str(path)
        p = Path(self.path)
        if p.parent != Path("."):
            p.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._create()

    def _create(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                slot TEXT NOT NULL,
                state TEXT NOT NULL,
                stable INTEGER NOT NULL DEFAULT 0,
                interrupted INTEGER NOT NULL DEFAULT 0,
                session_file TEXT,
                config_version TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_activity REAL NOT NULL,
                update_waiting INTEGER NOT NULL DEFAULT 0,
                loaded_extensions TEXT NOT NULL DEFAULT '[]',
                new_extensions TEXT NOT NULL DEFAULT '[]',
                capabilities TEXT NOT NULL,
                browser_handoff TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_slot ON sessions(slot);
            CREATE INDEX IF NOT EXISTS idx_sessions_state ON sessions(state);
            CREATE TABLE IF NOT EXISTS presets (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                doc TEXT NOT NULL,
                tools TEXT,
                capabilities TEXT NOT NULL,
                prompt TEXT,
                origin TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS learnings (
                id TEXT PRIMARY KEY,
                sid TEXT NOT NULL,
                host TEXT NOT NULL,
                title TEXT NOT NULL,
                verified TEXT NOT NULL,
                because TEXT NOT NULL,
                board TEXT NOT NULL DEFAULT '',
                job TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                seen TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL,
                last_seen REAL NOT NULL,
                hits INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                decided_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_learnings_status ON learnings(status);
            CREATE INDEX IF NOT EXISTS idx_learnings_host ON learnings(host);
            CREATE INDEX IF NOT EXISTS idx_learnings_sid ON learnings(sid);
            -- one row per (fact, session) that reported it: hits counts
            -- DISTINCT reporters, so alternating sessions cannot inflate it
            CREATE TABLE IF NOT EXISTS learning_reporters (
                id TEXT NOT NULL,
                sid TEXT NOT NULL,
                PRIMARY KEY (id, sid)
            );
            CREATE TABLE IF NOT EXISTS versions (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                ts REAL NOT NULL
            );
            """
        )
        self.db.commit()
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(sessions)")}
        if "capabilities" not in cols:
            raise RegistryError(
                f"{self.path}: the registry predates capability grants — its "
                "rows record no grant to honour (a capability set is "
                "create-time; nothing may invent one). Archive the file"
            )
        if "browser_handoff" not in cols:
            self.db.execute("ALTER TABLE sessions ADD COLUMN browser_handoff TEXT")
        if "named" not in cols:
            self.db.execute(
                "ALTER TABLE sessions ADD COLUMN named INTEGER NOT NULL DEFAULT 0"
            )
        self.db.commit()

    # -- version stamps (what the guest actually runs) -----------------

    def set_version(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO versions(key, value, ts) VALUES(?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (key, value, time.time()),
        )
        self.db.commit()

    def get_version(self, key: str) -> str | None:
        cur = self.db.execute("SELECT value FROM versions WHERE key=?", (key,))
        row = cur.fetchone()
        return row["value"] if row else None

    # -- rows ---------------------------------------------------------------

    @staticmethod
    def _row_to_session(r: sqlite3.Row) -> SessionRow:
        return SessionRow(
            id=r["id"],
            display_name=r["display_name"],
            slot=r["slot"],
            state=r["state"],
            stable=bool(r["stable"]),
            interrupted=bool(r["interrupted"]),
            session_file=r["session_file"],
            config_version=r["config_version"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            last_activity=r["last_activity"],
            update_waiting=bool(r["update_waiting"]),
            loaded_extensions=tuple(json.loads(r["loaded_extensions"])),
            new_extensions=tuple(json.loads(r["new_extensions"])),
            capabilities=Grant.from_json(r["capabilities"]),
            browser_handoff=r["browser_handoff"],
            named=bool(r["named"]),
        )

    def upsert_session(
        self,
        session_id: str,
        *,
        display_name: str | None = None,
        slot: str,
        state: str = ALLOCATED,
        config_version: str | None = None,
        capabilities: Grant,
    ) -> SessionRow:
        now = time.time()
        existing = self.get(session_id)
        if existing is None:
            name = normalize_name(display_name) if display_name else ""
            self.db.execute(
                "INSERT INTO sessions (id, display_name, slot, state, created_at,"
                " updated_at, last_activity, config_version, capabilities, named)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    name or session_id[:8],
                    slot,
                    state,
                    now,
                    now,
                    now,
                    config_version,
                    json.dumps(capabilities.to_json()),
                    # a create-time name is the human's choice: the auto-namer
                    # never touches it
                    int(bool(name)),
                ),
            )
        else:
            # a released row is never re-allocated: session ids are uuids,
            # minted once.
            if existing.state == FREE:
                raise RegistryError(f"session {session_id} is released; mint a new id")
            self.db.execute(
                "UPDATE sessions SET slot=?, state=?, updated_at=?, config_version=?"
                " WHERE id=?",
                (slot, state, now, config_version, session_id),
            )
        self.db.commit()
        row = self.get(session_id)
        assert row is not None
        return row

    def get(self, session_id: str) -> Optional[SessionRow]:
        r = self.db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return self._row_to_session(r) if r else None

    def list_sessions(self, *, include_released: bool = True) -> list[SessionRow]:
        q = "SELECT * FROM sessions"
        if not include_released:
            q += f" WHERE state != '{FREE}'"
        rows = self.db.execute(q + " ORDER BY created_at").fetchall()
        return [self._row_to_session(r) for r in rows]

    def session_for_slot(self, slot: str) -> Optional[SessionRow]:
        """The live-or-allocating row owning a slot (None if the slot is
        held by a released row or no one)."""
        for r in self.db.execute(
            "SELECT * FROM sessions WHERE slot=? AND state != ? ORDER BY updated_at DESC",
            (slot, FREE),
        ).fetchall():
            return self._row_to_session(r)
        return None

    # -- state machine --------------------------------------------------------

    def set_state(self, session_id: str, state: str, *, cause: str = "") -> SessionRow:
        row = self.get(session_id)
        if row is None:
            raise RegistryError(f"unknown session {session_id}")
        if state not in _STATES:
            raise RegistryError(f"unknown state {state}")
        if row.state == state:
            return row  # idempotent
        if (row.state, state) not in _ALLOWED:
            raise InvalidTransition(f"{session_id}: {row.state} -> {state} ({cause})")
        self.db.execute(
            "UPDATE sessions SET state=?, updated_at=? WHERE id=?",
            (state, time.time(), session_id),
        )
        self.db.commit()
        return self.get(session_id)  # type: ignore[return-value]

    def touch(self, session_id: str) -> None:
        """Activity bump."""
        self.db.execute(
            "UPDATE sessions SET last_activity=?, updated_at=? WHERE id=?",
            (time.time(), time.time(), session_id),
        )
        self.db.commit()

    # -- fields ---------------------------------------------------------------

    def set_session_file(self, session_id: str, path: Optional[str]) -> None:
        self.db.execute(
            "UPDATE sessions SET session_file=?, updated_at=? WHERE id=?",
            (path, time.time(), session_id),
        )
        self.db.commit()

    def set_config_version(self, session_id: str, version: Optional[str]) -> None:
        """Record the config version the session booted from (spawn-time
        only — config reaches a session only at spawn, and a respawn must
        resolve the SAME lower the session booted from). The column is
        also the prune pin: a version is deleted only when no live row
        records it (and no mount names it)."""
        self.db.execute(
            "UPDATE sessions SET config_version=?, updated_at=? WHERE id=?",
            (version, time.time(), session_id),
        )
        self.db.commit()

    def pinned_config_versions(self) -> set[str]:
        """The config versions a not-yet-released session may still need:
        every ALLOCATED/LIVE row's recorded version. Terminal rows
        (DRAINING/CLEANING/FREE) pin nothing — release unmounts the lower
        before it frees the slot, and no respawn ever comes for a terminal
        row. NULLs (a row upserted before its lower was resolved) pin
        nothing either: such a session never mounted a version."""
        rows = self.db.execute(
            "SELECT config_version FROM sessions"
            " WHERE state IN (?, ?) AND config_version IS NOT NULL",
            (ALLOCATED, LIVE),
        ).fetchall()
        return {r["config_version"] for r in rows}

    def set_stable(self, session_id: str, stable: bool) -> None:
        self.db.execute(
            "UPDATE sessions SET stable=?, updated_at=? WHERE id=?",
            (int(stable), time.time(), session_id),
        )
        self.db.commit()

    def set_browser_handoff(self, session_id: str, note: str | None) -> None:
        """The agent's 'a human should look at the browser' marker. Transient
        like ``interrupted`` — it describes the live browser, not the
        transcript, and a released session has none."""
        self.db.execute(
            "UPDATE sessions SET browser_handoff=?, updated_at=? WHERE id=?",
            (note, time.time(), session_id),
        )
        self.db.commit()

    def set_display_name(self, session_id: str, name: str, *, user: bool) -> bool:
        """Set the row's name. ``user=True`` is the human's word — it also
        marks the row named, and the auto-namer never overrides it. With
        ``user=False`` (the auto-namer) the write is refused once the row is
        named, and the name it lands settles the row the same way: the
        auto-namer names a session exactly once. Returns whether the name
        landed. The name is normalized (see :func:`normalize_name`) on BOTH
        paths — a write never stores what a read would have to clean."""
        name = normalize_name(name)
        if user:
            cur = self.db.execute(
                "UPDATE sessions SET display_name=?, named=1, updated_at=? WHERE id=?",
                (name, time.time(), session_id),
            )
        else:
            cur = self.db.execute(
                "UPDATE sessions SET display_name=?, named=1, updated_at=?"
                " WHERE id=? AND named=0",
                (name, time.time(), session_id),
            )
        self.db.commit()
        return cur.rowcount > 0

    def mark_interrupted(self, session_id: str, interrupted: bool = True) -> None:
        self.db.execute(
            "UPDATE sessions SET interrupted=?, updated_at=? WHERE id=?",
            (int(interrupted), time.time(), session_id),
        )
        self.db.commit()

    def set_update_waiting(self, session_id: str, flag: bool) -> None:
        self.db.execute(
            "UPDATE sessions SET update_waiting=?, updated_at=? WHERE id=?",
            (int(flag), time.time(), session_id),
        )
        self.db.commit()

    def set_extensions(
        self, session_id: str, loaded: tuple[str, ...], new: tuple[str, ...]
    ) -> None:
        self.db.execute(
            "UPDATE sessions SET loaded_extensions=?, new_extensions=?, updated_at=?"
            " WHERE id=?",
            (json.dumps(list(loaded)), json.dumps(list(new)), time.time(), session_id),
        )
        self.db.commit()

    def delete(self, session_id: str) -> bool:
        """Remove a row entirely (a failed start that never became a
        session). Returns True if a row was removed."""
        cur = self.db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self.db.commit()
        return cur.rowcount > 0

    def delete_released(self, older_than: float) -> int:
        """Registry GC: drop dead rows older than the cutoff."""
        cur = self.db.execute(
            "DELETE FROM sessions WHERE state=? AND updated_at<?", (FREE, older_than)
        )
        self.db.commit()
        return cur.rowcount

    # -- the capability presets (app/caps) -------------------------------- #

    @staticmethod
    def _row_to_preset(r: sqlite3.Row) -> Preset:
        return Preset(
            id=r["id"],
            title=r["title"],
            doc=r["doc"],
            capabilities=tuple(json.loads(r["capabilities"])),
            tools=r["tools"],  # NULL (derive) or "*" (inherit) — stored plainly
            prompt=r["prompt"],
            origin=r["origin"],
        )

    def list_presets(self) -> list[Preset]:
        return [
            self._row_to_preset(r)
            for r in self.db.execute("SELECT * FROM presets ORDER BY rowid")
        ]

    def get_preset(self, preset_id: str) -> Optional[Preset]:
        r = self.db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone()
        return self._row_to_preset(r) if r else None

    def upsert_preset(self, preset: Preset) -> Preset:
        """Store a set; the caller validates it against the catalogue."""
        self.db.execute(
            "INSERT INTO presets (id, title, doc, tools, capabilities, prompt,"
            " origin, ts) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET title=excluded.title, doc=excluded.doc,"
            " tools=excluded.tools, capabilities=excluded.capabilities,"
            " prompt=excluded.prompt, origin=excluded.origin,"
            " ts=excluded.ts",
            (
                preset.id,
                preset.title,
                preset.doc,
                preset.tools,
                json.dumps(list(preset.capabilities)),
                preset.prompt,
                preset.origin,
                time.time(),
            ),
        )
        self.db.commit()
        got = self.get_preset(preset.id)
        assert got is not None
        return got

    def delete_preset(self, preset_id: str) -> bool:
        cur = self.db.execute("DELETE FROM presets WHERE id=?", (preset_id,))
        self.db.commit()
        return cur.rowcount > 0

    def seed_presets(self, presets: list[Preset]) -> dict:
        """Apply a config version's shipped set: upsert every shipped id, drop
        repo-origin ids this version no longer ships, leave human sets alone.
        A shipped id a HUMAN set already owns is skipped, never overwritten:
        the human's set is their save, and a config release cannot take it
        back by shipping the same id."""
        seeded = [Preset(**{**p.__dict__, "origin": "repo"}) for p in presets]
        upserted: list[str] = []
        unchanged: list[str] = []
        skipped: list[str] = []
        for preset in seeded:
            existing = self.get_preset(preset.id)
            if existing is not None and existing.origin == "human":
                skipped.append(preset.id)
                continue
            if existing is not None and existing == preset:
                unchanged.append(preset.id)  # re-seeding every boot must not churn ts
                continue
            self.upsert_preset(preset)
            upserted.append(preset.id)
        keep = [p.id for p in seeded]
        # an empty shipped list retires EVERY repo row (NOT IN () is a syntax
        # error and NOT IN (NULL) matches nothing — delete plainly instead)
        if keep:
            stale = [
                r["id"]
                for r in self.db.execute(
                    "SELECT id FROM presets WHERE origin='repo'"
                    f" AND id NOT IN ({','.join('?' * len(keep))})", keep
                ).fetchall()
            ]
        else:
            stale = [
                r["id"]
                for r in self.db.execute(
                    "SELECT id FROM presets WHERE origin='repo'"
                ).fetchall()
            ]
        for preset_id in stale:
            self.delete_preset(preset_id)
        return {"seeded": upserted, "unchanged": unchanged,
                "removed": stale, "skipped": skipped}

    # -- the learning queue (app/learn.py) --------------------------------- #

    def record_learning(self, session_id: str, entry: dict) -> tuple[bool, bool]:
        """One proposed fact into the queue; ``(is_new, moved)`` — a fact the
        queue did not hold, and a row that moved at all (new, or an existing
        one gaining a reporter).

        Ids are facts, so a repeat is one row. ``hits`` counts DISTINCT
        sessions that reported it (a repeat by the same session, or a report
        by a session that already met the fact, adds nothing); ``sid`` moves
        to the last reporter. ``last_seen`` moves only with a new reporter —
        a re-sweep of an unchanged ledger never touches the row, so the
        queue's ETag stays put. A decided row keeps its status.
        """
        now = time.time()
        known = self.db.execute(
            "SELECT 1 FROM learnings WHERE id=?", (entry["id"],)
        ).fetchone()
        reported = self.db.execute(
            "INSERT OR IGNORE INTO learning_reporters (id, sid) VALUES (?,?)",
            (entry["id"], session_id),
        ).rowcount
        new_reporter = 1 if reported else 0
        self.db.execute(
            "INSERT INTO learnings (id, sid, host, title, verified, because, board,"
            " job, url, seen, ts, last_seen, hits, status)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?, ?,1,?)"
            " ON CONFLICT(id) DO UPDATE SET"
            "   sid=excluded.sid,"
            "   last_seen=CASE WHEN ? THEN excluded.last_seen ELSE learnings.last_seen END,"
            "   hits=hits + ?,"
            "   ts=MIN(ts, excluded.ts)",
            (
                entry["id"],
                session_id,
                entry["host"],
                entry["title"],
                entry["verified"],
                entry["because"],
                entry.get("board", ""),
                entry.get("job", ""),
                entry.get("url", ""),
                entry.get("seen", ""),
                now,
                now,
                LEARN_PENDING,
                new_reporter,
                new_reporter,
            ),
        )
        self.db.commit()
        return known is None, bool(new_reporter) or known is None

    def learning_get(self, learning_id: str) -> Optional[dict]:
        r = self.db.execute(
            "SELECT * FROM learnings WHERE id=?", (learning_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_learnings(self, status: str | None = None) -> list[dict]:
        """The queue, newest activity first."""
        if status is None:
            cur = self.db.execute(
                "SELECT * FROM learnings ORDER BY last_seen DESC"
            )
        else:
            cur = self.db.execute(
                "SELECT * FROM learnings WHERE status=? ORDER BY last_seen DESC",
                (status,),
            )
        return [dict(r) for r in cur.fetchall()]

    def learning_counts(self) -> dict:
        """pending/accepted/rejected totals — the badge and the doctor's meter."""
        got = {s: 0 for s in _LEARN_STATES}
        for r in self.db.execute(
            "SELECT status, COUNT(*) AS n FROM learnings GROUP BY status"
        ).fetchall():
            if r["status"] in got:
                got[r["status"]] = r["n"]
        return got

    def pending_learning_counts(self) -> dict[str, int]:
        """Pending count per session, one grouped query."""
        return {
            r["sid"]: r["n"]
            for r in self.db.execute(
                "SELECT sid, COUNT(*) AS n FROM learnings WHERE status=?"
                " GROUP BY sid",
                (LEARN_PENDING,),
            ).fetchall()
        }

    def pending_learning_count(self, session_id: str) -> int:
        r = self.db.execute(
            "SELECT COUNT(*) AS n FROM learnings WHERE status=? AND sid=?",
            (LEARN_PENDING, session_id),
        ).fetchone()
        return int(r["n"])

    def set_learning_status(
        self, learning_id: str, status: str, host: str | None = None
    ) -> bool:
        """The human's answer; ``host`` optionally retargets, so the row
        agrees with what was published. Returns whether a row changed. A row
        going back to pending carries NO decision timestamp: a pending row
        with a ``decided_at`` claims an answer it does not have."""
        if status not in _LEARN_STATES:
            raise RegistryError(f"unknown learning state {status}")
        decided = None if status == LEARN_PENDING else time.time()
        if host is None:
            cur = self.db.execute(
                "UPDATE learnings SET status=?, decided_at=? WHERE id=?",
                (status, decided, learning_id),
            )
        else:
            cur = self.db.execute(
                "UPDATE learnings SET status=?, decided_at=?, host=? WHERE id=?",
                (status, decided, host, learning_id),
            )
        self.db.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self.db.close()
