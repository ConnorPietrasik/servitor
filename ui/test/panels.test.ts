import { describe, expect, it } from "vitest";
import {
  argsKey,
  callOfPanelKey,
  panelRows,
  resultKey,
  TAIL_PANEL,
  thinkIds,
  thinkKey,
  thinkWants,
  toolWants,
  unnamedReasoning,
} from "../src/panels";
import { liveSlot, LIVE_END, LIVE_SLOT } from "../src/rows";
import type { Row } from "../src/types";

// An open panel is the ONLY thing that puts a body on the wire, so what a
// panel's key means is a bandwidth contract: the call behind a tool key, the
// message behind a thinking one, and a category must not come back just
// because one panel is open.

// An open panel's state, and a row with TWO thinking parts on its manifest:
// two panels, one body.
const open = (...keys: [string, boolean][]) => new Map(keys);
const row = (id: string, over: Partial<Row> = {}): Row => ({
  id,
  parent_id: null,
  timestamp: null,
  role: "assistant",
  text: "the answer",
  thinking: "ponder",
  thinking_signature: "SIG",
  tool_calls: [],
  blocks: [
    { kind: "thinking", chars: 6, index: 0 },
    { kind: "text", chars: 10, index: 1 },
    { kind: "thinking", chars: 6, index: 2 },
  ],
  ...over,
});

describe("panel keys", () => {
  it("namespaces the two panels of one call", () => {
    // the call's args line and its result row are different rows: sharing
    // a bare id would open both at once
    expect(argsKey("c1", "bash")).toBe("t:c1");
    expect(resultKey("c1", "e9")).toBe("r:c1");
    expect(callOfPanelKey("t:c1")).toBe("c1");
    expect(callOfPanelKey("r:c1")).toBe("c1");
  });

  it("falls back to a key that names no call", () => {
    // an id-less call and a result row keyed by its entry id: the state
    // still stays apart, but the wire must never be asked for a name or an
    // entry id as if it were a call
    expect(argsKey("", "bash")).toBe("t?bash");
    expect(resultKey("", "e9")).toBe("r?e9");
    expect(callOfPanelKey("t?bash")).toBeNull();
    expect(callOfPanelKey("r?e9")).toBeNull();
  });

  it("reads no CALL out of a thinking panel's key", () => {
    // a thinking panel asks by its MESSAGE, not by a call (thinkWants)
    expect(callOfPanelKey("__tail__:th0")).toBeNull();
    expect(callOfPanelKey("3.assistant.12.9")).toBeNull();
  });
});

describe("toolWants", () => {
  const open = (...keys: [string, boolean][]) => new Map(keys);

  it("names one call per open panel, settled or not", () => {
    // a running call is named too: its args are final at `toolcall_end`,
    // before it runs, and naming it also puts the stream's later frames for
    // it on the wire — so nothing is ever held out of the ask
    expect(toolWants(open(["t:c1", true], ["r:c2", true]), false)).toEqual([
      "tool:c1",
      "tool:c2",
    ]);
  });

  it("names a call once whether its args or its result is open", () => {
    expect(toolWants(open(["t:c1", true], ["r:c1", true]), false)).toEqual([
      "tool:c1",
    ]);
  });

  it("asks for nothing when nothing is open", () => {
    expect(toolWants(open(["t:c1", false]), false)).toEqual([]);
    expect(toolWants(new Map(), false)).toEqual([]);
  });

  it("lets the checkbox buy the category instead", () => {
    // "expanded by default" means every call, and naming them one by one
    // would only lengthen the URL
    expect(toolWants(open(["t:c1", true]), true)).toEqual(["tools"]);
    expect(toolWants(new Map(), true)).toEqual(["tools"]);
  });

  it("asks for NOTHING when a panel names no call", () => {
    // no id: nothing to name, and the row it belongs to already carries that
    // body's size — buying it would mean the whole category
    expect(toolWants(open(["t?bash", true]), false)).toEqual([]);
    expect(toolWants(open(["r?e9", true]), false)).toEqual([]);
    // beside a call that does have one, which is still named
    expect(toolWants(open(["t?bash", true], ["t:c1", true]), false)).toEqual([
      "tool:c1",
    ]);
  });
});

