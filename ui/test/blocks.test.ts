import { describe, expect, it } from "vitest";
import {
  feedBlock,
  manifestCovers,
  manifestFor,
  openBlock,
  settleText,
  settleThinking,
  thinkingPanels,
  thinkingTotal,
} from "../src/blocks";
import type { Msg, MsgBlock } from "../src/types";

function msg(partial: Partial<Msg>): Msg {
  return {
    id: "e1",
    parent_id: null,
    timestamp: null,
    role: "assistant",
    text: "",
    thinking: "",
    thinking_signature: "",
    tool_calls: [],
    ...partial,
  };
}

describe("openBlock", () => {
  it("opens one block per contentIndex", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    openBlock(blocks, "tool", 1);
    openBlock(blocks, "text", 2);
    expect(blocks).toEqual([
      { kind: "thinking", chars: 0, index: 0 },
      { kind: "tool", index: 1 },
      { kind: "text", chars: 0, index: 2 },
    ]);
  });

  it("ignores a re-delivered start", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    openBlock(blocks, "text", 0);
    expect(blocks).toHaveLength(1);
  });
});

describe("feedBlock", () => {
  it("attributes a delta to the block with its contentIndex", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 5, 0);
    expect(blocks).toEqual([{ kind: "text", chars: 5, index: 0 }]);
  });

  it("leaves a body unattributed when its start was lost", () => {
    // part 0 settled, part 1's text_start lost to a gap: part 1's
    // deltas must NOT land on part 0 — unattributed, so manifestCovers
    // falls the render back to fixed order instead of misplacing them
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 3, 0);
    feedBlock(blocks, "text", 4, 1);
    expect(blocks).toEqual([{ kind: "text", chars: 3, index: 0 }]);
  });

  it("never feeds across kinds", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "text", 4, 0);
    expect(blocks).toEqual([{ kind: "thinking", chars: 0, index: 0 }]);
  });

  it("ignores a zero-length feed and a missing contentIndex", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "thinking", 0, 0);
    feedBlock(blocks, "thinking", 9, undefined);
    expect(blocks).toEqual([{ kind: "thinking", chars: 0, index: 0 }]);
  });
});

describe("manifestCovers", () => {
  it("covers a manifest whose per-kind chars tile the accumulators", () => {
    const m = msg({ text: "the answer", thinking: "ponder" });
    m.tool_calls = [{ id: "t1", name: "read", arguments: {} }];
    expect(
      manifestCovers(m, [
        { kind: "thinking", chars: 6 },
        { kind: "tool" },
        { kind: "text", chars: 10 },
      ]),
    ).toBe(true);
    // an extra tool block (no tool call left) renders as nothing: still
    // covered — no body is misplaced or dropped
    const m2 = msg({ text: "the answer" });
    expect(
      manifestCovers(m2, [
        { kind: "tool" },
        { kind: "tool" },
        { kind: "text", chars: 10 },
      ]),
    ).toBe(true);
  });

  it("rejects a manifest that under-covers a body", () => {
    const m = msg({ text: "twelve chars" });
    expect(manifestCovers(m, [{ kind: "text", chars: 5 }])).toBe(false);
    const t = msg({ thinking: "ponder more" });
    expect(manifestCovers(t, [{ kind: "thinking", chars: 6 }])).toBe(false);
  });

  it("covers a lean row: an empty accumulator claims no bytes", () => {
    // thinking withheld ("", thinking_chars carries the size): the
    // manifest's thinking chars must not be judged against ""
    const m = msg({
      text: "the answer",
      thinking: "",
      thinking_chars: 17,
      thinking_omitted: true,
    });
    expect(
      manifestCovers(m, [
        { kind: "text", chars: 10 },
        { kind: "thinking", chars: 17 },
      ]),
    ).toBe(true);
  });

  it("rejects fewer tool blocks than tool calls", () => {
    const m = msg({
      tool_calls: [
        { id: "t1", name: "read", arguments: {} },
        { id: "t2", name: "write", arguments: {} },
      ],
    });
    expect(manifestCovers(m, [{ kind: "tool" }])).toBe(false);
  });
});

