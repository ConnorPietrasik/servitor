import { describe, expect, it } from "vitest";
import { streamWants, wantQs, type Want } from "../src/api";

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

  it("carries a message entry whole, like a call entry", () => {
    // a thinking panel asks by the row's entry id: same one-parameter-per-
    // entry rule, so an id is one entry whatever it holds
    expect(wantQs(["think:e42" as Want], true)).toBe("?want=think%3Ae42");
    const qs = new URLSearchParams(
      wantQs(["tool:t1", "think:e42"] as Want[], true).slice(1),
    );
    expect(qs.getAll("want")).toEqual(["tool:t1", "think:e42"]);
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

describe("streamWants", () => {
  // The two routes read one ask differently: a streamed frame names no
  // message, so the app 400s a `think:` entry on /events rather than take an
  // ask it can never honor. The snapshot takes all three kinds.
  it("leaves a message entry out of the stream's ask", () => {
    expect(streamWants(["think:e42", "tool:t1", "thinking"])).toEqual([
      "tool:t1",
      "thinking",
    ]);
  });

  it("sends the stream nothing when a message ask was all there was", () => {
    expect(streamWants(["think:e42"])).toEqual([]);
    expect(wantQs(streamWants(["think:e42"]), false)).toBe("");
  });
});
