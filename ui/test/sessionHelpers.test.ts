import { describe, expect, it } from "vitest";
import {
  fmtAgo,
  bytesLine,
  confirmDetail,
  stateChip,
  totalHeld,
} from "../src/sessionHelpers";
import { groupHosts } from "../src/learningsCore";
import type { LearningRow, SessionRow, UsageResp } from "../src/types";

const row = (over: Partial<SessionRow> = {}): SessionRow => ({
  id: "abcdef0123456789",
  display_name: null,
  named: false,
  slot: "slot-01",
  state: "live",
  busy: false,
  stable: false,
  capabilities: {
    capabilities: [],
    tools: null,
    prompt: null,
    browser: false,
    lib: false,
    preset: null,
    catalogue_sha: "",
  },
  read_only: false,
  browser: false,
  browser_handoff: null,
  interrupted: false,
  session_file: null,
  config_version: null,
  model: null,
  update_waiting: false,
  new_extensions: [],
  learnings_pending: 0,
  last_activity: null,
  live_process: false,
  dialogs_pending: 0,
  ...over,
});

const usage = (over: Partial<UsageResp> = {}): UsageResp => ({
  areas: {},
  by_session: {},
  shared_bytes: 0,
  loose_bytes: 0,
  fs: {},
  at: 0,
  gc_idle_days: null,
  ...over,
});

describe("fmtAgo", () => {
  it("shows a dash for a session with no activity timestamp", () => {
    expect(fmtAgo(null)).toBe("—");
    expect(fmtAgo(undefined)).toBe("—");
  });

  it("rounds the age into seconds, minutes, hours and days", () => {
    const now = Date.now() / 1000;
    expect(fmtAgo(now - 30)).toMatch(/^\d+s ago$/);
    expect(fmtAgo(now - 90)).toBe("1m ago");
    expect(fmtAgo(now - 3700)).toBe("1h ago");
    expect(fmtAgo(now - 90000)).toBe("1d ago");
  });
});

describe("bytesLine", () => {
  it("sums every billed area except the file count", () => {
    const u = usage({
      by_session: { abcdef0123456789: { files: 3, sessions: 100, outbox: 24 } },
    });
    expect(bytesLine(row(), u)).toBe("124 B held");
  });

  it("appends the GC countdown only while an unpinned session is close to expiry", () => {
    const now = Date.now() / 1000;
    const u = usage({
      gc_idle_days: 14,
      by_session: { abcdef0123456789: { files: 1, sessions: 100 } },
    });
    const s = row({ last_activity: now - 11 * 86400 });
    expect(bytesLine(s, u)).toBe("100 B held · GC in 3d");
    expect(bytesLine(row({ stable: true, last_activity: now - 11 * 86400 }), u)).toBe("100 B held");
    expect(bytesLine(row({ last_activity: null }), u)).toBe("100 B held");
  });

  it("returns null when the session has no usage row", () => {
    expect(bytesLine(row(), usage())).toBeNull();
    expect(bytesLine(row(), null)).toBeNull();
  });
});

describe("totalHeld", () => {
  it("sums all non-file areas across sessions", () => {
    const u = usage({
      by_session: {
        a: { files: 2, sessions: 100 },
        b: { files: 1, outbox: 50 },
      },
    });
    expect(totalHeld(u)).toBe(150);
    expect(totalHeld(null)).toBe(0);
  });
});

describe("confirmDetail", () => {
  it("names the exact consequence and the held bytes", () => {
    const u = usage({
      gc_idle_days: 14,
      by_session: { abcdef0123456789: { files: 1, sessions: 100 } },
    });
    const detail = confirmDetail(row({ learnings_pending: 2 }), u);
    expect(detail).toContain("abcdef01");
    expect(detail).toContain("(100 B held)");
    expect(detail).toContain("2 field note(s) stay in the findings queue");
  });

  it("keeps a bare GC countdown out of the swept-bytes parenthesis", () => {
    const now = Date.now() / 1000;
    const u = usage({
      gc_idle_days: 14,
      by_session: { abcdef0123456789: { files: 1 } },
    });
    const detail = confirmDetail(row({ last_activity: now - 11 * 86400 }), u);
    expect(detail).not.toContain("(GC in");
    expect(bytesLine(row({ last_activity: now - 11 * 86400 }), u)).toBe("GC in 3d");
  });

  it("keeps the GC countdown out of swept bytes when bytes are also held", () => {
    const now = Date.now() / 1000;
    const u = usage({
      gc_idle_days: 14,
      by_session: { abcdef0123456789: { files: 1, sessions: 100 } },
    });
    const s = row({ last_activity: now - 11 * 86400 });
    const detail = confirmDetail(s, u);
    expect(bytesLine(s, u)).toBe("100 B held · GC in 3d");
    expect(detail).toContain("(100 B held)");
    expect(detail).not.toContain("GC in");
  });
});

describe("stateChip", () => {
  it("refines running over live, and puts waiting dialogs first", () => {
    expect(stateChip(row({ dialogs_pending: 1, busy: true }))).toEqual({
      label: "awaiting reply (1)",
      cls: "chip warn",
    });
    expect(stateChip(row({ busy: true, live_process: true }))).toEqual({
      label: "running",
      cls: "chip live",
    });
    expect(stateChip(row({ live_process: true }))).toEqual({
      label: "live",
      cls: "chip live",
    });
    expect(stateChip(row({ interrupted: true }))).toEqual({
      label: "interrupted",
      cls: "chip warn",
    });
    expect(stateChip(row({ state: "draining" }))).toEqual({
      label: "draining",
      cls: "chip warn",
    });
    expect(stateChip(row({ state: "cleaning" }))).toEqual({
      label: "cleaning",
      cls: "chip warn",
    });
    expect(stateChip(row())).toEqual({ label: "idle", cls: "chip idle" });
  });
});

describe("groupHosts", () => {
  const lrow = (host: string, id: string): LearningRow => ({
    id,
    host,
    title: id,
    verified: "check",
    because: "reason",
    board: "",
    job: "",
    url: "",
    seen: "",
    sid: "s",
    ts: 0,
    last_seen: 0,
    hits: 1,
    status: "pending",
    decided_at: null,
    session_live: true,
  });

  it("groups by host in sorted host order and keeps the input order inside a host", () => {
    const grouped = groupHosts([
      lrow("b.example", "b1"),
      lrow("a.example", "a1"),
      lrow("b.example", "b2"),
      lrow("a.example", "a2"),
    ]);
    expect(grouped.map(([h]) => h)).toEqual(["a.example", "b.example"]);
    expect(grouped.map(([, list]) => list.map((r) => r.id))).toEqual([
      ["a1", "a2"],
      ["b1", "b2"],
    ]);
  });
});