describe("settleThinking", () => {
  it("replaces the settled block's slice and keeps the earlier blocks", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "thinking", 2, 0); // "ab"
    openBlock(blocks, "text", 1);
    openBlock(blocks, "thinking", 2);
    feedBlock(blocks, "thinking", 3, 2); // "xyz" (the block being settled)
    const acc = settleThinking("abxyz", blocks, 2, "Q");
    expect(acc).toBe("abQ");
    expect(blocks).toEqual([
      { kind: "thinking", chars: 2, index: 0 },
      { kind: "text", chars: 0, index: 1 },
      { kind: "thinking", chars: 1, index: 2 },
    ]);
    expect(thinkingTotal(blocks)).toBe(3);
  });

  it("keeps an earlier settled body when a later start was lost", () => {
    // part 0 settled; part 1's thinking_start lost to a gap: part 1's
    // deltas sit unattributed in the accumulator and its end finds no
    // block — the settle is refused, part 0's body survives, and the
    // manifest under-covers so the render falls back
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "thinking", 3, 0); // "abc"
    let acc = settleThinking("abc", blocks, 0, "abc");
    feedBlock(blocks, "thinking", 5, 1); // part 1's deltas: no block
    acc = settleThinking(acc + "defff", blocks, 1, "defff");
    expect(acc).toBe("abcdefff");
    expect(blocks).toEqual([{ kind: "thinking", chars: 3, index: 0 }]);
    expect(manifestCovers(msg({ thinking: acc }), blocks)).toBe(false);
  });

  it("replaces in place around an earlier unattributed body", () => {
    // part 0's start lost ("ab" unattributed at the accumulator head);
    // part 1's block settles: its slice sits after the unattributed
    // bytes, which survive
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 1);
    feedBlock(blocks, "thinking", 3, 1); // "xyz"
    const acc = settleThinking("abxyz", blocks, 1, "Q");
    expect(acc).toBe("abQ");
    expect(blocks).toEqual([{ kind: "thinking", chars: 1, index: 1 }]);
  });

  it("never wipes earlier bodies when the block over-claims", () => {
    // the settled block's chars exceed the accumulator (deltas partly
    // lost): the earlier block's body must survive the replacement
    const blocks: MsgBlock[] = [
      { kind: "thinking", chars: 5, index: 0 },
      { kind: "thinking", chars: 10, index: 1 },
    ];
    const acc = settleThinking("abcdefg", blocks, 1, "Q");
    expect(acc).toBe("abcdeQ");
  });

  it("takes a withheld size and leaves the accumulator alone", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    const acc = settleThinking("", blocks, 0, "", 42);
    expect(acc).toBe("");
    expect(blocks).toEqual([{ kind: "thinking", chars: 42, index: 0 }]);
  });

  it("lets a present body win the size", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "thinking", 3, 0);
    settleThinking("abc", blocks, 0, "Q", 99);
    expect(blocks).toEqual([{ kind: "thinking", chars: 1, index: 0 }]);
  });

  it("is a no-op when no block claims the contentIndex", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 3, 0);
    expect(settleThinking("xyz", blocks, 1, "Q")).toBe("xyz");
    expect(settleThinking("xyz", blocks, undefined, "Q")).toBe("xyz");
    expect(blocks).toEqual([{ kind: "text", chars: 3, index: 0 }]);
  });
});

describe("settleText", () => {
  it("replaces the settled block's slice in place", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 3, 0); // "abc"
    openBlock(blocks, "text", 1);
    feedBlock(blocks, "text", 3, 1); // "def"
    const acc = settleText("abcdef", blocks, 1, "DEF!");
    expect(acc).toBe("abcDEF!");
    expect(blocks).toEqual([
      { kind: "text", chars: 3, index: 0 },
      { kind: "text", chars: 4, index: 1 },
    ]);
  });

  it("clears the slice for an empty authoritative body", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 3, 0);
    expect(settleText("abc", blocks, 0, "")).toBe("");
    expect(blocks).toEqual([{ kind: "text", chars: 0, index: 0 }]);
  });

  it("leaves the accumulator alone when no block claims the part", () => {
    const blocks: MsgBlock[] = [];
    openBlock(blocks, "text", 0);
    feedBlock(blocks, "text", 3, 0);
    expect(settleText("abcdef", blocks, 1, "DEF")).toBe("abcdef");
    expect(blocks).toEqual([{ kind: "text", chars: 3, index: 0 }]);
  });
});

describe("manifestFor / thinkingPanels", () => {
  it("takes the manifest only for a covering assistant row", () => {
    const a = msg({ text: "hi", blocks: [{ kind: "text", chars: 2 }] });
    expect(manifestFor(a)).toEqual(a.blocks);
    expect(thinkingPanels(a)).toBe(0);
    const uncovered = msg({
      text: "twelve chars",
      blocks: [{ kind: "text", chars: 5 }],
    });
    expect(manifestFor(uncovered)).toBeNull();
    expect(manifestFor({ ...msg({}), role: "user" })).toBeNull();
    expect(manifestFor(msg({ blocks: [] }))).toBeNull();
  });

  it("counts one panel per thinking block, or one total on the fallback", () => {
    const m = msg({
      blocks: [
        { kind: "thinking", chars: 2 },
        { kind: "text", chars: 2 },
        { kind: "thinking", chars: 3 },
      ],
      text: "hi",
      thinking: "abcde",
    });
    expect(thinkingPanels(m)).toBe(2);
    expect(thinkingPanels(msg({ thinking: "x" }))).toBe(1);
    expect(
      thinkingPanels(msg({ thinking: "", thinking_omitted: true })),
    ).toBe(1);
    expect(thinkingPanels(msg({}))).toBe(0);
  });
});

describe("a full manifest walk", () => {
  it("slices every part back out of the accumulators", () => {
    // think, tool, text, think — pi's event arrival order
    const blocks: MsgBlock[] = [];
    let thinking = "";
    let text = "";
    openBlock(blocks, "thinking", 0);
    feedBlock(blocks, "thinking", 6, 0);
    thinking += "ponder";
    thinking = settleThinking(thinking, blocks, 0, "ponder");
    openBlock(blocks, "tool", 1);
    openBlock(blocks, "text", 2);
    feedBlock(blocks, "text", 10, 2);
    text += "the answer";
    text = settleText(text, blocks, 2, "the answer");
    openBlock(blocks, "thinking", 3);
    feedBlock(blocks, "thinking", 11, 3);
    thinking += "ponder more";

    const m = msg({
      text,
      thinking,
      tool_calls: [{ id: "t1", name: "read", arguments: {} }],
    });
    expect(manifestCovers(m, blocks)).toBe(true);

    // the renderer's walk: per-kind cumulative offsets
    let textAt = 0;
    let thinkAt = 0;
    let toolAt = 0;
    const sliced: string[] = [];
    for (const b of blocks) {
      if (b.kind === "text") {
        sliced.push(m.text.slice(textAt, textAt + b.chars));
        textAt += b.chars;
      } else if (b.kind === "thinking") {
        sliced.push(m.thinking.slice(thinkAt, thinkAt + b.chars));
        thinkAt += b.chars;
      } else {
        sliced.push(m.tool_calls[toolAt++].id);
      }
    }
    expect(sliced).toEqual(["ponder", "t1", "the answer", "ponder more"]);
  });
});