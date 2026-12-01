#!/usr/bin/env node
/**
 * learn.mjs — the job-apply skill's learning ledger.
 *
 *   node learn.mjs add  --host <host> --title "..." --verified "<command or
 *                       selector that worked>" --because "<failure it avoids>"
 *                       [--board <ats>] [--url <application url>]
 *   node learn.mjs show <host> | --all
 *   node learn.mjs list
 *   node learn.mjs merge <kept-learnings-file> [--dest <dir>] [--dry-run]
 *
 * Two stores, one format. A session may only WRITE to its own outbox
 * (`outbox/learnings/<host>.md`) — the installed skill is a read-only config
 * lower, per-session edits would be invisible to every other session and gone at
 * release. A human promotes outbox entries into the installed store
 * (`references/learnings/<host>.md`, under git) with `merge`, then `make sync`.
 * So knowledge travels the same one-way path as everything else: agent proposes,
 * human commits, config reaches the next session at spawn.
 *
 * The ledger is the antidote to folklore: entries are structured, deduplicated by
 * content hash, length-capped, and refused when the fact already lives in
 * references/ats.md (which would be context paid twice). `--force` overrides.
 */
import { readFileSync, writeFileSync, existsSync, mkdirSync, readdirSync, appendFileSync } from 'node:fs';
import { dirname, resolve, basename } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

const SKILL = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const INSTALLED = resolve(SKILL, 'references', 'learnings');
const ATS = resolve(SKILL, 'references', 'ats.md');
const OUTBOX = process.env.SERVITOR_LEARN_DIR || 'outbox/learnings';
const MAX_FIELD = 240; // one fact, one line — a learning that needs a paragraph is a lesson for ats.md

const args = process.argv.slice(2);
const flags = {};
const positional = [];
for (let i = 0; i < args.length; i += 1) {
  const a = args[i];
  if (a.startsWith('--')) {
    const key = a.slice(2);
    if (i + 1 < args.length && !args[i + 1].startsWith('--')) flags[key] = args[(i += 1)];
    else flags[key] = true;
  } else positional.push(a);
}
const cmd = positional[0];

const slug = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
const norm = (s) => String(s).toLowerCase().replace(/\s+/g, ' ').trim();
// The dedupe key is the *fact*, not its provenance: the same discovery reached from
// a different URL or on a later date must collide.
const hash = (e) =>
  createHash('sha256').update(`${norm(e.verified)}|${norm(e.because)}`).digest('hex').slice(0, 12);

function render(e) {
  return [
    `### ${e.host} — ${e.title}`,
    `- board: ${e.board || 'not stated'}`,
    `- url: ${e.url || 'not stated'}`,
    `- seen: ${e.seen}`,
    `- verified: ${e.verified}`,
    `- because: ${e.because}`,
    `<!-- id ${e.id} -->`,
  ].join('\n');
}

