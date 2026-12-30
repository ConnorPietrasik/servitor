// Demo backend for the Servitor UI.
//
// Serves ui/dist (the phone UI at /, the desktop console at /desktop) plus a
// mock /api/v1 with realistic fixtures, mutable state, SSE streams and simple
// live-reply simulation. No guest, no VM, no pi process.
//
// Run standalone: node ui/demo/mock-server.mjs
// Or import startDemoServer({port}) from the screenshot script.

import { createHash } from "node:crypto";
import { readFileSync, existsSync, realpathSync, statSync } from "node:fs";
import { createServer } from "node:http";
import { join, resolve, extname, basename, sep } from "node:path";
import { fileURLToPath } from "node:url";
import {
  BOARD_NOTES, BROWSER_CDP_BASE, BROWSER_VNC_BASE,
  CONFIG_BYTES, CONFIG_FILES, GOLDEN_BYTES, GOLDEN_FILES, GUEST_STATE_ROOT,
  OLD_CONFIG_VERSION, buildFixtures, cleanHost, normText, orderedClosure,
  renderLedgerBytes, sessionCapabilitiesPayload,
} from "./fixtures.mjs";

const DIST = fileURLToPath(new URL("../dist", import.meta.url));
const DIST_ROOT = resolve(DIST);
const SAMPLE_JPEG = readFileSync(fileURLToPath(new URL("./sample-frame.jpg", import.meta.url)));

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".txt": "text/plain; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
  ".pdf": "application/pdf",
  ".csv": "text/csv",
  ".jsonl": "application/x-ndjson",
  ".sh": "text/x-shellscript",
  ".log": "text/plain",
};

// The app-wide stream's closed kind set (app/lifecycle.py GLOBAL_EVENTS),
// so a kinds view is validated like the app's rather than silently empty.
const GLOBAL_KINDS = new Set([
  "started", "released", "release_start", "respawned", "idle_killed",
  "interrupted", "drained", "spawn_fatal", "slot_quarantined",
  "new_extension", "extension_dialog", "extension_dialog_resolved",
  "agent_start", "agent_end", "browser_handoff", "agent_settled",
  "file_uploaded", "file_kept", "lib_saved", "lib_deleted", "file_deleted",
  "file_renamed", "keep_deleted", "learnings_staged", "learnings_changed",
  "session_renamed", "update_applying", "update_restarted", "gap",
]);

function hashBytes(buf) {
  return createHash("sha256").update(buf).digest("hex");
}

function sha256Hex(value) {
  const buf = typeof value === "string" ? Buffer.from(value, "utf8") : value;
  return createHash("sha256").update(buf).digest("hex");
}

function sortedValue(value) {
  if (Array.isArray(value)) return value.map(sortedValue);
  if (value && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = sortedValue(value[key]);
    return out;
  }
  return value;
}

function digest12Canonical(value) {
  return sha256Hex(JSON.stringify(sortedValue(value))).slice(0, 12);
}

function presetSha(preset) {
  return digest12Canonical({
    capabilities: preset.capabilities,
    doc: preset.doc,
    id: preset.id,
    prompt: preset.prompt,
    title: preset.title,
    tools: preset.tools,
  });
}

function grantSha(grant) {
  return digest12Canonical({
    capabilities: grant?.capabilities ?? [],
    tools: grant?.tools ?? null,
    prompt: grant?.prompt ?? null,
    browser: !!grant?.browser,
    lib: !!grant?.lib,
    preset: grant?.preset ?? null,
    catalogue_sha: grant?.catalogue_sha ?? "",
  });
}

function etagOf(obj) {
  return `"${createHash("sha256")
    .update(JSON.stringify(obj))
    .digest("hex")
    .slice(0, 32)}"`;
}

function mimeForName(name) {
  const type = MIME[extname(String(name ?? "")).toLowerCase()];
  return type ? type.split(";")[0].trim() : "application/octet-stream";
}

function sendJson(res, status, obj, headers = {}) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(body),
    ...headers,
  });
  res.end(body);
}

function matchesIfNoneMatch(req, tag) {
  const asked = req.headers["if-none-match"];
  if (typeof asked !== "string" || !asked.trim()) return false;
  const raw = asked.trim();
  if (raw === "*") return true;
  const want = tag.startsWith("W/") ? tag.slice(2) : tag;
  return raw.split(",").some((part) => {
    const p = part.trim();
    const strong = p.startsWith("W/") ? p.slice(2) : p;
    return strong === want;
  });
}

function sendEtagJson(req, res, obj) {
  const tag = etagOf(obj);
  if (matchesIfNoneMatch(req, tag)) {
    res.writeHead(304, { etag: tag });
    res.end();
    return;
  }
  sendJson(res, 200, obj, { etag: tag, "cache-control": "no-cache" });
}

function sendText(res, status, text, contentType = "text/plain; charset=utf-8", headers = {}) {
  res.writeHead(status, {
    "content-type": contentType,
    "content-length": Buffer.byteLength(text),
    ...headers,
  });
  res.end(text);
}

function sendBuffer(res, status, buf, headers = {}) {
  res.writeHead(status, {
    "content-type": "application/octet-stream",
    "content-length": buf.length,
    ...headers,
  });
  res.end(buf);
}

