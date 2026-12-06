"""The job-apply learning ledger — the agent proposes, a human accepts.

    staged     ``<state>/outbox/<sid>/learnings/ledger.jsonl`` — the session's
        own bytes; root reads them only through :func:`owned_open`.
    installed  ``<state>/lib/jobs/apply/learnings/<host>.jsonl`` — durable,
        human-accepted knowledge, mounted RO into every session at ``./lib``.

The review queue between them is a registry table (see :mod:`app.registry`).
The line format is shared with the writer
(``agent-config/skills/job-apply/scripts/learn.mjs``): test_learn_ledger.py
pins the reader, test_learn_contract.py runs the real writer against it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any, Iterable, Optional

from app.delivery.store import (
    DeliveryError,
    FileNotDelivered,
    owned_open,
    safe_relpath,
)
from app.iso.configswap import active_dir
from app.iso.layout import StatePaths
from app.registry import LEARN_REJECTED, Registry

log = logging.getLogger("servitor.learn")

LEDGER_DIR = "learnings"
LEDGER_FILE = "ledger.jsonl"
#: accepted facts live in the library; the agent reads them at ``./lib``
LIB_DIR = "jobs/apply/learnings"

MAX_FIELD = 240
MAX_URL = 300
MAX_HOST = 120

#: one record's fields, in the order the installed file renders them
FIELDS = ("host", "board", "job", "url", "seen", "title", "verified", "because")
REQUIRED = ("host", "title", "verified", "because")

_HOST_CHARS = re.compile(r"[^a-z0-9.\-]")
#: the additive push moves a link aside as `<base>.<n>.jsonl` when the repo
#: reclaims `<base>.jsonl`; an all-numeric tail alone is NOT the artifact
#: (a host key may legitimately end in digits, e.g. an address-shaped one)
_SUFFIXED = re.compile(r"\.\d+$")


def norm(s: Any) -> str:
    return " ".join(str(s or "").lower().split())


def entry_id(verified: Any, because: Any) -> str:
    """The fact's identity: hash of the command and the failure it avoids.
    Provenance (URL, date, session) never enters it — nor does the host: one
    fact is filed under one host (DESIGN.md), and a retarget at accept MOVES
    it rather than copying it."""
    return hashlib.sha256(f"{norm(verified)}|{norm(because)}".encode()).hexdigest()[:12]


def clean_host(raw: Any) -> str:
    """Normalize a host key: strip scheme, path, and port; lowercase; drop
    leading dots — ``_safe_name`` (via ``safe_relpath``) strips them from the
    library filename, so a host that keeps them would file under a key the
    file on disk does not carry. An all-dots host cleans to "", which is the
    refusal, not a path."""
    s = str(raw or "").strip().lower()
    s = s.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
    s = s.rsplit("@", 1)[-1].split(":", 1)[0]
    return _HOST_CHARS.sub("", s).lstrip(".")[:MAX_HOST]


def _one_line(v: Any, cap: int) -> str:
    """One line of at most ``cap`` chars. ``learn.mjs`` collapses the same
    way, and the id hashes this form."""
    s = " ".join(str(v or "").split())
    return "".join(ch for ch in s if ord(ch) >= 0x20)[:cap]


def make_entry(raw: Any) -> Optional[dict]:
    """One record, or None when it is not a fact (never raises: the staged
    file is agent-written). Undeclared fields are dropped.
    """
    if not isinstance(raw, dict):
        return None
    e = {
        "host": clean_host(raw.get("host")),
        "board": _one_line(raw.get("board"), MAX_FIELD),
        "job": _one_line(raw.get("job"), MAX_FIELD),
        "url": _one_line(raw.get("url"), MAX_URL),
        "seen": _one_line(raw.get("seen"), 40),
        "title": _one_line(raw.get("title"), MAX_FIELD),
        "verified": _one_line(raw.get("verified"), MAX_FIELD),
        "because": _one_line(raw.get("because"), MAX_FIELD),
    }
    if any(not e[k] for k in REQUIRED):
        return None
    e["id"] = entry_id(e["verified"], e["because"])
    return e


def parse_ledger(text: str) -> list[dict]:
    """The ledger's lines in file order, duplicates by id collapsed to the
    first. A line that is not JSON, or not a fact, is skipped."""
    out: list[dict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        e = make_entry(raw)
        if e is None or e["id"] in seen:
            continue
        seen.add(e["id"])
        out.append(e)
    return out


def render_ledger(entries: Iterable[dict]) -> bytes:
    """The installed file's bytes, sorted by id: the same facts render
    byte-identically."""
    rows = {e["id"]: e for e in entries if e.get("id")}
    return "".join(
        json.dumps({k: rows[i].get(k, "") for k in FIELDS} | {"id": i}, sort_keys=True)
        + "\n"
        for i in sorted(rows)
    ).encode("utf-8")


_DISTINCTIVE = re.compile(
    r"[.#][A-Za-z][A-Za-z0-9_\-]{4,}"
    r"|__[A-Za-z][A-Za-z0-9]{3,}"
    r"|rcf\d+"
    r"|['\"`][^'\"`\s]{5,}['\"`]"
    r"|\b[A-Za-z]+ProfileFields\.\w+"
)


def tokens(verified: Any) -> list[str]:
    out: list[str] = []
    for t in _DISTINCTIVE.findall(str(verified or "")):
        t = norm(t.strip("'\"`"))
        if t and t not in out:
            out.append(t)
    return out


def overlap_with(entry: dict, name: str, text: str) -> str | None:
    """``"<where> (<token>)"`` when the fact reuses a distinctive token that
    appears (rarely) in ``text``."""
    hay = norm(text)
    for t in tokens(entry.get("verified", "")):
        if 0 < hay.count(t) <= 3:
            return f"{name} ({t})"
    return None


def installed_rel(host: str) -> str:
    """The library path for one host's ledger; ``safe_relpath`` validates it."""
    return safe_relpath(f"{LIB_DIR}/{host}.jsonl")


