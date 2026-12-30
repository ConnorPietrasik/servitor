// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import {
  listFiles, listKept, listLearnings, listLib, listSessions,
} from "../src/api";

describe("listing ETag cache", () => {
  it("refuses an uncached 304 instead of returning an empty listing", async () => {
    const fetchMock = vi.fn(async () => ({
      status: 304,
      ok: false,
      headers: { get: () => "" },
      json: async () => ({}),
    }));
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    try {
      const cases: [string, () => Promise<unknown>][] = [
        ["/sessions", () => listSessions()],
        ["/files", () => listFiles("early")],
        ["/files", () => listKept()],
        ["/files/lib", () => listLib()],
        ["/learnings", () => listLearnings()],
      ];
      for (const [needle, call] of cases) {
        await expect(call()).rejects.toThrow(`${needle} -> 304`);
      }
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("sends If-None-Match and returns the cached rows on 304", async () => {
    const calls: { headers: Record<string, string> }[] = [];
    let mode = "200";
    let etag = '"etag-1"';
    const fetchMock = vi.fn(async (_url: string, opts: RequestInit = {}) => {
      calls.push({ headers: (opts.headers ?? {}) as Record<string, string> });
      if (mode === "304") {
        return { status: 304, ok: false, headers: { get: () => "" } };
      }
      return {
        status: 200,
        ok: true,
        headers: { get: (k: string) => (k.toLowerCase() === "etag" ? etag : null) },
        json: async () => ({
          sessions: [{ id: mode === "200b" ? "s2" : "s1" }],
        }),
      };
    });
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    try {
      const first = await listSessions();
      expect(first.sessions[0].id).toBe("s1");
      expect(calls[0].headers["if-none-match"]).toBeUndefined();

      mode = "304";
      const second = await listSessions();
      expect(second.sessions).toEqual(first.sessions);
      expect(calls[1].headers["if-none-match"]).toBe('"etag-1"');
      expect(fetchMock).toHaveBeenCalledTimes(2);

      mode = "200b";
      etag = '"etag-2"';
      const third = await listSessions();
      expect(third.sessions[0].id).toBe("s2");
      expect(calls[2].headers["if-none-match"]).toBe('"etag-1"');

      mode = "304";
      const fourth = await listSessions();
      expect(fourth.sessions[0].id).toBe("s2");
      expect(calls[3].headers["if-none-match"]).toBe('"etag-2"');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("keeps the server's error detail in listing failures", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const detail = url.includes("/learnings")
        ? "status must be pending|accepted|rejected"
        : url.includes("/files")
          ? url.includes("/lib")
            ? { loc: ["path", "p"] }
            : "the shelf is unavailable"
          : "the session list is unavailable";
      return {
        status: url.includes("/files/lib") ? 500 : 400,
        ok: false,
        headers: { get: () => "" },
        json: async () => ({ detail }),
      };
    });
    vi.stubGlobal("fetch", fetchMock as unknown as typeof fetch);
    try {
      await expect(listSessions()).rejects.toThrow(
        "/sessions -> the session list is unavailable",
      );
      await expect(listFiles("err-session")).rejects.toThrow(
        "/files -> the shelf is unavailable",
      );
      await expect(listKept()).rejects.toThrow(
        "/files -> the shelf is unavailable",
      );
      await expect(listLib()).rejects.toThrow(
        '/files/lib -> {"loc":["path","p"]}',
      );
      await expect(listLearnings()).rejects.toThrow(
        "/learnings -> status must be pending|accepted|rejected",
      );
      const nonJson = vi.fn(async () => ({
        status: 502,
        ok: false,
        headers: { get: () => "" },
        json: async () => { throw new Error("not json"); },
      }));
      vi.stubGlobal("fetch", nonJson as unknown as typeof fetch);
      await expect(listSessions()).rejects.toThrow("/sessions -> 502");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
