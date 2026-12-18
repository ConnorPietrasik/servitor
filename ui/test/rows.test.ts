import { describe, expect, it } from "vitest";
import {
  roleOrdinals,
  tailCarryTarget,
  LIVE_RESULT,
  liveSlot,
  recarry,
  rowKey,
  settled,
  toolResultRow,
} from "../src/rows";
import type { Msg, Row } from "../src/types";

// The row the live stream builds vs. the row the snapshot serves for the
// SAME entry — field for field the same, or the output the run left on screen
// changes shape under the human the first time the list is re-fetched.
//
// The entry behind them: a toolResult message carrying the text "hello\nworld"
// and a 2-byte PNG, tool call "call_a" of tool "bash", stamped 1767225600000.
// The fixtures below are hand-copied from the app (entry_to_message through
// ContentProjection.redact / project_message); a vitest run cannot execute the
// python, so nothing here fails if the server's shapes move.
//
// What legitimately differs: the id (the live row has no entry id yet), the
// parent_id, and the timestamp — pi builds the message with `Date.now()` and
// stamps the entry when it APPENDS it, two clock reads apart. Nothing renders
// `Msg.timestamp`, so the difference is invisible, but the equality is not a
// property of the system and must not be asserted as one.

// ContentProjection.redact's output for that message when the subscriber
// did not ask for tool bodies: the content is gone, its size and the
// picture's meter are what is left
const STREAM_LEAN = {
  content: {},
  content_chars: 11,
  content_omitted: true,
  images: [{ mime: "image/png", bytes: 2 }],
  images_omitted: true,
  isError: false,
  role: "toolResult",
  timestamp: 1767225600000,
  toolCallId: "call_a",
  toolName: "bash",
};

// project_message's output for the same entry, lean
const SNAPSHOT_LEAN = {
  id: "e9",
  parent_id: "e8",
  timestamp: "2026-01-01T00:00:00.000Z",
  role: "tool_result",
  text: "",
  thinking: "",
  thinking_signature: "",
  tool_calls: [],
  tool_call_id: "call_a",
  tool_name: "bash",
  is_error: false,
  result: "",
  result_chars: 11,
  result_omitted: true,
  images: [{ mime: "image/png", bytes: 2 }],
  images_omitted: true,
};

// the same pair with tool bodies wanted: the parts ride verbatim, and the
// snapshot serves the text twice (into `result` and `text`) as it always has
const STREAM_VERBOSE = {
  content: [
    { type: "text", text: "hello\nworld" },
    { type: "image", data: "aGk=", mimeType: "image/png" },
  ],
  isError: false,
  role: "toolResult",
  timestamp: 1767225600000,
  toolCallId: "call_a",
  toolName: "bash",
};

const SNAPSHOT_VERBOSE = {
  id: "e9",
  parent_id: "e8",
  timestamp: "2026-01-01T00:00:00.000Z",
  role: "tool_result",
  text: "hello\nworld",
  thinking: "",
  thinking_signature: "",
  tool_calls: [],
  tool_call_id: "call_a",
  tool_name: "bash",
  is_error: false,
  result: "hello\nworld",
  images: [{ mime: "image/png", bytes: 2, data: "aGk=" }],
};

// The invariant: every field the live row carries must equal the snapshot's
// copy of the same entry. The server may carry more than this client reads
// (api, stopReason) — the row is a subset, never a disagreement.
const LIVE_ONLY = new Set(["id", "parent_id", "timestamp"]);
function matchesSnapshot(live: Msg, snapshot: Record<string, unknown>) {
  for (const [k, v] of Object.entries(live)) {
    if (LIVE_ONLY.has(k)) continue;
    expect(snapshot[k], `field ${k}`).toEqual(v);
  }
}

