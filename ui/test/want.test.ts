import { describe, expect, it } from "vitest";
import { wantQs, type Want } from "../src/api";

// The wire form of the projection ask, against the server that reads it
// (app/api/content.py's parse_want). One `?want=` QUERY PARAMETER per entry
// is the whole contract: a comma-joined list cannot carry a call id, because
// the parameter is URL-decoded before anything looks at it and a comma in an
// id is then indistinguishable from a separator.

describe("wantQs", () => {
  it("sends nothing when nothing is asked", () => {
    expect(wantQs([], true)).toBe("");
    expect(wantQs([], false)).toBe("");
  });

  it("opens the query string on the first entry only", () => {
    expect(wantQs(["tools"], true)).toBe("?want=tools");
    expect(wantQs(["tools"], false)).toBe("&want=tools");
    expect(wantQs(["tools", "compaction"], false)).toBe(
      "&want=tools&want=compaction",
    );
    expect(wantQs(["tools", "compaction"], true)).toBe(
      "?want=tools&want=compaction",
    );
  });

  it("keeps a separator inside a call id out of the list", () => {
    // one parameter per entry, so the id arrives whole: the server splits
    // nothing and a comma is an ordinary character
    expect(wantQs(["tool:a,b" as Want], true)).toBe("?want=tool%3Aa%2Cb");
    // and it round-trips to exactly one entry, not two
    const qs = new URLSearchParams(wantQs(["tool:a,b" as Want], true).slice(1));
    expect(qs.getAll("want")).toEqual(["tool:a,b"]);
  });

  it("percent-encodes the URL's own syntax", () => {
    // a call id is a provider's, not ours: & # = space and anything
    // non-ASCII must not reach the URL's grammar
    const qs = new URLSearchParams(
      wantQs(["tool:a&b=c#d e" as Want], true).slice(1),
    );
    expect(qs.getAll("want")).toEqual(["tool:a&b=c#d e"]);
    const uni = new URLSearchParams(
      wantQs(["tool:café" as Want], true).slice(1),
    );
    expect(uni.getAll("want")).toEqual(["tool:café"]);
  });
});
