#!/usr/bin/env node
// Verify a resume build PDF (structure + degree-pool invariant). The only
// dependency is yaml, already required by build.mjs.
//
// Usage: node verify.mjs [job] [output.pdf]
//   job         only used to pick the default output path, same convention as
//               build.mjs (../used-pdfs/<Name>-Resume.pdf for `default`,
//               <Name>-Resume-<job>.pdf otherwise; <Name> from profile.yaml)
//   output.pdf  the PDF to verify (defaults as above)
//
// Checks (true pt = CSS px * 0.75: Chrome lays out in a 300-dpi user space
// under a 0.24x CTM — see the units note in references/resume-build.md; raw Tf
// numbers are the CSS px values, NOT pt):
//   * content CTM is still ~0.24x (the factor this script relies on)
//   * exactly 1 page, letter MediaBox (612x792)
//   * every embedded font family is one of the expected set — a surprise
//     family means a font file failed to load and Chrome fell back; required
//     families are present (a missing one = @font-face regression or
//     synthesized style)
//   * every text size (x0.75 -> pt) is in its family's allowed scale:
//       Merriweather-Bold     33 (name), 10 (entry titles)
//       Merriweather-Regular  10 (entry titles)
//       Merriweather-Italic   10 (degree/subtitle), 9 (italic award items),
//                             8 (GPA honors, edu notes)
//       Open Sans (400 & 700) 9 (body/bullets/headings/contact), 8 (dates+GPA)
//       Liberation Sans       9 (bullet dots; only present when bullets exist)
//     Sizes are checked per family, so e.g. 8pt in Liberation Sans or 33pt in
//     anything but Merriweather-Bold fails. Presence is content-dependent, so
//     only anchors are required: the 33pt name, 10pt titles, 9pt body.
//   * degree-pool invariant, checked against out-<job>.html (the
//     deterministic intermediate build.mjs feeds to Chrome — the PDF's text
//     is custom-encoded glyph indices, not extractable without font tables):
//     every education entry with a `degrees` map renders each degree exactly
//     once — the job file's `degree:` pick (or the profile default) on the
//     education line, the rest in that entry's awards block. Names come from
//     profile.yaml: the check binds any profile and knows no school. Skipped
//     with a note if the HTML is missing (verifying a non-build.mjs PDF).
//   * the header's contact line, against the same HTML: phone formatting, and
//     every identity field that profile.yaml fills (github, linkedin) present
//     as both printed text and a scheme-carrying href — a field the template
//     stopped rendering must fail here, not print silently absent.
//   * every certification name renders in the awards/certifications block.
//
// Exit 0 = pass, 1 = fail.

import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import zlib from 'node:zlib';
import YAML from 'yaml';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');
const jobName = process.argv[2] || 'default';
// profile.yaml drives the degree invariant and the default filename; a PDF from
// elsewhere is still verified structurally without it.
let profile = {};
try {
  profile = YAML.parse(readFileSync(resolve(ROOT, 'profile.yaml'), 'utf8'));
} catch {
  /* no profile: the structural checks stand alone */
}
const who =
  (profile.identity?.full_name || 'resume')
    .replace(/[^\p{L}\p{N}]+/gu, '-')
    .replace(/^-|-$/g, '') || 'resume';
const pdfPath =
  process.argv[3] ||
  resolve(
    ROOT,
    'used-pdfs',
    jobName === 'default' ? `${who}-Resume.pdf` : `${who}-Resume-${jobName}.pdf`,
  );

if (!existsSync(pdfPath)) {
  console.error(`verify: no such file: ${pdfPath}`);
  process.exit(1);
}

const raw = readFileSync(pdfPath, 'latin1');
const errors = [];
const PX_TO_PT = 0.75;
const TOL = 0.05; // content-stream size rounding (13.3299999, 10.6700001, ...)

const FAMILIES = {
  'Merriweather-Bold': { pt: [33, 10], required: true },
  'Merriweather-Regular': { pt: [10], required: true },
  'Merriweather-Italic': { pt: [10, 9, 8], required: true },
  'OpenSans-Regular': { pt: [9, 8], required: true },
  'LiberationSans': { pt: [9], required: false },
};
const near = (a, b) => Math.abs(a - b) <= TOL;
const fmt = (pt) => String(Math.round(pt * 100) / 100);

