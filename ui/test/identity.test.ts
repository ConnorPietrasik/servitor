import { describe, expect, it } from "vitest";
import { fp } from "../src/identity";

// a fingerprint stands in for the entry id the live events do not carry, so
// it decides whether a row is appended or deduped away: one that merges two
// DIFFERENT rows loses one.
function m(partial: Partial<{
  role: string;
  text: string;
  thinking: string;
  thinking_chars?: number;
  tool_calls: { id?: string; name?: string }[];
}>) {
  return {
    role: "assistant",
    text: "",
    thinking: "",
    tool_calls: [],
    ...partial,
  };
}

describe("fp", () => {
  it("tells apart two tool turns that carry no text and no thinking", () => {
    // the usual shape of a tool turn: both rows fingerprint as the empty
    // message unless the tool calls say which they are, and the second one
    // is then deduped away at message_end, taking its tool lines with it
    const first = m({ tool_calls: [{ id: "call_a", name: "bash" }] });
    const second = m({ tool_calls: [{ id: "call_b", name: "read" }] });
    expect(fp(first)).not.toBe(fp(second));
  });

  it("tells apart two turns calling the same tool twice", () => {
    const first = m({ tool_calls: [{ id: "call_a", name: "bash" }] });
    const second = m({ tool_calls: [{ id: "call_b", name: "bash" }] });
    expect(fp(first)).not.toBe(fp(second));
  });

  it("counts the calls a row carries", () => {
    const one = m({ tool_calls: [{ id: "a", name: "bash" }] });
    const two = m({
      tool_calls: [
        { id: "a", name: "bash" },
        { id: "b", name: "bash" },
      ],
    });
    expect(fp(one)).not.toBe(fp(two));
  });

  it("lets arguments ride without deciding identity", () => {
    // tool ARGUMENTS are projected — a lean subscriber is given their size
    // instead — so a row's identity cannot read them or the two forms would
    // disagree and the row would be appended twice
    const noArgs = m({ tool_calls: [{ id: "a", name: "bash" }] });
    const withArgs = {
      ...noArgs,
      tool_calls: [
        { id: "a", name: "bash", arguments: { command: "ls" } },
      ],
    };
    expect(fp(noArgs)).toBe(fp(withArgs));
  });

  it("lets a reasoning body ride without deciding identity", () => {
    // the same rule for the reasoning accumulator: a row this tab settled
    // whole and the snapshot's lean copy of it are ONE message, and the
    // fingerprint reading the body instead of its size says otherwise
    const lean = m({ text: "Done.", thinking_chars: 9 });
    const whole = m({ text: "Done.", thinking: "pondering" });
    expect(fp(lean)).toBe(fp(whole));
  });

  it("still tells apart identical answers in a lean view", () => {
    const a = m({ text: "Done.", thinking_chars: 4 });
    const b = m({ text: "Done.", thinking_chars: 4 });
    expect(fp(a)).toBe(fp(b));
    const c = m({ text: "Done.", thinking: "other", thinking_chars: 5 });
    expect(fp(a)).not.toBe(fp(c));
  });

  it("keys on the role", () => {
    expect(fp(m({}))).not.toBe(
      fp({ role: "user", text: "", thinking: "", tool_calls: [] }),
    );
  });

  it("cannot be shifted by a separator inside a field", () => {
    // one JSON array, not a delimited string: under a `|`-joined fingerprint
    // these two rows are the SAME string
    const one = m({ text: "a|b", tool_calls: [] });
    const two = m({ text: "a", thinking: "b", tool_calls: [] });
    expect(fp(one)).not.toBe(fp(two));
  });
});