let CRC_TABLE = null;
function crc32(buf) {
  if (!CRC_TABLE) {
    CRC_TABLE = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let j = 0; j < 8; j++) c = (c >>> 1) ^ (c & 1 ? 0xedb88320 : 0);
      CRC_TABLE[i] = c >>> 0;
    }
  }
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i++) crc = CRC_TABLE[(crc ^ buf[i]) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

// A tiny stored ZIP (no compression): enough for the demo's archive links to
// download a real archive instead of a 501 JSON body.
function makeZip(entries) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  const dosTime = 0;
  const dosDate = 0x0021; // 1980-01-01
  for (const entry of entries) {
    const nameBuf = Buffer.from(entry.name, "utf8");
    const dataBuf = Buffer.isBuffer(entry.data) ? entry.data : Buffer.from(entry.data, "utf8");
    const crc = crc32(dataBuf);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(0, 6);
    local.writeUInt16LE(0, 8);
    local.writeUInt16LE(dosTime, 10);
    local.writeUInt16LE(dosDate, 12);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(dataBuf.length, 18);
    local.writeUInt32LE(dataBuf.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    local.writeUInt16LE(0, 28);
    locals.push(local, nameBuf, dataBuf);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(0, 8);
    central.writeUInt16LE(0, 10);
    central.writeUInt16LE(dosTime, 12);
    central.writeUInt16LE(dosDate, 14);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(dataBuf.length, 20);
    central.writeUInt32LE(dataBuf.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt16LE(0, 30);
    central.writeUInt16LE(0, 32);
    central.writeUInt16LE(0, 34);
    central.writeUInt16LE(0, 36);
    central.writeUInt32LE(offset, 42);
    centrals.push(central, nameBuf);
    offset += local.length + nameBuf.length + dataBuf.length;
  }
  const centralBuf = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(0, 4);
  end.writeUInt16LE(0, 6);
  end.writeUInt16LE(entries.length, 8);
  end.writeUInt16LE(entries.length, 10);
  end.writeUInt32LE(centralBuf.length, 12);
  end.writeUInt32LE(offset, 16);
  end.writeUInt16LE(0, 20);
  return Buffer.concat([...locals, centralBuf, end]);
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return Buffer.concat(chunks);
}

function fieldErr(type, loc, msg, input, ctx) {
  const out = { type, loc, msg, input };
  if (ctx !== undefined) out.ctx = ctx;
  return out;
}
function validationError(res, errors) {
  sendJson(res, 422, { detail: errors });
  return false;
}
function missingErr(field, input, prefix = ["body"]) {
  return fieldErr("missing", [...prefix, field], "Field required", input);
}
function stringErr(field, input, idx = null, prefix = ["body"]) {
  const loc = [...prefix, field];
  if (idx !== null) loc.push(idx);
  return fieldErr("string_type", loc, "Input should be a valid string", input);
}
function listErr(field, input, prefix = ["body"]) {
  return fieldErr("list_type", [...prefix, field], "Input should be a valid list", input);
}
function boolErr(field, input, prefix = ["body"]) {
  if (typeof input === "string"
    || (typeof input === "number" && Number.isInteger(input))) {
    return fieldErr("bool_parsing", [...prefix, field],
      "Input should be a valid boolean, unable to interpret input", input);
  }
  return fieldErr("bool_type", [...prefix, field],
    "Input should be a valid boolean", input);
}
function parseBoolInput(value) {
  if (typeof value === "boolean") return { ok: true, value };
  if (typeof value === "number" && Number.isInteger(value)
    && (value === 0 || value === 1)) return { ok: true, value: value === 1 };
  if (typeof value === "string") {
    const s = value.toLowerCase();
    if (["true", "1", "yes", "on"].includes(s)) return { ok: true, value: true };
    if (["false", "0", "no", "off"].includes(s)) return { ok: true, value: false };
  }
  return { ok: false };
}
function strBodyField(body, field, required, nullable, errors) {
  const v = body[field];
  if (v === undefined) {
    if (required) errors.push(missingErr(field, body));
    else if (nullable) return null;
    return undefined;
  }
  if (nullable && v === null) return null;
  if (typeof v !== "string") {
    errors.push(stringErr(field, v));
    return undefined;
  }
  return v;
}
function listStrBodyFieldNullable(body, field, errors) {
  const v = body[field];
  if (v === undefined || v === null) return null;
  if (!Array.isArray(v)) {
    errors.push(listErr(field, v));
    return undefined;
  }
  const out = [];
  for (let i = 0; i < v.length; i++) {
    if (typeof v[i] !== "string") {
      errors.push(stringErr(field, v[i], i));
    } else {
      out.push(v[i]);
    }
  }
  return out;
}
function listStrBodyField(body, field, errors) {
  const v = body[field];
  if (v === undefined) {
    errors.push(missingErr(field, body));
    return undefined;
  }
  if (!Array.isArray(v)) {
    errors.push(listErr(field, v));
    return undefined;
  }
  const out = [];
  for (let i = 0; i < v.length; i++) {
    if (typeof v[i] !== "string") {
      errors.push(stringErr(field, v[i], i));
    } else {
      out.push(v[i]);
    }
  }
  return out;
}
function boolBodyField(body, field, defaultValue, errors, nullable = false) {
  const v = body[field];
  if (v === undefined) return defaultValue;
  if (nullable && v === null) return null;
  const parsed = parseBoolInput(v);
  if (!parsed.ok) {
    errors.push(boolErr(field, v));
    return undefined;
  }
  return parsed.value;
}
function intBodyField(body, field, min, max, errors) {
  const v = body[field];
  if (v === undefined || v === null) return null;
  let n;
  if (typeof v === "boolean") {
    n = v ? 1 : 0;
  } else if (typeof v === "number") {
    if (!Number.isInteger(v)) {
      errors.push(fieldErr(
        "int_from_float", ["body", field],
        "Input should be a valid integer, got a number with a fractional part", v,
      ));
      return undefined;
    }
    n = v;
  } else if (typeof v === "string") {
    const t = v.trim();
    if (!/^[+-]?\d+$/.test(t)) {
      errors.push(fieldErr(
        "int_parsing", ["body", field],
        "Input should be a valid integer, unable to parse string as an integer", v,
      ));
      return undefined;
    }
    n = Number(t);
  } else {
    errors.push(fieldErr(
      "int_type", ["body", field], "Input should be a valid integer", v,
    ));
    return undefined;
  }
  if (min !== undefined && n < min) {
    errors.push(fieldErr(
      "greater_than_equal", ["body", field],
      `Input should be greater than or equal to ${min}`, v, { ge: min },
    ));
    return undefined;
  }
  if (max !== undefined && n > max) {
    errors.push(fieldErr(
      "less_than_equal", ["body", field],
      `Input should be less than or equal to ${max}`, v, { le: max },
    ));
    return undefined;
  }
  return n;
}
function queryInt(raw, field, min) {
  const errors = [];
  if (raw === null) {
    errors.push(missingErr(field, null, ["query"]));
    return { errors };
  }
  const t = String(raw).trim();
  if (!/^[+-]?\d+$/.test(t)) {
    errors.push(fieldErr(
      "int_parsing", ["query", field],
      "Input should be a valid integer, unable to parse string as an integer", raw,
    ));
    return { errors };
  }
  const n = Number(t);
  if (min !== undefined && n < min) {
    errors.push(fieldErr(
      "greater_than_equal", ["query", field],
      `Input should be greater than or equal to ${min}`, raw, { ge: min },
    ));
    return { errors };
  }
  return { value: n };
}
function queryBool(raw, field) {
  const errors = [];
  if (raw === null) return { value: false };
  const parsed = parseBoolInput(String(raw));
  if (!parsed.ok) {
    errors.push(fieldErr(
      "bool_parsing", ["query", field],
      "Input should be a valid boolean, unable to interpret input", raw,
    ));
    return { errors };
  }
  return { value: parsed.value };
}
async function readJsonBody(req) {
  const raw = await readBody(req);
  if (!raw.length) {
    throw {
      status: 422,
      detail: [fieldErr("missing", ["body"], "Field required", null)],
    };
  }
  let parsed;
  try {
    parsed = JSON.parse(raw.toString("utf8"));
  } catch (e) {
    throw {
      status: 422,
      detail: [fieldErr(
        "json_invalid", ["body", 1], "JSON decode error", {},
        { error: String(e.message ?? e) },
      )],
    };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw {
      status: 422,
      detail: [fieldErr(
        "model_attributes_type", ["body"],
        "Input should be a valid dictionary or object to extract fields from",
        parsed,
      )],
    };
  }
  return parsed;
}

function decodeCapture(s) {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

/** app/delivery/store.py _safe_relpath for a free-text name: separators
  collapse, leading dots strip, all-dot components and NUL are refused. */
function safeRelpath(name) {
  const raw = String(name ?? "");
  if (raw.includes("\x00")) throw new Error(`unsafe upload path: '${raw}'`);
  const parts = [];
  for (const component of raw.replace(/\\/g, "/").split("/")) {
    if (!component) continue;
    const c = component.trim().replace(/^\.+/, "");
    if (!c) throw new Error(`unsafe upload path: '${raw}'`);
    parts.push(c);
  }
  if (!parts.length) throw new Error(`unsafe upload path: '${raw}'`);
  return parts.join("/");
}

/** app/delivery/store.py _outbox_target: strips edge separators, refuses
  NUL and empty/dot/dotdot components; dot-file names are allowed. */
function safeOutboxRel(to) {
  const raw = String(to ?? "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  if (String(to ?? "").includes("\x00")) {
    throw new Error(`unsafe destination: '${String(to ?? "")}'`);
  }
  const parts = raw.split("/");
  if (!raw || parts.some((p) => p === "" || p === "." || p === "..")) {
    throw new Error(`unsafe destination: '${String(to ?? "")}'`);
  }
  return parts.join("/");
}

/** app/delivery/service.py _free_names: x.csv -> x.1.csv preserving the
  parent folder; the last component's first dot splits stem/extension. */
function freePath(wanted, taken) {
  if (!taken.has(wanted)) return wanted;
  const idx = wanted.lastIndexOf("/");
  const parent = idx >= 0 ? wanted.slice(0, idx) : "";
  const base = idx >= 0 ? wanted.slice(idx + 1) : wanted;
  const dot = base.indexOf(".");
  const stem = dot >= 0 ? base.slice(0, dot) : base;
  const ext = dot >= 0 ? base.slice(dot + 1) : "";
  for (let i = 1; i < 100000; i++) {
    const candBase = dot >= 0 ? `${stem}.${i}.${ext}` : `${base}.${i}`;
    const cand = parent ? `${parent}/${candBase}` : candBase;
    if (!taken.has(cand)) return cand;
  }
  throw new Error(`no free name for '${wanted}'`);
}

/** app/delivery/service.py Delivery.rename prefix rules: a bare name stays in
  the source area, uploads/<path> or outbox/<path> names its own area, a
  leading slash must name the source area, the other area is refused. */
function renameRel(to, kind) {
  const raw = String(to ?? "").replace(/\\/g, "/");
  const stripped = raw.replace(/^\/+|\/+$/g, "");
  const first = stripped.split("/")[0];
  if (raw.startsWith("/") && first !== kind) {
    throw new Error(`an absolute 'to' must be in the source's own area (${kind}): '${stripped}'`);
  }
  let dst = stripped;
  if (!["uploads", "outbox"].includes(first)) dst = `${kind}/${dst}`;
  const parts = dst.split("/");
  const dKind = parts[0];
  const dRel = parts.slice(1).join("/");
  if (dKind !== kind || !["uploads", "outbox"].includes(dKind) || !dRel) {
    throw new Error(
      "rename takes a bare name or path (the source's own area), or "
      + "'uploads/<path>' / 'outbox/<path>', both sides in the same area",
    );
  }
  return dRel;
}

function parseWant(url, allowThink = true) {
  const want = [];
  for (const raw of url.searchParams.getAll("want")) {
    const w = String(raw ?? "");
    if (!w) continue; // a blank entry asks for nothing
    if (["thinking", "tools", "compaction"].includes(w)) {
      if (!want.includes(w)) want.push(w);
      continue;
    }
    if (w === "tool:") return { error: "tool:<call> names nothing" };
    if (w === "think:") return { error: "think:<message> names nothing" };
    if (w.startsWith("tool:")) {
      if (!want.includes(w)) want.push(w);
      continue;
    }
    if (w.startsWith("think:")) {
      if (!allowThink) {
        return {
          error:
            "think:<entryId> names a message and a frame carries no message id — only /messages honors one",
        };
      }
      if (!want.includes(w)) want.push(w);
      continue;
    }
    return {
      error:
        `unknown content category: ${w} — one ?want= per entry, a call is tool:<id> and a message is think:<id>`,
    };
  }
  return { want, set: new Set(want) };
}

const HEAVY_TYPES = new Set([
  "message_start", "message_update", "message_end", "turn_end", "agent_end",
  "tool_execution_start", "tool_execution_update", "tool_execution_end",
  "compaction_end",
]);
const DROP_SUBTYPES = new Set(["thinking_delta", "toolcall_delta"]);
const CATS = ["thinking", "tools", "compaction"];
const RESULT_KEYS = ["result", "partialResult", "content"];

function pyLen(value) {
  if (typeof value === "string") return [...value].length;
  return [...JSON.stringify(value)].length;
}

function truthyBody(value) {
  if (typeof value === "string") return value.length > 0;
  if (Array.isArray(value)) return value.length > 0;
  if (value && typeof value === "object") return Object.keys(value).length > 0;
  return Boolean(value);
}

function resultText(value) {
  const content = value && typeof value === "object" && !Array.isArray(value)
    ? value.content : value;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content.filter((p) =>
      p && typeof p === "object" && p.type === "text" && typeof p.text === "string")
      .map((p) => p.text).join("");
  }
  return null;
}

function resultSize(key, value) {
  if (RESULT_KEYS.includes(key)) {
    const text = resultText(value);
    if (text !== null) return pyLen(text);
  }
  return pyLen(value);
}

function imagesOf(value) {
  let nodes = value && typeof value === "object" && !Array.isArray(value)
    ? value.content : value;
  if (nodes && typeof nodes === "object" && !Array.isArray(nodes)) nodes = [nodes];
  if (!Array.isArray(nodes)) return [];
  const out = [];
  for (const p of nodes) {
    if (p && typeof p === "object" && p.type === "image"
      && typeof p.data === "string" && p.data) {
      out.push([String(p.mimeType || "application/octet-stream"), p.data]);
    }
  }
  return out;
}

function imageMeters(value) {
  return imagesOf(value).map(([mime, data]) => ({
    mime,
    bytes: Math.max(0, Math.floor(data.length / 4) * 3
      - (data.match(/=/g)?.length ?? 0)),
  }));
}

function ownerOf(node, inherited) {
  const tid = node.toolCallId;
  if (typeof tid === "string" && tid) return tid;
  if (node.type === "toolCall"
    || (typeof node.id === "string"
      && node.arguments && typeof node.arguments === "object")) {
    const cid = node.id;
    if (typeof cid === "string" && cid) return cid;
  }
  return inherited;
}

/** app/api/content.py _walk: classify heavy bodies, collect `(category, call)`
  pairs, and with drop=true return the projected copy. */
function walkProject(node, keeps, drop, call = null, pairs = null) {
  pairs = pairs ?? new Set();
  if (Array.isArray(node)) {
    const out = [];
    for (const item of node) {
      const child = walkProject(item, keeps, drop, call, pairs);
      if (drop) out.push(child);
    }
    return drop ? out : node;
  }
  if (!node || typeof node !== "object") return node;
  const nextCall = ownerOf(node, call);
  const stype = typeof node.type === "string" ? node.type : null;
  const role = typeof node.role === "string" ? node.role : null;
  const out = drop ? {} : node;
  for (const [key, value] of Object.entries(node)) {
    let cat = null;
    if (key === "thinking" || key === "thinkingSignature") {
      cat = "thinking";
    } else if (["result", "partialResult", "args", "arguments"].includes(key)) {
      cat = (key === "result" && stype === "compaction_end") ? null : "tools";
    } else if ((key === "delta" || key === "content") && stype) {
      if (stype === "thinking_delta" || stype === "thinking_end") cat = "thinking";
      else if (stype === "toolcall_delta" || stype === "toolcall_end") cat = "tools";
    } else if (key === "content" && role === "toolResult") {
      cat = "tools";
    } else if (key === "summary") {
      cat = "compaction";
    }
    if (cat !== null) {
      if (truthyBody(value)) {
        pairs.add(`${cat}\0${nextCall ?? ""}`);
        if (keeps && !keeps(cat, nextCall)) {
          if (drop) {
            if (key === "thinkingSignature") {
              out[key] = "";
              continue;
            }
            out[key] = typeof value === "string" ? "" : {};
            if (cat === "tools") {
              const meters = imageMeters(value);
              if (meters.length) {
                out.images = meters;
                out.images_omitted = true;
              }
            }
            if (RESULT_KEYS.includes(key) && !resultText(value)) continue;
            out[`${key}_chars`] = resultSize(key, value);
            out[`${key}_omitted`] = true;
            continue;
          }
        }
      }
      if (drop) out[key] = value;
      continue;
    }
    const child = walkProject(value, keeps, drop, nextCall, pairs);
    if (drop) out[key] = child;
  }
  return drop ? out : node;
}

function heavyOf(record, name) {
  if (!record || typeof record !== "object" || Array.isArray(record)) return null;
  const rtype = typeof record.type === "string" ? record.type : null;
  if (!rtype || !HEAVY_TYPES.has(rtype)) return null;
  const pairs = new Set();
  walkProject(record, null, false, null, pairs);
  if (!pairs.size) return null;
  const whole = ["message", "messages", "toolResults"]
    .some((k) => Object.prototype.hasOwnProperty.call(record, k));
  const sub = rtype === "message_update"
    ? record.assistantMessageEvent : null;
  const droppable = !whole && (rtype === "tool_execution_update"
    || (sub && typeof sub === "object"
      && typeof sub.type === "string" && DROP_SUBTYPES.has(sub.type)));
  return { pairs, droppable };
}

function keepsFor(wantSet) {
  const cats = new Set([...wantSet].filter((w) => CATS.includes(w)));
  const calls = new Set([...wantSet].filter((w) => w.startsWith("tool:"))
    .map((w) => w.slice(5)));
  return (cat, call) => {
    if (cat !== "tools") return cats.has(cat);
    return cats.has("tools") || (call !== null && calls.has(call));
  };
}

function projectStreamEvent(name, data, wantSet) {
  const record = data ?? {};
  const heavy = heavyOf(record, name);
  if (!heavy) return record;
  const keeps = keepsFor(wantSet);
  const kept = [...heavy.pairs].filter((pair) => {
    const sep = pair.indexOf("\0");
    const cat = pair.slice(0, sep);
    const call = pair.slice(sep + 1) || null;
    return keeps(cat, call);
  });
  if (!kept.length && heavy.droppable) return null;
  if (kept.length === heavy.pairs.size) return record;
  return walkProject(record, keeps, true, null, null);
}

function validatePromptSteerBody(body) {
  const errors = [];
  const text = strBodyField(body, "text", true, false, errors);
  return { errors, text };
}
function validateStableBody(body) {
  const errors = [];
  const stable = boolBodyField(body, "stable", true, errors);
  return { errors, stable };
}
function validateReleaseBody(body) {
  const errors = [];
  let reason = strBodyField(body, "reason", false, false, errors);
  if (reason === undefined) reason = "user close";
  return { errors, reason };
}
function validateDialogAnswerBody(body) {
  const errors = [];
  const value = strBodyField(body, "value", false, true, errors);
  const confirmed = boolBodyField(body, "confirmed", null, errors, true);
  const cancelled = boolBodyField(body, "cancelled", false, errors);
  return { errors, value, confirmed, cancelled };
}
function validateForkBody(body) {
  const errors = [];
  const entryId = strBodyField(body, "entry_id", true, false, errors);
  return { errors, entryId };
}
function validateModelBody(body) {
  const errors = [];
  const provider = strBodyField(body, "provider", true, false, errors);
  const modelId = strBodyField(body, "modelId", true, false, errors);
  return { errors, provider, modelId };
}
function validateNameBody(body) {
  const errors = [];
  const name = strBodyField(body, "name", true, false, errors);
  return { errors, name };
}
function validateBrowserHandoffBody(body) {
  const errors = [];
  const note = strBodyField(body, "note", false, true, errors);
  return { errors, note };
}
function validateBrowserResizeBody(body) {
  const errors = [];
  const width = intBodyField(body, "width", 320, 2560, errors);
  const height = intBodyField(body, "height", 240, 1440, errors);
  const maximized = boolBodyField(body, "maximized", false, errors);
  if (!errors.length) {
    if (maximized) {
      if (width !== null || height !== null) {
        errors.push(fieldErr(
          "value_error", ["body"],
          "Value error, maximized takes no width/height", body, { error: {} },
        ));
      }
    } else if (width === null || height === null) {
      errors.push(fieldErr(
        "value_error", ["body"],
        "Value error, a resize needs both width and height (or maximized)",
        body, { error: {} },
      ));
    }
  }
  return { errors, width, height, maximized };
}
function validateBrowserWatchBody(body) {
  const errors = [];
  const on = boolBodyField(body, "on", true, errors);
  return { errors, on };
}
function validatePresetBody(body) {
  const errors = [];
  const id = strBodyField(body, "id", true, false, errors);
  const title = strBodyField(body, "title", true, false, errors);
  let doc = strBodyField(body, "doc", false, false, errors);
  if (doc === undefined) doc = "";
  const capabilities = listStrBodyField(body, "capabilities", errors);
  const tools = strBodyField(body, "tools", false, true, errors);
  const prompt = strBodyField(body, "prompt", false, true, errors);
  return { errors, id, title, doc, capabilities, tools, prompt };
}
function validateStartBody(body) {
  const errors = [];
  const displayName = strBodyField(body, "display_name", false, true, errors);
  const preset = strBodyField(body, "preset", false, true, errors);
  const capabilities = listStrBodyFieldNullable(body, "capabilities", errors);
  const prompt = strBodyField(body, "prompt", false, true, errors);
  return { errors, displayName, preset, capabilities, prompt };
}
function validateKeepBody(body) {
  const errors = [];
  const path = strBodyField(body, "path", true, false, errors);
  const asName = strBodyField(body, "as_name", false, true, errors);
  return { errors, path, asName };
}
function validateAttachBody(body) {
  const errors = [];
  const source = strBodyField(body, "source", true, false, errors);
  const path = strBodyField(body, "path", true, false, errors);
  const asName = strBodyField(body, "as_name", false, true, errors);
  return { errors, source, path, asName };
}
function validateRenameBody(body) {
  const errors = [];
  const to = strBodyField(body, "to", true, false, errors);
  return { errors, to };
}
function validateLearningsBody(body, hostOptional) {
  const errors = [];
  const ids = listStrBodyField(body, "ids", errors);
  let host = null;
  if (hostOptional) host = strBodyField(body, "host", false, true, errors);
  return { errors, ids, host };
}

export function startDemoServer({
  port = 0,
  host = process.env.DEMO_HOST ?? "127.0.0.1",
  distDir = null,
} = {}) {
  const distRoot = resolve(distDir ?? DIST_ROOT);
  const distPrefix = distRoot + sep;
  const state = buildFixtures();
  let sessionSeq = state.nextSessionSeq ?? 1;
  let globalSeq = 0;
  const hubSeqBySid = new Map();
  let uploadSeq = 1;
  const RING_MAX = 500;
  const globalRing = [];
  const sessionRing = new Map();
  /** @type {{ res: any, sid: string | null, kind: string, view: Set<string> | null, wantSet: Set<string> | null, hb: any }[]} */
  const streams = [];
  const staged = new Map(); // sid -> Map upload_id -> staged record
  const browserProfiles = new Map(); // slot -> durable profile (survives release)
  const configVersions = new Set(state.configVersions ?? [
    state.catalog.version,
    ...(state.oldCatalog ? [state.oldCatalog.version] : []),
  ]);
  const previousActive = state.oldCatalog?.version ?? null;
  const autonameTimers = new Map(); // sid -> scheduled namer timer
  const respawnedSids = new Set(); // sid -> respawned at least once
  const outboxSnapshots = new Map(); // sid -> Map path -> outbox row
  const sessionBytes = {};
  for (const [sid, areas] of Object.entries(state.usage.by_session ?? {})) {
    if (typeof areas.sessions === "number") sessionBytes[sid] = areas.sessions;
  }
  for (const b of state.browser.values()) {
    if (!b?.profile) continue;
    if (!browserProfiles.has(b.slot)) browserProfiles.set(b.slot, { ...b.profile });
    b.profile = browserProfiles.get(b.slot);
  }

  function ringPush(ring, ev) {
    ring.push(ev);
    if (ring.length > RING_MAX) ring.shift();
  }
  function recordEvent(sid, name, data) {
    let id;
    if (sid === null) {
      id = ++globalSeq;
      const ev = { id, name, data, sid };
      ringPush(globalRing, ev);
      return ev;
    }
    id = (hubSeqBySid.get(sid) ?? 0) + 1;
    hubSeqBySid.set(sid, id);
    const ev = { id, name, data, sid };
    if (!sessionRing.has(sid)) sessionRing.set(sid, []);
    ringPush(sessionRing.get(sid), ev);
    return ev;
  }
  function writeSse(res, ev, wantSet = null) {
    try {
      let data = ev.data;
      if (wantSet) {
        const projected = projectStreamEvent(ev.name, ev.data, wantSet);
        if (projected === null) return;
        data = projected;
      }
      res.write(`id: ${ev.id}\nevent: ${ev.name}\ndata: ${JSON.stringify(data)}\n\n`);
    } catch {
      /* socket gone */
    }
  }
  function flushClient(c) {
    c.flushing = false;
    const batch = c.pending;
    c.pending = [];
    if (!batch.length) return;
    const ring = c.kind === "global" ? globalRing : sessionRing.get(c.sid) ?? [];
    const cursor = c.cursor ?? 0;
    if (ring.length && ring[0].id > cursor + 1) {
      try {
        c.res.write(`event: gap\ndata: ${JSON.stringify({ after: cursor })}\n\n`);
      } catch {
        /* socket gone */
      }
      c.cursor = c.kind === "global"
        ? globalSeq : hubSeqBySid.get(c.sid) ?? 0;
      return;
    }
    for (const ev of batch) {
      if (c.kind === "global") {
        if (c.view && !c.view.has(ev.name)) continue;
        writeSse(c.res, ev);
      } else {
        writeSse(c.res, ev, c.wantSet);
      }
    }
    c.cursor = batch[batch.length - 1].id;
  }
  function deliverClient(c, ev) {
    c.pending.push(ev);
    if (!c.flushing) {
      c.flushing = true;
      setImmediate(() => flushClient(c));
    }
  }
  function streamEvent(sid, name, data) {
    const ev = recordEvent(sid, name, data);
    for (const c of streams) {
      if (c.kind !== "session" || c.sid !== sid) continue;
      deliverClient(c, ev);
    }
  }
  function sessionAppEvent(sid, name, detail) {
    streamEvent(sid, name, {
      detail: String(detail ?? ""), ts: Math.floor(Date.now() / 1000),
    });
  }
  function publishGlobal(name, payload) {
    const ev = recordEvent(null, name, payload);
    for (const c of streams) {
      if (c.kind !== "global") continue;
      deliverClient(c, ev);
    }
  }
  function globalAppEvent(name, sessionId, detail) {
    publishGlobal(name, {
      session_id: sessionId ?? null,
      detail: String(detail ?? ""),
      ts: Math.floor(Date.now() / 1000),
    });
  }
  function globalRunEvent(name, sessionId) {
    publishGlobal(name, {
      session_id: sessionId, ts: Math.floor(Date.now() / 1000),
    });
  }
  function openStream(req, res, kind, sid, view, url, wantSet = null) {
    const ring = kind === "global" ? globalRing : sessionRing.get(sid) ?? [];
    const latest = kind === "global" ? globalSeq : hubSeqBySid.get(sid) ?? 0;
    let resume = null;
    const header = req.headers["last-event-id"];
    if (typeof header === "string") {
      const trimmed = header.trim();
      if (!/^[+-]?\d+$/.test(trimmed)) {
        sendJson(res, 400, { detail: "bad Last-Event-ID" });
        return null;
      }
      resume = parseInt(trimmed, 10);
    }
    if (resume === null) {
      const afterRaw = url.searchParams.get("after");
      if (afterRaw !== null) {
        const q = queryInt(afterRaw, "after", 0);
        if (q.errors) {
          sendJson(res, 422, { detail: q.errors });
          return null;
        }
        resume = q.value;
      } else if (kind === "global") {
        const headRaw = url.searchParams.get("head");
        if (headRaw !== null) {
          const q = queryBool(headRaw, "head");
          if (q.errors) {
            sendJson(res, 422, { detail: q.errors });
            return null;
          }
          resume = q.value ? latest : 0;
        } else {
          resume = 0;
        }
      } else {
        resume = 0;
      }
    }
    res.writeHead(200, {
      "content-type": "text/event-stream",
      "cache-control": "no-cache",
      connection: "keep-alive",
      "x-accel-buffering": "no",
    });
    res.write("retry: 60000\n\n");
    const client = {
      res, sid, kind, view,
      wantSet: kind === "session" ? (wantSet ?? new Set()) : null,
      cursor: null,
      pending: [],
      flushing: false,
      hb: null,
    };
    streams.push(client);
    req.on("close", () => {
      if (client.hb) clearInterval(client.hb);
      const i = streams.indexOf(client);
      if (i >= 0) streams.splice(i, 1);
    });
    client.hb = setInterval(() => {
      try {
        res.write(":hb\n\n");
      } catch {
        /* socket gone */
      }
    }, 15000);
    client.hb.unref?.();
    const hubStart = Math.max(0, resume) + 1;
    const gap =
      resume > latest || (ring.length && ring[0].id > hubStart);
    if (gap) {
      try {
        res.write(`event: gap\ndata: ${JSON.stringify({ after: hubStart })}\n\n`);
      } catch {
        /* socket gone */
      }
    } else {
      for (const ev of ring) {
        if (ev.id <= resume) continue;
        if (kind === "global" && view && !view.has(ev.name)) continue;
        writeSse(res, ev, client.wantSet);
      }
    }
    client.cursor = latest;
    return client;
  }
  function findRow(sid) {
    return state.sessions.find((r) => r.id === sid) ?? null;
  }
  function ensureMaps(sid) {
    if (!state.messages.has(sid)) state.messages.set(sid, []);
    if (!state.files.has(sid)) state.files.set(sid, { outbox: [], uploads: [] });
    if (!state.browser.has(sid)) state.browser.set(sid, null);
    if (!state.dialogs.has(sid)) state.dialogs.set(sid, { dialogs: [] });
  }
  function ensureStaged(sid) {
    if (!staged.has(sid)) staged.set(sid, new Map());
    return staged.get(sid);
  }
  function freeSlot() {
    const used = new Set(state.sessions.map((s) => s.slot));
    for (let i = 1; i <= 16; i++) {
      const name = `slot${i}`;
      if (!used.has(name)) return name;
    }
    return null;
  }
  function emitBrowserFrame(sid, b) {
    if (!b || !b.up || !b.watching) return;
    b.subject = b.subject ?? {
      url: "https://boards.example/jobs/4421",
      title: "Job board — Apply",
    };
    b.frameSeq = (b.frameSeq ?? 0) + 1;
    const gen = b.frameGen ?? 1;
    streamEvent(sid, "browser_frame", {
      seq: b.frameSeq,
      gen,
      w: 320,
      h: 240,
      bytes: SAMPLE_JPEG.length,
      url: b.subject.url,
      title: b.subject.title,
    });
  }
  function refreshUsage() {
    const areas = {
      blobs: { bytes: 0, files: 0 },
      browser: { bytes: 0, files: 0 },
      config: { bytes: CONFIG_BYTES * configVersions.size,
        files: CONFIG_FILES * configVersions.size },
      inbox: { bytes: 0, files: 0 },
      keep: { bytes: 0, files: 0 },
      lib: { bytes: 0, files: 0 },
      outbox: { bytes: 0, files: 0 },
      scratch: { bytes: 0, files: 0 },
      sessions: { bytes: 0, files: 0 },
      staging: { bytes: 0, files: 0 },
    };
    const by_session = {};
    const blobs = new Map();
    let dupBytes = 0;
    const addBlob = (r) => {
      const key = `${r.sha256}|${r.size}`;
      if (!blobs.has(key)) blobs.set(key, r.size);
    };
    for (const s of state.sessions) {
      const f = state.files.get(s.id) ?? { outbox: [], uploads: [] };
      const outboxBytes = f.outbox.reduce((n, x) => n + x.size, 0);
      const uploadBytes = f.uploads.reduce((n, x) => n + x.size, 0);
      const outboxFiles = f.outbox.length;
      const uploadFiles = f.uploads.length;
      const transcriptFiles = s.session_file ? 1 : 0;
      const sessionsBytes = sessionBytes[s.id] ?? 0;
      areas.sessions.bytes += sessionsBytes;
      areas.sessions.files += transcriptFiles;
      areas.outbox.bytes += outboxBytes;
      areas.outbox.files += outboxFiles;
      for (const u of f.uploads) {
        addBlob(u);
        areas.inbox.files += 1;
        dupBytes += u.size;
      }
      const entry = { files: outboxFiles + uploadFiles + transcriptFiles };
      if (sessionsBytes) entry.sessions = sessionsBytes;
      if (outboxBytes) entry.outbox = outboxBytes;
      if (uploadBytes) entry.inbox = uploadBytes;
      const recs = staged.get(s.id);
      if (recs && recs.size) {
        let stageBytes = 0;
        let stageFiles = 0;
        for (const rec of recs.values()) {
          const meta = JSON.stringify({
            upload_id: rec.upload_id, name: rec.name,
            created: rec.created, updated: rec.updated,
          });
          stageBytes += rec.data.length + Buffer.byteLength(meta, "utf8");
          stageFiles += 2; // part + meta
        }
        areas.staging.bytes += stageBytes;
        areas.staging.files += stageFiles;
        entry.staging = stageBytes;
        entry.files += stageFiles;
      }
      by_session[s.id] = entry;
    }
    for (const r of state.kept) {
      addBlob(r);
      areas.keep.files += 1;
      dupBytes += r.size;
    }
    for (const r of state.lib) {
      areas.lib.files += 1;
      if (r.sha256) {
        addBlob(r);
        dupBytes += r.size;
      } else {
        areas.lib.bytes += r.size;
      }
    }
    areas.blobs.files = blobs.size;
    areas.blobs.bytes = [...blobs.values()].reduce((n, b) => n + b, 0);
    for (const profile of browserProfiles.values()) {
      if (profile?.exists) {
        areas.browser.bytes += profile.bytes;
        areas.browser.files += profile.files;
      }
    }
    areas.browser.bytes += GOLDEN_BYTES;
    areas.browser.files += GOLDEN_FILES;
    state.usage.areas = areas;
    state.usage.by_session = by_session;
    state.usage.shared_bytes = dupBytes;
    state.usage.loose_bytes = 0;
    state.usage.at = Math.floor(Date.now() / 1000);
    state.usage.gc_idle_days = 14;
  }

  function clearAutonameTimer(sid) {
    const timer = autonameTimers.get(sid);
    if (timer) {
      clearTimeout(timer);
      autonameTimers.delete(sid);
    }
  }

  function retireHandoffState(sid) {
    const row = findRow(sid);
    const b = state.browser.get(sid);
    if (row) row.browser_handoff = null;
    if (b) b.handoff = null;
    sessionAppEvent(sid, "browser_handoff", "cleared");
    globalAppEvent("browser_handoff", sid, "cleared");
    if (row && !row.live_process && b && b.up) {
      const stopped = b.processes ?? 0;
      b.up = false;
      b.cdp = { answering: false, browser: null };
      b.window = null;
      b.screen = null;
      b.vnc_port_open = false;
      b.xvfb_socket = false;
      b.processes = 0;
      b.problems = ["no browser answering on its CDP port"];
      sessionAppEvent(sid, "browser_down",
        `${stopped} process(es) signalled`);
    }
  }

  function releaseSessionById(sid, reason = "user close") {
    const row = findRow(sid);
    if (!row) return null;
    sessionAppEvent(sid, "release_start", reason);
    globalAppEvent("release_start", sid, reason);
    const f = state.files.get(sid);
    const recs = staged.get(sid);
    const sweptPaths = (f?.outbox.length ?? 0) + (f?.uploads.length ?? 0)
      + (recs?.size ?? 0) + (row.session_file ? 1 : 0);
    clearAutonameTimer(sid);
    state.sessions = state.sessions.filter((r) => r.id !== sid);
    state.messages.delete(sid);
    state.files.delete(sid);
    state.browser.delete(sid);
    state.dialogs.delete(sid);
    state.sessionCapabilities.delete(sid);
    staged.delete(sid);
    outboxSnapshots.delete(sid);
    respawnedSids.delete(sid);
    delete sessionBytes[sid];
    const pinned = new Set([state.catalog.version]);
    if (previousActive) pinned.add(previousActive);
    for (const s of state.sessions) pinned.add(s.config_version);
    const pruned = [...configVersions].filter((v) => !pinned.has(v));
    for (const v of pruned) configVersions.delete(v);
    const got = recomputeLearnings();
    updateSessionsPendingCounts(got.pendingBySid);
    refreshUsage();
    const detail = `swept ${sweptPaths} paths`;
    sessionAppEvent(sid, "released", detail);
    globalAppEvent("released", sid, detail);
    return {
      released: true, quarantined: false, errors: [], config_pruned: pruned,
    };
  }

  function releaseOldestForPressure() {
    const owned = new Set(Array.from({ length: 16 }, (_, i) => `slot${i + 1}`));
    const candidates = state.sessions
      .filter((r) => (r.state === "allocated" || r.state === "live")
        && owned.has(r.slot) && !r.stable && !r.busy)
      .sort((a, b) => (a.last_activity ?? 0) - (b.last_activity ?? 0));
    if (!candidates.length) return false;
    return !!releaseSessionById(candidates[0].id, "slot pressure")?.released;
  }

  function sessionWatchers(sid) {
    return streams.filter((c) => c.kind === "session" && c.sid === sid).length;
  }

  function outboxDeltaFor(sid) {
    const cur = state.files.get(sid)?.outbox ?? [];
    const prev = outboxSnapshots.get(sid);
    const curMap = new Map(cur.map((f) => [f.path, f]));
    if (!prev) {
      outboxSnapshots.set(sid, curMap);
      return null;
    }
    const added = [];
    const changed = [];
    const removed = [];
    for (const f of cur) {
      const old = prev.get(f.path);
      if (!old) {
        added.push({ ...f });
        continue;
      }
      if (old.size !== f.size || old.mtime !== f.mtime
        || old.sha256 !== f.sha256 || old.mime !== f.mime
        || old.stable !== f.stable) {
        changed.push({ ...f });
      }
    }
    for (const path of prev.keys()) {
      if (!curMap.has(path)) removed.push(path);
    }
    outboxSnapshots.set(sid, curMap);
    if (!added.length && !changed.length && !removed.length) return null;
    return { added, changed, removed, at: Math.floor(Date.now() / 1000) };
  }

  function browserPorts(slot) {
    const index = Number(/^slot(\d+)$/.exec(slot)?.[1] ?? 0);
    return { index, cdpPort: BROWSER_CDP_BASE + index, vncPort: BROWSER_VNC_BASE + index };
  }

  function noBrowserStatus(row) {
    const { index, cdpPort, vncPort } = browserPorts(row.slot);
    const profile = browserProfiles.get(row.slot) ?? {
      path: `${GUEST_STATE_ROOT}/browser/${row.slot}/profile`,
      exists: false, files: 0, bytes: 0, age_days: null, durable: true,
    };
    const golden = {
      path: `${GUEST_STATE_ROOT}/browser/golden`,
      exists: true, entries: 6, mode: 448, owner: "browser",
    };
    return {
      session_id: row.id,
      wanted: false,
      up: false,
      slot: row.slot,
      display: index,
      cdp_port: cdpPort,
      vnc_port: vncPort,
      cdp_url: `http://127.0.0.1:${cdpPort}`,
      cdp: { answering: false, browser: null },
      window: null,
      screen: null,
      vnc_port_open: false,
      xvfb_socket: false,
      processes: 0,
      profile,
      golden,
      log: `${GUEST_STATE_ROOT}/browser/${row.slot}/browser.log`,
      handoff: row.browser_handoff ?? null,
      watching: false,
      subject: null,
      problems: [],
    };
  }

  function retireHandoffAfterRemoval(sid) {
    const r = findRow(sid);
    if (!r || !r.browser || r.browser_handoff === null
      || r.browser_handoff === undefined) return;
    const outbox = state.files.get(sid)?.outbox ?? [];
    if (outbox.some((x) => x.path === "HANDOFF.md")) return;
    retireHandoffState(sid);
  }

  function catalogForRow(row) {
    if (!row) return state.catalog;
    if (row.config_version === state.catalog.version) return state.catalog;
    if (state.oldCatalog && row.config_version === state.oldCatalog.version) return state.oldCatalog;
    return null;
  }

  function distinctiveTokens(verified) {
    const re = /[.#][A-Za-z][A-Za-z0-9_\-]{4,}|__[A-Za-z][A-Za-z0-9]{3,}|rcf\d+|['\"`][^'\"`\s]{5,}['\"`]|\b[A-Za-z]+ProfileFields\.\w+/g;
    const out = [];
    for (const match of String(verified ?? "").matchAll(re)) {
      const t = normText(match[0].replace(/^['\"`]|['\"`]$/g, ""));
      if (t && !out.includes(t)) out.push(t);
    }
    return out;
  }

  function overlapWith(entry, name, text) {
    const hay = normText(text);
    for (const t of distinctiveTokens(entry.verified)) {
      const count = hay.split(t).length - 1;
      if (count > 0 && count <= 3) return `${name} (${t})`;
    }
    return null;
  }

  function recomputeLearnings() {
    const l = state.learnings;
    const live = new Set(state.sessions.map((s) => s.id));
    const pendingBySid = {};
    const where = {};
    for (const [host, rows] of Object.entries(l.installed)) {
      for (const e of rows) where[e.id] = host;
    }
    for (const r of l.learnings) {
      if (r.status === "pending") {
        pendingBySid[r.sid] = (pendingBySid[r.sid] ?? 0) + 1;
        const entries = l.installed[r.host] ?? [];
        delete r.already;
        delete r.duplicate_of;
        delete r.known_from;
        if (where[r.id]) {
          r.already = where[r.id];
        } else {
          const near = entries.find((e) => normText(e.verified) === normText(r.verified));
          if (near) {
            r.duplicate_of = near.id;
          } else {
            const known = overlapWith(r, "ats.md", BOARD_NOTES);
            if (known) r.known_from = known;
          }
        }
      } else {
        delete r.already;
        delete r.duplicate_of;
        delete r.known_from;
      }
      r.session_live = live.has(r.sid);
    }
    l.counts = {
      pending: l.learnings.filter((r) => r.status === "pending").length,
      accepted: l.learnings.filter((r) => r.status === "accepted").length,
      rejected: l.learnings.filter((r) => r.status === "rejected").length,
    };
    return { pendingBySid, counts: l.counts };
  }

  function updateSessionsPendingCounts(pendingBySid) {
    for (const s of state.sessions) {
      s.learnings_pending = pendingBySid[s.id] ?? 0;
    }
  }

  function emitLearningsChanged(action) {
    const got = recomputeLearnings();
    updateSessionsPendingCounts(got.pendingBySid);
    globalAppEvent("learnings_changed", null,
      JSON.stringify({
        action,
        total: got.counts.pending,
        sessions: got.pendingBySid,
      }));
    refreshUsage();
  }

  function libLedgerRow(rel) {
    return state.lib.find((r) => r.path === rel) ?? null;
  }

  function writeLibLedger(host, entries, prevSize) {
    const rel = `jobs/apply/learnings/${host}.jsonl`;
    const idx = state.lib.findIndex((r) => r.path === rel);
    if (entries.length === 0) {
      if (idx >= 0) state.lib.splice(idx, 1);
      return { path: rel, entries: 0, wrote: false, freed: prevSize };
    }
    const blob = renderLedgerBytes(entries);
    const sha256 = hashBytes(blob);
    const size = blob.length;
    const mtime = Math.floor(Date.now() / 1000);
    const row = { path: rel, size, mtime, sha256, mime: "application/x-ndjson" };
    if (idx >= 0) state.lib[idx] = row;
    else state.lib.push(row);
    return {
      path: rel,
      entries: entries.length,
      wrote: true,
      sha256,
      size,
      freed: Math.max(prevSize - size, 0),
    };
  }

  function ledgerSize(host, entries) {
    const rel = `jobs/apply/learnings/${host}.jsonl`;
    return libLedgerRow(rel)?.size ?? renderLedgerBytes(entries).length;
  }

  function learningIds(raw) {
    if (!Array.isArray(raw)) return { error: "ids is empty" };
    const ids = [];
    for (const i of raw) {
      if (typeof i !== "string" || !/^[0-9a-f]{12}$/.test(i)) {
        return { error: `not a learning id: '${String(i).slice(0, 40)}'` };
      }
      if (!ids.includes(i)) ids.push(i);
    }
    if (!ids.length) return { error: "ids is empty" };
    return { ids };
  }

  function learningHost(raw) {
    if (raw === undefined || raw === null) return { host: null };
    const h = cleanHost(raw);
    if (!h) return { error: "the host to file under is not a host" };
    return { host: h };
  }

  function settleName(raw) {
    const s = String(raw ?? "")
      .replace(/[\x00-\x1f\x7f]/g, " ")
      .split(/\s+/)
      .filter(Boolean)
      .join(" ");
    if (!s) return { error: "the name is empty" };
    if ([...s].length > 80) return { error: "the name is longer than 80 characters" };
    return { name: s };
  }

  function projectMessages(sid, want) {
    const list = state.messages.get(sid) ?? [];
    const cats = new Set(want.filter((w) => CATS.includes(w)));
    const calls = new Set(want.filter((w) => w.startsWith("tool:"))
      .map((w) => w.slice(5)));
    const msgs = new Set(want.filter((w) => w.startsWith("think:"))
      .map((w) => w.slice(6)));
    const out = [];
    for (const m of list) {
      const copy = JSON.parse(JSON.stringify(m));
      if (copy.role === "compaction") {
        if (!cats.has("compaction") && truthyBody(copy.summary)) {
          copy.summary_chars = pyLen(copy.summary);
          copy.summary = "";
          copy.summary_omitted = true;
        }
        out.push(copy);
        continue;
      }
      const namedMsg = typeof copy.id === "string" && msgs.has(copy.id);
      if (!cats.has("thinking") && !namedMsg && truthyBody(copy.thinking)) {
        copy.thinking_chars = pyLen(copy.thinking);
        copy.thinking = "";
        copy.thinking_omitted = true;
        copy.thinking_signature = "";
      }
      const own = copy.tool_call_id;
      const keepResult = cats.has("tools")
        || (typeof own === "string" && calls.has(own));
      if (!keepResult) {
        if (truthyBody(copy.result)) {
          copy.result_chars = pyLen(copy.result);
          copy.result = "";
          copy.result_omitted = true;
        }
        if (copy.role === "tool_result" && truthyBody(copy.text)) copy.text = "";
        if (Array.isArray(copy.images) && copy.images.length) {
          copy.images = copy.images
            .filter((r) => r && typeof r === "object")
            .map((r) => ({
              mime: String(r.mime || "application/octet-stream"),
              bytes: Number(r.bytes ?? 0),
            }));
          copy.images_omitted = true;
        }
      }
      if (!cats.has("tools") && Array.isArray(copy.tool_calls)) {
        copy.tool_calls = copy.tool_calls.map((tc) => {
          if (!tc || typeof tc !== "object" || !truthyBody(tc.arguments)) return tc;
          if (typeof tc.id === "string" && calls.has(tc.id)) return tc;
          const t = { ...tc };
          t.arguments_chars = pyLen(tc.arguments);
          t.arguments = {};
          t.arguments_omitted = true;
          return t;
        });
      }
      out.push(copy);
    }
    return {
      leaf_id: out.length ? out[out.length - 1].id : null,
      cursor: hubSeqBySid.get(sid) ?? 0,
      messages: out,
      model: findRow(sid)?.model ?? null,
    };
  }

  function broadcastAssistantReply(sid, text) {
    const row = findRow(sid);
    const now = Math.floor(Date.now() / 1000);
    ensureMaps(sid);
    const msgs = state.messages.get(sid) ?? [];
    const reply = `Demo reply: "${text}" — sample output from the mock server.`;
    const reasoning =
      "Demo reasoning: inspecting the request before answering.";
    const uid = `demo-u-${sessionSeq}`;
    const aid = `demo-a-${sessionSeq}`;
    msgs.push({
      id: uid,
      parent_id: null,
      timestamp: new Date().toISOString(),
      role: "user",
      text,
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
    });
    msgs.push({
      id: aid,
      parent_id: null,
      timestamp: new Date().toISOString(),
      role: "assistant",
      text: reply,
      thinking: reasoning,
      thinking_signature: "",
      tool_calls: [],
      blocks: [
        { kind: "thinking", chars: pyLen(reasoning) },
        { kind: "text", chars: pyLen(reply) },
      ],
    });
    sessionSeq += 1;
    if (row) {
      if (!row.live_process) {
        row.live_process = true;
        row.state = "live";
        respawnedSids.add(sid);
        const cat = catalogForRow(row);
        if (!row.model && cat?.default) {
          const def = cat.default;
          row.model = { provider: def.provider, modelId: def.id, name: def.name };
        }
        sessionAppEvent(sid, "respawned", "transcript intact");
        globalAppEvent("respawned", sid, "transcript intact");
      }
      row.busy = true;
      row.last_activity = now;
    }
    streamEvent(sid, "agent_start", { type: "agent_start" });
    globalRunEvent("agent_start", sid);
    streamEvent(sid, "message_start", { type: "message_start",
      message: { role: "user", content: text } });
    streamEvent(sid, "message_start", { type: "message_start",
      message: { role: "assistant" } });
    streamEvent(sid, "message_update", { type: "message_update",
      assistantMessageEvent: { type: "thinking_start", contentIndex: 1 },
    });
    streamEvent(sid, "message_update", { type: "message_update",
      assistantMessageEvent: { type: "thinking_delta", delta: reasoning,
        contentIndex: 1 },
    });
    streamEvent(sid, "message_update", { type: "message_update",
      assistantMessageEvent: { type: "thinking_end", content: reasoning,
        contentIndex: 1 },
    });
    streamEvent(sid, "tool_execution_start", { type: "tool_execution_start",
      toolCallId: "call_demo", toolName: "read",
      args: { path: "README.md" },
    });
    streamEvent(sid, "tool_execution_update", { type: "tool_execution_update",
      toolCallId: "call_demo", toolName: "read",
      partialResult: "Demo partial tool output",
    });
    streamEvent(sid, "tool_execution_end", { type: "tool_execution_end",
      toolCallId: "call_demo", toolName: "read",
      result: "Demo tool output",
    });
    streamEvent(sid, "message_update", { type: "message_update",
      assistantMessageEvent: { type: "text_start", contentIndex: 0 },
    });
    const parts = reply.match(/.{1,36}/gs) ?? [reply];
    for (const part of parts) {
      streamEvent(sid, "message_update", { type: "message_update",
        assistantMessageEvent: { type: "text_delta", delta: part, contentIndex: 0 },
      });
    }
    streamEvent(sid, "message_update", { type: "message_update",
      assistantMessageEvent: { type: "text_end", contentIndex: 0, content: reply },
    });
    streamEvent(sid, "message_end", { type: "message_end",
      message: { role: "assistant", content: reply },
    });
    if (row) {
      row.busy = false;
      row.last_activity = Math.floor(Date.now() / 1000);
    }
    streamEvent(sid, "agent_settled", { type: "agent_settled" });
    globalRunEvent("agent_settled", sid);
  }

  function capabilitiesResponse() {
    const { atoms: _atoms, ...rest } = state.caps;
    return rest;
  }

  function sessionCapabilitiesFor(sid) {
    const row = findRow(sid);
    if (!row) return null;
    const atoms = (row.capabilities?.capabilities ?? [])
      .map((id) => state.caps.atoms.get(id))
      .filter(Boolean);
    const sc = sessionCapabilitiesPayload({
      sid,
      grant: row.capabilities,
      atoms,
      caps: state.caps,
      defaultTools: state.defaultTools ?? [],
      configVersion: row.config_version,
      sessionFile: row.session_file,
      live: !!row.live_process,
      respawned: respawnedSids.has(sid),
    });
    state.sessionCapabilities.set(sid, sc);
    return sc;
  }

  function apiAllowedMethods(path) {
    const allow = (...methods) => new Set(methods);
    if (path === "/api/v1/events" || path === "/api/v1/usage"
      || path === "/api/v1/capabilities" || path === "/api/v1/models"
      || path === "/api/v1/files" || path === "/api/v1/files/lib"
      || path === "/api/v1/learnings") return allow("GET");
    if (path === "/api/v1/sessions") return allow("GET", "POST");
    if (path === "/api/v1/presets") return allow("POST");
    if (/^\/api\/v1\/presets\/[^/]+$/.test(path)) return allow("DELETE");
    if (/^\/api\/v1\/files\/keep\/.+$/.test(path)
      || /^\/api\/v1\/files\/lib\/.+$/.test(path)) return allow("GET", "DELETE");
    if (/^\/api\/v1\/learnings\/(accept|reject|restore)$/.test(path)) return allow("POST");
    if (/^\/api\/v1\/learnings\/installed\/[^/]+\/[^/]+$/.test(path)) return allow("DELETE");
    if (/^\/api\/v1\/sessions\/[^/]+\/events$/.test(path)) return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+$/.test(path)) return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+\/(probe|models|messages|capabilities|files|dialogs)$/.test(path))
      return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+\/staged$/.test(path)) return allow("GET", "POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/staged\/[^/]+\/chunk$/.test(path)) return allow("PUT");
    if (/^\/api\/v1\/sessions\/[^/]+\/staged\/[^/]+\/complete$/.test(path)) return allow("POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/staged\/[^/]+$/.test(path)) return allow("DELETE");
    if (/^\/api\/v1\/sessions\/[^/]+\/(prompt|steer|follow-up|abort|fork|name|autoname|stable|release|model)$/.test(path))
      return allow("POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/dialogs\/[^/]+\/answer$/.test(path)) return allow("POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/browser$/.test(path)) return allow("GET", "POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/browser\/(stop|resize|wipe|handoff|watch)$/.test(path))
      return allow("POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/browser\/frame\/\d+$/.test(path)) return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+\/thumbs\/.+$/.test(path)) return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+\/files\/archive$/.test(path)) return allow("GET");
    if (/^\/api\/v1\/sessions\/[^/]+\/files\/(upload|keep|lib|attach)$/.test(path))
      return allow("GET", "POST");
    if (/^\/api\/v1\/sessions\/[^/]+\/files\/(uploads|outbox)\/.+$/.test(path))
      return allow("GET", "DELETE", "PATCH");
    if (/^\/api\/v1\/sessions\/[^/]+\/files\/.+$/.test(path)) return allow("GET");
    return null;
  }
  async function handleApi(req, res, url) {
    const path = url.pathname;
    const method = req.method ?? "GET";
    const allowed = apiAllowedMethods(path);
    if (allowed && !allowed.has(method)) {
      sendJson(res, 405, { detail: "Method Not Allowed" });
      return;
    }

    // ---- app-wide SSE ----
    if (path === "/api/v1/events" && method === "GET") {
      const kindsParam = url.searchParams.get("kinds");
      let view = null;
      if (kindsParam) {
        const asked = kindsParam.split(",").map((k) => k.trim()).filter(Boolean);
        const unknown = asked.filter((k) => !GLOBAL_KINDS.has(k));
        if (unknown.length) {
          sendJson(res, 400, { detail: `unknown kind(s): ${unknown.join(", ")}` });
          return;
        }
        if (asked.length) view = new Set(asked);
      }
      openStream(req, res, "global", null, view, url);
      return;
    }

    const sessionEvents = path.match(/^\/api\/v1\/sessions\/([^/]+)\/events$/);
    if (sessionEvents && method === "GET") {
      const sid = decodeCapture(sessionEvents[1]);
      if (!findRow(sid)) {
        sendJson(res, 404, { detail: "no such session" });
        return;
      }
      const parsed = parseWant(url, false);
      if (parsed.error) {
        sendJson(res, 400, { detail: parsed.error });
        return;
      }
      openStream(req, res, "session", sid, null, url, parsed.set);
      return;
    }

    // ---- global routes ----
    if (path === "/api/v1/usage" && method === "GET") {
      refreshUsage();
      sendJson(res, 200, state.usage);
      return;
    }
    if (path === "/api/v1/capabilities" && method === "GET") {
      sendJson(res, 200, capabilitiesResponse());
      return;
    }
    if (path === "/api/v1/presets" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validatePresetBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      if (!v.id || !/^[a-z][a-z0-9_-]*$/.test(v.id)) {
        sendJson(res, 400, { detail: "invalid preset id" });
        return;
      }
      if (v.tools !== null) {
        sendJson(res, 400, {
          detail: "a saved set always derives its --tools allowlist — "
            + "tools must be null (\"*\" is the shipped presets' inheritance, not a save)",
        });
        return;
      }
      const rawCapIds = v.capabilities;
      if (rawCapIds.length === 0) {
        sendJson(res, 400, {
          detail: `preset '${v.id}': capabilities is empty`,
        });
        return;
      }
      const sortedIds = [...rawCapIds].sort();
      const unknown = sortedIds.find((id) => !state.caps.atoms.has(id));
      if (unknown !== undefined) {
        sendJson(res, 400, {
          detail: `preset '${v.id}': capability '${unknown}' is not in this config version's catalogue`,
        });
        return;
      }
      // check_preset mirrors the app: sorted ids, every atom's required deps
      // must be in the saved list (no implicit closure for a human set)
      const wanted = new Set(rawCapIds);
      for (const id of sortedIds) {
        const atom = state.caps.atoms.get(id);
        const dep = (atom.requires ?? []).find((d) => !wanted.has(d));
        if (dep) {
          sendJson(res, 400, {
            detail: `preset '${v.id}': capability '${id}' requires '${dep}'`,
          });
          return;
        }
      }
      const atoms = rawCapIds.map((id) => state.caps.atoms.get(id)).filter(Boolean);
      const declared = [...new Set(atoms.flatMap((a) => a.tools ?? []))].sort();
      if (declared.length === 0) {
        sendJson(res, 400, {
          detail: `preset '${v.id}' derives an empty --tools allowlist: `
            + "grant a capability that declares a tool",
        });
        return;
      }
      const prompt = v.prompt;
      if (prompt !== null && (
        !/^[A-Z][A-Z0-9_]*\.md$/.test(prompt)
        || !state.caps.prompts.includes(prompt)
      )) {
        sendJson(res, 400, { detail: `prompt ${prompt} is not a prompt of this config` });
        return;
      }
      const readOnly = declared.every((t) => state.caps.read_only_tools.includes(t));
      if (readOnly && !prompt) {
        sendJson(res, 400, {
          detail: `preset '${v.id}' is read-only (${JSON.stringify(declared)}) but carries no prompt`
            + ": the config's SYSTEM.md describes editing, writing, and the web, which this session cannot do",
        });
        return;
      }
      if (atoms.some((a) => a.browser) && !atoms.some((a) => (a.tools ?? []).includes("bash"))) {
        sendJson(res, 400, {
          detail: `preset '${v.id}' grants a browser without the shell that drives it`,
        });
        return;
      }
      const title = v.title.trim();
      if (!title) {
        sendJson(res, 400, { detail: `preset '${v.id}': title is required` });
        return;
      }
      const doc = v.doc ? v.doc : title;
      const preset = {
        id: v.id,
        title,
        doc,
        tools: null,
        capabilities: rawCapIds,
        prompt,
        origin: "human",
      };
      preset.sha = presetSha(preset);
      const idx = state.caps.presets.findIndex((p) => p.id === preset.id);
      if (idx >= 0 && state.caps.presets[idx].origin === "repo") {
        sendJson(res, 409, {
          detail: `${preset.id} ships with the config `
            + "(agent-config/capabilities.json) — save your own id",
        });
        return;
      }
      if (idx >= 0) state.caps.presets[idx] = preset;
      else state.caps.presets.push(preset);
      sendJson(res, 200, preset);
      return;
    }
    const presetDelete = path.match(/^\/api\/v1\/presets\/([^/]+)$/);
    if (presetDelete && method === "DELETE") {
      const id = decodeCapture(presetDelete[1]);
      const idx = state.caps.presets.findIndex((p) => p.id === id);
      if (idx < 0) {
        sendJson(res, 404, { detail: `no preset ${id}` });
        return;
      }
      if (state.caps.presets[idx].origin === "repo") {
        sendJson(res, 409, {
          detail: `${id} ships with the config `
            + "(agent-config/capabilities.json) — remove it there",
        });
        return;
      }
      state.caps.presets.splice(idx, 1);
      sendJson(res, 200, { deleted: id });
      return;
    }
    if (path === "/api/v1/models" && method === "GET") {
      sendEtagJson(req, res, state.catalog);
      return;
    }
    if (path === "/api/v1/sessions" && method === "GET") {
      const got = recomputeLearnings();
      updateSessionsPendingCounts(got.pendingBySid);
      const rows = [...state.sessions].sort((a, b) =>
        (b.last_activity ?? 0) - (a.last_activity ?? 0),
      );
      sendEtagJson(req, res, { sessions: rows });
      return;
    }
    if (path === "/api/v1/sessions" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateStartBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      let preset = null;
      if (v.preset !== null) {
        preset = state.caps.presets.find((p) => p.id === v.preset) ?? null;
        if (!preset) {
          sendJson(res, 400, { detail: "no such set" });
          return;
        }
      }
      const hasExplicit = v.capabilities !== null;
      if (preset && hasExplicit) {
        sendJson(res, 400, { detail: "resolve exactly one of a preset or an explicit capability set" });
        return;
      }
      let capIds;
      if (preset) {
        capIds = preset.capabilities;
      } else if (hasExplicit) {
        capIds = v.capabilities;
      } else {
        const dp = state.caps.presets.find((p) => p.id === state.caps.default_preset);
        if (!dp) {
          sendJson(res, 400, { detail: "no default capability set" });
          return;
        }
        preset = dp;
        capIds = dp.capabilities;
      }
      const rawCapIds = Array.isArray(capIds) ? capIds : [];
      if (rawCapIds.length === 0) {
        sendJson(res, 400, { detail: "a session must be granted at least one capability" });
        return;
      }
      let closedIds;
      try {
        closedIds = orderedClosure(state.caps, rawCapIds);
      } catch (e) {
        sendJson(res, 400, { detail: String(e.message ?? e) });
        return;
      }
      const atoms = closedIds.map((id) => state.caps.atoms.get(id)).filter(Boolean);
      let prompt = v.prompt !== null ? v.prompt : preset?.prompt ?? null;
      if (
        prompt !== null
        && (
          !/^[A-Z][A-Z0-9_]*\.md$/.test(prompt)
          || !state.caps.prompts.includes(prompt)
        )
      ) {
        sendJson(res, 400, { detail: `prompt ${prompt} is not a prompt of this config` });
        return;
      }
      const toolsMode = preset && preset.tools === "*" ? "*" : null;
      const browser = atoms.some((a) => a.browser);
      const lib = atoms.some((a) => a.lib);
      const declared = [...new Set(atoms.flatMap((a) => a.tools ?? []))].sort();
      if (toolsMode === null && declared.length === 0) {
        sendJson(res, 400, { detail: "a set must derive a non-empty tool allowlist" });
        return;
      }
      const readOnly =
        declared.length > 0
        && declared.every((t) => state.caps.read_only_tools.includes(t));
      if (readOnly && !prompt) {
        sendJson(res, 400, { detail: "a read-only set needs its own prompt" });
        return;
      }
      let displayName = null;
      let named = false;
      if (v.displayName !== null) {
        const settled = settleName(v.displayName);
        if (settled.error) {
          sendJson(res, 400, { detail: settled.error });
          return;
        }
        displayName = settled.name;
        named = true;
      }
      const presetId = preset?.id ?? null;
      let slot = freeSlot();
      if (!slot) {
        if (!releaseOldestForPressure()) {
          sendJson(res, 503, {
            detail: "all slots are held by live sessions and none is releasable — "
              + "stable sessions and sessions with a run in flight are never "
              + "candidates — try again later",
          });
          return;
        }
        slot = freeSlot();
        if (!slot) {
          sendJson(res, 503, { detail: "no free slot after pressure release" });
          return;
        }
      }
      const id = `s-new-${sessionSeq}`;
      sessionSeq += 1;
      if (displayName === null) displayName = "";
      const slotIndex = Number(/^slot(\d+)$/.exec(slot)?.[1] ?? 0);
      const cdpPort = BROWSER_CDP_BASE + slotIndex;
      const vncPort = BROWSER_VNC_BASE + slotIndex;
      let profile = browserProfiles.get(slot);
      if (!profile) {
        profile = {
          path: `${GUEST_STATE_ROOT}/browser/${slot}/profile`,
          exists: false,
          files: 0,
          bytes: 0,
          age_days: null,
          durable: true,
        };
        browserProfiles.set(slot, profile);
      }
      const row = {
        id,
        display_name: displayName,
        named,
        slot,
        state: "live",
        busy: false,
        stable: false,
        capabilities: {
          capabilities: closedIds,
          tools: toolsMode,
          prompt,
          browser,
          lib,
          preset: presetId,
          catalogue_sha: state.caps.catalogue_sha,
        },
        read_only: readOnly,
        browser,
        browser_handoff: null,
        interrupted: false,
        session_file: `${GUEST_STATE_ROOT}/sessions/${id}/${id}.jsonl`,
        config_version: state.catalog.version,
        model: state.catalog.default
          ? {
              provider: state.catalog.default.provider,
              modelId: state.catalog.default.id,
              name: state.catalog.default.name,
            }
          : null,
        update_waiting: false,
        new_extensions: [],
        learnings_pending: 0,
        last_activity: Math.floor(Date.now() / 1000),
        live_process: true,
        dialogs_pending: 0,
      };
      state.sessions.unshift(row);
      sessionBytes[id] = 1000;
      ensureMaps(id);
      state.browser.set(id, browser
        ? {
          session_id: id,
          wanted: true,
          up: false,
          slot,
          display: slotIndex,
          cdp_port: cdpPort,
          vnc_port: vncPort,
          cdp_url: `http://127.0.0.1:${cdpPort}`,
          cdp: { answering: false, browser: null },
          window: null,
          screen: null,
          vnc_port_open: false,
          xvfb_socket: false,
          processes: 0,
          profile,
          golden: { path: `${GUEST_STATE_ROOT}/browser/golden`, exists: true, entries: 6, mode: 448, owner: "browser" },
          log: `${GUEST_STATE_ROOT}/browser/${slot}/browser.log`,
          handoff: null,
          watching: false,
          subject: null,
          problems: ["no browser answering on its CDP port"],
        }
        : null);
      refreshUsage();
      const startedDetail =
        `slot=${slot} config=${row.config_version} caps=${presetId ?? "custom"}`;
      sessionAppEvent(id, "started", startedDetail);
      globalAppEvent("started", id, startedDetail);
      sendJson(res, 200, {
        session_id: id,
        slot: row.slot,
        session_file: row.session_file,
        config_version: row.config_version,
        capabilities: row.capabilities,
        browser,
      });
      return;
    }

    // ---- kept shelf & library ----
    if (path === "/api/v1/files" && method === "GET") {
      const rows = [...state.kept].sort((a, b) => b.mtime - a.mtime);
      sendEtagJson(req, res, { keep: rows });
      return;
    }
    if (path === "/api/v1/files/lib" && method === "GET") {
      const rows = [...state.lib].sort((a, b) => b.mtime - a.mtime);
      sendEtagJson(req, res, { lib: rows });
      return;
    }
    const keepDelete = path.match(/^\/api\/v1\/files\/keep\/(.+)$/);
    if (keepDelete && method === "DELETE") {
      const p = decodeCapture(keepDelete[1]);
      const idx = state.kept.findIndex((r) => r.path === p);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such kept file" });
        return;
      }
      const freed = state.kept[idx].size;
      state.kept.splice(idx, 1);
      refreshUsage();
      globalAppEvent("keep_deleted", null, p);
      sendJson(res, 200, { deleted: `keep/${p}`, size: freed });
      return;
    }
    const keepDownload = path.match(/^\/api\/v1\/files\/keep\/(.+)$/);
    if (keepDownload && method === "GET") {
      const p = decodeCapture(keepDownload[1]);
      const hit = state.kept.find((r) => r.path === p);
      if (!hit) {
        sendJson(res, 404, { detail: "no such kept file" });
        return;
      }
      const mime = hit.mime ?? mimeForName(p);
      sendText(res, 200, `demo kept file: ${p}\n`, mime,
        { "content-disposition": `attachment; filename="${basename(p)}"` });
      return;
    }
    const libDelete = path.match(/^\/api\/v1\/files\/lib\/(.+)$/);
    if (libDelete && method === "DELETE") {
      const p = decodeCapture(libDelete[1]);
      const idx = state.lib.findIndex((r) => r.path === p);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such library file" });
        return;
      }
      const freed = state.lib[idx].size;
      state.lib.splice(idx, 1);
      refreshUsage();
      globalAppEvent("lib_deleted", null, p);
      sendJson(res, 200, { deleted: `lib/${p}`, size: freed });
      return;
    }
    const libDownload = path.match(/^\/api\/v1\/files\/lib\/(.+)$/);
    if (libDownload && method === "GET") {
      const p = decodeCapture(libDownload[1]);
      const hit = state.lib.find((r) => r.path === p);
      if (!hit) {
        sendJson(res, 404, { detail: "no such library file" });
        return;
      }
      const mime = hit.mime ?? mimeForName(p);
      sendText(res, 200, `demo library file: ${p}\n`, mime,
        { "content-disposition": `attachment; filename="${basename(p)}"` });
      return;
    }

    // ---- learnings ----
    if (path === "/api/v1/learnings" && method === "GET") {
      const status = url.searchParams.get("status");
      if (status !== null && !["pending", "accepted", "rejected"].includes(status)) {
        sendJson(res, 400, {
          detail: "status must be pending|accepted|rejected",
        });
        return;
      }
      const got = recomputeLearnings();
      updateSessionsPendingCounts(got.pendingBySid);
      const rows = status === null
        ? state.learnings.learnings
        : state.learnings.learnings.filter((r) => r.status === status);
      sendEtagJson(req, res, {
        learnings: rows,
        installed: state.learnings.installed,
        counts: state.learnings.counts,
      });
      return;
    }
    if (path.startsWith("/api/v1/learnings/")) {
      const l = state.learnings;
      function extraErrors(allowed, body) {
        const extra = Object.keys(body ?? {}).filter((k) => !allowed.includes(k));
        return extra.map((k) => fieldErr(
          "extra_forbidden", ["body", k], "Extra inputs are not permitted", body[k],
        ));
      }
      if (path === "/api/v1/learnings/accept" && method === "POST") {
        const body = await readJsonBody(req);
        const v = validateLearningsBody(body, true);
        const errors = [...v.errors, ...extraErrors(["ids", "host"], body)];
        if (errors.length) {
          validationError(res, errors);
          return;
        }
        const parsedIds = learningIds(v.ids);
        if (parsedIds.error) {
          sendJson(res, 400, { detail: parsedIds.error });
          return;
        }
        const parsedHost = learningHost(v.host);
        if (parsedHost.error) {
          sendJson(res, 400, { detail: parsedHost.error });
          return;
        }
        const hostProvided = parsedHost.host !== null;
        const host = parsedHost.host;
        const accepted = [];
        const missing = [];
        const notes = [];
        const files = [];
        const by_host = new Map();
        const moves = new Map();
        for (const id of parsedIds.ids) {
          const row = l.learnings.find((r) => r.id === id);
          if (!row) {
            missing.push(id);
            continue;
          }
          const target = hostProvided ? host : cleanHost(row.host);
          if (!target) {
            missing.push(id);
            continue;
          }
          if (hostProvided && row.host !== target) {
            if (!moves.has(row.host)) moves.set(row.host, []);
            moves.get(row.host).push([id, target]);
          }
          if (!by_host.has(target)) by_host.set(target, []);
          by_host.get(target).push({
            id: row.id,
            host: target,
            title: row.title,
            verified: row.verified,
            because: row.because,
            board: row.board ?? "",
            job: row.job ?? "",
            url: row.url ?? "",
            seen: row.seen ?? "",
          });
        }
        const sortById = (entries) => [...entries]
          .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
        for (const [oldHost, moved] of moves.entries()) {
          const have = l.installed[oldHost] ?? [];
          const drop = new Set(moved.map(([id]) => id));
          const rest = sortById(have.filter((e) => !drop.has(e.id)));
          if (rest.length === have.length) continue;
          const got = writeLibLedger(oldHost, rest, ledgerSize(oldHost, have));
          got.moved_out = have.length - rest.length;
          files.push(got);
          if (rest.length) l.installed[oldHost] = rest;
          else delete l.installed[oldHost];
          for (const [id, target] of moved)
            notes.push(`${id}: moved out of ${oldHost} (filed under ${target})`);
        }
        const now = Math.floor(Date.now() / 1000);
        for (const [h, entries] of by_host.entries()) {
          const have = l.installed[h] ?? [];
          const haveIds = new Set(have.map((e) => e.id));
          const added = entries.filter((e) => !haveIds.has(e.id));
          if (added.length) {
            const next = sortById([...have, ...added]);
            files.push(writeLibLedger(h, next, ledgerSize(h, have)));
            l.installed[h] = next;
          }
          for (const e of entries) {
            const row = l.learnings.find((r) => r.id === e.id);
            if (!row) continue;
            row.status = "accepted";
            row.host = h;
            row.decided_at = now;
            accepted.push(e.id);
            if (haveIds.has(e.id)) notes.push(`${e.id}: already installed for ${h}`);
          }
        }
        const counts = recomputeLearnings().counts;
        if (!accepted.length) {
          sendJson(res, 404, { detail: "no such learning(s)" });
          return;
        }
        emitLearningsChanged("accept");
        sendJson(res, 200, { accepted, files, notes, missing, counts });
        return;
      }
      if (path === "/api/v1/learnings/reject" && method === "POST") {
        const body = await readJsonBody(req);
        const v = validateLearningsBody(body, false);
        const errors = [...v.errors, ...extraErrors(["ids"], body)];
        if (errors.length) {
          validationError(res, errors);
          return;
        }
        const parsedIds = learningIds(v.ids);
        if (parsedIds.error) {
          sendJson(res, 400, { detail: parsedIds.error });
          return;
        }
        const rejected = [];
        const now = Math.floor(Date.now() / 1000);
        for (const id of parsedIds.ids) {
          const row = l.learnings.find((r) => r.id === id);
          if (!row) continue;
          row.status = "rejected";
          row.decided_at = now;
          rejected.push(id);
        }
        if (!rejected.length) {
          sendJson(res, 404, { detail: "no such learning(s)" });
          return;
        }
        const counts = recomputeLearnings().counts;
        emitLearningsChanged("reject");
        sendJson(res, 200, { rejected, counts });
        return;
      }
      if (path === "/api/v1/learnings/restore" && method === "POST") {
        const body = await readJsonBody(req);
        const v = validateLearningsBody(body, false);
        const errors = [...v.errors, ...extraErrors(["ids"], body)];
        if (errors.length) {
          validationError(res, errors);
          return;
        }
        const parsedIds = learningIds(v.ids);
        if (parsedIds.error) {
          sendJson(res, 400, { detail: parsedIds.error });
          return;
        }
        const pending = [];
        for (const id of parsedIds.ids) {
          const row = l.learnings.find((r) => r.id === id);
          if (!row) continue;
          row.status = "pending";
          row.decided_at = null;
          pending.push(id);
        }
        if (!pending.length) {
          sendJson(res, 404, { detail: "no such learning(s)" });
          return;
        }
        const counts = recomputeLearnings().counts;
        emitLearningsChanged("restore");
        sendJson(res, 200, { pending, counts });
        return;
      }
      const prune = path.match(/^\/api\/v1\/learnings\/installed\/([^/]+)\/([^/]+)$/);
      if (prune && method === "DELETE") {
        const hostRaw = decodeCapture(prune[1]);
        const id = decodeCapture(prune[2]);
        if (!/^[0-9a-f]{12}$/.test(id)) {
          sendJson(res, 400, { detail: "not a learning id" });
          return;
        }
        const host = cleanHost(hostRaw);
        const entries = l.installed[host] ?? [];
        const idx = entries.findIndex((e) => e.id === id);
        if (idx < 0) {
          sendJson(res, 404, { detail: "no such installed learning" });
          return;
        }
        const rest = [...entries].filter((e) => e.id !== id)
          .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
        const got = writeLibLedger(host, rest, ledgerSize(host, entries));
        got.pruned = 1;
        const row = l.learnings.find((r) => r.id === id);
        const answered = !!(row && row.status !== "rejected");
        if (answered) {
          row.status = "rejected";
          row.decided_at = Math.floor(Date.now() / 1000);
        }
        got.answered = answered;
        if (rest.length) l.installed[host] = rest;
        else delete l.installed[host];
        emitLearningsChanged("prune");
        sendJson(res, 200, got);
        return;
      }
    }

    // ---- session-scoped routes ----
    const sessionRoot = path.match(/^\/api\/v1\/sessions\/([^/]+)(\/.*)?$/);
    if (!sessionRoot) {
      sendJson(res, 404, { detail: "not found" });
      return;
    }
    const sid = decodeCapture(sessionRoot[1]);
    const tail = sessionRoot[2] ?? "";
    const row = findRow(sid);
    if (!row) {
      if (method === "POST") {
        let validator = null;
        if (tail === "/prompt" || tail === "/steer" || tail === "/follow-up") {
          validator = validatePromptSteerBody;
        } else if (tail === "/fork") {
          validator = validateForkBody;
        } else if (tail === "/name") {
          validator = validateNameBody;
        } else if (tail === "/stable") {
          validator = validateStableBody;
        } else if (tail === "/release") {
          validator = validateReleaseBody;
        } else if (tail === "/model") {
          validator = validateModelBody;
        } else if (tail === "/files/keep" || tail === "/files/lib") {
          validator = validateKeepBody;
        } else if (tail === "/files/attach") {
          validator = validateAttachBody;
        } else if (tail === "/browser/handoff") {
          validator = validateBrowserHandoffBody;
        } else if (tail === "/browser/watch") {
          validator = validateBrowserWatchBody;
        } else if (tail === "/browser/resize") {
          validator = validateBrowserResizeBody;
        } else if (/^\/dialogs\/[^/]+\/answer$/.test(tail)) {
          validator = validateDialogAnswerBody;
        }
        if (validator) {
          const body = await readJsonBody(req);
          const v = validator(body);
          if (v.errors.length) {
            validationError(res, v.errors);
            return;
          }
        } else if (tail === "/files/upload" || tail === "/staged") {
          const nameRaw = url.searchParams.get("name");
          if (nameRaw === null) {
            validationError(res, [missingErr("name", null, ["query"])]);
            return;
          }
        }
      } else if (method === "PUT" && /^\/staged\/[^/]+\/chunk$/.test(tail)) {
        const q = queryInt(url.searchParams.get("offset"), "offset", 0);
        if (q.errors) {
          validationError(res, q.errors);
          return;
        }
      } else if (method === "PATCH" && /^\/files\/(uploads|outbox)\/.+$/.test(tail)) {
        const body = await readJsonBody(req);
        const v = validateRenameBody(body);
        if (v.errors.length) {
          validationError(res, v.errors);
          return;
        }
      } else if (method === "GET" && tail === "/files/archive") {
        if (!url.searchParams.getAll("path").length) {
          validationError(res, [missingErr("path", null, ["query"])]);
          return;
        }
      }
      sendJson(res, 404, { detail: "no such session" });
      return;
    }

    if (tail === "" && method === "GET") {
      const got = recomputeLearnings();
      updateSessionsPendingCounts(got.pendingBySid);
      sendJson(res, 200, row);
      return;
    }
    if (tail === "/models" && method === "GET") {
      const cat = catalogForRow(row);
      if (!cat) {
        sendJson(res, 503, {
          detail: `config version ${row.config_version} unavailable`,
        });
        return;
      }
      sendEtagJson(req, res, cat);
      return;
    }
    if (tail === "/messages" && method === "GET") {
      const parsed = parseWant(url, true);
      if (parsed.error) {
        sendJson(res, 400, { detail: parsed.error });
        return;
      }
      sendJson(res, 200, projectMessages(sid, parsed.want));
      return;
    }
    if (tail === "/capabilities" && method === "GET") {
      if (!row) {
        sendJson(res, 404, { detail: "no such session" });
        return;
      }
      sendJson(res, 200, sessionCapabilitiesFor(sid));
      return;
    }
    if (tail === "/files" && method === "GET") {
      if (!row) {
        sendJson(res, 404, { detail: "no such session" });
        return;
      }
      ensureMaps(sid);
      const delta = outboxDeltaFor(sid);
      if (delta && sessionWatchers(sid) > 0) {
        streamEvent(sid, "files_changed", delta);
      }
      sendEtagJson(req, res, state.files.get(sid));
      return;
    }
    if (tail === "/dialogs" && method === "GET") {
      if (!row.live_process) {
        sendJson(res, 409, { detail: "no live process for this session" });
        return;
      }
      ensureMaps(sid);
      sendJson(res, 200, state.dialogs.get(sid));
      return;
    }
    if (tail === "/staged" && method === "GET") {
      const map = ensureStaged(sid);
      const rows = [...map.values()].map((r) => ({
        upload_id: r.upload_id,
        name: r.name,
        size: r.offset,
        created: r.created,
        updated: r.updated,
      }));
      sendJson(res, 200, { staged: rows });
      return;
    }
    if (tail === "/staged" && method === "POST") {
      const nameRaw = url.searchParams.get("name");
      if (nameRaw === null) {
        validationError(res, [missingErr("name", null, ["query"])]);
        return;
      }
      try {
        safeRelpath(nameRaw);
      } catch (e) {
        sendJson(res, 400, { detail: String(e.message ?? e) });
        return;
      }
      const now = Math.floor(Date.now() / 1000);
      const upload_id = `demo-up-${uploadSeq++}`;
      const rec = {
        upload_id, name: nameRaw, offset: 0, created: now, updated: now,
        data: Buffer.alloc(0),
      };
      ensureStaged(sid).set(upload_id, rec);
      refreshUsage();
      sendJson(res, 201, { upload_id, offset: 0 });
      return;
    }
    const stagedChunk = tail.match(/^\/staged\/([^/]+)\/chunk$/);
    if (stagedChunk && method === "PUT") {
      const q = queryInt(url.searchParams.get("offset"), "offset", 0);
      if (q.errors) {
        validationError(res, q.errors);
        return;
      }
      const offset = q.value;
      const uploadId = decodeCapture(stagedChunk[1]);
      const map = ensureStaged(sid);
      const rec = map.get(uploadId);
      if (!rec) {
        sendJson(res, 404, { detail: "no such staged upload" });
        return;
      }
      const body = await readBody(req);
      if (offset !== rec.offset) {
        sendJson(res, 409, { offset: rec.offset });
        return;
      }
      rec.data = Buffer.concat([rec.data, body]);
      rec.offset += body.length;
      rec.updated = Math.floor(Date.now() / 1000);
      refreshUsage();
      sendJson(res, 200, { offset: rec.offset });
      return;
    }
    const stagedComplete = tail.match(/^\/staged\/([^/]+)\/complete$/);
    if (stagedComplete && method === "POST") {
      const uploadId = decodeCapture(stagedComplete[1]);
      const map = ensureStaged(sid);
      const rec = map.get(uploadId);
      if (!rec) {
        sendJson(res, 404, { detail: "no such staged upload" });
        return;
      }
      let name;
      try {
        name = safeRelpath(rec.name);
      } catch (e) {
        sendJson(res, 400, { detail: String(e.message ?? e) });
        return;
      }
      const size = rec.offset;
      const sha256 = hashBytes(rec.data);
      const mime = mimeForName(name);
      ensureMaps(sid);
      const f = state.files.get(sid);
      const now = Math.floor(Date.now() / 1000);
      const existing = f.uploads.find((u) => u.name === name);
      if (existing && existing.sha256 === sha256 && existing.size === size) {
        existing.mime = mime;
        existing.ts = now;
      } else {
        if (existing) {
          const taken = new Set(f.uploads.map((u) => u.name));
          name = freePath(name, taken);
        }
        f.uploads.push({ name, sha256, size, mime, ts: now });
      }
      map.delete(uploadId);
      refreshUsage();
      const detail = `${name} ${size}B ${mime}`;
      sessionAppEvent(sid, "file_uploaded", detail);
      globalAppEvent("file_uploaded", sid, detail);
      sendJson(res, 201, { name, sha256, size, mime });
      return;
    }
    const stagedDrop = tail.match(/^\/staged\/([^/]+)$/);
    if (stagedDrop && method === "DELETE") {
      const uploadId = decodeCapture(stagedDrop[1]);
      const map = ensureStaged(sid);
      if (!map.has(uploadId)) {
        sendJson(res, 404, { detail: "no such staged upload" });
        return;
      }
      map.delete(uploadId);
      refreshUsage();
      sendJson(res, 200, { cancelled: uploadId });
      return;
    }
    if (tail === "/prompt") {
      if (method !== "POST") {
        sendJson(res, 405, { detail: "method" });
        return;
      }
      const body = await readJsonBody(req);
      const v = validatePromptSteerBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      broadcastAssistantReply(sid, v.text);
      sendJson(res, 200, { disposition: "started" });
      return;
    }
    if (tail === "/steer" || tail === "/follow-up") {
      if (method !== "POST") {
        sendJson(res, 405, { detail: "method" });
        return;
      }
      const body = await readJsonBody(req);
      const v = validatePromptSteerBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      if (!row.live_process) {
        sendJson(res, 409, { detail: "no live process for this session" });
        return;
      }
      broadcastAssistantReply(sid, v.text);
      sendJson(res, 200, { disposition: "started" });
      return;
    }
    if (tail === "/abort" && method === "POST") {
      if (!row.live_process) {
        sendJson(res, 409, { detail: "no live process for this session" });
        return;
      }
      const wasBusy = !!row.busy;
      row.busy = false;
      if (wasBusy) {
        ensureMaps(sid);
        const d = state.dialogs.get(sid);
        const dialogs = d?.dialogs ?? [];
        for (const rid of dialogs.map((x) => x.id)) {
          sessionAppEvent(sid, "extension_dialog_resolved", rid);
          globalAppEvent("extension_dialog_resolved", sid, rid);
        }
        if (dialogs.length) {
          d.dialogs = [];
          row.dialogs_pending = 0;
        }
        streamEvent(sid, "agent_settled", { type: "agent_settled" });
        globalRunEvent("agent_settled", sid);
      }
      sendJson(res, 200, { ok: true });
      return;
    }
    if (tail === "/fork" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateForkBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      if (!row.live_process) {
        row.live_process = true;
        row.state = "live";
        respawnedSids.add(sid);
        const cat = catalogForRow(row);
        if (!row.model && cat?.default) {
          const def = cat.default;
          row.model = { provider: def.provider, modelId: def.id, name: def.name };
        }
        sessionAppEvent(sid, "respawned", "transcript intact");
        globalAppEvent("respawned", sid, "transcript intact");
      }
      const entryId = v.entryId;
      const list = state.messages.get(sid) ?? [];
      const idx = list.findIndex((m) => m.id === entryId);
      if (idx < 0) {
        sendJson(res, 502, { detail: "fork: fork failed: no such entry" });
        return;
      }
      const text = String(list[idx].text ?? "");
      state.messages.set(sid, list.slice(0, idx));
      row.session_file =
        `${GUEST_STATE_ROOT}/sessions/${sid}/fork-${sessionSeq++}.jsonl`;
      sendJson(res, 200, { forked: true, cancelled: false, text });
      return;
    }
    if (tail === "/name" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateNameBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const settled = settleName(v.name);
      if (settled.error) {
        sendJson(res, 400, { detail: settled.error });
        return;
      }
      row.display_name = settled.name;
      row.named = true;
      sessionAppEvent(sid, "session_renamed", row.display_name);
      globalAppEvent("session_renamed", sid, row.display_name);
      sendJson(res, 200, { display_name: row.display_name, named: true });
      return;
    }
    if (tail === "/autoname" && method === "POST") {
      if (row.named) {
        sendJson(res, 200, { scheduled: false, named: true });
        return;
      }
      if (autonameTimers.has(sid)) {
        sendJson(res, 200, { scheduled: false, named: false });
        return;
      }
      const timer = setTimeout(() => {
        autonameTimers.delete(sid);
        const r = findRow(sid);
        if (!r || r.named) return;
        const list = state.messages.get(sid) ?? [];
        const first = list.find((m) =>
          m.role === "user" && String(m.text ?? "").trim());
        if (!first) return;
        const raw = [...String(first.text).split(/\s+/).filter(Boolean)
          .join(" ")].slice(0, 80).join("");
        const settled = settleName(raw);
        if (!settled.name) return;
        r.display_name = settled.name;
        r.named = true;
        sessionAppEvent(sid, "session_renamed", settled.name);
        globalAppEvent("session_renamed", sid, settled.name);
      }, 80);
      timer.unref?.();
      autonameTimers.set(sid, timer);
      sendJson(res, 200, { scheduled: true, named: false });
      return;
    }
    if (tail === "/stable" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateStableBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      row.stable = v.stable;
      sendJson(res, 200, { ok: true });
      return;
    }
    if (tail === "/release" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateReleaseBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const out = releaseSessionById(sid, v.reason);
      sendJson(res, 200, out);
      return;
    }
    if (tail === "/model" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateModelBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const cat = catalogForRow(row);
      if (!cat) {
        sendJson(res, 503, {
          detail: `config version ${row.config_version} unavailable`,
        });
        return;
      }
      const provider = v.provider;
      const modelId = v.modelId;
      const ref = cat.models.find((m) => m.provider === provider && m.id === modelId);
      if (!ref) {
        sendJson(res, 400, {
          detail: `${provider}/${modelId} is not in this session's catalog (config ${cat.version})`,
        });
        return;
      }
      if (!row.live_process) {
        row.live_process = true;
        row.state = "live";
        respawnedSids.add(sid);
        if (!row.model && cat.default) {
          row.model = {
            provider: cat.default.provider, modelId: cat.default.id,
            name: cat.default.name,
          };
        }
        sessionAppEvent(sid, "respawned", "transcript intact");
        globalAppEvent("respawned", sid, "transcript intact");
      }
      const model = { provider, modelId, name: ref.name ?? null };
      row.model = model;
      sessionAppEvent(sid, "model_changed", `${provider}/${modelId}`);
      sendJson(res, 200, { model });
      return;
    }
    const dialogAnswer = tail.match(/^\/dialogs\/([^/]+)\/answer$/);
    if (dialogAnswer && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateDialogAnswerBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      if (!row.live_process) {
        sendJson(res, 409, { detail: "no live process for this session" });
        return;
      }
      ensureMaps(sid);
      const did = decodeCapture(dialogAnswer[1]);
      const d = state.dialogs.get(sid);
      const dialogs = d?.dialogs ?? [];
      const idx = dialogs.findIndex((x) => x.id === did);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no pending dialog with that id" });
        return;
      }
      const oldPending = row.dialogs_pending ?? dialogs.length;
      d.dialogs.splice(idx, 1);
      row.dialogs_pending = Math.max(0, oldPending - 1);
      sessionAppEvent(sid, "extension_dialog_answered", did);
      sendJson(res, 200, { ok: true });
      return;
    }
    if (tail === "/browser" && method === "GET") {
      const b = state.browser.get(sid);
      if (!b) {
        sendJson(res, 200, noBrowserStatus(row));
        return;
      }
      sendJson(res, 200, b);
      return;
    }
    if (tail === "/browser" && method === "POST") {
      const b = state.browser.get(sid);
      if (!b || !b.wanted) {
        sendJson(res, 503, {
          detail: `${sid} was created without a browser — its capability grant has none `
            + "(create-time: start a new session)",
        });
        return;
      }
      if (b.up) {
        sendJson(res, 200, {
          started: false, already: true, note: "browser already up on its port",
        });
        return;
      }
      let startNote = null;
      b.up = true;
      b.cdp.answering = true;
      b.cdp.browser = "Chrome/158";
      b.window = b.window ?? { width: 1440, height: 900, windowState: "normal" };
      b.screen = b.screen ?? { width: 1440, height: 900 };
      b.vnc_port_open = true;
      b.xvfb_socket = true;
      b.processes = 3;
      if (b.profile && !b.profile.exists) {
        const seed = b.golden?.exists && (b.golden.entries ?? 0) > 0;
        b.profile.files = seed ? GOLDEN_FILES : 0;
        b.profile.bytes = seed ? GOLDEN_BYTES : 0;
        b.profile.age_days = seed ? 0 : null;
        b.profile.exists = true;
        if (seed) {
          startNote = `seeded from ${b.golden.path} (this slot had no profile yet)`;
        } else {
          startNote = `${b.golden?.path ?? ""} holds no seed profile and ${b.slot} has none yet — starting empty.`;
        }
      } else if (b.profile) {
        b.profile.exists = true;
      }
      b.problems = [];
      refreshUsage();
      sessionAppEvent(sid, "browser_up", `cdp=${b.cdp_port}`);
      sendJson(res, 200, {
        started: true, already: false, viewer: true, note: startNote,
      });
      if (b.watching) emitBrowserFrame(sid, b);
      return;
    }
    if (tail === "/browser/stop" && method === "POST") {
      const b = state.browser.get(sid);
      if (!b || !b.wanted) {
        sendJson(res, 503, {
          detail: `${sid} was created without a browser (there is nothing of its own to stop)`,
        });
        return;
      }
      const stopped = b.up ? (b.processes ?? 0) : 0;
      b.up = false;
      b.cdp = { answering: false, browser: null };
      b.window = null;
      b.screen = null;
      b.vnc_port_open = false;
      b.xvfb_socket = false;
      b.processes = 0;
      b.problems = ["no browser answering on its CDP port"];
      sessionAppEvent(sid, "browser_down", `${stopped} process(es) signalled`);
      sendJson(res, 200, { stopped });
      return;
    }
    if (tail === "/browser/resize" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateBrowserResizeBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const b = state.browser.get(sid);
      const maximized = v.maximized;
      const width = v.width;
      const height = v.height;
      if (!b || !b.wanted) {
        sendJson(res, 409, {
          detail: `${sid} was created without a browser (there is nothing of its own to resize)`,
        });
        return;
      }
      if (!b.up) {
        sendJson(res, 409, {
          detail: `${b.slot}: no browser answering on its CDP port`,
        });
        return;
      }
      const screen = b.screen ?? { width: 1440, height: 900 };
      let w;
      let h;
      let stateWord;
      let restarted = false;
      if (maximized) {
        w = screen.width;
        h = screen.height;
        stateWord = "maximized";
        b.window = { width: w, height: h, windowState: stateWord };
      } else {
        w = width;
        h = height;
        stateWord = "normal";
        if (w > screen.width || h > screen.height) {
          restarted = true;
          b.screen = { width: w, height: h };
          b.window = { width: w, height: h, windowState: stateWord };
          b.cdp = { answering: true, browser: "Chrome/158" };
          b.vnc_port_open = true;
          b.xvfb_socket = true;
          b.processes = 3;
          b.problems = [];
          sessionAppEvent(sid, "browser_down", "display resized");
          sessionAppEvent(sid, "browser_up", `${w}x${h}`);
        } else {
          b.window = { width: w, height: h, windowState: stateWord };
        }
      }
      sendJson(res, 200, {
        width: w,
        height: h,
        windowState: stateWord,
        screen: b.screen,
        restarted,
      });
      if (restarted && b.watching) emitBrowserFrame(sid, b);
      return;
    }
    if (tail === "/browser/wipe" && method === "POST") {
      const b = state.browser.get(sid);
      if (!b || !b.wanted) {
        sendJson(res, 409, { detail: "this session has no browser to wipe" });
        return;
      }
      const profileExists = !!b.profile?.exists;
      const files = profileExists ? (b.profile.files ?? 0) : 0;
      const bytes = profileExists ? (b.profile.bytes ?? 0) : 0;
      const path = `${GUEST_STATE_ROOT}/browser/${b.slot}`;
      const stopped = b.processes ?? 0;
      const out = { wiped: profileExists, files, bytes, path, stopped };
      if (b.profile) {
        b.profile.exists = false;
        b.profile.files = 0;
        b.profile.bytes = 0;
        b.profile.age_days = null;
      }
      b.up = false;
      b.cdp = { answering: false, browser: null };
      b.window = null;
      b.screen = null;
      b.vnc_port_open = false;
      b.xvfb_socket = false;
      b.processes = 0;
      b.watching = false;
      b.subject = null;
      b.frameSeq = 0;
      b.frameGen = 0;
      b.problems = ["no browser answering on its CDP port"];
      refreshUsage();
      sessionAppEvent(sid, "browser_down",
        `profile wiped: ${files} file(s), ${stopped} process(es) signalled`);
      sendJson(res, 200, out);
      return;
    }
    if (tail === "/browser/handoff" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateBrowserHandoffBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const b = state.browser.get(sid);
      if (!b || !b.wanted) {
        sendJson(res, 409, { detail: `${sid} has no browser to hand over` });
        return;
      }
      const text = v.note === null ? null : (v.note.trim() || null);
      if (text === null) {
        ensureMaps(sid);
        const outbox = state.files.get(sid).outbox;
        const idx = outbox.findIndex((x) => x.path === "HANDOFF.md");
        if (idx >= 0) {
          outbox.splice(idx, 1);
          retireHandoffState(sid);
          refreshUsage();
        } else {
          retireHandoffState(sid);
        }
        sendJson(res, 200, { handoff: null });
        return;
      }
      row.browser_handoff = text;
      b.handoff = text;
      sessionAppEvent(sid, "browser_handoff", text);
      globalAppEvent("browser_handoff", sid, text);
      sendJson(res, 200, { handoff: text });
      return;
    }
    if (tail === "/browser/watch" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateBrowserWatchBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const on = v.on;
      const b = state.browser.get(sid);
      if (!b || !b.wanted) {
        sendJson(res, 409, { detail: `${sid} has no browser to watch` });
        return;
      }
      if (on) {
        const wasWatching = !!b.watching;
        if (!wasWatching) {
          b.watching = true;
          b.subject = null;
          b.frameSeq = 0;
          b.frameGen = (b.frameGen ?? 0) + 1;
        }
        sendJson(res, 200, { watching: true, subject: b.subject });
        if (b.up) emitBrowserFrame(sid, b);
        return;
      }
      b.watching = false;
      b.subject = null;
      b.frameSeq = 0;
      b.frameGen = 0;
      sessionAppEvent(sid, "browser_frame_off", "a viewer's off");
      sendJson(res, 200, { watching: false });
      return;
    }
    const frameReq = tail.match(/^\/browser\/frame\/(\d+)$/);
    if (frameReq && method === "GET") {
      const b = state.browser.get(sid);
      const seq = Number(frameReq[1]);
      if (!b || !b.frameSeq || (seq !== b.frameSeq
        && !(b.frameSeq > 1 && seq === b.frameSeq - 1))) {
        sendJson(res, 404, { detail: "frame gone" });
        return;
      }
      sendBuffer(res, 200, SAMPLE_JPEG,
        { "content-type": "image/jpeg",
          "cache-control": "private, no-store" });
      return;
    }
    const thumbReq = tail.match(/^\/thumbs\/(.+)$/);
    if (thumbReq && method === "GET") {
      const p = decodeCapture(thumbReq[1]);
      const slash = p.indexOf("/");
      const kind = slash >= 0 ? p.slice(0, slash) : p;
      const rel = slash >= 0 ? p.slice(slash + 1) : "";
      const f = state.files.get(sid) ?? { outbox: [], uploads: [] };
      let hit = null;
      if (kind === "outbox") hit = f.outbox.find((x) => x.path === rel) ?? null;
      else if (kind === "uploads") hit = f.uploads.find((x) => x.name === rel) ?? null;
      if (!hit) {
        sendJson(res, 404, { detail: "no such file" });
        return;
      }
      if (!hit.mime || !hit.mime.startsWith("image/")) {
        sendJson(res, 406, { detail: "not a picture" });
        return;
      }
      const shaTag = hit.sha256 ? `"${hit.sha256}"` : null;
      const verTag = `"${sid}:${p}:${hit.size}-${hit.mtime ?? hit.ts ?? 0}"`;
      const current = shaTag ?? verTag;
      if (matchesIfNoneMatch(req, current)
        || matchesIfNoneMatch(req, verTag)
        || (shaTag && matchesIfNoneMatch(req, shaTag))) {
        res.writeHead(304, { etag: current });
        res.end();
        return;
      }
      sendBuffer(res, 200, SAMPLE_JPEG, {
        "content-type": "image/jpeg",
        etag: current,
        "cache-control": "private, no-cache",
      });
      return;
    }
    if (tail === "/files/upload" && method === "POST") {
      ensureMaps(sid);
      const nameRaw = url.searchParams.get("name");
      if (nameRaw === null) {
        validationError(res, [missingErr("name", null, ["query"])]);
        return;
      }
      let name;
      try {
        name = safeRelpath(nameRaw);
      } catch (e) {
        sendJson(res, 400, { detail: String(e.message ?? e) });
        return;
      }
      const body = await readBody(req);
      const f = state.files.get(sid);
      const sha256 = hashBytes(body);
      const size = body.length;
      const mime = mimeForName(name);
      const now = Math.floor(Date.now() / 1000);
      const existing = f.uploads.find((u) => u.name === name);
      if (existing && existing.sha256 === sha256 && existing.size === size) {
        existing.mime = mime;
        existing.ts = now;
      } else {
        if (existing) {
          const taken = new Set(f.uploads.map((u) => u.name));
          name = freePath(name, taken);
        }
        f.uploads.push({ name, sha256, size, mime, ts: now });
      }
      refreshUsage();
      const detail = `${name} ${size}B ${mime}`;
      sessionAppEvent(sid, "file_uploaded", detail);
      globalAppEvent("file_uploaded", sid, detail);
      sendJson(res, 201, { name, sha256, size, mime });
      return;
    }
    if ((tail === "/files/keep" || tail === "/files/lib") && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateKeepBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const source = v.path;
      if (!source.startsWith("outbox/") && !source.startsWith("uploads/")) {
        sendJson(res, 404, { detail: `no such file: ${source}` });
        return;
      }
      const rel = source.replace(/^(outbox|uploads)\//, "");
      let wanted;
      try {
        wanted = v.asName ? safeRelpath(v.asName) : rel;
      } catch (e) {
        sendJson(res, 404, { detail: `no such file: ${e.message ?? e}` });
        return;
      }
      const f =
        state.files.get(sid)?.outbox.find((x) => x.path === rel)
        ?? state.files.get(sid)?.uploads.find((x) => x.name === rel);
      if (!f) {
        sendJson(res, 404, { detail: `no such file: ${rel}` });
        return;
      }
      const size = f.size;
      const mime = f.mime ?? mimeForName(rel);
      const sha256 = f.sha256 ?? hashBytes(Buffer.from(`demo file: ${rel}\n`, "utf8"));
      const now = Math.floor(Date.now() / 1000);
      let destPath;
      if (tail === "/files/keep") {
        const taken = new Set(state.kept.map((r) => r.path));
        destPath = freePath(`${sid}/${wanted}`, taken);
        const row = {
          path: destPath,
          size,
          mtime: now,
          sha256,
          mime,
        };
        state.kept.push(row);
        refreshUsage();
        const detail = JSON.stringify({ source, path: destPath });
        sessionAppEvent(sid, "file_kept", detail);
        globalAppEvent("file_kept", sid, detail);
        sendJson(res, 201, { ...row, ts: now });
        return;
      }
      const taken = new Set(state.lib.map((r) => r.path));
      destPath = freePath(wanted, taken);
      const row = {
        path: destPath,
        size,
        mtime: now,
        sha256,
        mime,
      };
      state.lib.push(row);
      refreshUsage();
      const detail = JSON.stringify({ source, path: destPath });
      sessionAppEvent(sid, "lib_saved", detail);
      globalAppEvent("lib_saved", sid, detail);
      sendJson(res, 201, { ...row, ts: now });
      return;
    }
    if (tail === "/files/attach" && method === "POST") {
      const body = await readJsonBody(req);
      const v = validateAttachBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      const source = v.source;
      const rawPath = v.path;
      const asName = v.asName;
      let hit = null;
      let derived = "";
      if (source === "keep") {
        const kr = state.kept.find((r) => r.path === rawPath);
        if (!kr) {
          sendJson(res, 404, { detail: `cannot attach: ${rawPath}` });
          return;
        }
        hit = kr;
        const slash = rawPath.indexOf("/");
        derived = slash >= 0 ? rawPath.slice(slash + 1) : rawPath;
      } else {
        const sfRow = findRow(source);
        if (!sfRow) {
          sendJson(res, 404, { detail: "no such session" });
          return;
        }
        if (!rawPath.startsWith("outbox/") && !rawPath.startsWith("uploads/")) {
          sendJson(res, 404, { detail: `cannot attach: ${rawPath}` });
          return;
        }
        const sf = state.files.get(source);
        const ob = sf?.outbox.find(
          (x) => x.path === rawPath.replace(/^outbox\//, ""),
        );
        const up = sf?.uploads.find(
          (x) => x.name === rawPath.replace(/^uploads\//, ""),
        );
        hit = ob ?? up ?? null;
        if (!hit) {
          const missingRel = rawPath.replace(/^(outbox|uploads)\//, "");
          sendJson(res, 404, { detail: `cannot attach: ${missingRel}` });
          return;
        }
        derived = rawPath.replace(/^(outbox|uploads)\//, "");
      }
      let name;
      try {
        name = safeRelpath(asName ? asName : derived);
      } catch (e) {
        sendJson(res, 404, { detail: `cannot attach: ${e.message ?? e}` });
        return;
      }
      ensureMaps(sid);
      const f = state.files.get(sid);
      const size = hit.size;
      const mime = hit.mime ?? mimeForName(derived);
      const sha256 = hit.sha256 ?? hashBytes(Buffer.from(
        `demo file: ${derived}\n`, "utf8",
      ));
      const now = Math.floor(Date.now() / 1000);
      const existing = f.uploads.find((u) => u.name === name);
      if (existing && existing.sha256 === sha256 && existing.size === size) {
        existing.mime = mime;
        existing.ts = now;
      } else {
        if (existing) {
          const taken = new Set(f.uploads.map((u) => u.name));
          name = freePath(name, taken);
        }
        f.uploads.push({ name, sha256, size, mime, ts: now });
      }
      refreshUsage();
      const detail = `${name} ${size}B (attached)`;
      sessionAppEvent(sid, "file_uploaded", detail);
      globalAppEvent("file_uploaded", sid, detail);
      sendJson(res, 201, { name, sha256, size, mime });
      return;
    }
    const uploadDelete = tail.match(/^\/files\/uploads\/(.+)$/);
    if (uploadDelete && method === "DELETE") {
      const name = decodeCapture(uploadDelete[1]);
      ensureMaps(sid);
      const f = state.files.get(sid);
      const idx = f.uploads.findIndex((u) => u.name === name);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such upload" });
        return;
      }
      const size = f.uploads[idx].size;
      f.uploads.splice(idx, 1);
      refreshUsage();
      const detail = `uploads/${name}`;
      sessionAppEvent(sid, "file_deleted", detail);
      globalAppEvent("file_deleted", sid, detail);
      sendJson(res, 200, { deleted: detail, size });
      return;
    }
    const uploadRename = tail.match(/^\/files\/uploads\/(.+)$/);
    if (uploadRename && method === "PATCH") {
      const name = decodeCapture(uploadRename[1]);
      const body = await readJsonBody(req);
      const v = validateRenameBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      ensureMaps(sid);
      const f = state.files.get(sid);
      const idx = f.uploads.findIndex((u) => u.name === name);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such upload" });
        return;
      }
      let target;
      try {
        const dRel = renameRel(v.to, "uploads");
        target = safeRelpath(dRel);
      } catch (e) {
        sendJson(res, 404, { detail: String(e.message ?? e) });
        return;
      }
      const srcRel = f.uploads[idx].name;
      if (target !== srcRel) {
        if (f.uploads.some((u) => u.name === target)) {
          sendJson(res, 404, { detail: `uploads/${target} already exists` });
          return;
        }
        f.uploads[idx].name = target;
      }
      const detail = `uploads/${name} -> ${target}`;
      sessionAppEvent(sid, "file_renamed", detail);
      globalAppEvent("file_renamed", sid, detail);
      sendJson(res, 200, { from: srcRel, to: target, size: f.uploads[idx].size });
      return;
    }
    const outboxDelete = tail.match(/^\/files\/outbox\/(.+)$/);
    if (outboxDelete && method === "DELETE") {
      const p = decodeCapture(outboxDelete[1]);
      ensureMaps(sid);
      const f = state.files.get(sid);
      const idx = f.outbox.findIndex((x) => x.path === p);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such file" });
        return;
      }
      const size = f.outbox[idx].size;
      f.outbox.splice(idx, 1);
      refreshUsage();
      const detail = `outbox/${p}`;
      sessionAppEvent(sid, "file_deleted", detail);
      globalAppEvent("file_deleted", sid, detail);
      retireHandoffAfterRemoval(sid);
      sendJson(res, 200, { deleted: detail, size });
      return;
    }
    const outboxRename = tail.match(/^\/files\/outbox\/(.+)$/);
    if (outboxRename && method === "PATCH") {
      const p = decodeCapture(outboxRename[1]);
      const body = await readJsonBody(req);
      const v = validateRenameBody(body);
      if (v.errors.length) {
        validationError(res, v.errors);
        return;
      }
      ensureMaps(sid);
      const f = state.files.get(sid);
      const idx = f.outbox.findIndex((x) => x.path === p);
      if (idx < 0) {
        sendJson(res, 404, { detail: "no such file" });
        return;
      }
      let target;
      try {
        const dRel = renameRel(v.to, "outbox");
        target = safeOutboxRel(dRel);
      } catch (e) {
        sendJson(res, 404, { detail: String(e.message ?? e) });
        return;
      }
      if (target !== p) {
        if (f.outbox.some((x) => x.path === target)) {
          sendJson(res, 404, { detail: `outbox/${target} already exists` });
          return;
        }
        f.outbox[idx].path = target;
      }
      const detail = `outbox/${p} -> ${target}`;
      sessionAppEvent(sid, "file_renamed", detail);
      globalAppEvent("file_renamed", sid, detail);
      if (p === "HANDOFF.md" && target !== "HANDOFF.md") {
        retireHandoffAfterRemoval(sid);
      }
      sendJson(res, 200, { from: p, to: target, size: f.outbox[idx].size });
      return;
    }
    if (tail === "/files/archive" && method === "GET") {
      ensureMaps(sid);
      const f = state.files.get(sid);
      const requested = url.searchParams.getAll("path");
      if (!requested.length) {
        validationError(res, [missingErr("path", null, ["query"])]);
        return;
      }
      const paths = requested;
      // mirrors app.delivery.service.archive_entries: entries are relative
      // to the selected folder/area, collisions suffix the last component,
      // and the zip is named for the deepest shared directory
      const firstWin = new Map();
      let bad = null;
      const addMatch = (kind, rp, arc) => {
        const key = `${kind}/${rp}`;
        if (!firstWin.has(key)) firstWin.set(key, arc);
      };
      for (const raw of paths) {
        const cleaned = String(raw ?? "")
          .replace(/\\/g, "/")
          .replace(/^\/+/, "")
          .replace(/\/+$/, "");
        const slash = cleaned.indexOf("/");
        const kind = slash >= 0 ? cleaned.slice(0, slash) : cleaned;
        const rel = slash >= 0 ? cleaned.slice(slash + 1) : "";
        const prefix = rel.replace(/\/+$/, "");
        let matched = false;
        if (kind === "outbox") {
          for (const row of f.outbox ?? []) {
            const rp = row.path;
            if (!prefix) {
              addMatch(kind, rp, rp);
              matched = true;
            } else if (rp === prefix) {
              addMatch(kind, rp, basename(rp));
              matched = true;
            } else if (rp.startsWith(prefix + "/")) {
              addMatch(kind, rp, rp.slice(prefix.length + 1));
              matched = true;
            }
          }
          if (!matched) {
            bad = `nothing to archive at ${raw}`;
            break;
          }
        } else if (kind === "uploads") {
          for (const u of f.uploads ?? []) {
            const n = u.name;
            if (!prefix) {
              addMatch(kind, n, n);
              matched = true;
            } else if (n === prefix) {
              addMatch(kind, n, basename(n));
              matched = true;
            } else if (n.startsWith(prefix + "/")) {
              addMatch(kind, n, n.slice(prefix.length + 1));
              matched = true;
            }
          }
          if (!matched) {
            bad = `no such upload: ${prefix}`;
            break;
          }
        } else {
          bad = `unknown archive path: ${raw}`;
          break;
        }
      }
      if (bad) {
        sendJson(res, 404, { detail: bad });
        return;
      }
      if (!firstWin.size) {
        sendJson(res, 404, { detail: `nothing to archive at ${paths.join(", ")}` });
        return;
      }
      const single = paths.length === 1;
      let name;
      let common = "";
      if (single) {
        const cleaned = String(paths[0] ?? "")
          .replace(/\\/g, "/")
          .replace(/^\/+/, "")
          .replace(/\/+$/, "");
        const slash = cleaned.indexOf("/");
        const kind = slash >= 0 ? cleaned.slice(0, slash) : cleaned;
        const rel = slash >= 0 ? cleaned.slice(slash + 1) : "";
        const prefix = rel.replace(/\/+$/, "");
        name = prefix ? basename(prefix) : kind;
      } else {
        const kinds = new Set(
          [...firstWin.keys()].map((k) => k.slice(0, k.indexOf("/"))),
        );
        if (kinds.size === 1) {
          const rps = [...firstWin.keys()].map((k) =>
            k.slice(k.indexOf("/") + 1),
          );
          let parts = rps[0].split("/").slice(0, -1);
          for (const rp of rps.slice(1)) {
            const d = rp.split("/").slice(0, -1);
            let i = 0;
            while (i < parts.length && i < d.length && parts[i] === d[i]) i++;
            parts = parts.slice(0, i);
          }
          common = parts.join("/");
        }
        name = common ? basename(common) : "files";
      }
      const safe = String(name).replace(/"/g, "").replace(/\//g, "_");
      const label = `${safe}.zip`;
      const used = new Set();
      const freeArc = (arc) => {
        if (!used.has(arc)) {
          used.add(arc);
          return arc;
        }
        const slash = arc.lastIndexOf("/");
        const head = slash >= 0 ? arc.slice(0, slash) : "";
        const base = slash >= 0 ? arc.slice(slash + 1) : arc;
        const dot = base.indexOf(".");
        const stem = dot >= 0 ? base.slice(0, dot) : base;
        const ext = dot >= 0 ? base.slice(dot) : "";
        for (let i = 1; i < 100000; i++) {
          const cand = head ? `${head}/${stem}.${i}${ext}` : `${stem}.${i}${ext}`;
          if (!used.has(cand)) {
            used.add(cand);
            return cand;
          }
        }
        return arc;
      };
      const entries = [];
      for (const [key, firstArc] of firstWin.entries()) {
        const slash = key.indexOf("/");
        const kind = key.slice(0, slash);
        const rp = key.slice(slash + 1);
        let arc = firstArc;
        if (!single) {
          if (common && rp.startsWith(common + "/")) {
            arc = rp.slice(common.length + 1);
          } else {
            arc = rp;
          }
        }
        const nameArc = freeArc(arc);
        entries.push({
          name: nameArc,
          data: Buffer.from(`demo archive entry: ${kind}/${rp}\n`, "utf8"),
        });
      }
      const zip = makeZip(entries);
      sendBuffer(res, 200, zip, {
        "content-type": "application/zip",
        "content-disposition": `attachment; filename="${label}"`,
      });
      return;
    }
    const fileDownload = tail.match(/^\/files\/(.+)$/);
    if (fileDownload && method === "GET") {
      const p = decodeCapture(fileDownload[1]);
      if (!p.startsWith("outbox/") && !p.startsWith("uploads/")) {
        sendJson(res, 404, { detail: "no such file" });
        return;
      }
      const slash = p.indexOf("/");
      const kind = slash >= 0 ? p.slice(0, slash) : p;
      const rel = slash >= 0 ? p.slice(slash + 1) : "";
      const f = state.files.get(sid) ?? { outbox: [], uploads: [] };
      const hit = kind === "outbox"
        ? f.outbox.find((x) => x.path === rel) ?? null
        : f.uploads.find((x) => x.name === rel) ?? null;
      if (!hit) {
        sendJson(res, 404, { detail: "no such file" });
        return;
      }
      const mime = hit.mime ?? mimeForName(rel);
      const headers = {
        "content-disposition":
          `attachment; filename="${basename(rel)}"`,
      };
      if (mime.startsWith("image/")) {
        sendBuffer(res, 200, SAMPLE_JPEG,
          { "content-type": mime, ...headers });
      } else {
        sendText(res, 200, `demo file: ${p}\n`, mime, headers);
      }
      return;
    }
    sendJson(res, 404, { detail: "not found" });
  }

  async function handle(req, res) {
    let url;
    try {
      url = new URL(req.url ?? "/", `http://${host}:${port}`);
    } catch {
      sendJson(res, 400, { detail: "bad url" });
      return;
    }
    const path = decodeCapture(url.pathname);
    if (path === "/healthz") {
      sendJson(res, 200, {
        ok: true,
        version: "0.1.0",
        api: "v1",
        boot_reconciled: [],
      });
      return;
    }
    if (path.startsWith("/api/")) {
      try {
        await handleApi(req, res, url);
      } catch (e) {
        if (e && typeof e === "object" && e.status === 422 && e.detail) {
          sendJson(res, 422, { detail: e.detail });
          return;
        }
        throw e;
      }
      return;
    }
    const spaRel = path.slice(1);
    if (spaRel.startsWith("api/") || spaRel.startsWith("panel/")
      || spaRel.startsWith("healthz") || spaRel.startsWith("openapi")
      || spaRel.startsWith("docs")) {
      sendJson(res, 404, { detail: "not found" });
      return;
    }
    if (req.method !== "GET" && req.method !== "HEAD") {
      sendJson(res, 405, { detail: "Method Not Allowed" });
      return;
    }
    // the mounted /assets tree: only real files inside dist; a directory,
    // a missing name or an escaping symlink is the 404 the mount gives.
    if (path === "/assets" || path.startsWith("/assets/")) {
      const relAsset = path === "/assets" ? ""
        : path.slice("/assets/".length);
      const file = resolve(distRoot, "assets", relAsset);
      let real = null;
      try {
        real = existsSync(file) ? realpathSync(file) : null;
      } catch {
        real = null;
      }
      if (real && real.startsWith(distPrefix)) {
        try {
          if (statSync(real).isFile()) {
            sendFile(res, real);
            return;
          }
        } catch {
          /* vanished between checks */
        }
      }
      sendJson(res, 404, { detail: "not found" });
      return;
    }
    // the desktop console: /desktop or /desktop.html, through the same
    // containment check as every served file; an escape falls back to index.
    if (path === "/desktop" || path === "/desktop/" || path === "/desktop.html") {
      const file = join(distRoot, "desktop.html");
      let real = null;
      try {
        real = existsSync(file) ? realpathSync(file) : null;
      } catch {
        real = null;
      }
      if (real && real.startsWith(distPrefix)) {
        try {
          if (statSync(real).isFile()) {
            sendFile(res, real);
            return;
          }
        } catch {
          /* vanished between checks */
        }
      }
    }
    const rel = path === "/" ? "index.html" : path.replace(/^\/+/, "");
    const file = resolve(distRoot, rel);
    if (file.startsWith(distPrefix) && existsSync(file)) {
      let real = null;
      try {
        real = realpathSync(file);
      } catch {
        /* vanished between checks */
      }
      if (real && real.startsWith(distPrefix)) {
        try {
          if (statSync(real).isFile()) {
            sendFile(res, real);
            return;
          }
        } catch {
          /* vanished between checks */
        }
      }
    }
    // SPA fallback: the phone UI's index.html for unknown routes
    const index = join(distRoot, "index.html");
    if (existsSync(index)) {
      sendFile(res, index);
      return;
    }
    sendText(res, 503, "ui/dist is missing — run npm run build in ui/ first\n");
  }

  function sendFile(res, file) {
    try {
      const buf = readFileSync(file);
      const type = MIME[extname(file)] ?? "application/octet-stream";
      res.writeHead(200, {
        "content-type": type,
        "content-length": buf.length,
        "cache-control": file.includes("/assets/") ? "public, max-age=31536000, immutable" : "no-cache",
      });
      res.end(buf);
    } catch (e) {
      sendText(res, 500, `demo server could not read ${file}: ${e}\n`);
    }
  }

  return new Promise((resolvePromise, reject) => {
    const server = createServer((req, res) => {
      void handle(req, res).catch((e) => {
        try {
          sendJson(res, 500, { detail: String(e) });
        } catch {
          /* socket gone */
        }
      });
    });
    server.on("error", reject);
    server.listen(port, host, () => {
      const addr = server.address();
      const p = typeof addr === "object" && addr ? addr.port : port;
      resolvePromise({
        server,
        port: p,
        host,
        url: `http://${host}:${p}`,
        close: () =>
          new Promise((r) => {
            for (const c of streams) {
              try {
                c.res.end();
              } catch {
                /* already closed */
              }
            }
            streams.length = 0;
            server.close(() => r());
            server.closeAllConnections?.();
          }),
      });
    });
  });
}

const isMain =
  process.argv[1] &&
  resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isMain) {
  const port = Number(process.env.DEMO_PORT ?? 8472);
  const demo = await startDemoServer({ port });
  console.log("Servitor demo UI");
  console.log(`  phone UI:   ${demo.url}/`);
  console.log(`  desktop UI: ${demo.url}/desktop`);
  console.log(`  sessions:   s-demo (chat), s-dialog (dialog + browser), s-strict, s-write, s-idle`);
  console.log(`  fixtures:   ${demo.url}/#/s/s-demo · ${demo.url}/desktop#/s/s-demo`);
  console.log("Press Ctrl-C to stop.");
  process.on("SIGINT", async () => {
    await demo.close();
    process.exit(0);
  });
}
