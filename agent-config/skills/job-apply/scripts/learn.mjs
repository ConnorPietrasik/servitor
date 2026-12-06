#!/usr/bin/env node
/**
 * learn.mjs — the job-apply skill's ledger writer.
 *
 *   node learn.mjs add  --host <host> --title "..." --verified "<command or
 *                       selector that worked>" --because "<failure it avoids>"
 *                       [--board <ats>] [--job <slug>] [--url <application url>]
 *                       [--force]
 *   node learn.mjs show <host> | --all
 *   node learn.mjs list
 *
 * One fact per JSON line in the session's own outbox:
 * `outbox/learnings/ledger.jsonl`. The id is the hash of the fact (its command
 * and the failure it avoids), so the same discovery found twice is one line.
 *
 * There is no promote command: the app sweeps this file into the human's
 * review queue (app/learn.py), and an accept writes
 * `lib/jobs/apply/learnings/<host>.jsonl`, which every session reads read-only
 * at `./lib`.
 */
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
} from 'node:fs';
import { createHash } from 'node:crypto';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const SKILL = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const ATS = resolve(SKILL, 'references', 'ats.md');
// Both paths are the session's own cwd-relative binds (its workdir): no env
// knobs — a session's env is a closed allowlist (app/rpc/launch.py), so an
// override could never reach one anyway.
const INSTALLED = 'lib/jobs/apply/learnings'; // readable at ./lib, read-only
const OUT = 'outbox/learnings';
const LEDGER = 'ledger.jsonl';

// the caps mirror app/learn.py
const MAX_FIELD = 240;
const MAX_URL = 300;
const MAX_HOST = 120;
const FIELDS = ['host', 'board', 'job', 'url', 'seen', 'title', 'verified', 'because'];

const args = process.argv.slice(2);
const flags = {};
const positional = [];
// A value may legitimately start with `--` (a selector, a shell fragment),
// so the boolean set decides: a value flag eats the next token unless that
// token is itself a flag (`--host --force` is a missing value, not a host).
const VALUE_FLAGS = new Set(['host', 'title', 'verified', 'because', 'board', 'job', 'url', 'seen']);
const BOOL_FLAGS = new Set(['force', 'all', 'json']);
const isFlagTok = (t) => /^--[a-z][a-z0-9-]*(=|$)/.test(t);
for (let i = 0; i < args.length; i += 1) {
  const a = args[i];
  if (!a.startsWith('--')) {
    positional.push(a);
    continue;
  }
  const eq = a.indexOf('=');
  if (eq > 2) {
    flags[a.slice(2, eq)] = a.slice(eq + 1);  // --key="value with dashes"
    continue;
  }
  const key = a.slice(2);
  if (BOOL_FLAGS.has(key)) {
    flags[key] = true;
    continue;
  }
  const next = args[i + 1];
  if (VALUE_FLAGS.has(key) && next !== undefined && !isFlagTok(next)) {
    flags[key] = next;
    i += 1;
  } else {
    // missing value (or an unknown flag): falsy, so the required-field
    // check below refuses it instead of ingesting garbage
    flags[key] = flags[key] ?? false;
  }
}
const cmd = positional[0];

const oneLine = (v, cap) =>
  String(v ?? '')
    .replace(/[\x00-\x1f\x7f]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, cap);

const cleanHost = (v) =>
  String(v ?? '')
    .trim()
    .toLowerCase()
    .split('://').pop()
    .split('/')[0]
    .split('?')[0]
    .split('@').pop()
    .split(':')[0]
    .replace(/[^a-z0-9.-]/g, '')
    // leading dots go the way the library filename goes (a leading dot is
    // stripped there, so a host that keeps one files under another key)
    .replace(/^\.+/, '')
    .slice(0, MAX_HOST);

const norm = (s) => String(s ?? '').toLowerCase().replace(/\s+/g, ' ').trim();
// the fact, not its provenance: two sessions that met the same quirk collide
const factId = (verified, because) =>
  createHash('sha256').update(`${norm(verified)}|${norm(because)}`, 'utf8').digest('hex').slice(0, 12);