describe("thinkWants", () => {
  // The ask, built the way Chat.tsx builds it: the render's rows through
  // thinkIds. A hand-built id map here is what let the lookup's key shape
  // drift from the render's — this way it cannot.
  const asksFor = (msgs: Row[], on: [string, boolean][]) =>
    thinkWants(open(...on), thinkIds(panelRows(msgs)), false);

  it("names one message per open panel, not the category", () => {
    const [r0] = panelRows([row("e42")]);
    expect(asksFor([row("e42")], [[thinkKey(r0.key, 0), true]])).toEqual([
      "think:e42",
    ]);
  });

  it("keys every panel of a row, not only the first", () => {
    // the render offers a key per thinking block; a lookup that knew only
    // `:th0` would leave the second panel unfetchable
    const [r0] = panelRows([row("e42")]);
    expect(asksFor([row("e42")], [[thinkKey(r0.key, 1), true]])).toEqual([
      "think:e42",
    ]);
  });

  it("names each open panel's own message once", () => {
    // two panels of one message: one ask, because the body is the
    // message's accumulator
    const msgs = [row("e42"), row("e43", { text: "other" })];
    const [a, b] = panelRows(msgs);
    expect(
      asksFor(msgs, [
        [thinkKey(a.key, 0), true],
        [thinkKey(b.key, 0), true],
        [thinkKey(b.key, 1), true],
      ]).sort(),
    ).toEqual(["think:e42", "think:e43"]);
  });

  it("asks for NOTHING when the panel's row is gone", () => {
    // a compaction renumbered it: no panel is rendered, so there is no body
    // to buy — the category would ride for a panel nobody sees. The tool
    // axis has the same rule: an unnameable call names no call.
    expect(asksFor([row("e42")], [["9.assistant.1.2:th0", true]])).toEqual([]);
  });

  it("never buys the category for a row the transcript has not named", () => {
    // a live slot has no entry id yet — pi mints it when it persists the
    // message — so there is no message to name, and only the checkbox puts
    // a body still being written on the wire
    const slot = liveSlot(() => "3");
    const live = { ...row(slot.id, { uid: slot.uid }) };
    expect(asksFor([live], [[thinkKey(TAIL_PANEL, 0), true]])).toEqual([]);
  });

  it("never asks with an id it cannot name", () => {
    // an empty id is a bare `think:` on the wire, which the app reads as a
    // malformed entry and 400s the WHOLE snapshot over
    const msgs = [row("")];
    const [r0] = panelRows(msgs);
    expect(thinkIds(panelRows(msgs)).get(thinkKey(r0.key, 0))).toBe("");
    expect(asksFor(msgs, [[thinkKey(r0.key, 0), true]])).toEqual([]);
  });

  it("asks for nothing when nothing is open, and the category on the box", () => {
    const msgs = [row("e42")];
    const rows = panelRows(msgs);
    const ids = thinkIds(rows);
    expect(asksFor(msgs, [[thinkKey(rows[0].key, 0), false]])).toEqual([]);
    expect(thinkWants(new Map(), ids, false)).toEqual([]);
    expect(thinkWants(new Map(), ids, true)).toEqual(["thinking"]);
    expect(
      thinkWants(open([thinkKey(rows[0].key, 0), true]), ids, true),
    ).toEqual(["thinking"]);
  });
});

describe("unnamedReasoning", () => {
  // The wait: a row this tab settled whose entry id no snapshot has handed
  // over yet, with a panel open on it. The id is what the branch re-read is
  // for, and it is what Chat.tsx carries across a read that came back empty.
  const waitsFor = (msgs: Row[], on: [string, boolean][], box = false) =>
    unnamedReasoning(thinkIds(panelRows(msgs)), open(...on), box);

  it("waits on a row the tab settled but the transcript has not named", () => {
    // `message_end` landed, so pi holds the message and appends the entry a
    // moment from now — one read away from the id `think:` asks by
    const msgs = [row(`${LIVE_END}7`, { uid: `${LIVE_SLOT}3` })];
    const [r0] = panelRows(msgs);
    expect(waitsFor(msgs, [[thinkKey(r0.key, 0), true]])).toEqual([
      `${LIVE_END}7`,
    ]);
  });

  it("waits on NOTHING for a row still being written", () => {
    // pi has written no entry at all, so there is nothing to name: the
    // `thinking` category is that body's path, and a read per tick through a
    // long turn would buy nothing (DESIGN.md, "The UI pays for change")
    const slot = liveSlot(() => "3");
    const msgs = [{ ...row(slot.id, { uid: slot.uid }) }];
    expect(waitsFor(msgs, [[thinkKey(TAIL_PANEL, 0), true]])).toEqual([]);
  });

  it("waits on nothing the transcript already named", () => {
    const msgs = [row("e42")];
    const [r0] = panelRows(msgs);
    expect(waitsFor(msgs, [[thinkKey(r0.key, 0), true]])).toEqual([]);
  });

  it("waits once for a row, however many of its panels are open", () => {
    const msgs = [row(`${LIVE_END}7`)];
    const [r0] = panelRows(msgs);
    expect(
      waitsFor(msgs, [
        [thinkKey(r0.key, 0), true],
        [thinkKey(r0.key, 1), true],
      ]),
    ).toEqual([`${LIVE_END}7`]);
  });

  it("waits on nothing closed, and nothing with no row behind it", () => {
    const msgs = [row(`${LIVE_END}7`)];
    const [r0] = panelRows(msgs);
    expect(waitsFor(msgs, [[thinkKey(r0.key, 0), false]])).toEqual([]);
    expect(waitsFor(msgs, [["9.assistant.1.2:th0", true]])).toEqual([]);
  });

  it("waits on nothing while the box is checked", () => {
    // the category already puts every body on the wire, so the row being
    // unnamed costs the panel nothing — and a read would name an id nobody
    // is asking by
    const msgs = [row(`${LIVE_END}7`)];
    const [r0] = panelRows(msgs);
    expect(
      waitsFor(msgs, [[thinkKey(r0.key, 0), true]], true),
    ).toEqual([]);
  });
});
