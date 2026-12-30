import { createHash } from "node:crypto";
import {
  existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { startDemoServer } from "../demo/mock-server.mjs";
import {
  BOARD_NOTES, BROWSER_CDP_BASE, BROWSER_VNC_BASE,
  CONFIG_BYTES, CONFIG_FILES, GOLDEN_BYTES, GOLDEN_FILES,
  GUEST_NODE_BIN, GUEST_STATE_ROOT,
  buildFixtures, entryId, orderedClosure, renderLedgerBytes,
} from "../demo/fixtures.mjs";

const hasBuiltDist =
  existsSync(fileURLToPath(new URL("../dist/index.html", import.meta.url))) &&
  existsSync(fileURLToPath(new URL("../dist/assets", import.meta.url)));

async function withDemo(fn) {
  const demo = await startDemoServer({ port: 0 });
  try {
    return await fn(demo.url);
  } finally {
    await demo.close();
  }
}

async function request(base, path, opts = {}) {
  const r = await fetch(base + path, opts);
  const text = await r.text();
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    body = text;
  }
  return { status: r.status, headers: r.headers, body, text };
}

function postJson(base, path, body) {
  return request(base, path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function openSse(url, headers = {}) {
  const ctrl = new AbortController();
  const r = await fetch(url, { headers, signal: ctrl.signal });
  return { status: r.status, reader: r.body.getReader(), ctrl };
}

async function collect(sse, ms = 300) {
  const chunks = [];
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    const res = await Promise.race([
      sse.reader.read().catch(() => null),
      sleep(Math.max(1, deadline - Date.now())).then(() => null),
    ]);
    if (!res || res.done) break;
    chunks.push(Buffer.from(res.value));
  }
  sse.reader.cancel().catch(() => {});
  sse.ctrl.abort();
  return Buffer.concat(chunks).toString();
}

let ZIP_CRC = null;
function zipCrc32(buf) {
  if (!ZIP_CRC) {
    ZIP_CRC = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let j = 0; j < 8; j++) c = (c >>> 1) ^ (c & 1 ? 0xedb88320 : 0);
      ZIP_CRC[i] = c >>> 0;
    }
  }
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i++) crc = ZIP_CRC[(crc ^ buf[i]) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

// Checks the archive the way a real unzipper does: central offsets must point
// at matching local headers, and each stored entry's CRC must match its bytes.
function zipCheck(buf) {
  const eocd = buf.lastIndexOf(Buffer.from([0x50, 0x4b, 0x05, 0x06]));
  if (eocd < 0) throw new Error("no ZIP end record");
  const total = buf.readUInt16LE(eocd + 10);
  const centralOffset = buf.readUInt32LE(eocd + 16);
  let pos = centralOffset;
  const names = [];
  for (let i = 0; i < total; i++) {
    if (buf.readUInt32LE(pos) !== 0x02014b50) throw new Error("bad ZIP central header");
    const method = buf.readUInt16LE(pos + 10);
    if (method !== 0) throw new Error("unexpected ZIP compression method");
    const crc = buf.readUInt32LE(pos + 16);
    const csize = buf.readUInt32LE(pos + 20);
    const usize = buf.readUInt32LE(pos + 24);
    const nameLen = buf.readUInt16LE(pos + 28);
    const extraLen = buf.readUInt16LE(pos + 30);
    const commentLen = buf.readUInt16LE(pos + 32);
    const localOff = buf.readUInt32LE(pos + 42);
    const name = buf.subarray(pos + 46, pos + 46 + nameLen).toString("utf8");
    if (buf.readUInt32LE(localOff) !== 0x04034b50) throw new Error("bad ZIP local header");
    const localNameLen = buf.readUInt16LE(localOff + 26);
    const localExtra = buf.readUInt16LE(localOff + 28);
    const localName = buf.subarray(localOff + 30, localOff + 30 + localNameLen).toString("utf8");
    if (localName !== name) throw new Error(`local/central name differ: ${localName} vs ${name}`);
    if (buf.readUInt32LE(localOff + 14) !== crc) throw new Error("local CRC differs");
    const dataStart = localOff + 30 + localNameLen + localExtra;
    const data = buf.subarray(dataStart, dataStart + csize);
    if (data.length !== usize || zipCrc32(data) !== crc) throw new Error("entry CRC mismatch");
    names.push(name);
    pos += 46 + nameLen + extraLen + commentLen;
  }
  if (pos !== eocd) throw new Error("central directory does not end at EOCD");
  return names;
}

function parseEvents(text) {
  const out = [];
  for (const frame of text.split("\n\n")) {
    let id = null;
    let name = null;
    let data = null;
    for (const line of frame.split("\n")) {
      if (line.startsWith("id: ")) id = line.slice(4);
      else if (line.startsWith("event: ")) name = line.slice(7);
      else if (line.startsWith("data: ")) data = line.slice(6);
    }
    if (name) out.push({ id, name, data });
  }
  return out;
}

describe("demo fixtures", () => {
  it("uses valid slot names and browser ports derived from the slot", () => {
    const f = buildFixtures();
    const slots = f.sessions.map((s) => s.slot);
    expect(slots.every((slot) => /^slot\d+$/.test(slot))).toBe(true);
    expect(new Set(slots).size).toBe(slots.length);
    for (const b of f.browser.values()) {
      const m = /^slot(\d+)$/.exec(b.slot);
      expect(m).not.toBeNull();
      const idx = Number(m[1]);
      expect(b.display).toBe(idx);
      expect(b.cdp_port).toBe(BROWSER_CDP_BASE + idx);
      expect(b.vnc_port).toBe(BROWSER_VNC_BASE + idx);
      expect(b.profile.path).toBe(`${GUEST_STATE_ROOT}/browser/${b.slot}/profile`);
      expect(b.log).toBe(`${GUEST_STATE_ROOT}/browser/${b.slot}/browser.log`);
      expect(b.golden).toEqual({
        path: `${GUEST_STATE_ROOT}/browser/golden`,
        exists: true, entries: 6, mode: 448, owner: "browser",
      });
      expect(b.problems).toEqual([]);
    }
  });

  it("derives usage from the same rows the screens list", () => {
    const f = buildFixtures();
    const outbox = f.sessions.reduce(
      (n, s) => n + (f.files.get(s.id)?.outbox ?? []).reduce((m, x) => m + x.size, 0),
      0,
    );
    const uploads = f.sessions.reduce(
      (n, s) => n + (f.files.get(s.id)?.uploads ?? []).reduce((m, x) => m + x.size, 0),
      0,
    );
    const uploadFiles = f.sessions.reduce(
      (n, s) => n + (f.files.get(s.id)?.uploads ?? []).length,
      0,
    );
    const keptBytes = f.kept.reduce((n, r) => n + r.size, 0);
    const blobs = new Map();
    for (const s of f.sessions) {
      for (const u of f.files.get(s.id)?.uploads ?? []) {
        if (!blobs.has(`${u.sha256}|${u.size}`)) blobs.set(`${u.sha256}|${u.size}`, u.size);
      }
    }
    for (const r of [...f.kept, ...f.lib]) {
      if (r.sha256 && !blobs.has(`${r.sha256}|${r.size}`))
        blobs.set(`${r.sha256}|${r.size}`, r.size);
    }
    const blobBytes = [...blobs.values()].reduce((n, v) => n + v, 0);
    const repoLibBytes = f.lib.filter((r) => !r.sha256).reduce((n, r) => n + r.size, 0);
    const linkedLibBytes = f.lib.filter((r) => r.sha256).reduce((n, r) => n + r.size, 0);
    expect(Object.keys(f.usage.areas)).toEqual([
      "blobs", "browser", "config", "inbox", "keep",
      "lib", "outbox", "scratch", "sessions", "staging",
    ]);
    expect(f.usage.areas.outbox.bytes).toBe(outbox);
    // blobs bill first: uploads, kept links and saved ledger links are all
    // references to stored blobs, deduped by sha+size
    expect(f.usage.areas.blobs.bytes).toBe(blobBytes);
    expect(f.usage.areas.blobs.files).toBe(blobs.size);
    expect(f.usage.areas.inbox.bytes).toBe(0);
    expect(f.usage.areas.inbox.files).toBe(uploadFiles);
    expect(f.usage.areas.config).toEqual({
      bytes: CONFIG_BYTES * 2, files: CONFIG_FILES * 2,
    });
    for (const entry of Object.values(f.usage.by_session)) {
      expect(entry.uploads).toBeUndefined();
    }
    expect(f.usage.areas.keep.bytes).toBe(0);
    expect(f.usage.areas.keep.files).toBe(f.kept.length);
    expect(f.usage.areas.lib.bytes).toBe(repoLibBytes);
    expect(f.usage.areas.lib.files).toBe(f.lib.length);
    for (const entry of Object.values(f.usage.by_session)) {
      expect(entry.browser).toBeUndefined();
    }
    const profiles = [...f.browser.values()].filter((b) => b.profile.exists);
    expect(f.usage.areas.browser.bytes).toBe(
      profiles.reduce((n, b) => n + b.profile.bytes, 0) + GOLDEN_BYTES,
    );
    expect(f.usage.areas.browser.files).toBe(
      profiles.reduce((n, b) => n + b.profile.files, 0) + GOLDEN_FILES,
    );
    // shared_bytes is what dedup saved: the bytes every non-blob reference
    // adds beyond the blob's own copy
    expect(f.usage.shared_bytes).toBe(uploads + keptBytes + linkedLibBytes);
    expect(f.usage.loose_bytes).toBe(0);
  });

  it("keeps pending learning counts equal to the pending rows", () => {
    const f = buildFixtures();
    const pendingBySid = {};
    for (const row of f.learnings.learnings.filter((r) => r.status === "pending")) {
      pendingBySid[row.sid] = (pendingBySid[row.sid] ?? 0) + 1;
    }
    for (const s of f.sessions) {
      expect(s.learnings_pending).toBe(pendingBySid[s.id] ?? 0);
    }
    expect(f.learnings.counts.pending).toBe(
      Object.values(pendingBySid).reduce((n, v) => n + v, 0),
    );
  });

  it("carries builtins in the capability picker payload and explain argv", () => {
    const f = buildFixtures();
    expect(f.caps.atoms.get("codemode").extensions).toContain("builtin:codemode");
    expect(f.caps.atoms.get("mcp").extensions).toContain("builtin:mcp");
    const demo = f.sessionCapabilities.get("s-demo");
    expect(demo.tools.mode).toBe("inherit");
    expect(demo.tools.declared).toContain("web_search");
    expect(demo.argv.some((a) => a === "--tools")).toBe(false);
    const write = f.sessionCapabilities.get("s-write");
    expect(write.argv.some((a) => a === "--tools")).toBe(false);
    expect(write.extensions).toContain("pi-web-access");
  });

  it("aligns prompts, default preset, read-only tools and default tools with agent-config", () => {
    const f = buildFixtures();
    expect(f.caps.default_preset).toBe("strict");
    expect(f.caps.prompts).toEqual(["STRICT_SYSTEM.md"]);
    expect(f.caps.read_only_tools).toEqual(["find", "grep", "ls", "read"]);
    expect(f.defaultTools).toEqual(["read", "bash", "edit", "write"]);
    const demo = f.sessionCapabilities.get("s-demo");
    expect(demo.argv[0]).toBe(GUEST_NODE_BIN);
    expect(demo.argv.some((a) => a === "--session-id")).toBe(true);
    expect(demo.argv.some((a) => a === "--session")).toBe(false);
    expect(demo.argv.some((a) => a === "--no-extensions")).toBe(true);
    expect(demo.argv.some((a) => a === "--exclude-tools")).toBe(true);
    expect(demo.argv.some((a) => a.includes("/opt/pi-ext/pi-web-access"))).toBe(true);
    expect(demo.env).toEqual([
      "EXA_API_KEY", "PI_WEB_ACCESS_CACHE_ROOT",
      "SERVITOR_GEN_BASE_URL", "SERVITOR_BROWSER_CDP_URL",
    ]);
    const strict = f.sessionCapabilities.get("s-strict");
    expect(strict.argv).toBeNull();
    expect(strict.tools).toEqual({
      mode: "allowlist",
      declared: ["find", "grep", "ls", "read"],
      granted_but_not_declared: [],
    });
    expect(strict.prompt).toBe("STRICT_SYSTEM.md");
    expect(strict.browser).toBe(false);
    expect(strict.lib).toBe(true);
  });

  it("orders sessions, kept and library newest-first and uses real fact ids", () => {
    const f = buildFixtures();
    expect(f.sessions.map((s) => s.id)).toEqual([
      "s-dialog", "s-demo", "s-write", "s-strict", "s-idle",
    ]);
    expect(f.kept.map((r) => r.path)).toEqual([
      "s-dialog/job-postings.json",
      "s-demo/v2/diagram.png",
      "s-demo/deploy-report.md",
      "s-write/runbook-draft.md",
    ]);
    expect(f.lib.map((r) => r.path)).toEqual([
      "jobs/apply/learnings/boards.example.jsonl",
      "jobs/apply/learnings/jobs.example.jsonl",
      "notes/deploy.md",
      "scripts/check.sh",
    ]);
    const rows = f.learnings.learnings;
    expect(new Set(rows.map((r) => r.id)).size).toBe(rows.length);
    for (const row of rows) {
      expect(row.id).toMatch(/^[0-9a-f]{12}$/);
      expect(row.id).toBe(entryId(row.verified, row.because));
    }
    for (const entries of Object.values(f.learnings.installed)) {
      for (const e of entries) expect(e.id).toBe(entryId(e.verified, e.because));
    }
    const l2 = rows.find((r) => r.title === "Saved state hides behind aria-live");
    expect(l2.known_from).toBeUndefined();
    const l3 = rows.find((r) => r.title === "Login redirect strips query" && r.status === "pending");
    expect(l3.already).toBeUndefined();
    expect(l3.duplicate_of).toBeUndefined();
    const accepted = rows.find((r) => r.status === "accepted" && r.sid === "s-released");
    expect(accepted.session_live).toBe(false);
    for (const [host, entries] of Object.entries(f.learnings.installed)) {
      expect(entries.map((e) => e.id)).toEqual([...entries.map((e) => e.id)].sort());
      const ledger = f.lib.find((r) =>
        r.path === `jobs/apply/learnings/${host}.jsonl`);
      expect(ledger.sha256).not.toBeNull();
      expect(ledger.size).toBe(renderLedgerBytes(entries).length);
    }
  });

  it("uses app config versions, nested session dirs, and app launch-line paths", () => {
    const f = buildFixtures();
    expect(f.catalog.version).toMatch(/^(v\d+|c[0-9a-f]{12})$/);
    expect(f.oldCatalog.version).toMatch(/^(v\d+|c[0-9a-f]{12})$/);
    expect(f.catalog.version).toBe("v2");
    expect(f.oldCatalog.version).toBe("v1");
    expect(f.oldCatalog.models.some((m) => m.id === "Muse-Glimmer-1.5-30B"))
      .toBe(false);
    expect(f.catalog.models.some((m) => m.id === "Muse-Glimmer-1.5-30B"))
      .toBe(true);
    expect(f.oldCatalog.catalogue_sha).toBeUndefined();
    for (const s of f.sessions) {
      expect(s.session_file).toBe(`${GUEST_STATE_ROOT}/sessions/${s.id}/${s.id}.jsonl`);
    }
    const idleRow = f.sessions.find((s) => s.id === "s-idle");
    expect(idleRow.display_name).toBe("");
    expect(idleRow.named).toBe(false);
    const idle = f.sessionCapabilities.get("s-idle");
    expect(idle.argv).toBeNull();
    expect(idle.catalogue_sha).not.toBe(f.sessionCapabilities.get("s-demo").catalogue_sha);
    expect(f.caps.catalogue_sha).toMatch(/^[0-9a-f]{12}$/);
    expect(f.caps.presets.find((p) => p.id === "browser").sha)
      .toMatch(/^[0-9a-f]{12}$/);
  });

  it("does not repeat the browser handoff wording", () => {
    const f = buildFixtures();
    expect(f.browser.get("s-dialog").handoff).toBe("finish the login and submit");
    expect(f.sessions.find((s) => s.id === "s-dialog").browser_handoff)
      .toBe("finish the login and submit");
  });
});

describe("demo mock server", () => {
  it("answers /healthz as JSON outside the API prefix", async () => {
    await withDemo(async (base) => {
      const h = await request(base, "/healthz");
      expect(h.status).toBe(200);
      expect(h.headers.get("content-type")).toContain("application/json");
      expect(h.body).toEqual({
        ok: true, version: "0.1.0", api: "v1", boot_reconciled: [],
      });
    });
  });

  it("attaches from keep or a session with the source's name, size and mime", async () => {
    await withDemo(async (base) => {
      const keep = await postJson(base, "/api/v1/sessions/s-write/files/attach", {
        source: "keep",
        path: "s-demo/v2/diagram.png",
      });
      expect(keep.status).toBe(201);
      expect(keep.body.name).toBe("v2/diagram.png");
      expect(keep.body.size).toBe(42000);
      expect(keep.body.mime).toBe("image/png");

      const named = await postJson(base, "/api/v1/sessions/s-write/files/attach", {
        source: "keep",
        path: "s-demo/v2/diagram.png",
        as_name: "diagram-copy.png",
      });
      expect(named.body.name).toBe("diagram-copy.png");
      expect(named.body.size).toBe(42000);

      const fromSession = await postJson(base, "/api/v1/sessions/s-write/files/attach", {
        source: "s-demo",
        path: "outbox/v2/routes.csv",
      });
      expect(fromSession.body.name).toBe("v2/routes.csv");
      expect(fromSession.body.size).toBe(2048);
      expect(fromSession.body.mime).toBe("text/csv");
    });
  });

  it("runs the resumable staged upload flow and lands a real upload row", async () => {
    await withDemo(async (base) => {
      const created = await postJson(base, "/api/v1/sessions", {});
      expect(created.status).toBe(200);
      const sid = created.body.session_id;

      expect((await request(base, `/api/v1/sessions/${sid}/staged`, {
        method: "POST",
      })).status).toBe(422);
      const unsafe = await request(base,
        `/api/v1/sessions/${sid}/staged?name=${encodeURIComponent("../evil.txt")}`,
        { method: "POST" });
      expect(unsafe.status).toBe(400);
      expect(unsafe.body.detail).toContain("unsafe upload path");
      const start = await request(base, `/api/v1/sessions/${sid}/staged?name=up.txt`, {
        method: "POST",
      });
      expect(start.status).toBe(201);
      expect(start.body.name).toBeUndefined();
      expect(start.body.offset).toBe(0);
      const id = start.body.upload_id;

      const first = await request(
        base,
        `/api/v1/sessions/${sid}/staged/${id}/chunk?offset=0`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" }, body: Buffer.from("hello") },
      );
      expect(first.status).toBe(200);
      expect(first.body.offset).toBe(5);

      expect((await request(base,
        `/api/v1/sessions/${sid}/staged/${id}/chunk`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" }, body: Buffer.from("x") },
      )).status).toBe(422);
      expect((await request(base,
        `/api/v1/sessions/${sid}/staged/${id}/chunk?offset=abc`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" }, body: Buffer.from("x") },
      )).status).toBe(422);
      const wrong = await request(
        base,
        `/api/v1/sessions/${sid}/staged/${id}/chunk?offset=3`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" }, body: Buffer.from("x") },
      );
      expect(wrong.status).toBe(409);
      expect(wrong.body.offset).toBe(5);

      const listed = await request(base, `/api/v1/sessions/${sid}/staged`);
      expect(listed.body.staged).toEqual([
        expect.objectContaining({ upload_id: id, name: "up.txt", size: 5 }),
      ]);

      const done = await request(base, `/api/v1/sessions/${sid}/staged/${id}/complete`, {
        method: "POST",
      });
      expect(done.status).toBe(201);
      expect(done.body.name).toBe("up.txt");
      expect(done.body.size).toBe(5);
      expect(done.body.mime).toBe("text/plain");
      expect(done.body.sha256).toBe(
        createHash("sha256").update("hello").digest("hex"),
      );

      const files = await request(base, `/api/v1/sessions/${sid}/files`);
      expect(files.body.uploads).toEqual([
        expect.objectContaining({ name: "up.txt", size: 5, mime: "text/plain" }),
      ]);

      const dropped = await request(base, `/api/v1/sessions/${sid}/staged/${id}`, {
        method: "DELETE",
      });
      expect(dropped.status).toBe(404);

      // same bytes under a taken name dedup (same name, manifest row replaced);
      // different bytes beside it suffix the last component
      const same = await request(base,
        `/api/v1/sessions/${sid}/staged?name=up.txt`, { method: "POST" });
      expect(same.status).toBe(201);
      const sameChunk = await request(base,
        `/api/v1/sessions/${sid}/staged/${same.body.upload_id}/chunk?offset=0`, {
          method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("hello"),
        });
      expect(sameChunk.status).toBe(200);
      const sameDone = await request(base,
        `/api/v1/sessions/${sid}/staged/${same.body.upload_id}/complete`, {
          method: "POST",
        });
      expect(sameDone.status).toBe(201);
      expect(sameDone.body.name).toBe("up.txt");
      const other = await request(base,
        `/api/v1/sessions/${sid}/staged?name=up.txt`, { method: "POST" });
      const otherChunk = await request(base,
        `/api/v1/sessions/${sid}/staged/${other.body.upload_id}/chunk?offset=0`, {
          method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("world"),
        });
      expect(otherChunk.status).toBe(200);
      const otherDone = await request(base,
        `/api/v1/sessions/${sid}/staged/${other.body.upload_id}/complete`, {
          method: "POST",
        });
      expect(otherDone.status).toBe(201);
      expect(otherDone.body.name).toBe("up.1.txt");
      const filesAfter = await request(base, `/api/v1/sessions/${sid}/files`);
      expect(filesAfter.body.uploads.map((u) => u.name)).toEqual(["up.txt", "up.1.txt"]);

      const cancel = await request(base,
        `/api/v1/sessions/${sid}/staged?name=cancel.txt`, { method: "POST" });
      const cancelled = await request(base,
        `/api/v1/sessions/${sid}/staged/${cancel.body.upload_id}`, { method: "DELETE" });
      expect(cancelled.status).toBe(200);
      expect(cancelled.body.cancelled).toBe(cancel.body.upload_id);
      const empty = await request(base, `/api/v1/sessions/${sid}/staged`);
      expect(empty.body.staged).toEqual([]);
    });
  });

  it("returns a real zip archive named and shaped like the app's", async () => {
    await withDemo(async (base) => {
      for (const [query, filename, entries] of [
        ["path=outbox", "outbox.zip",
          ["deploy-report.md", "v2/routes.csv", "v2/diagram.png", "scratch.log", "summary.json"]],
        ["path=uploads", "uploads.zip",
          ["brief.md", "shots/board.png", "shots/notes.txt"]],
        ["path=outbox/v2/routes.csv", "routes.csv.zip", ["routes.csv"]],
        ["path=uploads/shots", "shots.zip", ["board.png", "notes.txt"]],
        ["path=outbox/v2", "v2.zip", ["routes.csv", "diagram.png"]],
        ["path=outbox/deploy-report.md&path=outbox/v2/routes.csv", "files.zip",
          ["deploy-report.md", "v2/routes.csv"]],
        ["path=outbox/v2/routes.csv&path=outbox/v2/diagram.png", "v2.zip",
          ["routes.csv", "diagram.png"]],
      ]) {
        const r = await fetch(`${base}/api/v1/sessions/s-demo/files/archive?${query}`);
        expect(r.status).toBe(200);
        expect(r.headers.get("content-type")).toBe("application/zip");
        expect(r.headers.get("content-disposition")).toBe(
          `attachment; filename="${filename}"`,
        );
        const buf = Buffer.from(await r.arrayBuffer());
        expect(buf.subarray(0, 4).toString("hex")).toBe("504b0304");
        expect(zipCheck(buf)).toEqual(entries);
      }
      const missing = await request(base, "/api/v1/sessions/s-demo/files/archive?path=outbox/nope.md");
      expect(missing.status).toBe(404);
      expect(missing.body.detail).toContain("nothing to archive");
      const noPath = await request(base,
        "/api/v1/sessions/s-demo/files/archive");
      expect(noPath.status).toBe(422);
      expect(noPath.body.detail[0].loc).toEqual(["query", "path"]);
      expect(noPath.body.detail[0].msg).toBe("Field required");
    });
  });

  it("validates session creation, allocates distinct valid slots and explains grants", async () => {
    await withDemo(async (base) => {
      expect((await postJson(base, "/api/v1/sessions", { preset: "nope" })).status).toBe(400);
      expect((await postJson(base, "/api/v1/sessions", { capabilities: ["nope"] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/sessions", { capabilities: [] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/sessions", { capabilities: ["read"] })).status).toBe(400);

      const ro = await postJson(base, "/api/v1/sessions", {
        capabilities: ["read"],
        prompt: "STRICT_SYSTEM.md",
      });
      expect(ro.status).toBe(200);
      expect(ro.body.slot).toBe("slot1");
      const roCaps = await request(base, `/api/v1/sessions/${ro.body.session_id}/capabilities`);
      expect(roCaps.body.tools.mode).toBe("allowlist");
      expect(roCaps.body.tools.declared).toEqual(["read"]);
      expect(roCaps.body.argv).toContain("--system-prompt");
      expect(roCaps.body.argv.some((a) => a.includes("STRICT_SYSTEM.md"))).toBe(true);
      expect(roCaps.body.argv.some((a) => a === "--tools")).toBe(true);
      expect(roCaps.body.argv.some((a) => a === "--exclude-tools")).toBe(true);

      const strict = await postJson(base, "/api/v1/sessions", {});
      expect(strict.status).toBe(200);
      expect(strict.body.slot).toBe("slot2");
      expect(strict.body.capabilities.preset).toBe("strict");
      const strictCaps = await request(base, `/api/v1/sessions/${strict.body.session_id}/capabilities`);
      expect(strictCaps.body.tools).toEqual({
        mode: "allowlist",
        declared: ["find", "grep", "ls", "read"],
        granted_but_not_declared: [],
      });
      expect(strictCaps.body.prompt).toBe("STRICT_SYSTEM.md");
      expect(strictCaps.body.argv.some((a) => a === "--tools")).toBe(true);
      expect(strictCaps.body.argv.some((a) => a.includes("STRICT_SYSTEM.md"))).toBe(true);

      const normal = await postJson(base, "/api/v1/sessions", { preset: "normal" });
      expect(normal.status).toBe(200);
      expect(normal.body.slot).toBe("slot4");
      expect(normal.body.capabilities.preset).toBe("normal");
      const normalCaps = await request(base, `/api/v1/sessions/${normal.body.session_id}/capabilities`);
      expect(normalCaps.body.tools.mode).toBe("inherit");
      expect(normalCaps.body.tools.declared).toContain("web_search");
      expect(normalCaps.body.tools.granted_but_not_declared).toEqual([]);
      expect(normalCaps.body.argv.some((a) => a === "--tools")).toBe(false);
      expect(normalCaps.body.argv.some((a) => a.includes("/opt/pi-ext/pi-web-access"))).toBe(true);
      expect(normalCaps.body.env).toEqual([
        "EXA_API_KEY", "PI_WEB_ACCESS_CACHE_ROOT", "SERVITOR_GEN_BASE_URL",
      ]);

      const caps = await request(base, "/api/v1/capabilities");
      expect(caps.body.default_preset).toBe("strict");
      expect(caps.body.prompts).toEqual(["STRICT_SYSTEM.md"]);
      expect(caps.body.read_only_tools).toEqual(["find", "grep", "ls", "read"]);
      expect(caps.headers.get("etag")).toBeNull();
      const capsAgain = await request(base, "/api/v1/capabilities", {
        headers: { "if-none-match": '"anything"' },
      });
      expect(capsAgain.status).toBe(200);
    });
  });

  it("verifies capability closure at creation and settles names", async () => {
    await withDemo(async (base) => {
      const browserOnly = await postJson(base,
        "/api/v1/sessions", { capabilities: ["browser"] });
      expect(browserOnly.status).toBe(400);
      expect(browserOnly.body.detail)
        .toBe("capability 'browser' requires 'bash': add it to the set");
      const searchOnly = await postJson(base,
        "/api/v1/sessions", { capabilities: ["search"] });
      expect(searchOnly.status).toBe(400);
      expect(searchOnly.body.detail)
        .toBe("capability 'search' requires 'web': add it to the set");

      for (const badName of ["", "   ", "x".repeat(81)]) {
        const r = await postJson(base,
          "/api/v1/sessions", { display_name: badName });
        expect(r.status).toBe(400);
        expect(r.body.detail).toMatch(/name is (empty|longer than 80)/);
      }

      const f = buildFixtures();
      const expected = orderedClosure(f.caps, ["bash", "browser"]);
      const named = await postJson(base,
        "/api/v1/sessions", { capabilities: ["bash", "browser"],
          display_name: "  spaced   name  " });
      expect(named.status).toBe(200);
      expect(named.body.capabilities.capabilities).toEqual(expected);
      expect(named.body.capabilities.preset).toBeNull();
      expect(named.body.browser).toBe(true);
      const row = await request(base,
        `/api/v1/sessions/${named.body.session_id}`);
      expect(row.body.display_name).toBe("spaced name");
      expect(row.body.named).toBe(true);
      const capsPayload = await request(base,
        `/api/v1/sessions/${named.body.session_id}/capabilities`);
      expect(capsPayload.body.capabilities.map((c) => c.id))
        .toEqual(expected);
      expect(capsPayload.body.preset).toBeNull();
      expect(capsPayload.body.argv.some((a) => a === "--session-id")).toBe(true);
      expect(capsPayload.body.argv.some((a) => a === "--session")).toBe(false);
      expect(capsPayload.body.sha).toMatch(/^[0-9a-f]{12}$/);
    });
  });

  it("validates saved presets and emits no learnings_changed for preset writes", async () => {
    await withDemo(async (base) => {
      expect((await postJson(base, "/api/v1/presets", { id: "bad", title: "Bad", capabilities: ["nope"] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/presets", { id: "bad", title: "Bad", capabilities: ["read"] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/presets", {
        id: "bad", title: "Bad", capabilities: ["read"], prompt: "STRICT_SYSTEM.md", tools: "*",
      })).status).toBe(400);
      expect((await postJson(base, "/api/v1/presets", {
        id: "bad", title: "Bad", capabilities: ["search"],
      })).status).toBe(400);
      const noTitle = await postJson(base, "/api/v1/presets", {
        id: "bad", capabilities: ["read"], prompt: "STRICT_SYSTEM.md",
      });
      expect(noTitle.status).toBe(422);
      expect(noTitle.body.detail[0].loc).toEqual(["body", "title"]);
      expect(noTitle.body.detail[0].msg).toBe("Field required");
      expect((await postJson(base, "/api/v1/presets", {
        id: "normal", title: "Normal", capabilities: ["bash"],
      })).status).toBe(409);
      expect((await request(base, "/api/v1/presets/normal",
        { method: "DELETE" })).status).toBe(409);
      const noPreset = await request(base, "/api/v1/presets/nope",
        { method: "DELETE" });
      expect(noPreset.status).toBe(404);
      expect(noPreset.body.detail).toBe("no preset nope");

      const sse = await openSse(`${base}/api/v1/events?head=1&kinds=learnings_changed`);
      const saved = await postJson(base, "/api/v1/presets", {
        id: "tmp-ro", title: "Tmp read-only", capabilities: ["read"],
        prompt: "STRICT_SYSTEM.md",
      });
      expect(saved.status).toBe(200);
      expect(saved.body.capabilities).toEqual(["read"]);
      expect((await request(base, "/api/v1/presets/tmp-ro", { method: "DELETE" })).status).toBe(200);
      const events = parseEvents(await collect(sse, 300));
      expect(events).toEqual([]);
    });
  });

  it("drops a released session from usage and emits its released event", async () => {
    await withDemo(async (base) => {
      const created = await postJson(base, "/api/v1/sessions", {});
      const sid = created.body.session_id;
      const sessionSse = await openSse(`${base}/api/v1/sessions/${sid}/events?after=0`);
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=release_start,released,file_uploaded`,
      );
      const attached = await postJson(base, `/api/v1/sessions/${sid}/files/attach`, {
        source: "keep",
        path: "s-demo/v2/diagram.png",
      });
      expect(attached.status).toBe(201);

      const before = await request(base, "/api/v1/usage");
      expect(before.body.by_session[sid].uploads).toBeUndefined();
      expect(before.body.by_session[sid].inbox).toBe(42000);
      expect(Object.keys(before.body.areas)).toEqual([
        "blobs", "browser", "config", "inbox", "keep",
        "lib", "outbox", "scratch", "sessions", "staging",
      ]);
      expect(before.body.areas.config).toEqual({
        bytes: CONFIG_BYTES * 2, files: CONFIG_FILES * 2,
      });
      expect(before.body.areas.browser.bytes)
        .toBeGreaterThan(GOLDEN_BYTES);

      const rel = await postJson(base, `/api/v1/sessions/${sid}/release`, {});
      expect(rel.status).toBe(200);
      expect(rel.body.config_pruned).toEqual([]);
      expect(rel.body.errors).toEqual([]);
      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      expect(sessionEvents.map((e) => e.name)).toEqual([
        "started", "file_uploaded", "release_start", "released",
      ]);
      const globalEvents = parseEvents(await collect(globalSse, 300));
      expect(globalEvents.map((e) => e.name)).toEqual([
        "file_uploaded", "release_start", "released",
      ]);
      const uploadEv = JSON.parse(globalEvents[0].data);
      expect(uploadEv.session_id).toBe(sid);
      expect(uploadEv.detail).toBe("v2/diagram.png 42000B (attached)");
      const relStart = JSON.parse(globalEvents[1].data);
      expect(relStart.session_id).toBe(sid);
      expect(relStart.detail).toBe("user close");
      expect(JSON.parse(globalEvents[2].data).detail).toContain("swept");

      const after = await request(base, "/api/v1/usage");
      expect(after.body.by_session[sid]).toBeUndefined();
      expect(after.body.areas.browser.bytes).toBe(before.body.areas.browser.bytes);
      expect(after.body.areas.config).toEqual({
        bytes: CONFIG_BYTES * 2, files: CONFIG_FILES * 2,
      });
      const rows = await request(base, "/api/v1/sessions");
      expect(rows.body.sessions.some((s) => s.id === sid)).toBe(false);
      expect(rows.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      expect(rows.body.sessions.map((s) => s.id)).toEqual([
        "s-dialog", "s-demo", "s-write", "s-strict", "s-idle",
      ]);
    });
  });

  it("emits session and global file mutation events", async () => {
    await withDemo(async (base) => {
      const created = await postJson(base, "/api/v1/sessions", {});
      const sid = created.body.session_id;
      const sessionSse = await openSse(`${base}/api/v1/sessions/${sid}/events?after=0`);
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=file_uploaded,file_deleted,file_renamed,file_kept,lib_saved`,
      );

      await postJson(base, `/api/v1/sessions/${sid}/files/attach`, {
        source: "keep", path: "s-demo/v2/diagram.png",
      });
      const rename = await request(base, `/api/v1/sessions/${sid}/files/uploads/v2/diagram.png`, {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ to: "diagram.png" }),
      });
      expect(rename.status).toBe(200);
      expect(rename.body).toEqual({ from: "v2/diagram.png", to: "diagram.png", size: 42000 });
      const keep = await postJson(base, `/api/v1/sessions/${sid}/files/keep`,
        { path: "uploads/diagram.png" });
      expect(keep.status).toBe(201);
      expect(keep.body.path).toBe(`${sid}/diagram.png`);
      expect(keep.body.ts).toBeGreaterThan(0);
      const save = await postJson(base, `/api/v1/sessions/${sid}/files/lib`,
        { path: "uploads/diagram.png" });
      expect(save.status).toBe(201);
      expect(save.body.path).toBe("diagram.png");
      const del = await request(base,
        `/api/v1/sessions/${sid}/files/uploads/diagram.png`, { method: "DELETE" });
      expect(del.status).toBe(200);
      expect(del.body.deleted).toBe("uploads/diagram.png");
      expect(del.body.size).toBe(42000);

      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      expect(sessionEvents.map((e) => e.name)).toEqual([
        "started", "file_uploaded", "file_renamed", "file_kept",
        "lib_saved", "file_deleted",
      ]);
      const sessionUpload = JSON.parse(sessionEvents[1].data);
      expect(sessionUpload.detail).toBe("v2/diagram.png 42000B (attached)");
      expect(typeof sessionUpload.ts).toBe("number");
      expect(JSON.parse(sessionEvents[2].data).detail)
        .toBe("uploads/v2/diagram.png -> diagram.png");
      const kept = sessionEvents.find((e) => e.name === "file_kept");
      const keptDetail = JSON.parse(JSON.parse(kept.data).detail);
      expect(keptDetail).toEqual({ source: "uploads/diagram.png", path: `${sid}/diagram.png` });
      const savedDetail = JSON.parse(JSON.parse(
        sessionEvents.find((e) => e.name === "lib_saved").data,
      ).detail);
      expect(savedDetail).toEqual({ source: "uploads/diagram.png", path: "diagram.png" });
      expect(JSON.parse(sessionEvents[5].data).detail)
        .toBe("uploads/diagram.png");
      const globalEvents = parseEvents(await collect(globalSse, 300));
      expect(globalEvents.map((e) => e.name)).toEqual([
        "file_uploaded", "file_renamed", "file_kept", "lib_saved", "file_deleted",
      ]);
      for (const ev of globalEvents) {
        const data = JSON.parse(ev.data);
        expect(data.session_id).toBe(sid);
        expect(typeof data.detail).toBe("string");
        expect(typeof data.ts).toBe("number");
      }
      expect(JSON.parse(globalEvents[0].data).detail)
        .toBe("v2/diagram.png 42000B (attached)");
    });
  });

  it("validates file names, dedups bytes and suffixes collisions", async () => {
    await withDemo(async (base) => {
      const created = await postJson(base, "/api/v1/sessions", {});
      expect(created.status).toBe(200);
      const sid = created.body.session_id;
      const sha = (s) => createHash("sha256").update(s).digest("hex");

      expect((await request(base, `/api/v1/sessions/${sid}/files/upload`, {
        method: "POST", headers: { "content-type": "application/octet-stream" },
        body: Buffer.from("A"),
      })).status).toBe(422);
      const unsafeUpload = await request(base,
        `/api/v1/sessions/${sid}/files/upload?name=${encodeURIComponent("../evil.txt")}`,
        { method: "POST", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("x") });
      expect(unsafeUpload.status).toBe(400);
      expect(unsafeUpload.body.detail)
        .toContain("unsafe upload path");

      const upload = async (name, bytes) => request(base,
        `/api/v1/sessions/${sid}/files/upload?name=${encodeURIComponent(name)}`,
        { method: "POST", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from(bytes) });
      const a1 = await upload("report.txt", "A");
      expect(a1.status).toBe(201);
      expect(a1.body).toEqual({ name: "report.txt", sha256: sha("A"), size: 1,
        mime: "text/plain" });
      const b1 = await upload("report.txt", "B");
      expect(b1.body.name).toBe("report.1.txt");
      expect(b1.body.sha256).toBe(sha("B"));
      const aSame = await upload("report.txt", "A");
      expect(aSame.body.name).toBe("report.txt");
      expect(aSame.body.sha256).toBe(sha("A"));
      const c1 = await upload("report.txt", "C");
      expect(c1.body.name).toBe("report.2.txt");
      expect(c1.body.sha256).toBe(sha("C"));
      const boardUpload = await upload("shots/board.png", "x");
      expect(boardUpload.body.name).toBe("shots/board.png");
      expect(boardUpload.body.sha256).toBe(sha("x"));

      const attachKeep = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "keep", path: "s-demo/v2/diagram.png" });
      expect(attachKeep.status).toBe(201);
      expect(attachKeep.body.name).toBe("v2/diagram.png");
      expect(attachKeep.body.size).toBe(42000);
      expect(attachKeep.body.mime).toBe("image/png");
      const attachKeepAgain = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "keep", path: "s-demo/v2/diagram.png" });
      expect(attachKeepAgain.body.name).toBe("v2/diagram.png");
      const attachSession = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "s-demo", path: "uploads/shots/board.png" });
      expect(attachSession.status).toBe(201);
      expect(attachSession.body.name).toBe("shots/board.1.png");
      expect(attachSession.body.size).toBe(86400);
      expect(attachSession.body.mime).toBe("image/png");
      const attachSessionAgain = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "s-demo", path: "uploads/shots/board.png" });
      expect(attachSessionAgain.body.name).toBe("shots/board.2.png");
      const attachRoutes = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "s-demo", path: "outbox/v2/routes.csv" });
      expect(attachRoutes.body.name).toBe("v2/routes.csv");
      expect(attachRoutes.body.size).toBe(2048);
      expect(attachRoutes.body.mime).toBe("text/csv");
      const badAttachName = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "keep", path: "s-demo/v2/diagram.png",
          as_name: "../evil.png" });
      expect(badAttachName.status).toBe(404);
      expect(badAttachName.body.detail)
        .toContain("cannot attach: unsafe upload path");
      const attachLib = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "lib", path: "notes/deploy.md" });
      expect(attachLib.status).toBe(404);
      expect(attachLib.body.detail).toBe("no such session");
      const missingAttach = await postJson(base,
        `/api/v1/sessions/${sid}/files/attach`,
        { source: "s-demo", path: "outbox/nope.md" });
      expect(missingAttach.status).toBe(404);
      expect(missingAttach.body.detail).toBe("cannot attach: nope.md");

      const keep1 = await postJson(base,
        `/api/v1/sessions/${sid}/files/keep`, { path: "uploads/report.txt" });
      expect(keep1.status).toBe(201);
      expect(keep1.body.path).toBe(`${sid}/report.txt`);
      expect(keep1.body.sha256).toBe(sha("A"));
      expect(typeof keep1.body.ts).toBe("number");
      const keep2 = await postJson(base,
        `/api/v1/sessions/${sid}/files/keep`, { path: "uploads/report.txt" });
      expect(keep2.body.path).toBe(`${sid}/report.1.txt`);
      const badKeepName = await postJson(base,
        `/api/v1/sessions/${sid}/files/keep`,
        { path: "uploads/report.txt", as_name: "../evil.md" });
      expect(badKeepName.status).toBe(404);
      expect(badKeepName.body.detail)
        .toContain("no such file: unsafe upload path");

      const lib1 = await postJson(base,
        `/api/v1/sessions/${sid}/files/lib`, { path: "uploads/report.txt" });
      expect(lib1.status).toBe(201);
      expect(lib1.body.path).toBe("report.txt");
      expect(lib1.body.sha256).toBe(sha("A"));
      expect(typeof lib1.body.ts).toBe("number");
      const lib2 = await postJson(base,
        `/api/v1/sessions/${sid}/files/lib`, { path: "uploads/report.txt" });
      expect(lib2.body.path).toBe("report.1.txt");
      const libRepoCollision = await postJson(base,
        "/api/v1/sessions/s-demo/files/lib",
        { path: "outbox/deploy-report.md", as_name: "notes/deploy.md" });
      expect(libRepoCollision.status).toBe(201);
      expect(libRepoCollision.body.path).toBe("notes/deploy.1.md");
      expect(libRepoCollision.body.size).toBe(18432);
      const badLibName = await postJson(base,
        `/api/v1/sessions/${sid}/files/lib`,
        { path: "uploads/report.txt", as_name: "../evil.md" });
      expect(badLibName.status).toBe(404);
      expect(badLibName.body.detail)
        .toContain("no such file: unsafe upload path");

      const keepDl = await request(base,
        `/api/v1/files/keep/${encodeURIComponent(`${sid}/report.txt`)}`);
      expect(keepDl.status).toBe(200);
      expect(keepDl.headers.get("content-type")).toBe("text/plain");
      expect(keepDl.headers.get("content-disposition"))
        .toBe('attachment; filename="report.txt"');
      expect(keepDl.text).toBe(`demo kept file: ${sid}/report.txt\n`);
      const libDl = await request(base,
        "/api/v1/files/lib/report.txt");
      expect(libDl.status).toBe(200);
      expect(libDl.headers.get("content-disposition"))
        .toBe('attachment; filename="report.txt"');
      expect(libDl.text).toBe("demo library file: report.txt\n");
      const uploadDl = await request(base,
        `/api/v1/sessions/${sid}/files/uploads/report.txt`);
      expect(uploadDl.status).toBe(200);
      expect(uploadDl.headers.get("content-disposition"))
        .toBe('attachment; filename="report.txt"');
      expect(uploadDl.text).toBe("demo file: uploads/report.txt\n");
      const imageDl = await fetch(
        `${base}/api/v1/sessions/${sid}/files/uploads/shots/board.png`);
      expect(imageDl.status).toBe(200);
      expect(imageDl.headers.get("content-type")).toBe("image/png");
      expect(imageDl.headers.get("content-disposition"))
        .toBe('attachment; filename="board.png"');
      expect((await imageDl.arrayBuffer()).byteLength).toBeGreaterThan(0);
      const del = await request(base,
        `/api/v1/sessions/${sid}/files/uploads/report.1.txt`,
        { method: "DELETE" });
      expect(del.status).toBe(200);
      expect(del.body).toEqual({ deleted: "uploads/report.1.txt", size: 1 });
      expect((await request(base,
        `/api/v1/sessions/${sid}/files/uploads/report.1.txt`,
        { method: "DELETE" })).status).toBe(404);
    });
  });

  it("refuses traversal and cross-area renames and retires a removed handoff marker", async () => {
    await withDemo(async (base) => {
      await postJson(base, "/api/v1/sessions/s-demo/files/attach",
        { source: "keep", path: "s-demo/v2/diagram.png" });
      const uploadPatch = (to) => request(base,
        "/api/v1/sessions/s-demo/files/uploads/v2/diagram.png",
        { method: "PATCH", headers: { "content-type": "application/json" },
          body: JSON.stringify({ to }) });
      for (const [to, status, needle] of [
        ["../x.png", 404, "unsafe upload path"],
        ["/outbox/x.png", 404, "absolute 'to' must be in the source's own area"],
        ["outbox/x.png", 404, "both sides in the same area"],
        ["uploads/brief.md", 404, "uploads/brief.md already exists"],
        ["", 404, "rename takes"],
      ]) {
        const r = await uploadPatch(to);
        expect(r.status).toBe(status);
        expect(r.body.detail).toContain(needle);
      }
      const missingTo = await request(base,
        "/api/v1/sessions/s-demo/files/uploads/v2/diagram.png",
        { method: "PATCH", headers: { "content-type": "application/json" },
          body: "{}" });
      expect(missingTo.status).toBe(422);
      expect(missingTo.body.detail[0].loc).toEqual(["body", "to"]);
      expect(missingTo.body.detail[0].msg).toBe("Field required");
      expect((await request(base,
        "/api/v1/sessions/s-demo/files/uploads/nope.txt",
        { method: "PATCH", headers: { "content-type": "application/json" },
          body: JSON.stringify({ to: "nope.txt" }) })).status).toBe(404);

      const outboxPatch = (path, to, targetSid = "s-demo") => request(base,
        `/api/v1/sessions/${targetSid}/files/outbox/${encodeURIComponent(path)}`,
        { method: "PATCH", headers: { "content-type": "application/json" },
          body: JSON.stringify({ to }) });
      for (const [to, needle] of [
        ["uploads/x.md", "both sides in the same area"],
        ["outbox/v2/routes.csv", "outbox/v2/routes.csv already exists"],
        ["../x.md", "unsafe destination"],
        ["", "both sides in the same area"],
      ]) {
        const r = await outboxPatch("deploy-report.md", to);
        expect(r.status).toBe(404);
        expect(r.body.detail).toContain(needle);
      }

      // rename away HANDOFF.md: the marker is gone, so the call retires
      const sessionSse = await openSse(
        `${base}/api/v1/sessions/s-dialog/events?after=0`);
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=browser_handoff`);
      const moved = await outboxPatch("HANDOFF.md", "HANDOFF-old.md", "s-dialog");
      expect(moved.status).toBe(200);
      expect(moved.body).toEqual({ from: "HANDOFF.md", to: "HANDOFF-old.md", size: 27 });
      const rowAfter = await request(base, "/api/v1/sessions/s-dialog");
      expect(rowAfter.body.browser_handoff).toBeNull();
      const browserAfter = await request(base,
        "/api/v1/sessions/s-dialog/browser");
      expect(browserAfter.body.handoff).toBeNull();
      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      const names = sessionEvents.map((e) => e.name);
      expect(names).toContain("file_renamed");
      expect(names).toContain("browser_handoff");
      const cleared = sessionEvents.find((e) => e.name === "browser_handoff");
      expect(JSON.parse(cleared.data).detail).toBe("cleared");
      const globalEvents = parseEvents(await collect(globalSse, 300));
      expect(globalEvents.map((e) => e.name)).toEqual(["browser_handoff"]);
      const gEv = JSON.parse(globalEvents[0].data);
      expect(gEv.session_id).toBe("s-dialog");
      expect(gEv.detail).toBe("cleared");
    });
  });

  it("deletes HANDOFF.md with the handoff flag and refuses bad handoff notes", async () => {
    await withDemo(async (base) => {
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=browser_handoff`);
      const sessionSse = await openSse(
        `${base}/api/v1/sessions/s-dialog/events?after=0`);
      const badNote = await postJson(base,
        "/api/v1/sessions/s-dialog/browser/handoff", { note: 42 });
      expect(badNote.status).toBe(422);
      expect(badNote.body.detail[0].type).toBe("string_type");
      expect(badNote.body.detail[0].loc).toEqual(["body", "note"]);
      const del = await request(base,
        "/api/v1/sessions/s-dialog/files/outbox/HANDOFF.md",
        { method: "DELETE" });
      expect(del.status).toBe(200);
      expect(del.body).toEqual({ deleted: "outbox/HANDOFF.md", size: 27 });
      const row = await request(base, "/api/v1/sessions/s-dialog");
      expect(row.body.browser_handoff).toBeNull();
      const browser = await request(base,
        "/api/v1/sessions/s-dialog/browser");
      expect(browser.body.handoff).toBeNull();
      const files = await request(base,
        "/api/v1/sessions/s-dialog/files");
      expect(files.body.outbox.some((f) => f.path === "HANDOFF.md")).toBe(false);
      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      expect(sessionEvents.map((e) => e.name)).toEqual([
        "file_deleted", "browser_handoff",
      ]);
      expect(JSON.parse(sessionEvents[1].data).detail).toBe("cleared");
      const globalEvents = parseEvents(await collect(globalSse, 300));
      expect(globalEvents.map((e) => e.name)).toEqual(["browser_handoff"]);
      expect(JSON.parse(globalEvents[0].data).detail).toBe("cleared");

      // explicit clear on a fresh demo deletes HANDOFF.md and retires too
      await withDemo(async (base2) => {
        const cleared = await postJson(base2,
          "/api/v1/sessions/s-dialog/browser/handoff",
          { note: null });
        expect(cleared.status).toBe(200);
        expect(cleared.body.handoff).toBeNull();
        const row2 = await request(base2, "/api/v1/sessions/s-dialog");
        expect(row2.body.browser_handoff).toBeNull();
        const files2 = await request(base2,
          "/api/v1/sessions/s-dialog/files");
        expect(files2.body.outbox.some((f) => f.path === "HANDOFF.md")).toBe(false);
      });
    });
  });

  it("emits browser watch frames and a global browser handoff", async () => {
    await withDemo(async (base) => {
      const sessionSse = await openSse(`${base}/api/v1/sessions/s-demo/events?after=0`);
      const globalSse = await openSse(`${base}/api/v1/events?head=1&kinds=browser_handoff`);
      await postJson(base, "/api/v1/sessions/s-demo/browser/watch", { on: true });
      await postJson(base, "/api/v1/sessions/s-demo/browser/watch", { on: false });
      await postJson(base, "/api/v1/sessions/s-demo/browser/handoff", { note: "human" });
      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      const names = sessionEvents.map((e) => e.name);
      expect(names).toEqual(["browser_frame", "browser_frame_off", "browser_handoff"]);
      const frame = JSON.parse(sessionEvents[0].data);
      expect(frame.seq).toBe(1);
      expect(frame.w).toBe(320);
      expect(frame.h).toBe(240);
      expect(frame.url).toContain("boards.example");
      expect(frame.bytes).toBeGreaterThan(0);
      const offEv = JSON.parse(sessionEvents[1].data);
      expect(offEv.detail).toBe("a viewer's off");
      const handoffEv = JSON.parse(sessionEvents[2].data);
      expect(handoffEv.detail).toBe("human");
      const globalEvents = parseEvents(await collect(globalSse, 300));
      expect(globalEvents.map((e) => e.name)).toEqual(["browser_handoff"]);
      const gHandoff = JSON.parse(globalEvents[0].data);
      expect(gHandoff.session_id).toBe("s-demo");
      expect(gHandoff.detail).toBe("human");
      // off cleared the cast, so the old frame is gone; watch defaults on
      // when the body omits `on` and serves the fresh frame
      expect((await fetch(`${base}/api/v1/sessions/s-demo/browser/frame/1`)).status)
        .toBe(404);
      const defaultWatch = await postJson(base,
        "/api/v1/sessions/s-demo/browser/watch", {});
      expect(defaultWatch.status).toBe(200);
      expect(defaultWatch.body.watching).toBe(true);
      expect(defaultWatch.body.subject).toBeNull();
      const picture = await fetch(`${base}/api/v1/sessions/s-demo/browser/frame/1`);
      expect(picture.status).toBe(200);
      expect(picture.headers.get("content-type")).toBe("image/jpeg");
      expect(picture.headers.get("cache-control")).toBe("private, no-store");
      expect((await picture.arrayBuffer()).byteLength).toBeGreaterThan(0);
      const off = await postJson(base,
        "/api/v1/sessions/s-demo/browser/watch", { on: false });
      expect(off.body).toEqual({ watching: false });
    });
  });

  it("honours head, kinds, after, Last-Event-ID and gap on SSE streams", async () => {
    await withDemo(async (base) => {
      const msgs = await request(base,
        "/api/v1/sessions/s-demo/messages?want=thinking&want=tools");
      const cursor = msgs.body.cursor;
      const sessionSse = await openSse(`${base}/api/v1/sessions/s-demo/events?after=${cursor}`);
      await postJson(base, "/api/v1/sessions/s-demo/name", { name: "Demo renamed" });
      const live = parseEvents(await collect(sessionSse, 300));
      expect(live.map((e) => e.name)).toEqual(["session_renamed"]);
      const lastId = Number(live[0].id);

      const resumed = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=${cursor}`,
        { "last-event-id": String(lastId) },
      );
      expect(parseEvents(await collect(resumed, 200))).toEqual([]);

      const replay = await openSse(`${base}/api/v1/sessions/s-demo/events?after=${cursor}`);
      expect(parseEvents(await collect(replay, 200)).map((e) => e.name)).toEqual([
        "session_renamed",
      ]);

      const gap = await openSse(`${base}/api/v1/sessions/s-demo/events?after=9999`);
      expect(parseEvents(await collect(gap, 200)).map((e) => e.name)).toEqual(["gap"]);

      const filtered = await openSse(
        `${base}/api/v1/events?head=1&kinds=browser_handoff,file_uploaded`,
      );
      await postJson(base, "/api/v1/sessions/s-demo/browser/handoff", { note: "x" });
      await postJson(base, "/api/v1/sessions/s-demo/files/attach", {
        source: "keep", path: "s-demo/v2/diagram.png",
      });
      await request(base, "/api/v1/sessions/s-demo/files/uploads/brief.md", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ to: "brief3.md" }),
      });
      const filteredEvents = parseEvents(await collect(filtered, 300));
      expect(filteredEvents.map((e) => e.name)).toEqual([
        "browser_handoff", "file_uploaded",
      ]);

      const bad = await request(base, "/api/v1/events?head=1&kinds=not-a-kind");
      expect(bad.status).toBe(400);
      expect(bad.body.detail).toContain("not-a-kind");
      expect((await request(base,
        "/api/v1/sessions/s-demo/events?want=think:e2")).status).toBe(400);
      const badAfter = await request(base,
        "/api/v1/sessions/s-demo/events?after=abc");
      expect(badAfter.status).toBe(422);
      const badLast = await request(base,
        "/api/v1/sessions/s-demo/events",
        { headers: { "last-event-id": "abc" } });
      expect(badLast.status).toBe(400);
      expect(badLast.body.detail).toBe("bad Last-Event-ID");
      const blanks = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=${cursor}&want=&want=thinking`,
      );
      expect(blanks.status).toBe(200);
      await collect(blanks, 120);
    });
  });

  it("projects stream and snapshot bodies leanly, honoring categories and per-call asks", async () => {
    await withDemo(async (base) => {
      const leanSse = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=0`);
      const richSse = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=0&want=thinking&want=tools`);
      const callSse = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=0&want=tool:call_demo`);
      const otherSse = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=0&want=tool:other`);
      const prompt = await postJson(base,
        "/api/v1/sessions/s-demo/prompt", { text: "Projection probe" });
      expect(prompt.status).toBe(200);
      const parse = async (sse) => parseEvents(await collect(sse, 300))
        .map((e) => ({ name: e.name, data: JSON.parse(e.data) }));
      const lean = await parse(leanSse);
      const rich = await parse(richSse);
      const call = await parse(callSse);
      const other = await parse(otherSse);

      const msgUpdates = (evs) => evs.filter((e) => e.name === "message_update")
        .map((e) => e.data.assistantMessageEvent);
      const leanUpdates = msgUpdates(lean);
      expect(leanUpdates.some((u) => u.type === "thinking_delta")).toBe(false);
      const leanThinkEnd = leanUpdates.find((u) => u.type === "thinking_end");
      expect(leanThinkEnd.content).toBe("");
      expect(leanThinkEnd.content_omitted).toBe(true);
      expect(leanThinkEnd.content_chars).toBeGreaterThan(0);
      expect(lean.some((e) => e.name === "tool_execution_update")).toBe(false);
      const leanStart = lean.find((e) => e.name === "tool_execution_start");
      expect(leanStart.data.args).toEqual({});
      expect(leanStart.data.args_omitted).toBe(true);
      expect(leanStart.data.args_chars).toBeGreaterThan(0);
      const leanEnd = lean.find((e) => e.name === "tool_execution_end");
      expect(leanEnd.data.result).toBe("");
      expect(leanEnd.data.result_omitted).toBe(true);
      expect(leanEnd.data.result_chars).toBeGreaterThan(0);

      const richUpdates = msgUpdates(rich);
      expect(richUpdates.find((u) => u.type === "thinking_delta").delta)
        .toContain("Demo reasoning");
      expect(richUpdates.find((u) => u.type === "thinking_end").content)
        .toContain("Demo reasoning");
      expect(rich.find((e) => e.name === "tool_execution_update").data.partialResult)
        .toBe("Demo partial tool output");
      expect(rich.find((e) => e.name === "tool_execution_end").data.result)
        .toBe("Demo tool output");
      expect(rich.find((e) => e.name === "tool_execution_start").data.args)
        .toEqual({ path: "README.md" });

      expect(call.some((e) => e.name === "tool_execution_update")).toBe(true);
      expect(call.find((e) => e.name === "tool_execution_end").data.result)
        .toBe("Demo tool output");
      expect(msgUpdates(call).find((u) => u.type === "thinking_end").content)
        .toBe("");
      expect(msgUpdates(call).some((u) => u.type === "thinking_delta")).toBe(false);

      expect(other.some((e) => e.name === "tool_execution_update")).toBe(false);
      expect(other.find((e) => e.name === "tool_execution_start").data.args)
        .toEqual({});
      expect(other.find((e) => e.name === "tool_execution_end").data.result)
        .toBe("");

      const leanMsgs = await request(base,
        "/api/v1/sessions/s-demo/messages");
      const liveLean = leanMsgs.body.messages[leanMsgs.body.messages.length - 1];
      expect(liveLean.thinking).toBe("");
      expect(liveLean.thinking_omitted).toBe(true);
      expect(liveLean.thinking_chars).toBeGreaterThan(0);
      const richMsgs = await request(base,
        "/api/v1/sessions/s-demo/messages?want=thinking");
      const liveRich = richMsgs.body.messages[richMsgs.body.messages.length - 1];
      expect(liveRich.thinking).toContain("Demo reasoning");
      const emoji = await postJson(base,
        "/api/v1/sessions/s-demo/prompt", { text: "😀 probe" });
      expect(emoji.status).toBe(200);
      const emojiMsgs = await request(base,
        "/api/v1/sessions/s-demo/messages");
      const emojiUser = emojiMsgs.body.messages.find((m) =>
        m.role === "user" && m.text === "😀 probe");
      expect(emojiUser.text).toBe("😀 probe");
    });
  });

  it("recomputes learning flags, counts, session_live and quoted ETags", async () => {
    await withDemo(async (base) => {
      const r = await request(base, "/api/v1/learnings");
      expect(r.status).toBe(200);
      expect(r.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      const l = r.body;
      expect(l.counts).toEqual({ pending: 4, accepted: 3, rejected: 1 });
      const l1 = l.learnings.find((x) => x.status === "pending" &&
        x.title === "Board commits only on Enter");
      expect(l1.id).toBe(entryId(l1.verified, l1.because));
      expect(l1.duplicate_of).toBe("f88cfc745fd6");
      expect(l1.already).toBeUndefined();
      expect(l1.known_from).toBeUndefined();
      expect(l1.session_live).toBe(true);
      const l2 = l.learnings.find((x) =>
        x.title === "Saved state hides behind aria-live");
      expect(l2.duplicate_of).toBeUndefined();
      expect(l2.already).toBeUndefined();
      expect(l2.known_from).toBeUndefined();
      expect(l2.session_live).toBe(true);
      const l3 = l.learnings.find((x) => x.status === "pending" &&
        x.title === "Login redirect strips query");
      expect(l3.id).toBe(entryId(l3.verified, l3.because));
      expect(l3.duplicate_of).toBe("36bd4b3b0e03");
      expect(l3.already).toBeUndefined();
      const l4 = l.learnings.find((x) =>
        x.title === "Apply form re-renders on file attach");
      expect(l4.duplicate_of).toBeUndefined();
      expect(l4.already).toBeUndefined();
      expect(l4.known_from).toBe("ats.md (rcf3211)");
      const a1 = l.learnings.find((x) => x.id === "f88cfc745fd6" &&
        x.status === "accepted");
      expect(a1.session_live).toBe(false);
      expect(a1.duplicate_of).toBeUndefined();
      const d4 = l.learnings.find((x) => x.id === "72a7d8f17d6f" &&
        x.status === "accepted");
      expect(d4.session_live).toBe(true);
      expect((await request(base, "/api/v1/learnings", {
        headers: { "if-none-match": r.headers.get("etag") },
      })).status).toBe(304);

      const sessions = await request(base, "/api/v1/sessions");
      expect(sessions.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      expect(sessions.body.sessions.map((s) => s.id)).toEqual([
        "s-dialog", "s-demo", "s-write", "s-strict", "s-idle",
      ]);
      expect(sessions.body.sessions.find((s) => s.id === "s-dialog")
        .learnings_pending).toBe(3);
      expect(sessions.body.sessions.find((s) => s.id === "s-demo")
        .learnings_pending).toBe(1);
      expect((await request(base, "/api/v1/sessions", {
        headers: { "if-none-match": sessions.headers.get("etag") },
      })).status).toBe(304);

      const kept = await request(base, "/api/v1/files");
      expect(kept.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      expect(kept.body.keep.map((x) => x.path)).toEqual([
        "s-dialog/job-postings.json",
        "s-demo/v2/diagram.png",
        "s-demo/deploy-report.md",
        "s-write/runbook-draft.md",
      ]);
      expect((await request(base, "/api/v1/files", {
        headers: { "if-none-match": kept.headers.get("etag") },
      })).status).toBe(304);

      const lib = await request(base, "/api/v1/files/lib");
      expect(lib.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      expect(lib.body.lib.map((x) => x.path)).toEqual([
        "jobs/apply/learnings/boards.example.jsonl",
        "jobs/apply/learnings/jobs.example.jsonl",
        "notes/deploy.md",
        "scripts/check.sh",
      ]);
      expect((await request(base, "/api/v1/files/lib", {
        headers: { "if-none-match": lib.headers.get("etag") },
      })).status).toBe(304);

      const models = await request(base, "/api/v1/models");
      expect(models.headers.get("etag")).toMatch(/^"[0-9a-f]{32}"$/);
      expect(models.body.version).toBe("v2");
      expect(models.body.models.some((m) => m.id === "Muse-Glimmer-1.5-30B"))
        .toBe(true);
      const oldModels = await request(base, "/api/v1/sessions/s-idle/models");
      expect(oldModels.body.version).toBe("v1");
      expect(oldModels.body.models.some((m) => m.id === "Muse-Glimmer-1.5-30B"))
        .toBe(false);
    });
  });

  it("answers learning decisions with real ledger semantics and app-wide counts", async () => {
    await withDemo(async (base) => {
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=learnings_changed,lib_deleted`,
      );
      const l0 = (await request(base, "/api/v1/learnings")).body;
      const l1 = l0.learnings.find((x) => x.status === "pending" &&
        x.title === "Board commits only on Enter");
      const l2 = l0.learnings.find((x) =>
        x.title === "Saved state hides behind aria-live");
      const lib0 = (await request(base, "/api/v1/files/lib")).body.lib;
      const boards0 = lib0.find((r) =>
        r.path === "jobs/apply/learnings/boards.example.jsonl");
      const jobs0 = lib0.find((r) =>
        r.path === "jobs/apply/learnings/jobs.example.jsonl");

      expect((await postJson(base, "/api/v1/learnings/accept",
        { ids: ["000000000000"] })).status).toBe(404);
      expect((await postJson(base, "/api/v1/learnings/reject",
        { ids: ["000000000000"] })).status).toBe(404);
      expect((await postJson(base, "/api/v1/learnings/restore",
        { ids: ["000000000000"] })).status).toBe(404);
      expect((await postJson(base, "/api/v1/learnings/accept",
        { ids: [] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/learnings/reject",
        { ids: ["nope"] })).status).toBe(400);
      expect((await postJson(base, "/api/v1/learnings/accept",
        { ids: [l1.id], host: ":::" })).status).toBe(400);

      const acceptL1 = await postJson(base, "/api/v1/learnings/accept",
        { ids: [l1.id] });
      expect(acceptL1.status).toBe(200);
      expect(acceptL1.body.accepted).toEqual([l1.id]);
      expect(acceptL1.body.missing).toEqual([]);
      expect(acceptL1.body.files.length).toBe(1);
      const file0 = acceptL1.body.files[0];
      expect(file0.path).toBe("jobs/apply/learnings/boards.example.jsonl");
      expect(file0.entries).toBe(3);
      expect(file0.wrote).toBe(true);
      expect(file0.sha256).toMatch(/^[0-9a-f]{64}$/);
      expect(file0.size).toBeGreaterThan(boards0.size);
      expect(file0.freed).toBe(0);
      expect(acceptL1.body.counts).toEqual({ pending: 3, accepted: 4, rejected: 1 });
      const lib1 = (await request(base, "/api/v1/files/lib")).body.lib;
      expect(lib1.find((r) => r.path === "jobs/apply/learnings/boards.example.jsonl")
        .size).toBe(file0.size);
      expect(lib1.find((r) => r.path === "jobs/apply/learnings/jobs.example.jsonl")
        .size).toBe(jobs0.size);
      const s1 = (await request(base, "/api/v1/sessions")).body.sessions;
      expect(s1.find((s) => s.id === "s-dialog").learnings_pending).toBe(2);
      expect(s1.find((s) => s.id === "s-demo").learnings_pending).toBe(1);

      const prune = await request(base,
        `/api/v1/learnings/installed/boards.example/${l1.id}`,
        { method: "DELETE" });
      expect(prune.status).toBe(200);
      expect(prune.body.path).toBe("jobs/apply/learnings/boards.example.jsonl");
      expect(prune.body.entries).toBe(2);
      expect(prune.body.wrote).toBe(true);
      expect(prune.body.sha256).toMatch(/^[0-9a-f]{64}$/);
      expect(prune.body.size).toBe(boards0.size);
      expect(prune.body.freed).toBe(file0.size - boards0.size);
      expect(prune.body.pruned).toBe(1);
      expect(prune.body.answered).toBe(true);

      const restoreL1 = await postJson(base, "/api/v1/learnings/restore",
        { ids: [l1.id] });
      expect(restoreL1.status).toBe(200);
      expect(restoreL1.body.pending).toEqual([l1.id]);
      expect(restoreL1.body.counts).toEqual({ pending: 4, accepted: 3, rejected: 1 });
      const afterRestore = (await request(base, "/api/v1/learnings")).body;
      const l1Pending = afterRestore.learnings.find((x) => x.id === l1.id);
      expect(l1Pending.status).toBe("pending");
      expect(l1Pending.already).toBeUndefined();
      expect(l1Pending.duplicate_of).toBe("f88cfc745fd6");
      expect(afterRestore.installed["boards.example"].length).toBe(2);
      expect((await request(base, "/api/v1/files/lib")).body.lib
        .find((r) => r.path === "jobs/apply/learnings/boards.example.jsonl")
        .size).toBe(boards0.size);

      const acceptAgain = await postJson(base, "/api/v1/learnings/accept",
        { ids: [l1.id] });
      expect(acceptAgain.status).toBe(200);
      expect(acceptAgain.body.accepted).toEqual([l1.id]);
      expect(acceptAgain.body.files.length).toBe(1);
      expect(acceptAgain.body.files[0].path)
        .toBe("jobs/apply/learnings/boards.example.jsonl");
      expect(acceptAgain.body.files[0].entries).toBe(3);
      expect(acceptAgain.body.files[0].size).toBe(file0.size);
      expect(acceptAgain.body.counts)
        .toEqual({ pending: 3, accepted: 4, rejected: 1 });
      const dupAccept = await postJson(base, "/api/v1/learnings/accept",
        { ids: [l1.id] });
      expect(dupAccept.status).toBe(200);
      expect(dupAccept.body.accepted).toEqual([l1.id]);
      expect(dupAccept.body.files).toEqual([]);
      expect(dupAccept.body.notes).toEqual([
        `${l1.id}: already installed for boards.example`,
      ]);
      expect((await request(base, "/api/v1/files/lib")).body.lib
        .find((r) => r.path === "jobs/apply/learnings/boards.example.jsonl")
        .size).toBe(file0.size);

      const rejectL2 = await postJson(base, "/api/v1/learnings/reject",
        { ids: [l2.id] });
      expect(rejectL2.status).toBe(200);
      expect(rejectL2.body.rejected).toEqual([l2.id]);
      expect(rejectL2.body.counts).toEqual({ pending: 2, accepted: 4, rejected: 2 });
      const sRej = (await request(base, "/api/v1/sessions")).body.sessions;
      expect(sRej.find((s) => s.id === "s-dialog").learnings_pending).toBe(2);
      expect(sRej.find((s) => s.id === "s-demo").learnings_pending).toBe(0);

      const restoreL2 = await postJson(base, "/api/v1/learnings/restore",
        { ids: [l2.id] });
      expect(restoreL2.status).toBe(200);
      expect(restoreL2.body.pending).toEqual([l2.id]);
      expect(restoreL2.body.counts).toEqual({ pending: 3, accepted: 4, rejected: 1 });
      const sRes = (await request(base, "/api/v1/sessions")).body.sessions;
      expect(sRes.find((s) => s.id === "s-dialog").learnings_pending).toBe(2);
      expect(sRes.find((s) => s.id === "s-demo").learnings_pending).toBe(1);

      const events = parseEvents(await collect(globalSse, 300));
      expect(events.map((e) => e.name)).toEqual([
        "learnings_changed", "learnings_changed", "learnings_changed",
        "learnings_changed", "learnings_changed", "learnings_changed",
        "learnings_changed",
      ]);
      const envelopes = events.map((e) => JSON.parse(e.data));
      for (const env of envelopes) {
        expect(env.session_id).toBeNull();
        expect(typeof env.detail).toBe("string");
        expect(typeof env.ts).toBe("number");
      }
      const payloads = envelopes.map((env) => JSON.parse(env.detail));
      expect(payloads.map((p) => p.action)).toEqual([
        "accept", "prune", "restore", "accept", "accept",
        "reject", "restore",
      ]);
      expect(payloads.map((p) => p.total)).toEqual([3, 3, 4, 3, 3, 2, 3]);
      expect(payloads[0].sessions).toEqual({ "s-dialog": 2, "s-demo": 1 });
      expect(payloads[5].sessions).toEqual({ "s-dialog": 2 });
      expect(payloads[6].sessions).toEqual({ "s-dialog": 2, "s-demo": 1 });
    });
  });

  it("moves a retargeted installed fact between host ledgers", async () => {
    await withDemo(async (base) => {
      const globalSse = await openSse(
        `${base}/api/v1/events?head=1&kinds=learnings_changed`,
      );
      const l0 = (await request(base, "/api/v1/learnings")).body;
      const d4 = l0.learnings.find((x) => x.id === "72a7d8f17d6f");
      const lib0 = (await request(base, "/api/v1/files/lib")).body.lib;
      const boards0 = lib0.find((r) =>
        r.path === "jobs/apply/learnings/boards.example.jsonl");
      const jobs0 = lib0.find((r) =>
        r.path === "jobs/apply/learnings/jobs.example.jsonl");

      const restore = await postJson(base, "/api/v1/learnings/restore",
        { ids: [d4.id] });
      expect(restore.status).toBe(200);
      expect(restore.body.pending).toEqual([d4.id]);
      expect(restore.body.counts).toEqual({ pending: 5, accepted: 2, rejected: 1 });
      const libRestored = (await request(base, "/api/v1/files/lib")).body.lib;
      expect(libRestored.find((r) =>
        r.path === "jobs/apply/learnings/boards.example.jsonl").size).toBe(boards0.size);
      const restoredRow = (await request(base, "/api/v1/learnings")).body
        .learnings.find((x) => x.id === d4.id);
      expect(restoredRow.status).toBe("pending");
      expect(restoredRow.already).toBe("boards.example");
      expect((await request(base, "/api/v1/learnings")).body
        .installed["boards.example"].some((e) => e.id === d4.id)).toBe(true);

      const moved = await postJson(base, "/api/v1/learnings/accept",
        { ids: [d4.id], host: "https://jobs.example/jobs/9003" });
      expect(moved.status).toBe(200);
      expect(moved.body.accepted).toEqual([d4.id]);
      expect(moved.body.files.length).toBe(2);
      const movedFile = moved.body.files.find((f) =>
        f.path === "jobs/apply/learnings/boards.example.jsonl");
      const targetFile = moved.body.files.find((f) =>
        f.path === "jobs/apply/learnings/jobs.example.jsonl");
      expect(movedFile.moved_out).toBe(1);
      expect(movedFile.entries).toBe(1);
      expect(movedFile.wrote).toBe(true);
      expect(movedFile.freed).toBe(boards0.size - movedFile.size);
      expect(targetFile.entries).toBe(2);
      expect(targetFile.wrote).toBe(true);
      expect(targetFile.freed).toBe(0);
      expect(moved.body.counts).toEqual({ pending: 4, accepted: 3, rejected: 1 });
      expect(moved.body.notes.some((n) =>
        n.includes("moved out of boards.example"))).toBe(true);
      const got = (await request(base, "/api/v1/learnings")).body;
      expect(got.installed["boards.example"].map((e) => e.id)).toEqual(["f88cfc745fd6"]);
      expect(got.installed["jobs.example"].map((e) => e.id).sort()).toEqual(
        ["36bd4b3b0e03", "72a7d8f17d6f"].sort(),
      );
      const d4Row = got.learnings.find((x) => x.id === d4.id);
      expect(d4Row.status).toBe("accepted");
      expect(d4Row.host).toBe("jobs.example");
      const lib1 = (await request(base, "/api/v1/files/lib")).body.lib;
      expect(lib1.find((r) => r.path === "jobs/apply/learnings/boards.example.jsonl")
        .size).toBe(movedFile.size);
      expect(lib1.find((r) => r.path === "jobs/apply/learnings/jobs.example.jsonl")
        .size).toBe(targetFile.size);
      expect(targetFile.size).toBeGreaterThan(jobs0.size);
      const s1 = (await request(base, "/api/v1/sessions")).body.sessions;
      expect(s1.find((s) => s.id === "s-dialog").learnings_pending).toBe(3);
      expect(s1.find((s) => s.id === "s-demo").learnings_pending).toBe(1);

      const events = parseEvents(await collect(globalSse, 300));
      const payloads = events.map((e) => JSON.parse(JSON.parse(e.data).detail));
      expect(payloads.map((p) => p.action)).toEqual(["restore", "accept"]);
      expect(payloads[0].total).toBe(5);
      expect(payloads[0].sessions).toEqual({ "s-dialog": 4, "s-demo": 1 });
      expect(payloads[1].total).toBe(4);
      expect(payloads[1].sessions).toEqual({ "s-dialog": 3, "s-demo": 1 });
    });
  });

  it("filters learnings by status, rejects extra keys, and writes app-shaped ledgers", async () => {
    await withDemo(async (base) => {
      const invalid = await request(base,
        "/api/v1/learnings?status=bogus");
      expect(invalid.status).toBe(400);
      expect(invalid.body.detail)
        .toBe("status must be pending|accepted|rejected");
      const pending = await request(base,
        "/api/v1/learnings?status=pending");
      expect(pending.status).toBe(200);
      expect(pending.body.learnings.length).toBe(4);
      expect(pending.body.learnings.every((r) => r.status === "pending"))
        .toBe(true);
      expect(pending.body.counts)
        .toEqual({ pending: 4, accepted: 3, rejected: 1 });
      expect((await request(base,
        "/api/v1/learnings?status=pending",
        { headers: { "if-none-match": pending.headers.get("etag") } })).status)
        .toBe(304);
      const acceptedOnly = await request(base,
        "/api/v1/learnings?status=accepted");
      expect(acceptedOnly.body.learnings.length).toBe(3);
      const rejectedOnly = await request(base,
        "/api/v1/learnings?status=rejected");
      expect(rejectedOnly.body.learnings.length).toBe(1);
      for (const entries of Object.values(pending.body.installed)) {
        expect(entries.map((e) => e.id))
          .toEqual([...entries.map((e) => e.id)].sort());
      }

      const acceptExtra = await postJson(base,
        "/api/v1/learnings/accept",
        { ids: ["856c7f0e7e63"], host: "boards.example", extra: "no" });
      expect(acceptExtra.status).toBe(422);
      expect(acceptExtra.body.detail).toEqual([{
        type: "extra_forbidden", loc: ["body", "extra"],
        msg: "Extra inputs are not permitted", input: "no",
      }]);
      for (const path of ["/api/v1/learnings/reject",
        "/api/v1/learnings/restore"]) {
        const r = await postJson(base, path,
          { ids: ["856c7f0e7e63"], host: "boards.example" });
        expect(r.status).toBe(422);
        expect(r.body.detail[0].loc).toEqual(["body", "host"]);
      }
      expect((await postJson(base,
        "/api/v1/learnings/accept", {})).status).toBe(422);
      expect((await postJson(base,
        "/api/v1/learnings/reject", { ids: "856c7f0e7e63" })).status)
        .toBe(422);
      expect((await postJson(base,
        "/api/v1/learnings/restore", { ids: "856c7f0e7e63" })).status)
        .toBe(422);
      const badHost = await postJson(base,
        "/api/v1/learnings/accept",
        { ids: ["856c7f0e7e63"], host: 42 });
      expect(badHost.status).toBe(422);
      expect(badHost.body.detail[0].type).toBe("string_type");
      expect(badHost.body.detail[0].loc).toEqual(["body", "host"]);
      expect((await postJson(base,
        "/api/v1/learnings/accept", { ids: [] })).status).toBe(400);
      const badId = await postJson(base,
        "/api/v1/learnings/reject", { ids: ["nope"] });
      expect(badId.status).toBe(400);
      expect(badId.body.detail).toBe("not a learning id: 'nope'");
      const badPrune = await request(base,
        "/api/v1/learnings/installed/boards.example/nope",
        { method: "DELETE" });
      expect(badPrune.status).toBe(400);
      expect(badPrune.body.detail).toBe("not a learning id");
      expect((await request(base,
        "/api/v1/learnings/installed/boards.example/000000000000",
        { method: "DELETE" })).status).toBe(404);

      const l1 = pending.body.learnings.find((r) =>
        r.title === "Board commits only on Enter");
      const accept = await postJson(base,
        "/api/v1/learnings/accept", { ids: [l1.id] });
      expect(accept.status).toBe(200);
      const file = accept.body.files[0];
      const got = (await request(base, "/api/v1/learnings")).body;
      const boards = got.installed["boards.example"];
      expect(boards.map((e) => e.id))
        .toEqual([...boards.map((e) => e.id)].sort());
      const bytes = renderLedgerBytes(boards);
      expect(file.path).toBe("jobs/apply/learnings/boards.example.jsonl");
      expect(file.size).toBe(bytes.length);
      expect(file.sha256)
        .toBe(createHash("sha256").update(bytes).digest("hex"));
      const libRow = (await request(base, "/api/v1/files/lib")).body.lib
        .find((r) => r.path === file.path);
      expect(libRow.size).toBe(bytes.length);
      expect(libRow.sha256).toBe(file.sha256);
      const dup = await postJson(base,
        "/api/v1/learnings/accept", { ids: [l1.id] });
      expect(dup.body.files).toEqual([]);
      expect(dup.body.notes)
        .toEqual([`${l1.id}: already installed for boards.example`]);
    });
  });

  it("returns 404 for missing sessions/sources, rejects bad dialogs, and handles percent paths", async () => {
    await withDemo(async (base) => {
      const missing = [
        ["GET", "/api/v1/sessions/nope"],
        ["GET", "/api/v1/sessions/nope/files"],
        ["GET", "/api/v1/sessions/nope/dialogs"],
        ["GET", "/api/v1/sessions/nope/events"],
        ["POST", "/api/v1/sessions/nope/prompt", { text: "x" }],
        ["POST", "/api/v1/sessions/nope/abort", {}],
        ["POST", "/api/v1/sessions/nope/fork", { entry_id: "e1" }],
        ["POST", "/api/v1/sessions/nope/browser/handoff", {}],
        ["GET", "/api/v1/sessions/nope/browser"],
        ["GET", "/api/v1/files/keep/nope.md"],
        ["DELETE", "/api/v1/files/keep/nope.md"],
        ["GET", "/api/v1/files/lib/nope"],
        ["DELETE", "/api/v1/files/lib/nope"],
      ];
      for (const [method, path, body] of missing) {
        const opts = { method };
        if (method === "POST") {
          opts.headers = { "content-type": "application/json" };
          opts.body = JSON.stringify(body ?? {});
        }
        expect((await request(base, path, opts)).status).toBe(404);
      }
      expect((await postJson(base,
        "/api/v1/sessions/nope/prompt", {})).status).toBe(422);
      expect((await postJson(base,
        "/api/v1/sessions/nope/fork", {})).status).toBe(422);
      expect((await request(base,
        "/api/v1/sessions/nope/files/upload", { method: "POST" })).status).toBe(422);
      expect((await request(base,
        "/api/v1/sessions/nope/staged", { method: "POST" })).status).toBe(422);
      expect((await request(base,
        "/api/v1/sessions/nope/files/archive")).status).toBe(422);
      const noBrowser = await request(base,
        "/api/v1/sessions/s-write/browser");
      expect(noBrowser.status).toBe(200);
      expect(noBrowser.body.wanted).toBe(false);
      expect(noBrowser.body.up).toBe(false);
      expect(noBrowser.body.problems).toEqual([]);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser", {})).status).toBe(503);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/stop", {})).status).toBe(503);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/handoff", {})).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/watch", {})).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/resize",
        { width: 800, height: 600 })).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/wipe", {})).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-write/browser/handoff", { note: "x" })).status).toBe(409);
      for (const call of [
        () => postJson(base, "/api/v1/sessions/s-demo/files/keep",
          { path: "outbox/nope.md" }),
        () => postJson(base, "/api/v1/sessions/s-demo/files/lib",
          { path: "outbox/nope.md" }),
        () => postJson(base, "/api/v1/sessions/s-demo/files/keep",
          { path: "uploads/nope.md" }),
        () => postJson(base, "/api/v1/sessions/s-write/files/attach",
          { source: "keep", path: "s-demo/nope.md" }),
        () => postJson(base, "/api/v1/sessions/s-write/files/attach",
          { source: "lib", path: "nope/nope.md" }),
        () => postJson(base, "/api/v1/sessions/s-write/files/attach",
          { source: "nope", path: "outbox/deploy-report.md" }),
        () => postJson(base, "/api/v1/sessions/s-write/files/attach",
          { source: "s-demo", path: "outbox/nope.md" }),
      ]) {
        expect((await call()).status).toBe(404);
      }

      const beforeDialogs = await request(base, "/api/v1/sessions/s-dialog/dialogs");
      expect(beforeDialogs.body.dialogs.length).toBe(1);
      expect((await request(base, "/api/v1/sessions/s-dialog"))
        .body.dialogs_pending).toBe(1);
      const badAnswer = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/not-a-dialog/answer",
        { value: "x" });
      expect(badAnswer.status).toBe(404);
      expect((await request(base, "/api/v1/sessions/s-dialog/dialogs"))
        .body.dialogs.length).toBe(1);
      expect((await request(base, "/api/v1/sessions/s-dialog"))
        .body.dialogs_pending).toBe(1);
      const goodAnswer = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer",
        { value: "boards.example/jobs" });
      expect(goodAnswer.status).toBe(200);
      expect((await request(base, "/api/v1/sessions/s-dialog/dialogs"))
        .body.dialogs.length).toBe(0);
      expect((await request(base, "/api/v1/sessions/s-dialog"))
        .body.dialogs_pending).toBe(0);
      expect((await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer",
        { value: "x" })).status).toBe(404);

      const start = await request(base,
        "/api/v1/sessions/s-demo/staged?name=a%2520b.txt",
        { method: "POST" });
      expect(start.status).toBe(201);
      expect(start.body.name).toBeUndefined();
      const chunk = await request(base,
        `/api/v1/sessions/s-demo/staged/${start.body.upload_id}/chunk?offset=0`, {
          method: "PUT",
          headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("percent bytes"),
        });
      expect(chunk.status).toBe(200);
      const done = await request(base,
        `/api/v1/sessions/s-demo/staged/${start.body.upload_id}/complete`,
        { method: "POST" });
      expect(done.status).toBe(201);
      expect(done.body.name).toBe("a%20b.txt");
      expect(done.body.sha256).toBe(
        createHash("sha256").update("percent bytes").digest("hex"),
      );
      const dl = await request(base,
        "/api/v1/sessions/s-demo/files/uploads/a%2520b.txt");
      expect(dl.status).toBe(200);
      expect(dl.headers.get("content-disposition"))
        .toBe('attachment; filename="a%20b.txt"');
      expect(dl.text).toContain("uploads/a%20b.txt");
      const del = await request(base,
        "/api/v1/sessions/s-demo/files/uploads/a%2520b.txt",
        { method: "DELETE" });
      expect(del.status).toBe(200);
      expect(del.body.deleted).toBe("uploads/a%20b.txt");
      expect(del.body.size).toBeGreaterThan(0);
      expect((await request(base,
        "/api/v1/sessions/s-demo/files/uploads/a%2520b.txt")).status).toBe(404);

      const keptPercent = await postJson(base,
        "/api/v1/sessions/s-demo/files/keep",
        { path: "outbox/deploy-report.md", as_name: "a%20b.md" });
      expect(keptPercent.status).toBe(201);
      expect(keptPercent.body.path).toBe("s-demo/a%20b.md");
      const keptDel = await request(base,
        "/api/v1/files/keep/s-demo/a%2520b.md", { method: "DELETE" });
      expect(keptDel.status).toBe(200);
      expect(keptDel.body.deleted).toBe("keep/s-demo/a%20b.md");
      expect(keptDel.body.size).toBe(18432);
      expect((await request(base,
        "/api/v1/files/keep/s-demo/a%2520b.md")).status).toBe(404);

      const libPercent = await postJson(base,
        "/api/v1/sessions/s-demo/files/lib",
        { path: "outbox/deploy-report.md", as_name: "a%20b.md" });
      expect(libPercent.status).toBe(201);
      expect(libPercent.body.path).toBe("a%20b.md");
      const libDel = await request(base,
        "/api/v1/files/lib/a%2520b.md", { method: "DELETE" });
      expect(libDel.status).toBe(200);
      expect(libDel.body.deleted).toBe("lib/a%20b.md");
      expect(libDel.body.size).toBe(18432);
      expect((await request(base,
        "/api/v1/files/lib/a%2520b.md")).status).toBe(404);

      expect((await request(base,
        "/api/v1/sessions/s-demo/thumbs/outbox/nope.png")).status).toBe(404);
      expect((await request(base,
        "/api/v1/sessions/s-demo/thumbs/outbox/deploy-report.md")).status).toBe(406);
      const thumb = await request(base,
        "/api/v1/sessions/s-demo/thumbs/outbox/v2/diagram.png");
      expect(thumb.status).toBe(200);
      expect(thumb.headers.get("content-type")).toBe("image/jpeg");
      expect((await request(base,
        "/api/v1/sessions/s-demo/files/uploads/nope.txt")).status).toBe(404);
      const picture = await request(base,
        "/api/v1/sessions/s-demo/files/uploads/shots/board.png");
      expect(picture.status).toBe(200);
      expect(picture.headers.get("content-type")).toBe("image/png");
      expect(picture.headers.get("content-disposition"))
        .toBe('attachment; filename="board.png"');
    });
  });

  it.skipIf(!hasBuiltDist)(
    "serves directories via the SPA fallback and refuses panel/docs prefixes",
    async () => {
      await withDemo(async (base) => {
        expect((await request(base, "/assets/")).status).toBe(404);
        expect((await request(base, "/assets/missing.js")).status).toBe(404);
        const panel = await request(base, "/panel");
        expect(panel.status).toBe(200);
        expect(panel.headers.get("content-type")).toContain("text/html");
        expect((await request(base, "/panel/actions")).status).toBe(404);
        for (const path of [
          "/openapi.json", "/openapi", "/docs", "/docs/", "/docsfoo",
          "/healthz/foo", "/api/foo", "/panel/foo",
        ]) {
          expect((await request(base, path)).status).toBe(404);
        }
        for (const path of ["/desktop", "/desktop/", "/desktop.html"]) {
          const r = await request(base, path);
          expect(r.status).toBe(200);
          expect(r.headers.get("content-type")).toContain("text/html");
          expect(r.text).toContain("<html");
        }
      });
    },
  );

  it("keeps SPA and desktop serving contained when dist files resolve outside", async () => {
    const scratch = mkdtempSync(join(tmpdir(), "servitor-demo-dist-"));
    const dist = join(scratch, "dist");
    mkdirSync(dist, { recursive: true });
    const secretFile = join(scratch, "servitor.env");
    writeFileSync(secretFile, "OMNISSIAH_API_KEY=super-secret\n");
    const index = "<html>index</html>\n";
    writeFileSync(join(dist, "index.html"), index);
    symlinkSync(secretFile, join(dist, "desktop.html"));
    symlinkSync(secretFile, join(dist, "link-out"));
    const demo = await startDemoServer({ port: 0, distDir: dist });
    try {
      for (const path of [
        "/desktop", "/desktop/", "/desktop.html", "/link-out",
        "/..%2fservitor.env",
      ]) {
        const r = await request(demo.url, path);
        expect(r.text).not.toContain("super-secret");
        expect(r.text).toBe(index);
      }
      expect((await request(demo.url, "/assets/")).status).toBe(404);
    } finally {
      await demo.close();
      rmSync(scratch, { recursive: true, force: true });
    }
  });

  it("projects message bodies and rejects unknown want entries", async () => {
    await withDemo(async (base) => {
      const lean = await request(base, "/api/v1/sessions/s-demo/messages");
      expect(lean.status).toBe(200);
      const e2 = lean.body.messages.find((m) => m.id === "e2");
      expect(e2.thinking).toBe("");
      expect(e2.thinking_omitted).toBe(true);
      expect(e2.thinking_chars).toBeGreaterThan(0);
      expect(e2.thinking_signature).toBe("");
      expect(e2.tool_calls[0].arguments).toEqual({});
      expect(e2.tool_calls[0].arguments_omitted).toBe(true);
      const e3 = lean.body.messages.find((m) => m.id === "e3");
      expect(e3.result).toBe("");
      expect(e3.result_omitted).toBe(true);
      expect(e3.images).toEqual([{ mime: "image/png", bytes: 1234 }]);
      expect(e3.images_omitted).toBe(true);
      const e10 = lean.body.messages.find((m) => m.id === "e10");
      expect(e10.summary).toBe("");
      expect(e10.summary_omitted).toBe(true);
      expect(lean.body.model).toEqual({
        provider: "omnissiah", modelId: "default", name: "Default",
      });

      const rich = await request(base,
        "/api/v1/sessions/s-demo/messages?want=thinking&want=tools&want=compaction");
      const re2 = rich.body.messages.find((m) => m.id === "e2");
      expect(re2.thinking).toContain("portcullis");
      expect(re2.thinking_signature).toBe("sig-demo");
      expect(re2.tool_calls[0].arguments.path)
        .toBe("deploy/portcullis/traefik-dynamic/servitor.yml");
      const re3 = rich.body.messages.find((m) => m.id === "e3");
      expect(re3.result).toContain("servitor");
      expect(re3.images[0].data).toBe("DEMO_BASE64");
      expect(re3.images_omitted).toBeUndefined();
      const re10 = rich.body.messages.find((m) => m.id === "e10");
      expect(re10.summary).toContain("portcullis");

      const one = await request(base,
        "/api/v1/sessions/s-demo/messages?want=tool:call_read1");
      const one2 = one.body.messages.find((m) => m.id === "e2");
      expect(one2.tool_calls[0].arguments.path)
        .toBe("deploy/portcullis/traefik-dynamic/servitor.yml");
      const one3 = one.body.messages.find((m) => m.id === "e3");
      expect(one3.result).toContain("servitor");
      expect(one3.images[0].data).toBe("DEMO_BASE64");
      const one5 = one.body.messages.find((m) => m.id === "e5");
      expect(one5.result).toBe("");
      expect(one5.result_omitted).toBe(true);
      const one4 = one.body.messages.find((m) => m.id === "e4");
      expect(one4.tool_calls.find((c) => c.id === "call_bash1")
        .arguments_omitted).toBe(true);

      const think = await request(base,
        "/api/v1/sessions/s-demo/messages?want=think:e2");
      const t2 = think.body.messages.find((m) => m.id === "e2");
      expect(t2.thinking).toContain("portcullis");
      expect(t2.thinking_signature).toBe("sig-demo");
      const t4 = think.body.messages.find((m) => m.id === "e4");
      expect(t4.thinking).toBe("");
      expect(t4.thinking_omitted).toBe(true);

      expect((await request(base,
        "/api/v1/sessions/s-demo/messages?want=bogus")).status).toBe(400);
      expect((await request(base,
        "/api/v1/sessions/s-demo/messages?want=tool:")).status).toBe(400);
      expect((await request(base,
        "/api/v1/sessions/s-demo/events?want=bogus")).status).toBe(400);
      expect((await request(base,
        "/api/v1/sessions/nope/messages")).status).toBe(404);
    });
  });

  it("spawns offline sessions on prompt, forks transcripts, names and switches models", async () => {
    await withDemo(async (base) => {
      const idle = await request(base, "/api/v1/sessions/s-idle");
      expect(idle.body.live_process).toBe(false);
      const idleSse = await openSse(
        `${base}/api/v1/sessions/s-idle/events?after=0`,
      );
      const glob = await openSse(
        `${base}/api/v1/events?head=1&kinds=agent_start,agent_settled`,
      );
      const prompt = await postJson(base,
        "/api/v1/sessions/s-idle/prompt", { text: "Plan the deploy" });
      expect(prompt.status).toBe(200);
      expect(prompt.body.disposition).toBe("started");
      const idleEvents = parseEvents(await collect(idleSse, 300));
      const names = idleEvents.map((e) => e.name);
      expect(names[0]).toBe("respawned");
      expect(names[1]).toBe("agent_start");
      expect(names[names.length - 1]).toBe("agent_settled");
      expect(names).toContain("message_start");
      expect(names).toContain("message_update");
      expect(names).toContain("message_end");
      expect(names).toContain("tool_execution_start");
      expect(names).not.toContain("tool_execution_update");
      expect(names).toContain("tool_execution_end");
      const leanStartEv = JSON.parse(
        idleEvents.find((e) => e.name === "tool_execution_start").data,
      );
      expect(leanStartEv.args).toEqual({});
      expect(leanStartEv.args_omitted).toBe(true);
      expect(JSON.parse(idleEvents[0].data).detail).toBe("transcript intact");
      const globalEvents = parseEvents(await collect(glob, 300));
      expect(globalEvents.map((e) => e.name))
        .toEqual(["agent_start", "agent_settled"]);
      const gStart = JSON.parse(globalEvents[0].data);
      expect(gStart.session_id).toBe("s-idle");
      expect(gStart.detail).toBeUndefined();
      expect(typeof gStart.ts).toBe("number");
      expect(JSON.parse(globalEvents[1].data).session_id).toBe("s-idle");
      const idleRow = await request(base, "/api/v1/sessions/s-idle");
      expect(idleRow.body.live_process).toBe(true);
      expect(idleRow.body.busy).toBe(false);
      expect(idleRow.body.model).toEqual({
        provider: "omnissiah", modelId: "default", name: "Default",
      });
      const idleMsgs = await request(base,
        "/api/v1/sessions/s-idle/messages");
      expect(idleMsgs.body.messages[0].text).toBe("Plan the deploy");
      expect(idleMsgs.body.messages[1].text).toContain("Demo reply");
      expect(idleMsgs.body.model).toEqual(idleRow.body.model);

      const fork = await postJson(base,
        "/api/v1/sessions/s-demo/fork", { entry_id: "e7" });
      expect(fork.status).toBe(200);
      expect(fork.body.forked).toBe(true);
      expect(fork.body.cancelled).toBe(false);
      expect(fork.body.text)
        .toBe("Good. Will /desktop resolve through the SPA fallback?");
      const forked = await request(base,
        "/api/v1/sessions/s-demo/messages");
      expect(forked.body.messages.map((m) => m.id))
        .toEqual(["e1", "e2", "e3", "e4", "e5", "e6"]);
      expect(forked.body.leaf_id).toBe("e6");
      const badFork = await postJson(base,
        "/api/v1/sessions/s-demo/fork", { entry_id: "nope" });
      expect(badFork.status).toBe(502);
      expect(badFork.body.detail).toMatch(/^fork: fork failed: /);

      const created = await postJson(base, "/api/v1/sessions", {});
      expect(created.status).toBe(200);
      expect(created.body.capabilities.preset).toBe("strict");
      const nsid = created.body.session_id;
      expect((await request(base, `/api/v1/sessions/${nsid}`))
        .body.named).toBe(false);
      await postJson(base, `/api/v1/sessions/${nsid}/prompt`,
        { text: "Plan the deploy" });
      const auto = await postJson(base,
        `/api/v1/sessions/${nsid}/autoname`, {});
      expect(auto.status).toBe(200);
      expect(auto.body.scheduled).toBe(true);
      expect(auto.body.named).toBe(false);
      const beforeTimer = await request(base, `/api/v1/sessions/${nsid}`);
      expect(beforeTimer.body.display_name).toBe("");
      expect(beforeTimer.body.named).toBe(false);
      await sleep(140);
      const nsrow = await request(base, `/api/v1/sessions/${nsid}`);
      expect(nsrow.body.display_name).toBe("Plan the deploy");
      expect(nsrow.body.named).toBe(true);
      const namedAuto = await postJson(base,
        "/api/v1/sessions/s-demo/autoname", {});
      expect(namedAuto.body.scheduled).toBe(false);
      expect(namedAuto.body.named).toBe(true);

      const sw = await postJson(base,
        "/api/v1/sessions/s-demo/model",
        { provider: "omnissiah-tp2", modelId: "Qwen4-35B" });
      expect(sw.status).toBe(200);
      expect(sw.body.model.name).toBe("Qwen4-35B @ tp2");
      expect((await request(base,
        "/api/v1/sessions/s-demo/messages")).body.model)
        .toEqual(sw.body.model);
      expect((await request(base,
        "/api/v1/sessions/s-demo")).body.model).toEqual(sw.body.model);
      const badModel = await postJson(base,
        "/api/v1/sessions/s-demo/model",
        { provider: "nope", modelId: "x" });
      expect(badModel.status).toBe(400);
      expect(badModel.body.detail).toContain("not in this session's catalog");
      expect((await request(base,
        "/api/v1/sessions/s-idle/models")).body.version).toBe("v1");
      expect((await request(base,
        "/api/v1/sessions/s-demo/models")).body.version).toBe("v2");
      expect((await request(base,
        "/api/v1/models")).body.version).toBe("v2");
      const oldSwitch = await postJson(base,
        "/api/v1/sessions/s-idle/model",
        { provider: "omnissiah-tp2", modelId: "Qwen4-35B" });
      expect(oldSwitch.status).toBe(200);
      expect((await request(base,
        "/api/v1/sessions/s-idle/messages")).body.model)
        .toEqual(oldSwitch.body.model);

      expect((await postJson(base,
        "/api/v1/sessions/s-demo/name", { name: "   " })).status).toBe(400);
      expect((await postJson(base,
        "/api/v1/sessions/s-demo/name", { name: "x".repeat(81) })).status)
        .toBe(400);
      const okName = await postJson(base,
        "/api/v1/sessions/s-demo/name", { name: "Renamed demo" });
      expect(okName.status).toBe(200);
      expect(okName.body.display_name).toBe("Renamed demo");
    });
  });

  it("respawns on offline prompt/model/fork and refuses dead-session controls", async () => {
    await withDemo(async (base) => {
      const sid = "s-strict";
      expect((await request(base, `/api/v1/sessions/${sid}/dialogs`)).status)
        .toBe(409);
      expect((await postJson(base, `/api/v1/sessions/${sid}/steer`,
        { text: "steer" })).status).toBe(409);
      expect((await postJson(base, `/api/v1/sessions/${sid}/follow-up`,
        { text: "follow" })).status).toBe(409);
      expect((await postJson(base, `/api/v1/sessions/${sid}/abort`, {})).status)
        .toBe(409);
      expect((await postJson(base,
        `/api/v1/sessions/${sid}/dialogs/dlg-1/answer`, { value: "x" })).status)
        .toBe(409);
      const badPrompt = await postJson(base,
        `/api/v1/sessions/${sid}/prompt`, {});
      expect(badPrompt.status).toBe(422);
      expect(badPrompt.body.detail[0].loc).toEqual(["body", "text"]);
      expect(badPrompt.body.detail[0].msg).toBe("Field required");
      const badModel = await postJson(base,
        `/api/v1/sessions/${sid}/model`, { provider: "nope", modelId: "x" });
      expect(badModel.status).toBe(400);
      expect(badModel.body.detail)
        .toBe("nope/x is not in this session's catalog (config v2)");
      expect((await request(base, `/api/v1/sessions/${sid}`))
        .body.live_process).toBe(false);

      const sessionSse = await openSse(
        `${base}/api/v1/sessions/${sid}/events?after=0`);
      const glob = await openSse(
        `${base}/api/v1/events?head=1&kinds=respawned,agent_start,agent_settled`,
      );
      const prompt = await postJson(base,
        `/api/v1/sessions/${sid}/prompt`, { text: "respawn probe" });
      expect(prompt.status).toBe(200);
      expect(prompt.body.disposition).toBe("started");
      const sessionEvents = parseEvents(await collect(sessionSse, 300));
      const names = sessionEvents.map((e) => e.name);
      expect(names[0]).toBe("respawned");
      expect(names[1]).toBe("agent_start");
      expect(names[names.length - 1]).toBe("agent_settled");
      expect(JSON.parse(sessionEvents[0].data).detail).toBe("transcript intact");
      const globalEvents = parseEvents(await collect(glob, 300));
      expect(globalEvents.map((e) => e.name))
        .toEqual(["respawned", "agent_start", "agent_settled"]);
      const gRes = JSON.parse(globalEvents[0].data);
      expect(gRes.session_id).toBe(sid);
      expect(gRes.detail).toBe("transcript intact");
      expect(typeof gRes.ts).toBe("number");
      const row = await request(base, `/api/v1/sessions/${sid}`);
      expect(row.body.live_process).toBe(true);
      expect((await request(base, `/api/v1/sessions/${sid}/dialogs`)).body)
        .toEqual({ dialogs: [] });
      const steer = await postJson(base,
        `/api/v1/sessions/${sid}/steer`, { text: "steer live" });
      expect(steer.status).toBe(200);
      expect(steer.body.disposition).toBe("started");
      const follow = await postJson(base,
        `/api/v1/sessions/${sid}/follow-up`, { text: "follow live" });
      expect(follow.status).toBe(200);
      expect(follow.body.disposition).toBe("started");
      expect((await postJson(base,
        `/api/v1/sessions/${sid}/abort`, {})).status).toBe(200);
    });

    await withDemo(async (base) => {
      expect((await request(base,
        "/api/v1/sessions/s-idle/dialogs")).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-idle/steer", { text: "x" })).status).toBe(409);
      expect((await postJson(base,
        "/api/v1/sessions/s-idle/dialogs/dlg-1/answer", { value: "x" })).status)
        .toBe(409);
      const oldBad = await postJson(base,
        "/api/v1/sessions/s-idle/model",
        { provider: "omnissiah-tp2", modelId: "Muse-Glimmer-1.5-30B" });
      expect(oldBad.status).toBe(400);
      expect(oldBad.body.detail)
        .toBe("omnissiah-tp2/Muse-Glimmer-1.5-30B is not in this session's catalog (config v1)");
      expect((await request(base, "/api/v1/sessions/s-idle"))
        .body.live_process).toBe(false);
      const activeMuse = await postJson(base,
        "/api/v1/sessions/s-demo/model",
        { provider: "omnissiah-tp2", modelId: "Muse-Glimmer-1.5-30B" });
      expect(activeMuse.status).toBe(200);
      expect(activeMuse.body.model.name).toBe("Muse-Glimmer-1.5-30B @ tp2");

      const idleSse = await openSse(
        `${base}/api/v1/sessions/s-idle/events?after=0`);
      const oldSwitch = await postJson(base,
        "/api/v1/sessions/s-idle/model",
        { provider: "omnissiah-tp2", modelId: "Qwen4-35B" });
      expect(oldSwitch.status).toBe(200);
      const idleEvents = parseEvents(await collect(idleSse, 300));
      expect(idleEvents.map((e) => e.name))
        .toEqual(["respawned", "model_changed"]);
      expect(JSON.parse(idleEvents[1].data).detail)
        .toBe("omnissiah-tp2/Qwen4-35B");
      expect((await request(base, "/api/v1/sessions/s-idle"))
        .body.live_process).toBe(true);
      expect((await request(base,
        "/api/v1/sessions/s-idle/messages")).body.model)
        .toEqual(oldSwitch.body.model);

      const writeSse = await openSse(
        `${base}/api/v1/sessions/s-strict/events?after=0`);
      const glob = await openSse(
        `${base}/api/v1/events?head=1&kinds=respawned`);
      const fork = await postJson(base,
        "/api/v1/sessions/s-strict/fork", { entry_id: "r1" });
      expect(fork.status).toBe(200);
      expect(fork.body.forked).toBe(true);
      expect(fork.body.cancelled).toBe(false);
      expect(fork.body.text)
        .toBe("Summarize the deploy notes in lib/notes/deploy.md.");
      const writeEvents = parseEvents(await collect(writeSse, 300));
      expect(writeEvents.map((e) => e.name)).toEqual(["respawned"]);
      const writeRow = await request(base, "/api/v1/sessions/s-strict");
      expect(writeRow.body.live_process).toBe(true);
      expect(writeRow.body.session_file)
        .toMatch(/^\/var\/lib\/servitor\/sessions\/s-strict\/fork-\d+\.jsonl$/);
      const forkedMsgs = await request(base,
        "/api/v1/sessions/s-strict/messages");
      expect(forkedMsgs.body.messages).toEqual([]);
      expect(forkedMsgs.body.leaf_id).toBeNull();
      const badStrictFork = await postJson(base,
        "/api/v1/sessions/s-strict/fork", { entry_id: "nope" });
      expect(badStrictFork.status).toBe(502);
      expect(badStrictFork.body.detail).toMatch(/^fork: fork failed: /);
      const globalEvents = parseEvents(await collect(glob, 300));
      expect(globalEvents.map((e) => e.name)).toEqual(["respawned"]);
      expect(JSON.parse(globalEvents[0].data).session_id).toBe("s-strict");
      expect(JSON.parse(globalEvents[0].data).detail).toBe("transcript intact");
    });

    await withDemo(async (base) => {
      const dialogSse = await openSse(
        `${base}/api/v1/sessions/s-dialog/events?after=0`);
      const glob = await openSse(
        `${base}/api/v1/events?head=1&kinds=extension_dialog_resolved,agent_settled`,
      );
      const dialogs = await request(base,
        "/api/v1/sessions/s-dialog/dialogs");
      expect(dialogs.body.dialogs.map((d) => d.id)).toEqual(["dlg-1"]);
      const badAnswer = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/not-a-dialog/answer",
        { value: "x" });
      expect(badAnswer.status).toBe(404);
      expect(badAnswer.body.detail).toBe("no pending dialog with that id");
      const abort = await postJson(base,
        "/api/v1/sessions/s-dialog/abort", {});
      expect(abort.status).toBe(200);
      expect(abort.body).toEqual({ ok: true });
      const events = parseEvents(await collect(dialogSse, 300));
      expect(events.map((e) => e.name))
        .toEqual(["extension_dialog_resolved", "agent_settled"]);
      expect(JSON.parse(events[0].data).detail).toBe("dlg-1");
      expect(JSON.parse(events[1].data).type).toBe("agent_settled");
      const globalEvents = parseEvents(await collect(glob, 300));
      expect(globalEvents.map((e) => e.name))
        .toEqual(["extension_dialog_resolved", "agent_settled"]);
      const gResolved = JSON.parse(globalEvents[0].data);
      expect(gResolved.session_id).toBe("s-dialog");
      expect(gResolved.detail).toBe("dlg-1");
      expect(typeof JSON.parse(globalEvents[1].data).ts).toBe("number");
      const row = await request(base, "/api/v1/sessions/s-dialog");
      expect(row.body.busy).toBe(false);
      expect(row.body.dialogs_pending).toBe(0);
      expect((await request(base,
        "/api/v1/sessions/s-dialog/dialogs")).body.dialogs).toEqual([]);
      expect((await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer",
        { value: "x" })).status).toBe(404);
    });
  });

  it("keeps durable browser profiles across release and wipes them on request", async () => {
    await withDemo(async (base) => {
      const before = await request(base, "/api/v1/usage");
      const browserBytes = before.body.areas.browser.bytes;
      expect(browserBytes).toBeGreaterThan(0);
      const rel = await postJson(base,
        "/api/v1/sessions/s-dialog/release", {});
      expect(rel.status).toBe(200);
      const after = await request(base, "/api/v1/usage");
      expect(after.body.areas.browser.bytes).toBe(browserBytes);
      const learnings = await request(base, "/api/v1/learnings");
      const pendingDialog = learnings.body.learnings.filter((x) =>
        x.status === "pending" && x.sid === "s-dialog");
      expect(pendingDialog.length).toBe(3);
      for (const row of pendingDialog) expect(row.session_live).toBe(false);
      expect(learnings.body.counts.pending).toBe(4);
      const sessions = await request(base, "/api/v1/sessions");
      expect(sessions.body.sessions.some((s) => s.id === "s-dialog")).toBe(false);
      expect(sessions.body.sessions.find((s) => s.id === "s-demo")
        .learnings_pending).toBe(1);

      const fill = [];
      for (let i = 0; i < 4; i++) {
        const r = await postJson(base, "/api/v1/sessions", {});
        expect(r.status).toBe(200);
        fill.push(r.body.slot);
      }
      expect(fill).toEqual(["slot1", "slot2", "slot4", "slot6"]);
      const created = await postJson(base,
        "/api/v1/sessions", { preset: "browser" });
      expect(created.status).toBe(200);
      expect(created.body.slot).toBe("slot7");
      expect(created.body.browser).toBe(true);
      const b = await request(base,
        `/api/v1/sessions/${created.body.session_id}/browser`);
      expect(b.body.profile.exists).toBe(true);
      expect(b.body.profile.bytes).toBe(18874112);
      expect(b.body.profile.files).toBe(412);
      const wipe = await postJson(base,
        `/api/v1/sessions/${created.body.session_id}/browser/wipe`, {});
      expect(wipe.status).toBe(200);
      expect(wipe.body.wiped).toBe(true);
      expect(wipe.body.files).toBe(412);
      expect(wipe.body.bytes).toBe(18874112);
      expect(wipe.body.path).toContain("/slot7");
      expect(wipe.body.stopped).toBe(0);
      const bAfter = await request(base,
        `/api/v1/sessions/${created.body.session_id}/browser`);
      expect(bAfter.body.profile.exists).toBe(false);
      expect(bAfter.body.profile.files).toBe(0);
      expect(bAfter.body.profile.bytes).toBe(0);
      expect(bAfter.body.up).toBe(false);
      expect(bAfter.body.problems)
        .toEqual(["no browser answering on its CDP port"]);
      expect(bAfter.body.watching).toBe(false);
      expect(bAfter.body.subject).toBeNull();
      const afterWipe = await request(base, "/api/v1/usage");
      expect(afterWipe.body.areas.browser.bytes)
        .toBe(browserBytes - 18874112);
      const start = await postJson(base,
        `/api/v1/sessions/${created.body.session_id}/browser`, {});
      expect(start.status).toBe(200);
      expect(start.body.started).toBe(true);
      expect(start.body.already).toBe(false);
      expect(start.body.viewer).toBe(true);
      expect(start.body.note).toContain("seeded from");
      const bStarted = await request(base,
        `/api/v1/sessions/${created.body.session_id}/browser`);
      expect(bStarted.body.profile.exists).toBe(true);
      expect(bStarted.body.profile.files).toBe(GOLDEN_FILES);
      expect(bStarted.body.profile.bytes).toBe(GOLDEN_BYTES);
      expect(bStarted.body.profile.age_days).toBe(0);
      expect(bStarted.body.up).toBe(true);
      expect(bStarted.body.problems).toEqual([]);
      const afterStart = await request(base, "/api/v1/usage");
      expect(afterStart.body.areas.browser.bytes)
        .toBe(afterWipe.body.areas.browser.bytes + GOLDEN_BYTES);
      const resize = await postJson(base,
        `/api/v1/sessions/${created.body.session_id}/browser/resize`,
        { maximized: true });
      expect(resize.status).toBe(200);
      expect(resize.body.width).toBe(1440);
      expect(resize.body.height).toBe(900);
      expect(resize.body.windowState).toBe("maximized");
      expect(resize.body.restarted).toBe(false);
    });
  });

  it("validates browser resize and watch, stops and restarts, and wipes the cast", async () => {
    await withDemo(async (base) => {
      const sid = "s-demo";
      const before = await request(base, `/api/v1/sessions/${sid}/browser`);
      expect(before.body.up).toBe(true);
      expect(before.body.wanted).toBe(true);
      expect(before.body.problems).toEqual([]);
      expect(before.body.screen).toEqual({ width: 1920, height: 1080 });

      const coercedWatch = await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: "yes" });
      expect(coercedWatch.status).toBe(200);
      expect(coercedWatch.body.watching).toBe(true);
      expect(coercedWatch.body.subject).toBeNull();
      const resize = (body) => postJson(base,
        `/api/v1/sessions/${sid}/browser/resize`, body);
      const missingShape = await resize({});
      expect(missingShape.status).toBe(422);
      expect(missingShape.body.detail[0].msg)
        .toContain("a resize needs both width and height (or maximized)");
      const oneSide = await resize({ width: 800 });
      expect(oneSide.status).toBe(422);
      expect(oneSide.body.detail[0].msg)
        .toContain("a resize needs both width and height (or maximized)");
      for (const [body, loc, needle] of [
        [{ width: 300, height: 600 }, ["body", "width"], "320"],
        [{ width: 800, height: 100 }, ["body", "height"], "240"],
        [{ width: 800, height: 600.5 }, ["body", "height"], "fractional part"],
        [{ maximized: true, width: 3000 }, ["body", "width"], "2560"],
        [{ maximized: true, width: 800, height: 600 }, ["body"], "maximized takes no width/height"],
      ]) {
        const r = await resize(body);
        expect(r.status).toBe(422);
        expect(r.body.detail[0].loc).toEqual(loc);
        expect(r.body.detail[0].msg).toContain(needle);
      }
      const coercedSize = await resize({ width: "800", height: "600" });
      expect(coercedSize.status).toBe(200);
      expect(coercedSize.body.width).toBe(800);
      expect(coercedSize.body.height).toBe(600);
      const inside = await resize({ width: 800, height: 600 });
      expect(inside.status).toBe(200);
      expect(inside.body.width).toBe(800);
      expect(inside.body.height).toBe(600);
      expect(inside.body.windowState).toBe("normal");
      expect(inside.body.screen).toEqual({ width: 1920, height: 1080 });
      expect(inside.body.restarted).toBe(false);
      const coercedMax = await resize({ maximized: "true" });
      expect(coercedMax.status).toBe(200);
      expect(coercedMax.body.windowState).toBe("maximized");
      const maximized = await resize({ maximized: true });
      expect(maximized.status).toBe(200);
      expect(maximized.body.width).toBe(1920);
      expect(maximized.body.height).toBe(1080);
      expect(maximized.body.windowState).toBe("maximized");
      expect(maximized.body.restarted).toBe(false);

      const sessionSse = await openSse(
        `${base}/api/v1/sessions/${sid}/events?after=0`);
      const watchOn = await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: true });
      expect(watchOn.status).toBe(200);
      expect(watchOn.body.watching).toBe(true);
      expect(watchOn.body.subject.url).toContain("boards.example");
      const frame = await fetch(`${base}/api/v1/sessions/${sid}/browser/frame/1`);
      expect(frame.status).toBe(200);
      expect(frame.headers.get("content-type")).toBe("image/jpeg");
      expect((await frame.arrayBuffer()).byteLength).toBeGreaterThan(0);
      const past = await resize({ width: 2000, height: 1000 });
      expect(past.status).toBe(200);
      expect(past.body.width).toBe(2000);
      expect(past.body.height).toBe(1000);
      expect(past.body.screen).toEqual({ width: 2000, height: 1000 });
      expect(past.body.restarted).toBe(true);
      const afterResize = await request(base,
        `/api/v1/sessions/${sid}/browser`);
      expect(afterResize.body.screen).toEqual({ width: 2000, height: 1000 });
      expect(afterResize.body.problems).toEqual([]);
      const watchOff = await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: false });
      expect(watchOff.body).toEqual({ watching: false });
      expect((await fetch(`${base}/api/v1/sessions/${sid}/browser/frame/1`)).status)
        .toBe(404);
      const stopped = await postJson(base,
        `/api/v1/sessions/${sid}/browser/stop`, {});
      expect(stopped.status).toBe(200);
      expect(stopped.body.stopped).toBe(3);
      const down = await request(base,
        `/api/v1/sessions/${sid}/browser`);
      expect(down.body.up).toBe(false);
      expect(down.body.problems)
        .toEqual(["no browser answering on its CDP port"]);
      expect(down.body.profile.exists).toBe(true);
      expect(down.body.profile.bytes).toBe(18874112);
      expect(down.body.profile.files).toBe(412);
      expect((await resize({ width: 800, height: 600 })).status).toBe(409);
      const downWatch = await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: true });
      expect(downWatch.status).toBe(200);
      expect(downWatch.body.watching).toBe(true);
      expect(downWatch.body.subject).toBeNull();
      expect((await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: false })).status).toBe(200);
      const started = await postJson(base,
        `/api/v1/sessions/${sid}/browser`, {});
      expect(started.status).toBe(200);
      expect(started.body.started).toBe(true);
      expect(started.body.already).toBe(false);
      expect(started.body.viewer).toBe(true);
      expect(started.body.note).toBeNull();
      const again = await postJson(base,
        `/api/v1/sessions/${sid}/browser`, {});
      expect(again.body).toEqual({ started: false, already: true,
        note: "browser already up on its port" });
      const upAgain = await request(base,
        `/api/v1/sessions/${sid}/browser`);
      expect(upAgain.body.up).toBe(true);
      expect(upAgain.body.problems).toEqual([]);
      const events = parseEvents(await collect(sessionSse, 300));
      expect(events.map((e) => e.name)).toEqual([
        "browser_frame", "browser_frame", "browser_down", "browser_up",
        "browser_frame", "browser_frame_off", "browser_down",
        "browser_frame_off", "browser_up",
      ]);
      const frameEv = JSON.parse(events[0].data);
      expect(frameEv.seq).toBe(1);
      expect(frameEv.bytes).toBeGreaterThan(0);
      const secondFrame = JSON.parse(events[1].data);
      expect(secondFrame.seq).toBe(2);
      expect(secondFrame.gen).toBe(1);
      expect(JSON.parse(events[2].data).detail).toBe("display resized");
      expect(JSON.parse(events[3].data).detail).toBe("2000x1000");
      const restartedFrame = JSON.parse(events[4].data);
      expect(restartedFrame.seq).toBe(3);
      expect(restartedFrame.gen).toBe(1);
      expect(JSON.parse(events[5].data).detail).toBe("a viewer's off");
      expect(JSON.parse(events[6].data).detail).toBe("3 process(es) signalled");

      // wipe removes the profile and the cast, leaving the handoff flag alone
      const dialogSse = await openSse(
        `${base}/api/v1/sessions/s-dialog/events?after=0`);
      await postJson(base, "/api/v1/sessions/s-dialog/browser/watch",
        { on: true });
      expect((await fetch(`${base}/api/v1/sessions/s-dialog/browser/frame/1`))
        .status).toBe(200);
      const wipe = await postJson(base,
        "/api/v1/sessions/s-dialog/browser/wipe", {});
      expect(wipe.status).toBe(200);
      expect(wipe.body).toEqual({
        wiped: true, files: 412, bytes: 18874112,
        path: `${GUEST_STATE_ROOT}/browser/slot7`, stopped: 3,
      });
      expect((await fetch(`${base}/api/v1/sessions/s-dialog/browser/frame/1`))
        .status).toBe(404);
      const wipedStatus = await request(base,
        "/api/v1/sessions/s-dialog/browser");
      expect(wipedStatus.body.up).toBe(false);
      expect(wipedStatus.body.watching).toBe(false);
      expect(wipedStatus.body.subject).toBeNull();
      expect(wipedStatus.body.profile.exists).toBe(false);
      expect(wipedStatus.body.profile.files).toBe(0);
      expect(wipedStatus.body.profile.bytes).toBe(0);
      expect(wipedStatus.body.problems)
        .toEqual(["no browser answering on its CDP port"]);
      expect(wipedStatus.body.handoff).toBe("finish the login and submit");
      const dialogEvents = parseEvents(await collect(dialogSse, 300));
      expect(dialogEvents.map((e) => e.name))
        .toEqual(["browser_frame", "browser_down"]);
      expect(JSON.parse(dialogEvents[1].data).detail)
        .toBe("profile wiped: 412 file(s), 3 process(es) signalled");
    });
  });

  it("releases the oldest releasable session before refusing slot pressure", async () => {
    await withDemo(async (base) => {
      const fixtureSlots = buildFixtures().sessions.map((s) => s.slot);
      const createdSlots = [];
      for (let i = 0; i < 11; i++) {
        const r = await postJson(base, "/api/v1/sessions", {});
        expect(r.status).toBe(200);
        expect(r.body.slot).toMatch(/^slot\d+$/);
        expect(fixtureSlots).not.toContain(r.body.slot);
        createdSlots.push(r.body.slot);
      }
      expect(new Set(createdSlots).size).toBe(11);
      const beforeUsage = await request(base, "/api/v1/usage");
      expect(beforeUsage.body.areas.config)
        .toEqual({ bytes: CONFIG_BYTES * 2, files: CONFIG_FILES * 2 });
      const glob = await openSse(
        `${base}/api/v1/events?head=1&kinds=release_start,released,started`,
      );
      const full = await postJson(base, "/api/v1/sessions", {});
      expect(full.status).toBe(200);
      expect(full.body.slot).toBe("slot14");
      const events = parseEvents(await collect(glob, 300));
      expect(events.map((e) => e.name)).toEqual([
        "release_start", "released", "started",
      ]);
      const startEv = JSON.parse(events[0].data);
      expect(startEv.session_id).toBe("s-idle");
      expect(startEv.detail).toBe("slot pressure");
      const releasedEv = JSON.parse(events[1].data);
      expect(releasedEv.session_id).toBe("s-idle");
      expect(releasedEv.detail).toContain("swept");
      const startedEv = JSON.parse(events[2].data);
      expect(startedEv.session_id).toBe(full.body.session_id);
      expect(startedEv.detail).toBe("slot=slot14 config=v2 caps=strict");
      const rows = await request(base, "/api/v1/sessions");
      expect(rows.body.sessions.length).toBe(16);
      expect(rows.body.sessions.some((s) => s.id === "s-idle")).toBe(false);
      expect(rows.body.sessions.find((s) => s.id === full.body.session_id)
        .slot).toBe("slot14");
      expect(new Set(rows.body.sessions.map((s) => s.slot)).size).toBe(16);
      const afterUsage = await request(base, "/api/v1/usage");
      expect(afterUsage.body.areas.config)
        .toEqual({ bytes: CONFIG_BYTES * 2, files: CONFIG_FILES * 2 });

      // stable sessions are never pressure candidates
      for (const s of rows.body.sessions) {
        await postJson(base, `/api/v1/sessions/${s.id}/stable`, { stable: true });
      }
      const refused = await postJson(base, "/api/v1/sessions", {});
      expect(refused.status).toBe(503);
      expect(refused.body.detail).toContain("none is releasable");
    });
  });
  it("validates JSON bodies like FastAPI and answers wrong methods with 405", async () => {
    await withDemo(async (base) => {
      const rawJson = (path, raw) => request(base, path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: raw,
      });
      const badBodies = [
        ["/api/v1/sessions", ""],
        ["/api/v1/sessions", "{bad"],
        ["/api/v1/presets", "{bad"],
        ["/api/v1/learnings/accept", ""],
        ["/api/v1/sessions/s-demo/stable", ""],
        ["/api/v1/sessions/s-demo/release", "{bad"],
        ["/api/v1/sessions/s-demo/model", ""],
        ["/api/v1/sessions/s-dialog/dialogs/dlg-1/answer", "{bad"],
        ["/api/v1/sessions/s-demo/files/keep", ""],
        ["/api/v1/sessions/s-demo/files/attach", ""],
        ["/api/v1/sessions/s-demo/browser/handoff", ""],
        ["/api/v1/sessions/s-demo/browser/watch", ""],
        ["/api/v1/sessions/s-demo/browser/resize", ""],
        ["/api/v1/sessions/s-demo/prompt", ""],
        ["/api/v1/sessions/s-demo/fork", ""],
        ["/api/v1/sessions/s-demo/name", ""],
      ];
      for (const [path, raw] of badBodies) {
        const r = await rawJson(path, raw);
        expect(r.status).toBe(422);
        expect(Array.isArray(r.body.detail)).toBe(true);
        expect(r.body.detail[0].loc[0]).toBe("body");
        expect(["missing", "json_invalid"]).toContain(r.body.detail[0].type);
      }

      // non-object JSON bodies are refused as dict-model errors
      const listBody = await rawJson("/api/v1/sessions", "[1,2]");
      expect(listBody.status).toBe(422);
      expect(listBody.body.detail[0].type).toBe("model_attributes_type");
      expect(listBody.body.detail[0].loc).toEqual(["body"]);

      // bool coercion on stable and watch, and refusal of null/non-bools
      const stableFalse = await postJson(base,
        "/api/v1/sessions/s-demo/stable", { stable: "false" });
      expect(stableFalse.status).toBe(200);
      expect((await request(base, "/api/v1/sessions/s-demo")).body.stable)
        .toBe(false);
      const stableNull = await postJson(base,
        "/api/v1/sessions/s-demo/stable", { stable: null });
      expect(stableNull.status).toBe(422);
      expect(stableNull.body.detail[0].type).toBe("bool_type");
      expect(stableNull.body.detail[0].loc).toEqual(["body", "stable"]);
      const stableBad = await postJson(base,
        "/api/v1/sessions/s-demo/stable", { stable: 42 });
      expect(stableBad.status).toBe(422);
      expect(stableBad.body.detail[0].type).toBe("bool_parsing");
      expect(stableBad.body.detail[0].loc).toEqual(["body", "stable"]);

      // release needs a string reason; a missing body/field uses the default
      const created = await postJson(base, "/api/v1/sessions", {});
      const sid = created.body.session_id;
      const badReason = await postJson(base,
        `/api/v1/sessions/${sid}/release`, { reason: 42 });
      expect(badReason.status).toBe(422);
      expect(badReason.body.detail[0].type).toBe("string_type");
      expect(badReason.body.detail[0].loc).toEqual(["body", "reason"]);
      const released = await postJson(base,
        `/api/v1/sessions/${sid}/release`, {});
      expect(released.status).toBe(200);
      expect((await request(base, `/api/v1/sessions/${sid}`)).status).toBe(404);

      // dialog answer validates value/confirmed/cancelled before the live check
      const badValue = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer", { value: 42 });
      expect(badValue.status).toBe(422);
      expect(badValue.body.detail[0].type).toBe("string_type");
      expect(badValue.body.detail[0].loc).toEqual(["body", "value"]);
      expect((await request(base,
        "/api/v1/sessions/s-dialog/dialogs")).body.dialogs.length).toBe(1);
      const badCancelled = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer", { cancelled: null });
      expect(badCancelled.status).toBe(422);
      expect(badCancelled.body.detail[0].type).toBe("bool_type");
      const answered = await postJson(base,
        "/api/v1/sessions/s-dialog/dialogs/dlg-1/answer", {});
      expect(answered.status).toBe(200);
      expect((await request(base,
        "/api/v1/sessions/s-dialog/dialogs")).body.dialogs).toEqual([]);
      const deadBadAnswer = await postJson(base,
        "/api/v1/sessions/s-strict/dialogs/dlg-1/answer", { value: 42 });
      expect(deadBadAnswer.status).toBe(422);

      // fork validates entry_id before respawning the dead row
      expect((await request(base,
        "/api/v1/sessions/s-strict")).body.live_process).toBe(false);
      const badForkShape = await postJson(base,
        "/api/v1/sessions/s-strict/fork", {});
      expect(badForkShape.status).toBe(422);
      expect(badForkShape.body.detail[0].loc).toEqual(["body", "entry_id"]);
      expect((await request(base,
        "/api/v1/sessions/s-strict")).body.live_process).toBe(false);

      // preset and session-create field types validate before business checks
      const noCaps = await postJson(base,
        "/api/v1/presets", { id: "bad", title: "Bad" });
      expect(noCaps.status).toBe(422);
      expect(noCaps.body.detail[0].loc).toEqual(["body", "capabilities"]);
      const badCaps = await postJson(base,
        "/api/v1/presets", { id: "bad", title: "Bad", capabilities: [42] });
      expect(badCaps.status).toBe(422);
      expect(badCaps.body.detail[0].loc).toEqual(["body", "capabilities", 0]);
      const badTools = await postJson(base,
        "/api/v1/presets", { id: "bad", title: "Bad", capabilities: ["bash"],
          tools: 42 });
      expect(badTools.status).toBe(422);
      expect(badTools.body.detail[0].loc).toEqual(["body", "tools"]);
      const badDoc = await postJson(base,
        "/api/v1/presets", { id: "bad", title: "Bad", capabilities: ["bash"],
          doc: null });
      expect(badDoc.status).toBe(422);
      expect(badDoc.body.detail[0].loc).toEqual(["body", "doc"]);
      const badCreateCaps = await postJson(base,
        "/api/v1/sessions", { capabilities: "bash" });
      expect(badCreateCaps.status).toBe(422);
      expect(badCreateCaps.body.detail[0].type).toBe("list_type");
      expect(badCreateCaps.body.detail[0].loc).toEqual(["body", "capabilities"]);
      const badCreateEntry = await postJson(base,
        "/api/v1/sessions", { capabilities: [42] });
      expect(badCreateEntry.status).toBe(422);
      expect(badCreateEntry.body.detail[0].loc)
        .toEqual(["body", "capabilities", 0]);
      const badDisplay = await postJson(base,
        "/api/v1/sessions", { display_name: 42 });
      expect(badDisplay.status).toBe(422);
      expect(badDisplay.body.detail[0].loc).toEqual(["body", "display_name"]);
      const badPresetType = await postJson(base,
        "/api/v1/sessions", { preset: 42 });
      expect(badPresetType.status).toBe(422);
      expect(badPresetType.body.detail[0].loc).toEqual(["body", "preset"]);
      const badPromptType = await postJson(base,
        "/api/v1/sessions", { prompt: 42 });
      expect(badPromptType.status).toBe(422);
      expect(badPromptType.body.detail[0].loc).toEqual(["body", "prompt"]);

      // prompt/steer/follow-up/model/name/keep/attach validate before business
      const badPromptText = await postJson(base,
        "/api/v1/sessions/s-demo/prompt", { text: 42 });
      expect(badPromptText.status).toBe(422);
      expect(badPromptText.body.detail[0].loc).toEqual(["body", "text"]);
      const deadSteerShape = await postJson(base,
        "/api/v1/sessions/s-strict/steer", {});
      expect(deadSteerShape.status).toBe(422);
      expect(deadSteerShape.body.detail[0].loc).toEqual(["body", "text"]);
      const deadFollowShape = await postJson(base,
        "/api/v1/sessions/s-strict/follow-up", {});
      expect(deadFollowShape.status).toBe(422);
      const badModelShape = await postJson(base,
        "/api/v1/sessions/s-demo/model", {});
      expect(badModelShape.status).toBe(422);
      expect(badModelShape.body.detail.map((e) => e.loc)).toEqual([
        ["body", "provider"], ["body", "modelId"],
      ]);
      const badNameShape = await postJson(base,
        "/api/v1/sessions/s-demo/name", {});
      expect(badNameShape.status).toBe(422);
      expect(badNameShape.body.detail[0].loc).toEqual(["body", "name"]);
      const badKeepShape = await postJson(base,
        "/api/v1/sessions/s-demo/files/keep", {});
      expect(badKeepShape.status).toBe(422);
      expect(badKeepShape.body.detail[0].loc).toEqual(["body", "path"]);
      const badAttachShape = await postJson(base,
        "/api/v1/sessions/s-demo/files/attach", {});
      expect(badAttachShape.status).toBe(422);
      expect(badAttachShape.body.detail[0].loc).toEqual(["body", "source"]);
      expect(badAttachShape.body.detail[1].loc).toEqual(["body", "path"]);
      const badAsName = await postJson(base,
        "/api/v1/sessions/s-demo/files/keep",
        { path: "uploads/report.txt", as_name: 42 });
      expect(badAsName.status).toBe(422);
      expect(badAsName.body.detail[0].loc).toEqual(["body", "as_name"]);

      // query validation mirrors FastAPI's typed query params
      expect((await request(base,
        "/api/v1/sessions/s-demo/files/upload", { method: "POST" })).status)
        .toBe(422);
      const uploadNoName = await request(base,
        "/api/v1/sessions/s-demo/files/upload", { method: "POST" });
      expect(uploadNoName.body.detail[0].loc).toEqual(["query", "name"]);
      const stagedNoName = await request(base,
        "/api/v1/sessions/s-demo/staged", { method: "POST" });
      expect(stagedNoName.status).toBe(422);
      expect(stagedNoName.body.detail[0].loc).toEqual(["query", "name"]);
      const opened = await request(base,
        "/api/v1/sessions/s-demo/staged?name=query.txt", { method: "POST" });
      const badOffset = await request(base,
        `/api/v1/sessions/s-demo/staged/${opened.body.upload_id}/chunk?offset=abc`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("x") });
      expect(badOffset.status).toBe(422);
      expect(badOffset.body.detail[0].loc).toEqual(["query", "offset"]);
      expect(badOffset.body.detail[0].type).toBe("int_parsing");
      const negOffset = await request(base,
        `/api/v1/sessions/s-demo/staged/${opened.body.upload_id}/chunk?offset=-1`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("x") });
      expect(negOffset.status).toBe(422);
      expect(negOffset.body.detail[0].type).toBe("greater_than_equal");
      const plusOffset = await request(base,
        `/api/v1/sessions/s-demo/staged/${opened.body.upload_id}/chunk?offset=%2B1`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("x") });
      expect(plusOffset.status).toBe(409);
      expect(plusOffset.body.offset).toBe(0);
      const badChunkMissing = await request(base,
        `/api/v1/sessions/s-demo/staged/${opened.body.upload_id}/chunk`,
        { method: "PUT", headers: { "content-type": "application/octet-stream" },
          body: Buffer.from("x") });
      expect(badChunkMissing.status).toBe(422);
      expect(badChunkMissing.body.detail[0].loc).toEqual(["query", "offset"]);

      // wrong methods answer 405 with FastAPI's detail, before session lookup
      for (const [method, path] of [
        ["POST", "/api/v1/usage"],
        ["GET", "/api/v1/presets"],
        ["DELETE", "/api/v1/sessions"],
        ["POST", "/api/v1/events"],
        ["POST", "/api/v1/sessions/s-demo/events"],
        ["GET", "/api/v1/sessions/s-demo/staged/u/chunk"],
        ["POST", "/api/v1/sessions/s-demo/files/archive"],
        ["POST", "/api/v1/sessions/s-demo/browser/frame/1"],
        ["POST", "/api/v1/sessions/s-demo/files"],
        ["GET", "/api/v1/sessions/s-demo/prompt"],
        ["POST", "/api/v1/sessions/nope"],
        ["GET", "/api/v1/sessions/nope/prompt"],
        ["POST", "/api/v1/presets/normal"],
        ["GET", "/api/v1/sessions/s-demo/dialogs/dlg-1/answer"],
        ["POST", "/api/v1/learnings/installed/boards.example/856c7f0e7e63"],
        ["PUT", "/api/v1/files/lib/notes/deploy.md"],
        ["POST", "/"],
      ]) {
        const r = await request(base, path, { method });
        expect(r.status).toBe(405);
        expect(r.body.detail).toBe("Method Not Allowed");
      }

      // ETag revalidation accepts weak tags, comma lists and '*'
      const sessions = await request(base, "/api/v1/sessions");
      const sessionsTag = sessions.headers.get("etag");
      for (const inm of [`W/${sessionsTag}`, `"other", ${sessionsTag}`, "*"]) {
        const r = await request(base, "/api/v1/sessions",
          { headers: { "if-none-match": inm } });
        expect(r.status).toBe(304);
        expect(r.headers.get("etag")).toBe(sessionsTag);
      }
      const models = await request(base, "/api/v1/models");
      expect((await request(base, "/api/v1/models",
        { headers: { "if-none-match": `W/${models.headers.get("etag")}` } })).status)
        .toBe(304);
      const kept = await request(base, "/api/v1/files");
      expect((await request(base, "/api/v1/files",
        { headers: { "if-none-match": `"x", ${kept.headers.get("etag")}` } })).status)
        .toBe(304);
      const lib = await request(base, "/api/v1/files/lib");
      expect((await request(base, "/api/v1/files/lib",
        { headers: { "if-none-match": "*" } })).status).toBe(304);
      const thumb = await request(base,
        "/api/v1/sessions/s-demo/thumbs/uploads/shots/board.png");
      const thumbTag = thumb.headers.get("etag");
      expect(thumb.status).toBe(200);
      expect((await request(base,
        "/api/v1/sessions/s-demo/thumbs/uploads/shots/board.png",
        { headers: { "if-none-match": `W/${thumbTag}` } })).status).toBe(304);
    });
  });

  it("starts frames after a watch ask made while the browser is down", async () => {
    await withDemo(async (base) => {
      const sid = "s-demo";
      const sessionSse = await openSse(
        `${base}/api/v1/sessions/${sid}/events?after=0`);
      const stopped = await postJson(base,
        `/api/v1/sessions/${sid}/browser/stop`, {});
      expect(stopped.status).toBe(200);
      const downWatch = await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: true });
      expect(downWatch.status).toBe(200);
      expect(downWatch.body.watching).toBe(true);
      expect(downWatch.body.subject).toBeNull();
      expect((await fetch(
        `${base}/api/v1/sessions/${sid}/browser/frame/1`)).status).toBe(404);
      const started = await postJson(base, `/api/v1/sessions/${sid}/browser`, {});
      expect(started.status).toBe(200);
      expect(started.body.started).toBe(true);
      expect(started.body.viewer).toBe(true);
      const events = parseEvents(await collect(sessionSse, 300));
      expect(events.map((e) => e.name))
        .toEqual(["browser_down", "browser_up", "browser_frame"]);
      const frameEv = JSON.parse(events[2].data);
      expect(frameEv.seq).toBe(1);
      expect(frameEv.url).toContain("boards.example");
      expect(frameEv.bytes).toBeGreaterThan(0);
      expect((await fetch(
        `${base}/api/v1/sessions/${sid}/browser/frame/1`)).status).toBe(200);
      await postJson(base,
        `/api/v1/sessions/${sid}/browser/watch`, { on: false });
      expect((await fetch(
        `${base}/api/v1/sessions/${sid}/browser/frame/1`)).status).toBe(404);
    });
  });

  it("parses SSE head/after queries and emits gap positions like the hub", async () => {
    await withDemo(async (base) => {
      for (const head of ["true", "yes", "1", "on"]) {
        const sse = await openSse(`${base}/api/v1/events?head=${head}`);
        expect(sse.status).toBe(200);
        await collect(sse, 60);
      }
      const badHead = await request(base, "/api/v1/events?head=abc");
      expect(badHead.status).toBe(422);
      expect(badHead.body.detail[0].loc).toEqual(["query", "head"]);
      expect(badHead.body.detail[0].type).toBe("bool_parsing");
      const negAfter = await request(base,
        "/api/v1/sessions/s-demo/events?after=-1");
      expect(negAfter.status).toBe(422);
      expect(negAfter.body.detail[0].loc).toEqual(["query", "after"]);
      expect(negAfter.body.detail[0].type).toBe("greater_than_equal");
      const plusAfter = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=%2B1`);
      expect(plusAfter.status).toBe(200);
      await collect(plusAfter, 60);
      const gapSse = await openSse(
        `${base}/api/v1/sessions/s-demo/events?after=9999`);
      const gapEvents = parseEvents(await collect(gapSse, 200));
      expect(gapEvents.map((e) => e.name)).toEqual(["gap"]);
      expect(JSON.parse(gapEvents[0].data)).toEqual({ after: 10000 });
    });
  });

});