function makeEntry(raw) {
  const e = {
    host: cleanHost(raw.host),
    board: oneLine(raw.board, MAX_FIELD),
    job: oneLine(raw.job, MAX_FIELD),
    url: oneLine(raw.url, MAX_URL),
    seen: oneLine(raw.seen, 40),
    title: oneLine(raw.title, MAX_FIELD),
    verified: oneLine(raw.verified, MAX_FIELD),
    because: oneLine(raw.because, MAX_FIELD),
  };
  if (!e.host || !e.title || !e.verified || !e.because) return null;
  e.id = factId(e.verified, e.because);
  return e;
}

function parse(file) {
  if (!existsSync(file)) return [];
  const out = [];
  const seen = new Set();
  for (const line of readFileSync(file, 'utf8').split('\n')) {
    const t = line.trim();
    if (!t) continue;
    let e;
    try {
      e = makeEntry(JSON.parse(t));
    } catch {
      continue;
    }
    if (!e || seen.has(e.id)) continue;
    seen.add(e.id);
    out.push(e);
  }
  return out;
}

const stagedFile = () => resolve(OUT, LEDGER);
const installedFile = (host) => resolve(INSTALLED, `${host}.jsonl`);

function installedAll() {
  if (!existsSync(INSTALLED)) return {};
  const by = {};
  const files = readdirSync(INSTALLED).filter((f) => f.endsWith('.jsonl')).sort();
  const known = new Set(files);
  for (const f of files) {
    const stem = f.slice(0, -'.jsonl'.length);
    // a collision artifact only when the base file exists; otherwise a `.<n>`
    // tail is the host (an address-shaped key), not the push's suffix
    const m = stem.match(/\.\d+$/);
    if (m && known.has(`${stem.slice(0, m.index)}.jsonl`)) continue;
    const host = cleanHost(stem);
    if (!host) continue;
    // two files, one host key: keep the first (sorted) file, deterministically
    if (host in by) continue;
    by[host] = parse(resolve(INSTALLED, f));
  }
  return by;
}