// --- objects (stream bodies blanked) and streams ---------------------------
const objects = new Map(); // obj number -> dict body
{
  const noStreams = raw.replace(/stream\r?\n[\s\S]*?endstream/g, 'stream');
  for (const m of noStreams.matchAll(/(\d+) 0 obj([\s\S]*?)endobj/g))
    objects.set(Number(m[1]), m[2]);
}

function streamOf(objNum) {
  const m = raw.match(
    new RegExp(`\\b${objNum} 0 obj[\\s\\S]*?stream\\r?\\n([\\s\\S]*?)endstream`),
  );
  if (!m) return null;
  try {
    return zlib.inflateSync(Buffer.from(m[1], 'latin1')).toString('latin1');
  } catch {
    return m[1]; // raw (uncompressed) stream
  }
}

// --- pages -----------------------------------------------------------------
const pageObjs = [...objects.entries()].filter(([, b]) =>
  /\/Type\s*\/Page(?![a-zA-Z])/.test(b),
);
const mbMatch = raw.match(/\/MediaBox\s*\[([^\]]+)\]/);
const mb = mbMatch ? mbMatch[1].trim().split(/\s+/).map(Number) : null;

if (pageObjs.length !== 1)
  errors.push(
    `${pageObjs.length} pages (expected 1). If page 1 holds only the header, the .columns flex block ` +
      'jumped pages (Chromium won\'t split flex across pages) — trim content until it fits; don\'t reflow the CSS.',
  );
if (mb && (mb[2] - mb[0] !== 612 || mb[3] - mb[1] !== 792))
  errors.push(`MediaBox ${mb.join(' ')} — expected letter 612x792`);

// --- fonts ------------------------------------------------------------------
// Family = the subset name with the 6-letter Chrome prefix stripped. Type3
// fonts (how this Chrome embeds the Open Sans woff2) have no /BaseFont — use
// their FontDescriptor's /FontName. NOTE the 700-weight Open Sans descriptor
// is also named OpenSans-Regular, so family identity is by name, not weight.
function familyOf(objNum) {
  const body = objects.get(objNum) || '';
  let name = null;
  if (/\/Subtype\s*\/Type3/.test(body)) {
    const fd = body.match(/\/FontDescriptor\s+(\d+) 0 R/);
    const fn = fd && objects.get(Number(fd[1]))?.match(/\/FontName\s*\/(\S+)/);
    name = fn ? fn[1] : 'Type3-unknown';
  } else {
    const bf = body.match(/\/BaseFont\s*\/(\S+)/);
    name = bf ? bf[1] : 'unknown';
  }
  return name.replace(/^[A-Z]{6}\+/, '');
}

const fontRes = new Map(); // F-name -> family
const contentStreams = [];
for (const [, pageBody] of pageObjs) {
  const fd = pageBody.match(/\/Font\s*<<([\s\S]*?)>>/);
  if (fd)
    for (const m of fd[1].matchAll(/\/(F\d+)\s+(\d+) 0 R/g))
      fontRes.set(m[1], familyOf(Number(m[2])));
  const c1 = pageBody.match(/\/Contents\s+(\d+) 0 R/);
  const cArr = pageBody.match(/\/Contents\s*\[([\s\S]*?)\]/);
  if (c1) contentStreams.push(streamOf(Number(c1[1])));
  if (cArr)
    for (const m of cArr[1].matchAll(/(\d+) 0 R/g)) contentStreams.push(streamOf(Number(m[1])));
}

// --- sizes ------------------------------------------------------------------
const seen = new Map(); // family -> Set of pt values
for (const cs of contentStreams) {
  if (!cs) continue;
  for (const m of cs.matchAll(/\/(F\d+)\s+(\d+\.?\d*|\.\d+)\s+Tf/g)) {
    const family = fontRes.get(m[1]) || `UNMAPPED-${m[1]}`;
    const pt = Number(m[2]) * PX_TO_PT;
    if (!seen.has(family)) seen.set(family, new Set());
    seen.get(family).add(pt);
  }
}