class Learnings:
    """The ledger's surface: read a session's proposals, answer the reviewer,
    publish accepts. One per process."""

    def __init__(
        self,
        registry: Registry,
        state: StatePaths,
        delivery=None,
        config_root: str | None = None,
    ) -> None:
        self.reg = registry
        self.state = state
        self.delivery = delivery
        # the ACTIVE config version's board notes
        self.config_root = config_root or state.config
        # installed-ledger cache, keyed by (path, size, mtime)
        self._cache: dict[tuple[str, int, int], list[dict]] = {}
        self._notes: tuple[tuple[str, int, int], str] | None = None
        # the staged ledger's version stamp per session as of the last ingest:
        # a re-sweep of an UNCHANGED file must not re-stamp the rows (that
        # would churn the queue's ETag and the DB every sweep for nothing)
        self._staged_sigs: dict[str, tuple] = {}

    # ------------------------------------------------------------------ #
    # ingest: one session's staged ledger -> the queue
    # ------------------------------------------------------------------ #

    def staged_path(self, sid: str) -> str:
        return f"{self.state.outbox_for(sid)}/{LEDGER_DIR}/{LEDGER_FILE}"

    def read_staged(self, sid: str, uid: int | None) -> list[dict] | None:
        """One session's staged entries from ONE gated open, or None when
        there is nothing to read (no ledger, or no uid). A ledger the gate
        REFUSED is a warning, never silence: the sweep marks the version
        ingested either way, so a quiet None here would hide the facts for
        good until the bytes move again.
        """
        path = self.staged_path(sid)
        opened = owned_open(path, uid)
        if opened is None:
            if os.path.lexists(path):
                if uid is None:
                    log.warning(
                        "learnings: %s exists but the session's slot uid cannot be "
                        "resolved — its facts are not queued", path
                    )
                else:
                    log.warning(
                        "learnings: %s exists but the root-read gate refused it "
                        "(not a regular file, an extra link, a symlink, or not "
                        "owned by uid %s) — its facts are not queued", path, uid
                    )
            return None
        fd = opened[0]
        with os.fdopen(fd, "rb") as f:
            return parse_ledger(f.read().decode("utf-8", "replace"))

    def staged_due(self, sid: str) -> tuple | None:
        """The staged ledger's version stamp when it differs from the last
        ingested version, None when there is nothing due (no ledger, or the
        bytes have not moved since the last read). The stamp is (dev, inode,
        size, mtime_ns): an append, a rewrite, or a replacement is due."""
        try:
            st = os.lstat(self.staged_path(sid))
        except OSError:
            self._staged_sigs.pop(sid, None)
            return None
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if sig == self._staged_sigs.get(sid):
            return None
        return sig

    def mark_ingested(self, sid: str, sig: tuple) -> None:
        self._staged_sigs[sid] = sig

    def forget_staged(self, sid: str) -> None:
        """Drop a session's ingest stamp — its ledger goes with it at
        release, and the map must not outlive the session."""
        self._staged_sigs.pop(sid, None)

    def read_staged_all(
        self, items: list[tuple[str, int]]
    ) -> dict[str, list[dict]]:
        """Several sessions in one call; those with nothing to read are
        absent from the result."""
        got: dict[str, list[dict]] = {}
        for sid, uid in items:
            entries = self.read_staged(sid, uid)
            if entries:
                got[sid] = entries
        return got

    def record(self, sid: str, entries: list[dict]) -> tuple[int, int]:
        """Queue what a read found; ``(new, moved)``: how many facts the queue
        did not hold, and how many rows moved at all (a new fact, or an
        existing one gaining a reporter). Idempotent on the entry id: a
        repeat by the same session moves nothing.
        """
        new = moved = 0
        for e in entries:
            is_new, row_moved = self.reg.record_learning(sid, e)
            new += is_new
            moved += row_moved
        return new, moved

    # ------------------------------------------------------------------ #
    # the queue, as the human sees it
    # ------------------------------------------------------------------ #

    async def listing(self, status: str | None = None) -> dict:
        """The queue, the installed ledgers, and per-row flags. ``status``
        filters the rows in the registry itself; ``counts`` stays global.
        The registry is loop-bound; the file reads (ledgers, board notes)
        run in a worker so the route never blocks the loop on them.
        """
        installed = await asyncio.to_thread(self.installed)
        where: dict[str, str] = {
            e["id"]: host for host, rows in installed.items() for e in rows
        }
        notes = await asyncio.to_thread(self.board_notes)
        live = {r.id for r in self.reg.list_sessions(include_released=False)}
        rows: list[dict] = []
        for r in self.reg.list_learnings(status):
            # the row outlives the session that found it; a link to a gone
            # session would 404, so the row says so instead
            r["session_live"] = r["sid"] in live
            if r["status"] == "pending":
                if r["id"] in where:
                    r["already"] = where[r["id"]]
                else:
                    near = next(
                        (
                            e
                            for e in installed.get(r["host"], [])
                            if norm(e["verified"]) == norm(r["verified"])
                        ),
                        None,
                    )
                    if near is not None:
                        r["duplicate_of"] = near["id"]
                    elif notes:
                        known = overlap_with(r, "ats.md", notes)
                        if known:
                            r["known_from"] = known
            rows.append(r)
        return {
            "learnings": rows,
            "installed": installed,
            "counts": self.reg.learning_counts(),
        }

    def board_notes(self) -> str:
        """The ACTIVE config version's board notes ("" when no job-apply skill
        is installed). Cached per file version.
        """
        lower = active_dir(self.config_root)
        if not lower:
            return ""
        path = f"{lower}/skills/job-apply/references/ats.md"
        try:
            st = os.stat(path)
        except OSError:
            return ""
        key = (path, st.st_size, int(st.st_mtime))
        if self._notes is not None and self._notes[0] == key:
            return self._notes[1]
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return ""
        self._forget(path)
        self._notes = (key, text)
        return text

    # ------------------------------------------------------------------ #
    # the installed store: lib/jobs/apply/learnings/<host>.jsonl
    # ------------------------------------------------------------------ #

    def installed(self) -> dict[str, list[dict]]:
        """Every installed ledger, by host, through the version cache."""
        root = f"{self.state.lib}/{LIB_DIR}"
        out: dict[str, list[dict]] = {}
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return out
        known = set(names)
        seen: set[str] = set()
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            stem = name[: -len(".jsonl")]
            m = _SUFFIXED.search(stem)
            if m and f"{stem[: m.start()]}.jsonl" in known:
                # the additive push moved a link aside because the repo
                # reclaimed the base path: an artifact, never a host. Without
                # the base file this is a host key that happens to end in
                # digits (an address-shaped one), and it is read as one.
                log.warning("learnings: ignoring %s (a suffixed collision, not a host)", name)
                continue
            host = clean_host(stem)
            if not host:
                continue
            if host in seen:
                # two files clean to one host key (``foo_bar`` / ``foobar``):
                # reading both would show one host's facts twice, and a write
                # would orphan the other — surface it, keep the first
                log.warning(
                    "learnings: %s cleans to host key %r already taken by another file", name, host
                )
                continue
            seen.add(host)
            entries = self._read_installed(f"{root}/{name}")
            if entries:
                out[host] = entries
        return out

    def _read_installed(self, path: str) -> list[dict]:
        try:
            st = os.stat(path)
        except OSError:
            # gone: the cache's version is dead
            self._forget(path)
            return []
        key = (path, st.st_size, int(st.st_mtime))
        got = self._cache.get(key)
        if got is None:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    got = parse_ledger(f.read())
            except OSError:
                return []
            self._forget(path)
            self._cache[key] = got
        return got

    def _forget(self, path: str) -> None:
        self._cache = {k: v for k, v in self._cache.items() if k[0] != path}
        if self._notes is not None and self._notes[0][0] == path:
            self._notes = None

    def _write_installed(self, host: str, entries: list[dict]) -> dict:
        """Publish one host's ledger through the store hop. Identical bytes
        write nothing; an empty set removes the file. The blocking calls
        (write, fsync, link) belong in a worker — callers run this through
        :func:`asyncio.to_thread`; the queue stays on the loop.
        """
        rel = installed_rel(host)
        path = f"{self.state.lib}/{rel}"
        blob = render_ledger(entries)
        if blob == render_ledger(self._read_installed(path)) and (
            blob or not os.path.exists(path)
        ):
            return {"path": rel, "entries": len(entries), "wrote": False, "freed": 0}
        if not blob:
            size = 0
            if self.delivery is not None:
                try:
                    size = self.delivery.delete_lib(rel)
                except FileNotDelivered:
                    pass  # already gone
            elif os.path.exists(path):
                raise DeliveryError("no delivery service: the library is not writable")
            self._forget(path)
            return {"path": rel, "entries": 0, "wrote": False, "freed": size}
        if self.delivery is None:
            raise DeliveryError("no delivery service: the library is not writable")
        try:
            prev = os.lstat(path).st_size
        except OSError:
            prev = 0
        row = self.delivery.publish_to_lib(rel, blob)
        self._forget(path)
        return {
            "path": rel,
            "entries": len(entries),
            "wrote": True,
            "sha256": row["sha256"],
            "size": row["size"],
            # bytes the library gave back (an accept that grows the file
            # frees nothing; a prune shrinks it)
            "freed": max(prev - row["size"], 0),
        }

    # ------------------------------------------------------------------ #
    # the human's answers
    # ------------------------------------------------------------------ #

    async def accept(self, ids: list[str], host: str | None = None) -> dict:
        """Install the named proposals: one library write per host. ``host``
        retargets every entry — and a retarget MOVES the fact: a copy
        installed under another host is dropped from that host's ledger in
        the same call, so the library never holds a fact no row claims.
        An id already installed (under its target) is marked accepted with
        no second write. The queue is loop-bound; the store hop is not —
        each file read/write runs in a worker.
        """
        by_host: dict[str, list[dict]] = {}
        missing: list[str] = []
        # a retarget MOVES the fact: old host -> [(id, new host)]. A copy
        # left under the old host would be installed knowledge no queue row
        # claims any more.
        moves: dict[str, list[tuple[str, str]]] = {}
        for i in ids:
            row = self.reg.learning_get(i)
            if row is None:
                missing.append(i)
                continue
            target = clean_host(host) if host else row["host"]
            if not target:
                missing.append(i)
                continue
            if host and row["host"] != target:
                moves.setdefault(row["host"], []).append((i, target))
            entry = {k: row[k] for k in FIELDS}
            entry["host"] = target
            # content-derived: parse recomputes the same id
            entry["id"] = row["id"]
            by_host.setdefault(target, []).append(entry)
        files: list[dict] = []
        notes: list[str] = []
        accepted: list[str] = []
        # one snapshot: a write touches its own host's file only, so the
        # other hosts' ``have`` views cannot go stale inside this call
        installed = await asyncio.to_thread(self.installed)
        # retarget cleanups run BEFORE the publish writes: the old copy is
        # gone before the new one appears, so a reader (or a crash) catching
        # the call mid-flight never sees the fact under both hosts. The
        # snapshot is updated so the response describes the final state.
        for old, moved in moves.items():
            have = installed.get(old, [])
            drop = {i for i, _ in moved}
            rest = [e for e in have if e["id"] not in drop]
            if len(rest) == len(have):
                continue  # never installed under the old host
            got = await asyncio.to_thread(self._write_installed, old, rest)
            # what the old ledger actually gave up, not what was asked of it
            got["moved_out"] = len(have) - len(rest)
            files.append(got)
            if rest:
                installed[old] = rest
            else:
                installed.pop(old, None)
            for i, target in moved:
                notes.append(f"{i}: moved out of {old} (filed under {target})")
        for h, entries in by_host.items():
            have = installed.get(h, [])
            have_ids = {e["id"] for e in have}
            added = [e for e in entries if e["id"] not in have_ids]
            # the file first, the decision after: a failed write must leave
            # the rows pending, never a claimed accept with nothing installed
            if added:
                files.append(await asyncio.to_thread(self._write_installed, h, have + added))
            for e in entries:
                self.reg.set_learning_status(e["id"], "accepted", host=h)
                accepted.append(e["id"])
                if e["id"] in have_ids:
                    notes.append(f"{e['id']}: already installed for {h}")
        return {
            "accepted": accepted,
            "files": files,
            "notes": notes,
            "missing": missing,
            "counts": self.reg.learning_counts(),
        }

    def reject(self, ids: list[str]) -> dict:
        """Refuse the proposals. The row stays decided, so a re-swept ledger
        does not make it pending again."""
        done = [i for i in ids if self.reg.set_learning_status(i, "rejected")]
        return {"rejected": done, "counts": self.reg.learning_counts()}

    def restore(self, ids: list[str]) -> dict:
        """Back to pending. An already-published fact stays published; its
        undo is :meth:`prune_installed`."""
        done = [i for i in ids if self.reg.set_learning_status(i, "pending")]
        return {"pending": done, "counts": self.reg.learning_counts()}

    async def prune_installed(self, host: str, learning_id: str) -> dict:
        """Drop one installed fact and mark its queue row ``rejected``, so the
        row does not claim a fact the store no longer holds."""
        h = clean_host(host)
        have = (await asyncio.to_thread(self.installed)).get(h, [])
        rest = [e for e in have if e["id"] != learning_id]
        if len(rest) == len(have):
            raise KeyError(f"no installed entry {learning_id} for {h}")
        got = await asyncio.to_thread(self._write_installed, h, rest)
        got["pruned"] = 1
        row = self.reg.learning_get(learning_id)
        got["answered"] = bool(
            row is not None
            and row["status"] != LEARN_REJECTED
            and self.reg.set_learning_status(learning_id, LEARN_REJECTED)
        )
        return got