// "one fact, one home": a distinctive token already in the board notes is a
// flag for the reviewer, not a refusal.
const DISTINCTIVE =
  /[.#][A-Za-z][A-Za-z0-9_-]{4,}|__[A-Za-z][A-Za-z0-9]{3,}|rcf\d+|['"`][^'"`\s]{5,}['"`]|\b[A-Za-z]+ProfileFields\.\w+/g;

function knownFrom(e) {
  if (!existsSync(ATS)) return null;
  const hay = norm(readFileSync(ATS, 'utf8'));
  for (const raw of new Set((e.verified.match(DISTINCTIVE) || []).map((t) => norm(t.replace(/^["'`]|["'`]$/g, ''))))) {
    if (!raw) continue;
    const hits = hay.split(raw).length - 1;
    if (hits > 0 && hits <= 3) return `ats.md (${raw})`;
  }
  return null;
}

function render(e, mark) {
  const bits = [e.board && `board ${e.board}`, e.job && `job ${e.job}`, e.seen && `seen ${e.seen}`]
    .filter(Boolean)
    .join(' · ');
  return [
    `${mark} ${e.host} — ${e.title}  [${e.id}]`,
    `  verified: ${e.verified}`,
    `  because:  ${e.because}`,
    bits ? `  ${bits}` : '',
    e.url ? `  url:      ${e.url}` : '',
  ]
    .filter(Boolean)
    .join('\n');
}

if (cmd === 'add') {
  const e = makeEntry({
    host: flags.host || positional[1],
    title: flags.title,
    verified: flags.verified,
    because: flags.because,
    board: flags.board,
    job: flags.job,
    url: flags.url,
    seen: flags.seen || new Date().toISOString().slice(0, 10),
  });
  for (const [name, v] of [
    ['--host', flags.host || positional[1]],
    ['--title', flags.title],
    ['--verified', flags.verified],
    ['--because', flags.because],
  ]) {
    if (!v) {
      console.error(`error: ${name} is required`);
      process.exit(2);
    }
  }
  if (!e) {
    console.error('error: the entry is not a fact (the host did not survive its shape, or a field is empty)');
    process.exit(2);
  }
  for (const [name, v, cap] of [
    ['verified', flags.verified, MAX_FIELD],
    ['because', flags.because, MAX_FIELD],
    ['title', flags.title, MAX_FIELD],
  ]) {
    if (String(v).length > cap) {
      console.error(`error: ${name} is ${String(v).length} chars (cap ${cap}). Cut it to the fact — the longer version belongs in ats.md.`);
      process.exit(2);
    }
  }
  const installed = installedAll();
  const mine = parse(stagedFile());
  const hit = (installed[e.host] || []).find((m) => m.id === e.id);
  if (hit) {
    // --force cannot help here: the id IS the content, so a re-staged copy
    // is byte-identical and an accept of it can never install anything.
    // The way back is prune-from-Findings (then add stages it again) or
    // reworded fields (which make it a different fact).
    console.log(`already installed for ${e.host} (id ${e.id}): ${hit.verified}`);
    console.log('Nothing written — there is nothing new to stage. If that note is now wrong, prune it from Findings first (or reword the fact: a different command or reason is a different id).');
    process.exit(0);
  }
  if (mine.some((m) => m.id === e.id) && !flags.force) {
    console.log(`already recorded this session (id ${e.id}) — nothing written`);
    process.exit(0);
  }
  mkdirSync(OUT, { recursive: true });
  const line = {};
  for (const k of FIELDS) line[k] = e[k];
  line.id = e.id;
  appendFileSync(stagedFile(), JSON.stringify(line) + '\n');
  const dup = mine.find((m) => norm(m.verified) === norm(e.verified) && m.id !== e.id);
  const known = knownFrom(e);
  console.log(`recorded (id ${e.id}) → ${stagedFile()}`);
  if (dup) console.log(`note: the same command is already recorded with a different reason (id ${dup.id}) — the human will keep one of the two`);
  if (known) console.log(`note: this reuses a token from ${known}. If the board notes are wrong, say so at review; if it is really a different fact, that is what --force is for.`);
  console.log(render(e, '+'));
  process.exit(0);
}

if (cmd === 'show') {
  const host = flags.all ? null : cleanHost(positional[1]);
  if (!host && !flags.all) {
    console.error('usage: learn.mjs show <host> | --all');
    process.exit(2);
  }
  const installed = installedAll();
  const knownIds = new Set(Object.values(installed).flat().map((e) => e.id));
  const staged = parse(stagedFile()).filter(
    (e) => (host === null || e.host === host) && !knownIds.has(e.id),
  );
  if (flags.json) {
    const shown = Object.fromEntries(
      Object.entries(installed).filter(([h]) => host === null || h === host),
    );
    console.log(JSON.stringify({ installed: shown, staged }));
    process.exit(0);
  }
  let printed = 0;
  for (const [h, rows] of Object.entries(installed)) {
    if (host !== null && h !== host) continue;
    for (const e of rows) {
      console.log(render(e, '·'));
      printed += 1;
    }
  }
  for (const e of staged) {
    console.log(render(e, '⚠ STAGED (this session, not yet accepted)'));
    printed += 1;
  }
  if (!printed) console.log(`nothing recorded for "${host || '--all'}" yet — verify and \`add\` as you go.`);
  process.exit(0);
}

if (cmd === 'list') {
  const installed = installedAll();
  const staged = parse(stagedFile());
  const hosts = [...new Set([...Object.keys(installed), ...staged.map((e) => e.host)])].sort();
  if (!hosts.length) {
    console.log('nothing recorded anywhere yet');
    process.exit(0);
  }
  const bytes = (h) => (existsSync(installedFile(h)) ? readFileSync(installedFile(h)).length : 0);
  for (const h of hosts) {
    const inst = (installed[h] || []).length;
    const mine = staged.filter((e) => e.host === h).length;
    console.log(`${h.padEnd(34)} installed ${String(inst).padStart(3)}  staged ${String(mine).padStart(3)}  ${Math.round(bytes(h) / 1024)}K`);
  }
  process.exit(0);
}

console.log(`usage:
  learn.mjs add --host <host> --title "..." --verified "<what worked>" --because "<failure it avoids>" [--board <ats>] [--job <slug>] [--url <url>] [--force]
  learn.mjs show <host> | --all
  learn.mjs list

writes ${stagedFile()} — a human accepts from there into ${INSTALLED}/<host>.jsonl
in the app.`);