describe("row identity", () => {
  const msg = (over: Partial<Msg>): Msg =>
    ({
      id: "e1",
      parent_id: null,
      timestamp: null,
      role: "assistant",
      text: "",
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
      ...over,
    }) as Msg;

  it("keys a tool result on the call it answers", () => {
    // the live row and the snapshot's copy of the same entry carry different
    // ids and the SAME call: the key must be the one they agree on, or the
    // row remounts at the re-attach and its open panel goes with it
    const live = toolResultRow("live-t-1", STREAM_LEAN) as Msg;
    const snap = msg({
      id: "e9",
      role: "tool_result",
      tool_call_id: "call_a",
    });
    expect(rowKey(live)).toBe(rowKey(snap));
    expect(rowKey(live)).toBe("tr:call_a");
  });

  it("keeps the key across a settle", () => {
    // the settled row's id is a fresh mint too — pi's message_end carries no
    // entry id, that arrives with the next snapshot — so the key minted at
    // message_start is the only thing that survives, and without it every
    // open panel's DOM, its scroll and any decoded thumbnail are thrown away
    // at the moment the run shows its next call
    const slot = liveSlot(() => "7");
    const before = rowKey(msg(slot));
    const after = settled(msg(slot), msg({ id: "live-end-9" }));
    expect(after.id).toBe("live-end-9");
    expect(rowKey(after)).toBe(before);
  });

  it("keeps the key across a re-attach's carry", () => {
    // the snapshot has no copy of an in-flight message, so the carry puts
    // it back under a fresh wire id — the key must not move
    let n = 0;
    const slot = liveSlot(() => `s${++n}`);
    const row = msg(slot);
    const carried = recarry(row, () => `s${++n}`);
    expect(carried.id).not.toBe(row.id);
    expect(rowKey(carried)).toBe(rowKey(row));
  });

  it("names a live tool result by the prefix the carry looks for", () => {
    // pi appends the entry a moment AFTER it emits the message, so a
    // re-attach in that window must be able to carry the row the run just
    // put on screen — and a tool result needs no uid to carry it under:
    // its identity IS the call it answers
    const row = toolResultRow(`${LIVE_RESULT}1`, STREAM_LEAN);
    expect(rowKey(row as Msg)).toBe("tr:call_a");
    expect((row as Msg).id.startsWith(LIVE_RESULT)).toBe(true);
  });

  it("leaves a row that was never re-identified on its own id", () => {
    expect(rowKey(msg({ id: "e7" }))).toBe("e7");
    // a tool result with no call to answer: nothing to key on but the id
    const orphan = msg({ id: "e8", role: "tool_result", tool_call_id: "" });
    expect(rowKey(orphan)).toBe("e8");
  });
});

describe("toolResultRow", () => {
  it("is the snapshot's lean row", () => {
    const live = toolResultRow("live-t-1", STREAM_LEAN);
    expect(live).not.toBeNull();
    matchesSnapshot(live as Msg, SNAPSHOT_LEAN);
    // and the whole of it: a withheld body is claimed by its size, the
    // picture by its meter, and neither by a byte
    expect(live).toMatchObject({
      role: "tool_result",
      text: "",
      result: "",
      result_chars: 11,
      result_omitted: true,
      images: [{ mime: "image/png", bytes: 2 }],
      images_omitted: true,
      tool_call_id: "call_a",
      tool_name: "bash",
      is_error: false,
      timestamp: "2026-01-01T00:00:00.000Z",
    });
  });

  it("is the snapshot's row with bodies", () => {
    const live = toolResultRow("live-t-1", STREAM_VERBOSE);
    expect(live).not.toBeNull();
    matchesSnapshot(live as Msg, SNAPSHOT_VERBOSE);
    expect(live).toMatchObject({
      text: "hello\nworld",
      result: "hello\nworld",
      images: [{ mime: "image/png", bytes: 2, data: "aGk=" }],
    });
    // a body that arrived claims no size
    expect(live?.result_chars).toBeUndefined();
    expect(live?.result_omitted).toBeUndefined();
    // and neither does a picture that rode verbatim
    expect(live?.images_omitted).toBeUndefined();
  });

  it("marks an image-only withheld output: the meter rides, no text claim", () => {
    // an image-only output withholds with no text marker to show for it
    // (content.py skips *_chars when no text is extractable) — the
    // picture's meter is the whole claim
    const live = toolResultRow("live-t-1", {
      role: "toolResult",
      toolCallId: "call_a",
      toolName: "bash",
      isError: false,
      timestamp: 1767225600000,
      content: {},
      images: [{ mime: "image/png", bytes: 2 }],
      images_omitted: true,
    });
    expect(live?.result).toBe("");
    expect(live?.result_chars).toBeUndefined();
    expect(live?.images).toEqual([{ mime: "image/png", bytes: 2 }]);
    expect(live?.images_omitted).toBe(true);
  });

  it("carries the call it answers — the row's identity", () => {
    // the render key and the panel's open state both hang off it, so the
    // live row and the snapshot's copy of it must agree or the panel
    // closes and the row remounts at the re-attach
    const lean = toolResultRow("live-t-1", STREAM_LEAN);
    const verbose = toolResultRow("live-t-2", STREAM_VERBOSE);
    expect(lean?.tool_call_id).toBe("call_a");
    expect(verbose?.tool_call_id).toBe("call_a");
  });

  it("sizes an output whose text never arrived", () => {
    const live = toolResultRow("live-t-1", {
      ...STREAM_LEAN,
      content: {},
      content_chars: 42,
      content_omitted: true,
      images: undefined,
    });
    expect(live?.result).toBe("");
    expect(live?.result_chars).toBe(42);
    expect(live?.result_omitted).toBe(true);
    expect(live?.images).toBeUndefined();
  });

  it("has no identity without the call it answers", () => {
    // no id: nothing to key the row on, nothing to dedup a redelivery
    // against — appending it would only ever double
    const noId = { ...STREAM_VERBOSE, toolCallId: "" };
    const missing = { ...STREAM_VERBOSE, toolCallId: undefined };
    expect(toolResultRow("live-t-1", noId)).toBeNull();
    expect(toolResultRow("live-t-1", missing)).toBeNull();
  });

  it("formats the message's own stamp, which is NOT the entry's", () => {
    // pi builds the message with Date.now() and stamps the ENTRY when it
    // appends it. Nothing renders it; pinned so a future change that starts
    // rendering it meets this rather than a silent drift.
    const row = toolResultRow("live-t-1", {
      ...STREAM_VERBOSE,
      timestamp: 1767225600123,
    });
    expect(row?.timestamp).toBe("2026-01-01T00:00:00.123Z");
    expect(row?.timestamp).not.toBe(SNAPSHOT_VERBOSE.timestamp);
    // a stamp that is not pi's epoch number leaves the field empty rather
    // than inventing one
    expect(
      toolResultRow("live-t-1", { ...STREAM_VERBOSE, timestamp: "nope" })
        ?.timestamp,
    ).toBeNull();
  });

  it("marks a failed call", () => {
    const live = toolResultRow("live-t-1", {
      ...STREAM_VERBOSE,
      isError: true,
    });
    expect(live?.is_error).toBe(true);
  });
});