const mainCS = contentStreams.find(Boolean) || '';
const ctm = mainCS.match(/^(\d+\.?\d*|\.\d+) 0 0 -(\d+\.?\d*|\.\d+) 0 (\d+\.?\d*|\.\d+) cm/);
if (ctm) {
  if (!near(Number(ctm[1]), 0.24) || !near(Number(ctm[3]), 792))
    errors.push(
      `content CTM is ${ctm[1]}x over ${ctm[3]}pt (expected 0.24x over 792) — the 0.75 px->pt ` +
        'factor in this script may be stale; re-verify units before trusting sizes',
    );
} else {
  errors.push('could not find the content CTM — PDF structure changed, update this script');
}

// unknown families (fallback fonts)
for (const [family, pts] of seen)
  if (!FAMILIES[family])
    errors.push(
      `unexpected font "${family}" at ${[...pts].sort((a, b) => a - b).map(fmt).join(', ')}pt — a ` +
        'declared font failed to load and Chrome fell back (check fonts/ and the @font-face rules)',
    );
// required families embedded
for (const [fam, spec] of Object.entries(FAMILIES))
  if (spec.required && !seen.has(fam))
    errors.push(`required font "${fam}" not embedded (font file missing? synthesized style?)`);
// per-family scale
for (const [family, pts] of seen) {
  const spec = FAMILIES[family];
  if (!spec) continue;
  for (const pt of pts)
    if (!spec.pt.some((v) => near(pt, v)))
      errors.push(`${family} at ${fmt(pt)}pt — allowed: ${spec.pt.join(', ')}pt`);
}
// anchors: name / titles / body actually rendered (catches header-only builds)
const has = (fam, pt) => [...(seen.get(fam) || [])].some((v) => near(v, pt));
if (!has('Merriweather-Bold', 33))
  errors.push('no 33pt text — the name (44px Merriweather Bold) is missing');
if (!['Merriweather-Bold', 'Merriweather-Regular', 'Merriweather-Italic'].some((f) => has(f, 10)))
  errors.push('no 10pt entry titles — header-only build (degenerate job file or flex jump)');
if (![...seen.entries()].some(([, pts]) => [...pts].some((v) => near(v, 9))))
  errors.push('no 9pt body text — header-only build (degenerate job file or flex jump)');

// Each education entry with a `degrees` map renders every degree exactly once:
// the chosen one on the education line, the rest in that entry's awards block.
let degreeLines = [];
let contactLines = [];
{
  const htmlPath = resolve(HERE, `out-${jobName}.html`);
  const pools = (profile.education || []).filter(
    (e) => e.degrees && Object.keys(e.degrees).length,
  );
  const escRe = (v) => String(v).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  if (!existsSync(htmlPath)) {
    degreeLines = [`skipped (no out-${jobName}.html — not a build.mjs output?)`];
    contactLines = ['skipped (no build HTML)'];
  } else if (!pools.length) {
    degreeLines = ['no degree pools in profile.yaml (nothing to check)'];
  } else {
    const html = readFileSync(htmlPath, 'utf8');
    for (const e of pools) {
      const DEGREES = Object.values(e.degrees);
      const label = (profile.awards || []).find((a) =>
        (a.items || []).some((it) => it?.degree_pool === e.id),
      )?.label;
      const eduTitle = html.match(
        new RegExp(`<div class="entry-title"><b>${escRe(e.school)},</b>[\\s\\S]*?<\\/i>`),
      )?.[0];
      const eduDegrees = DEGREES.filter((d) => eduTitle?.includes(d));
      if (eduTitle && eduDegrees.length !== 1)
        errors.push(
          `${e.school} education line shows ${eduDegrees.length} main-eligible degrees (expected 1)`,
        );
      const awardsChunk = label
        ? html.match(
            new RegExp(
              `<div class="award-label">From ${escRe(label)}:<\\/div>[\\s\\S]*?(?=<div class="award-label">|$)`,
            ),
          )?.[0]
        : undefined;
      if (!awardsChunk) {
        errors.push(
          `no "From ${label ?? `<label of the awards group holding degree_pool: ${e.id}>`}:" ` +
            `awards block in the HTML — profile.yaml needs a degree_pool item for ${e.id}`,
        );
      } else {
        const inAwards = DEGREES.filter((d) => awardsChunk.includes(d));
        const expected = DEGREES.filter((d) => d !== eduDegrees[0]);
        if (inAwards.length !== expected.length || inAwards.some((d) => !expected.includes(d)))
          errors.push(
            `${e.school} awards block lists [${inAwards.join(' | ')}] — ` +
              `expected the non-main degrees [${expected.join(' | ')}]`,
          );
      }
      for (const d of DEGREES) {
        const n = html.split(d).length - 1;
        if (n !== 1)
          errors.push(
            `"${d}" appears ${n}x in the HTML (expected 1) — degree_pool marker or the job file's degree: pick is wrong`,
          );
      }
      degreeLines.push(
        `${e.school}: ${DEGREES.length} degrees, each exactly once (` +
          (eduDegrees.length ? 'main on education line, rest in awards'
                             : 'all in awards, no education line') +
          ')',
      );
    }
  }
}

