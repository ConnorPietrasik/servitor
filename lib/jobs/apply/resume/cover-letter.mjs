#!/usr/bin/env node
// Build a cover-letter PDF from PLAIN PROSE + ../profile.yaml.
//
// Usage: node cover-letter.mjs <prose-file.txt> <output.pdf>
//
// The prose is what a writing model produces well: plain text, no markup.
// This script owns everything structural, so the writer never touches HTML:
//   * the header — derived from profile.yaml exactly like the resume
//     (identity.mjs is the one derivation point; the pair must match)
//   * the date  — deterministic (today); never trusted to the prose
// The prose itself must be the complete letter body: the salutation
// ("Dear …,"), the paragraphs, and the sign-off — with NO date, no name
// block and no header.
//
// Prose contract:
//   * a blank line separates paragraphs
//   * a single newline is a line break inside a paragraph (the sign-off:
//     "Sincerely," <newline> full name)
//   * everything else is plain text (HTML is escaped, markup is not parsed)
//
// The HTML intermediate is written beside this build (out-letter-<slug>.html,
// <slug> = the prose file's basename): the template's @font-face urls resolve
// relative to the resume/ directory — the same reason build.mjs writes
// out-<job>.html there. The PDF is produced via render-pdf.sh (the shared
// renderer; its flags are a verified set — do not tidy them).

import { readFileSync, writeFileSync } from 'node:fs';
import { basename, dirname, resolve, extname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import YAML from 'yaml';
import { esc, headerHtml } from './identity.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

function fail(msg) {
  console.error(`cover-letter: ${msg}`);
  process.exit(1);
}

const [proseArg, pdfArg] = process.argv.slice(2);
if (!proseArg || !pdfArg)
  fail('usage: node cover-letter.mjs <prose-file.txt> <output.pdf>');

const profile = YAML.parse(readFileSync(resolve(ROOT, 'profile.yaml'), 'utf8'));
let prose;
try {
  prose = readFileSync(proseArg, 'utf8').replace(/^\uFEFF/, '');
} catch {
  fail(`prose file not found: ${proseArg}`);
}

// Paragraphs: blank-line separated; a single newline inside a paragraph is a
// line break (the sign-off pair). Empty/whitespace-only input is a loud
// failure, not a blank PDF.
const paragraphs = prose
  .split(/\n{2,}/)
  .map((p) => p.trim())
  .filter((p) => p.length > 0);
if (paragraphs.length === 0)
  fail(`the prose file is empty: ${proseArg}`);
if (paragraphs.length === 1)
  fail(`the prose has no paragraph breaks — a letter is salutation + body + sign-off (blank line between each)`);

const body = paragraphs
  .map((p) => `<p>${esc(p).replace(/\n/g, '<br>')}</p>`)
  .join('\n');

// The date is the script's, not the model's: a letter dated by a model is a
// letter with a made-up date.
const date = new Date().toLocaleDateString('en-US', {
  year: 'numeric',
  month: 'long',
  day: 'numeric',
});

const { name, contactLine, headerRight } = headerHtml(profile);
const template = readFileSync(resolve(HERE, 'letter-template.html'), 'utf8');
const html = template
  .replace(/\{\{NAME\}\}/g, esc(name)) // header AND the <title> (PDF /Title)
  .replace('{{CONTACT_LINE}}', contactLine)
  .replace('{{HEADER_RIGHT}}', headerRight)
  .replace('{{DATE}}', esc(date))
  .replace('{{BODY}}', body);

// out-letter-<slug>.html, <slug> = the prose basename (the dossier's slug):
// it lands in resume/ so the template's fonts/ urls resolve.
const slug = basename(proseArg, extname(proseArg));
const htmlPath = resolve(HERE, `out-letter-${slug}.html`);
writeFileSync(htmlPath, html);

// The renderer lives beside this build (lib/jobs/apply/resume/), which in the
// guest has no fixed relation to the skill directory — it travels with the
// build it serves.
const r = spawnSync('bash', [resolve(HERE, 'render-pdf.sh'), htmlPath, pdfArg], {
  stdio: 'inherit',
});
if (r.status !== 0) process.exit(r.status ?? 1);
console.log(`HTML: ${htmlPath}`);