function parse(file) {
  if (!existsSync(file)) return [];
  const entries = [];
  for (const block of readFileSync(file, 'utf8').split(/^### /m).slice(1)) {
    const [head, ...rest] = block.split('\n');
    const body = rest.join('\n');
    const field = (name) => (body.match(new RegExp(`^- ${name}: (.*)$`, 'm')) || [])[1] || '';
    const id = (body.match(/<!-- id ([0-9a-f]{12}) -->/) || [])[1] || '';
    const [host, ...title] = head.split(' — ');
    entries.push({
      host: host.trim(),
      title: title.join(' — ').trim(),
      board: field('board'),
      url: field('url'),
      seen: field('seen'),
      verified: field('verified'),
      because: field('because'),
      id,
    });
  }
  return entries;
}

const installedFile = (host) => resolve(INSTALLED, `${host}.md`);
const outboxFile = (host) => resolve(OUTBOX, `${host}.md`);

function allInstalled() {
  if (!existsSync(INSTALLED)) return [];
  return readdirSync(INSTALLED)
    .filter((f) => f.endsWith('.md'))
    .flatMap((f) => parse(resolve(INSTALLED, f)));
}

// A fact already in the hand-written board notes must not be paid for twice.
// Only DISTINCTIVE tokens count (an identifier that appears ≤3 times in the
// source): `[role=listbox]` is vocabulary, `#main-attachment` is a fact.
function alreadyKnown(e) {
  const raw = e.verified.match(
    /[.#][A-Za-z][A-Za-z0-9_-]{4,}|__[A-Za-z][A-Za-z0-9]{3,}|["'`][^"'`\n]{5,}["'`]|rcf\d+|\b[A-Za-z]+ProfileFields\.\w+/g,
  ) || [];
  const tokens = [...new Set(raw.map((t) => norm(t.replace(/^["'`]|["'`]$/g, ''))))];
  if (!tokens.length) return null;
  const sources = [
    ['ats.md', existsSync(ATS) ? readFileSync(ATS, 'utf8') : ''],
    [`${e.host}.md (installed)`, existsSync(installedFile(e.host)) ? readFileSync(installedFile(e.host), 'utf8') : ''],
  ];
  for (const [name, text] of sources) {
    if (!text) continue;
    const hay = norm(text);
    const distinctive = tokens.filter((t) => {
      const hits = (hay.match(new RegExp(t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'g')) || []).length;
      return hits > 0 && hits <= 3; // present, and rare enough to be a fact not vocabulary
    });
    if (distinctive.length) return `${name} (${distinctive[0]})`;
  }
  return null;
}

function header(host) {
  return `# ${host} — verified field notes\n\nWritten by job-apply sessions, promoted by hand. Every entry is a\ncommand or selector that worked and the failure it avoids. Prune what stops\nbeing true; the ledger has no retention policy but its reader.\n`;
}

if (cmd === 'add') {
  const e = {
    host: slug(flags.host || positional[1]),
    title: (flags.title || '').trim(),
    board: flags.board || '',
    url: flags.url || '',
    seen: `${new Date().toISOString().slice(0, 10)} ${process.env.USER || process.env.LOGNAME || 'slot?'}`,
    verified: (flags.verified || '').trim(),
    because: (flags.because || '').trim(),
  };
  for (const [name, v] of [['--host', e.host], ['--title', e.title], ['--verified', e.verified], ['--because', e.because]]) {
    if (!v) {
      console.error(`error: ${name} is required (a fact with no command or no reason is folklore)`);
      process.exit(2);
    }
  }
  for (const [name, v] of [['verified', e.verified], ['because', e.because], ['title', e.title]]) {
    if (v.length > MAX_FIELD) {
      console.error(`error: ${name} is ${v.length} chars (cap ${MAX_FIELD}). Cut it to the fact, or propose an ats.md edit.`);
      process.exit(2);
    }
    if (/[\r\n]/.test(v)) {
      console.error(`error: ${name} must be one line`);
      process.exit(2);
    }
  }
  e.id = hash(e);
  const file = outboxFile(e.host);
  const mine = parse(file);
  if (mine.some((m) => m.id === e.id)) {
    console.log(`already recorded this session (id ${e.id}) — nothing written`);
    process.exit(0);
  }
  const dup = allInstalled().find((m) => m.id === e.id);
  if (dup && !flags.force) {
    console.log(`already installed for ${e.host} (id ${e.id}): ${dup.verified}\nNothing written. If that entry is now WRONG, edit ats.md/${dup.host}.md in the repo instead of adding a second fact.`);
    process.exit(0);
  }
  const known = alreadyKnown(e);
  if (known && !flags.force) {
    console.error(`error: "${e.verified}" reuses a token already in ${known}.`);
    console.error('If the board notes are wrong or incomplete, fix them in the repo (one fact, one home).');
    console.error('If this really is a different fact, re-run with --force and make the wording say how.');
    process.exit(3);
  }
  mkdirSync(OUTBOX, { recursive: true });
  if (!existsSync(file)) writeFileSync(file, header(e.host) + '\n');
  appendFileSync(file, `\n${render(e)}\n`);
  console.log(`recorded (id ${e.id}${known ? `, shares a token with ${known}` : ''}) → ${file}`);
  console.log(render(e));
  process.exit(0);
}

if (cmd === 'show') {
  const host = slug(positional[1]);
  if (!host && !flags.all) {
    console.error('usage: learn.mjs show <host> | --all');
    process.exit(2);
  }
  const installed = flags.all ? allInstalled() : parse(installedFile(host));
  const fresh = flags.all
    ? existsSync(OUTBOX)
      ? readdirSync(OUTBOX).filter((f) => f.endsWith('.md')).flatMap((f) => parse(resolve(OUTBOX, f)))
      : []
    : parse(outboxFile(host));
  const seen = new Set();
  for (const [label, list] of [['installed', installed], ['this session (outbox, not yet promoted)', fresh]]) {
    const rows = list.filter((e) => !seen.has(e.id) && !!seen.add(e.id));
    if (!rows.length) continue;
    console.log(`## ${label}\n`);
    for (const e of rows) console.log(`${render(e)}\n`);
  }
  if (!seen.size) console.log(`no recorded facts for "${host}" yet — verify and \`add\` them as you go.`);
  process.exit(0);
}

if (cmd === 'list') {
  const rows = [];
  const hosts = new Set([...(existsSync(INSTALLED) ? readdirSync(INSTALLED) : []), ...(existsSync(OUTBOX) ? readdirSync(OUTBOX) : [])]
    .filter((f) => f.endsWith('.md')).map((f) => f.replace(/\.md$/, '')));
  for (const host of [...hosts].sort()) {
    const inst = parse(installedFile(host));
    const out = parse(outboxFile(host));
    const bytes = existsSync(installedFile(host)) ? readFileSync(installedFile(host)).length : 0;
    rows.push(`${host.padEnd(34)} installed ${String(inst.length).padStart(3)}  staged ${String(out.length).padStart(3)}  ${String(Math.round(bytes / 1024)) + 'K'}`);
  }
  console.log(rows.length ? rows.join('\n') : 'no learnings recorded');
  process.exit(0);
}

if (cmd === 'merge') {
  const src = positional[1];
  const dest = resolve(flags.dest || INSTALLED);
  if (!src || !existsSync(src)) {
    console.error(`usage: learn.mjs merge <kept-learnings-file> [--dest <dir>] [--dry-run]`);
    process.exit(2);
  }
  const incoming = parse(src);
  if (!incoming.length) {
    console.error(`no entries parsed from ${src}`);
    process.exit(1);
  }
  mkdirSync(dest, { recursive: true });
  const byHost = {};
  for (const e of incoming) (byHost[e.host] ||= []).push(e);
  const report = [];
  for (const [host, list] of Object.entries(byHost)) {
    const file = resolve(dest, `${host}.md`);
    const have = parse(file);
    const fresh = list.filter((e) => !have.some((h) => h.id === e.id));
    const near = list.filter((e) => have.some((h) => h.id !== e.id && norm(h.verified) === norm(e.verified)));
    if (fresh.length) {
      if (!flags['dry-run']) {
        if (!existsSync(file)) writeFileSync(file, header(host) + '\n');
        appendFileSync(file, fresh.map(render).map((t) => `\n${t}\n`).join(''));
      }
      report.push(`${host}.md: +${fresh.length} (${fresh.map((e) => e.id).join(', ')})`);
    }
    const dupes = list.length - fresh.length - near.length;
    if (dupes > 0) report.push(`${host}.md: =${dupes} already installed`);
    if (near.length) report.push(`${host}.md: !${near.length} same command, different reason — read them and keep ONE (ids ${near.map((e) => e.id).join(', ')})`);
  }
  console.log(`${flags['dry-run'] ? 'would write' : 'wrote'} ${dest}`);
  console.log(report.join('\n'));
  console.log('\nReview, then: git add -A <dest> && git commit -m "job-apply: learned notes" && make sync');
  console.log('Config reaches a session only at spawn — running sessions keep the skill they booted with.');
  process.exit(0);
}

console.log(`usage:
  learn.mjs add --host <host> --title "..." --verified "<what worked>" --because "<failure it avoids>" [--board <ats>] [--url <url>] [--force]
  learn.mjs show <host> | --all
  learn.mjs list
  learn.mjs merge <kept-file> [--dest <dir>] [--dry-run]`);