// The header's contact line, read whenever there is a build HTML: the phone
// renders xxx-xxx-xxxx only when the profile holds ten digits, and anything else
// (an extension, another country, a half-filled profile) prints as written. The
// github / linkedin handles must render twice each — printed text and the
// https href build.mjs gives them — so a template that drops one of the two
// anchors fails here instead of shipping a resume missing the handle.
{
  const htmlPath = resolve(HERE, `out-${jobName}.html`);
  const id = profile.identity || {};
  if (existsSync(htmlPath) && !contactLines.length) {
    const html = readFileSync(htmlPath, 'utf8');
    const escRe = (v) => String(v).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const digits = String(id.phone || '').replace(/\D/g, '');
    const us = digits.length === 11 && digits.startsWith('1') ? digits.slice(1) : digits;
    const want = us.length === 10
      ? `${us.slice(0, 3)}-${us.slice(3, 6)}-${us.slice(6)}`
      : String(id.phone || '').trim();
    if (!want) errors.push('profile.yaml identity.phone is empty — the header has no phone');
    else if (!html.includes(want))
      errors.push(`header does not show the phone as "${want}" (build.mjs formatting changed?)`);
    if (!id.email || !html.includes(String(id.email)))
      errors.push('header is missing identity.email');
    for (const key of ['github', 'linkedin']) {
      const v = id[key];
      if (!v) continue;
      const text = String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
      if (!new RegExp(escRe(text)).test(html))
        errors.push(`header is missing identity.${key} (the template dropped it?)`);
      const href = /^[a-z][a-z0-9+.-]*:\/\//i.test(String(v)) ? String(v) : `https://${String(v)}`;
      if (!html.includes(`href="${href.replace(/"/g, '&quot;')}"`))
        errors.push(`identity.${key} has no absolute href (hrefFor regressed?)`);
    }
    const certs = (profile.certifications || []).map((c) =>
      String(typeof c === 'string' ? c : c.name),
    );
    const missingCerts = certs.filter((c) => !html.includes(c));
    if (missingCerts.length)
      errors.push(
        `certifications missing from the awards block: ${missingCerts.join(', ')} — ` +
          'build.mjs renders profile.certifications as label-less award items',
      );
    contactLines.push(`phone ${want || '(none)'}, email, ${['github', 'linkedin'].filter((k) => id[k]).join('/') || 'no handles'}, ${certs.length} certification(s)`);
  }
}

// --- report -------------------------------------------------------------------
console.log(`verify: ${pdfPath}`);
console.log(`  pages: ${pageObjs.length}${mb ? `, MediaBox ${mb.join(' ')}` : ' (no MediaBox)'}`);
for (const [fam, spec] of Object.entries(FAMILIES)) {
  const pts = seen.get(fam);
  const sizes = pts
    ? [...pts].sort((a, b) => a - b).map(fmt).join(', ') + 'pt'
    : '(absent)';
  console.log(`  ${fam.padEnd(20)} ${sizes}${spec.required ? '' : ' (optional)'}`);
}
for (const l of degreeLines) console.log(`  ${'degree pools'.padEnd(20)} ${l}`);
for (const l of contactLines) console.log(`  ${'contact line'.padEnd(20)} ${l}`);
if (errors.length) {
  for (const e of errors) console.error(`verify FAIL: ${e}`);
  process.exit(1);
}
console.log('PASS');