describe("tailCarryTarget", () => {
  const row = (over: Partial<Row> & { id: string }): Row =>
    ({
      parent_id: null,
      timestamp: null,
      role: "assistant",
      text: "",
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
      ...over,
    }) as Msg;
  // an in-flight slot, settled: the wire id moved, the key did not
  const settling = (n: number) => {
    const slot = liveSlot(() => `s${n}`);
    return { ...row({ id: `live-end-${n}` }), uid: slot.uid };
  };
  const tailOf = (msgs: Msg[]) => {
    const last = msgs[msgs.length - 1];
    return last && last.role === "assistant" ? rowKey(last) : null;
  };

  it("finds the row a settle left behind, whatever now follows it", () => {
    // pi emits the assistant's message_end and the tool result's a breath
    // apart, and one coalesced flush lands both: the tail is a tool result,
    // the settled message is not last, and a carry that asks "what is the
    // tail now?" carries nothing until the next message.
    const settled0 = settling(1);
    const tool = row({ id: "live-t-1", role: "tool_result", tool_call_id: "c1" });
    const msgs = [settled0, tool];
    const prev = { key: "live-a-s1", ord: 0 };

    expect(tailOf(msgs)).toBeNull();
    expect(tailCarryTarget(msgs, prev, tailOf(msgs))).toBe(0);
  });

  it("carries on the next turn too, when the row is still there", () => {
    const settled0 = settling(1);
    const next = row({ id: "live-a-s2" });
    const msgs = [settled0, next];
    expect(tailCarryTarget(msgs, { key: "live-a-s1", ord: 0 }, rowKey(next))).toBe(
      0,
    );
  });

  it("is a no-op while the row is still the tail", () => {
    // the tail has not changed: the caller does not even ask
    const inFlight = row({ id: "live-a-s1", uid: "live-a-s1" });
    expect(tailCarryTarget([inFlight], { key: "live-a-s1", ord: 0 }, "live-a-s1")).toBe(
      0,
    );
  });

  it("says so when a re-attach re-identified the tail", () => {
    // a row keyed by its id can be handed a new one (a re-attach's snapshot
    // carries the transcript's own) — but this IS the tail and renders under
    // "__tail__", where its state already is
    const snap = row({ id: "e12" });
    expect(tailCarryTarget([snap], { key: "live-a-s1", ord: 0 }, "e12")).toBe(-2);
  });

  it("finds a re-identified row that is no longer the tail", () => {
    const snap = row({ id: "e12" });
    const tool = row({ id: "e13", role: "tool_result", tool_call_id: "c1" });
    expect(tailCarryTarget([snap, tool], { key: "live-a-s1", ord: 0 }, null)).toBe(0);
  });

  it("reports -1 when a compaction took the row away", () => {
    // nothing to carry to: the state must go, or it holds a category on the
    // wire for a panel that no longer exists
    const other = row({ id: "e20", text: "a different message" });
    expect(tailCarryTarget([other], { key: "live-a-s1", ord: 4 }, null)).toBe(-1);
  });

  it("counts ordinals per role, so a tool result does not renumber", () => {
    const a = row({ id: "e1" });
    const tool = row({ id: "e2", role: "tool_result", tool_call_id: "c1" });
    const b = row({ id: "e3" });
    expect(roleOrdinals([a, tool, b])).toEqual([0, 0, 1]);
  });
});
