import { describe, expect, it } from "vitest";
import { argsKey, callOfPanelKey, resultKey, toolWants } from "../src/panels";

// An open panel is the ONLY thing that puts a call's bodies on the wire, so
// what a panel's key means is a bandwidth contract: the call behind the key
// is what gets asked for, and a category must not come back just because one
// panel is open.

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

  it("reads no call out of a thinking panel's key", () => {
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
