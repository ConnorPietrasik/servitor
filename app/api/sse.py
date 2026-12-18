"""Per-session SSE event hub.

One hub per session. Every session event — pi events AND app events — is
published here, gets a monotonic integer id, and is kept in a bounded
ring (the per-session cap) for ``Last-Event-ID`` resume.

The ring is a replay buffer for delivery; it NEVER feeds back into the
run. A consumer that falls behind the ring — slow connection, backgrounded
phone, closed app — is simply evicted: the stream emits a ``gap`` event
(at subscribe and mid-stream) and the client re-syncs via the API
(transcript fetch + re-subscribe). The same gap covers a position this
hub never issued — an app restart mints fresh hubs with ids from 1, and
a pre-restart position must re-sync, not wait for the new hub to
re-issue those ids. The producer never awaits a client — a dropped or
slow connection never cancels, slows, or stalls a run. Memory is the ring
cap plus whatever the projection cache holds beside it (below); the
transcript on disk is never touched.

The cap is a memory policy knob (``SERVITOR_SSE_RING_BYTES``, default
50 MB) — it sizes the resume window, never a capability cap.

The ring stores full events and projects at delivery, per subscriber:
each consumer names the content bodies it wants (``want``, see
``app.api.content``); the rest arrive redacted or dropped. A projection
is cached on the entry so a second subscriber at the same projection pays
no recompute, keyed by the BODIES it kept rather than by the ask — so two
asks that agree about a frame share one entry. An event caches at most ``PROJECTIONS_PER_EVENT`` of them and the
cache is not counted against the cap: past the budget a projection is
still delivered, it is simply recomputed.
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.api.content import ContentProjection, Heavy, delivery, keeper

# the per-session replay cap (production default; per-hub configurable via
# SseHub(cap_bytes=...), from SERVITOR_SSE_RING_BYTES)
EVENT_BUFFER_CAP = 50 * 1024 * 1024

# how many projections one event caches. A memory policy beside the ring
# cap, never a limit on what a subscriber may ask for: the entry OUTLIVES
# the subscription that filled it (the ring keeps the event for the resume
# window), so an unbounded cache holds one copy of the frame per distinct
# ask ever made. Past the budget a projection is still delivered, it is
# simply recomputed.
PROJECTIONS_PER_EVENT = 8


def _dumps(record: Any) -> str:
    """One event body in the wire form — the same compact JSON the ring
    stores, so a projected frame is indistinguishable from a stored one."""
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


# the heartbeat sentinel name stream_events yields (the endpoint maps it to
# a bare ":hb\n\n" comment line — no id, no data)
HEARTBEAT = "hb"


@dataclass
class SseEvent:
    id: int
    name: str
    data: str  # compact JSON, utf-8
    nbytes: int
    # the bodies this event carries, or None when it has no negotiable
    # content (see ContentProjection.heavy_of)
    heavy: Heavy | None = None
    # projections this event has been asked for, keyed by the bodies kept
    # (at most PROJECTIONS_PER_EVENT of them)
    lean: dict[frozenset[tuple[str, str | None]], str] = field(
        default_factory=dict
    )


def ring_cap(cap_bytes: int | None) -> int:
    """The replay cap for a hub: the configured value, or the default.

    One helper so the cap an operator tunes (SERVITOR_SSE_RING_BYTES)
    lands on EVERY hub.
    """
    return int(cap_bytes) if cap_bytes else EVENT_BUFFER_CAP


class SseHub:
    """Bounded per-session event ring with resume + gap semantics.

    All methods are called from the app's event loop (publish is
    synchronous by design — it runs inside the driver's gated dispatch).
    """

    def __init__(
        self,
        session_id: str,
        cap_bytes: int | None = None,
        projection: ContentProjection | None = None,
    ) -> None:
        """``projection`` is this hub's content policy; with none every
        subscriber gets every body (the app-wide stream carries lifecycle
        kinds, which have no negotiable content)."""
        self.session_id = session_id
        self.cap = ring_cap(cap_bytes)
        self.projection = projection
        self._next_id = 1
        self._ring: deque[SseEvent] = deque()
        self._bytes = 0
        self._latest_id = 0
        # live consumers: sub_id -> last delivered event id
        self._consumers: dict[int, int] = {}
        self._next_sub = 1
        # publish -> waiters wake-up (lost-wakeup-free: a waiter registers
        # its future BEFORE re-checking the latest id)
        self._waiters: set[asyncio.Future] = set()
        # the app's stop path — see close()
        self._closed = False

    # ------------------------------------------------------------------ #
    # publish
    # ------------------------------------------------------------------ #

    def on_event(self, record: dict[str, Any]) -> None:
        """Driver on_event sink: one pi record in, one numbered SSE event
        out (the event name is the record's ``type``)."""
        self.publish(str(record.get("type", "event")), record)

    def publish(self, name: str, data: dict[str, Any] | str) -> int:
        """Append one event; return its id. Synchronous. Never blocks on a
        consumer — eviction is unconditional (the gap contract)."""
        heavy = self.projection.heavy_of(data) if self.projection else None
        data_str = data if isinstance(data, str) else _dumps(data)
        ev = SseEvent(
            id=self._next_id,
            name=name,
            data=data_str,
            nbytes=len(data_str.encode("utf-8")) + 48,  # framing overhead
            heavy=heavy,
        )
        self._next_id += 1
        self._latest_id = ev.id
        self._ring.append(ev)
        self._bytes += ev.nbytes
        self._evict()
        for fut in list(self._waiters):
            if not fut.done():
                fut.set_result(None)
        self._waiters.clear()
        return ev.id

    def _evict(self) -> None:
        """Free events every live consumer already has, then evict to the
        cap. Eviction may move PAST a slow consumer — that is the gap
        contract (the stream detects the skip via gap_before). The run is
        never blocked by delivery.
        """
        mc = self._min_consumed()
        if mc:
            # (watermarks are clamped to latest at subscribe, so mc is
            # always below the newest id: this can never pop the last —
            # the hold gap_before() relies on)
            while self._ring and self._ring[0].id <= mc:
                old = self._ring.popleft()
                self._bytes -= old.nbytes
        while self._bytes > self.cap and len(self._ring) > 1:
            old = self._ring.popleft()
            self._bytes -= old.nbytes

    # ------------------------------------------------------------------ #
    # subscribe / consume
    # ------------------------------------------------------------------ #

    def subscribe(self, after_id: int = 0) -> tuple[int, list[SseEvent], bool]:
        """Register a live consumer. Returns (sub_id, replay, gap).

        ``replay`` is a SNAPSHOT (list), not a lazy view of the ring: the
        generator yields lazily and the publisher mutates the ring between
        yields; the list comprehension is synchronous (no await), so the
        snapshot is atomic with respect to the event loop.

        ``gap`` is True when the requested position is not resume-able
        — the client must re-sync via the API, not guess: evicted past
        the ring edge, or past this hub's own ``latest_id``. A live
        client only holds ids THIS hub issued (its ``?after=`` is this
        hub's cursor, its Last-Event-ID its own), so a higher position
        is a dead hub's — an app restart mints fresh hubs with ids from
        1. Waiting for the new hub to re-issue those ids would deliver
        fresh events as continuous over a hole, so gap and re-sync.
        """
        sub = self._next_sub
        self._next_sub += 1
        start = max(0, after_id) + 1
        gap = after_id > self._latest_id or (
            bool(self._ring) and self._ring[0].id > start
        )
        # a position past the head has seen everything this hub ever
        # issued: clamp, because consume() only raises — an unclamped
        # watermark pins the eviction floor above the head and drains
        # the ring with no gap ever firing (gap_before is False empty).
        self._consumers[sub] = min(max(after_id, 0), self._latest_id)
        return sub, [e for e in self._ring if e.id >= start], gap

    def gap_before(self, cursor: int) -> bool:
        """True when the ring has evicted past the consumer's next
        position (cursor + 1): the stream must emit a ``gap`` and the
        client re-syncs via the API. An empty ring means nothing was
        ever published, not everything evicted: once a hub has
        published it always keeps at least its newest event (eviction
        never pops the last), so there is nothing to be past."""
        return bool(self._ring) and self._ring[0].id > cursor + 1

    def events_after(self, cursor: int) -> list[SseEvent]:
        return [e for e in self._ring if e.id > cursor]

    def body(
        self, ev: SseEvent, keeps: Callable[[str, str | None], bool]
    ) -> str | None:
        """The body this subscriber receives for ``ev``: full when it asked
        for every body the event carries, a projection otherwise, or None
        for a repeated delta it asked for none of (the caller still
        advances the cursor).

        All three answers come off one comparison against the record's own
        account of itself (``Heavy.bodies``), so a frame is never reported
        as carrying less than it does. A projection is cached under the
        BODIES it kept, not under the ask that made it (see
        ``app.api.content.delivery``)."""
        if ev.heavy is None:
            return ev.data
        bodies = ev.heavy.bodies
        kept = delivery(bodies, keeps)
        if not kept and ev.heavy.droppable:
            # nothing is asked for and the frame is a repeated delta: not
            # sent at all
            return None
        if len(kept) == len(bodies):
            return ev.data  # everything in it is asked for
        # its projection is keyed under the BODIES it kept, shared with
        # every other ask that keeps the same of this frame
        return self._project(ev, kept, keeps)

    def _project(
        self,
        ev: SseEvent,
        kept: frozenset[tuple[str, str | None]],
        keeps: Callable[[str, str | None], bool],
    ) -> str:
        """The redacted form of ``ev``, cached under the bodies it keeps."""
        assert self.projection is not None  # heavy implies a projection
        cached = ev.lean.get(kept)
        if cached is None:
            cached = _dumps(self.projection.redact(json.loads(ev.data), keeps))
            if len(ev.lean) < PROJECTIONS_PER_EVENT:
                ev.lean[kept] = cached
        return cached

    def consume(self, sub_id: int, up_to_id: int) -> None:
        """A consumer reports it has received events through up_to_id."""
        prev = self._consumers.get(sub_id)
        if prev is None:
            return
        if up_to_id > prev:
            self._consumers[sub_id] = up_to_id

    def unsubscribe(self, sub_id: int) -> None:
        self._consumers.pop(sub_id, None)

    def close(self) -> None:
        """Terminal (the app's stop path): end every stream. Idempotent.

        An SSE response never terminates on its own — the browser holds it
        open for the life of the tab, and uvicorn's graceful shutdown only
        disables keep-alive — so without this, live waiters hold uvicorn's
        'waiting for connections' phase open to the unit's TimeoutStopSec
        SIGKILL. It wakes the waiters so the response generators exit on
        their next iteration; a waiter registered after the close returns
        at once (the wait loop checks ``closed``).
        """
        self._closed = True
        for fut in list(self._waiters):
            if not fut.done():
                fut.set_result(None)
        self._waiters.clear()

    @property
    def closed(self) -> bool:
        return self._closed

    async def wait_new(self, cursor: int) -> None:
        """Wait until an event with id > cursor exists — or the hub is
        closed (returns at once, whatever the cursor)."""
        loop = asyncio.get_running_loop()
        while not self._closed:
            fut: asyncio.Future = loop.create_future()
            self._waiters.add(fut)
            # re-check BOTH after registering: a close() that lands in the
            # window between the loop-top check and this point (close runs
            # in the SIGTERM handler, on the loop thread) has already
            # woken+cleared the set — the _latest_id check alone would then
            # await a future nobody will ever resolve.
            if self._latest_id > cursor or self._closed:
                self._waiters.discard(fut)
                return
            try:
                await fut
            finally:
                self._waiters.discard(fut)

    @property
    def latest_id(self) -> int:
        return self._latest_id

    @property
    def buffered_bytes(self) -> int:
        return self._bytes

    @property
    def consumer_count(self) -> int:
        """Live SSE consumers (open chat tabs). The idle-kill guard
        ("a human is watching: never idle-kill") reads this."""
        return len(self._consumers)

    # ------------------------------------------------------------------ #
    # diagnostics
    # ------------------------------------------------------------------ #

    def _min_consumed(self) -> int:
        return min(self._consumers.values()) if self._consumers else 0

    def ring_snapshot(self, limit: int = 200) -> list[dict]:
        """Diagnostic view (bounded)."""
        return [
            {"id": e.id, "name": e.name, "nbytes": e.nbytes}
            for e in list(self._ring)[-limit:]
        ]


async def stream_events(
    hub: SseHub,
    sub_id: int,
    start: int,
    replay: list[SseEvent],
    gap: bool,
    is_disconnected,
    heartbeat_secs: float,
    kinds: frozenset[str] | None = None,
    want: frozenset[str] = frozenset(),
):
    """The live SSE tail for one subscription — the endpoint's streaming
    body. Yields ``(name, data, id_or_None)`` tuples; the endpoint formats
    them into frames. ``(HEARTBEAT, None, None)`` is the heartbeat sentinel.

    This loop only READS the ring — it never waits on the run for a
    client. A ``gap`` tuple is emitted whenever the consumer's position has
    been evicted — at subscribe or mid-stream — and the stream resumes from
    the newest event: the client re-syncs via the API, never a partial
    tail, and the ring is never re-sent after a gap. Events published while
    the client re-syncs still arrive (the cursor is snapshotted before the
    yield). Ends when the request disconnects or the hub is closed (the
    client's EventSource auto-reconnects, ?after= resumes).

    ``kinds`` (the app-wide stream only) is a per-subscription VIEW: this
    subscriber is delivered only the named kinds. The view never changes
    the transport — a filtered event still advances the cursor and is
    consumed, or a long-lived filtered stream pins the ring at its cap
    behind events it will never read, and position (hence gap detection and
    Last-Event-ID resume) counts every event, filtered or not. ``gap`` and
    the heartbeat are the stream's own frames, not ring events.

    ``want`` shapes the body the same way ``kinds`` filters names:
    per-subscription, and it never moves the cursor — a dropped frame is
    consumed exactly like a filtered one, so lean and verbose subscribers
    resume from the same place.
    """
    keeps = keeper(want)
    if gap:
        # the requested position was evicted: the client must re-sync from the API
        cursor = hub.latest_id
        yield ("gap", json.dumps({"after": start}), None)
        hub.consume(sub_id, cursor)
    else:
        cursor = start
        for e in replay:
            if await is_disconnected():
                return
            if kinds is None or e.name in kinds:
                body = hub.body(e, keeps)
                if body is not None:
                    yield (e.name, body, e.id)
            cursor = e.id
        hub.consume(sub_id, cursor)
    while True:
        if await is_disconnected():
            return
        try:
            await asyncio.wait_for(hub.wait_new(cursor), timeout=heartbeat_secs)
        except asyncio.TimeoutError:
            yield (HEARTBEAT, None, None)
            continue
        if hub.closed:
            # the stop path closed the hub: end the stream — the client's
            # EventSource auto-reconnects (?after=<cursor> resumes)
            return
        # the ring evicted past our cursor (slow consumer): gap — the client
        # re-syncs via the API; this stream continues from the newest event
        # at gap time (no partial tail, no ring re-send)
        if hub.gap_before(cursor):
            missed_from = cursor
            cursor = hub.latest_id
            yield ("gap", json.dumps({"after": missed_from}), None)
            hub.consume(sub_id, cursor)
            continue
        batch = hub.events_after(cursor)
        for e in batch:
            if await is_disconnected():
                return
            if kinds is None or e.name in kinds:
                body = hub.body(e, keeps)
                if body is not None:
                    yield (e.name, body, e.id)
        if batch:
            hub.consume(sub_id, batch[-1].id)
            cursor = batch[-1].id
