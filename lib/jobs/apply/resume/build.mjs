#!/usr/bin/env node
// Build a resume PDF from ../profile.yaml + jobs/<job>.yaml.
//
// Usage: node build.mjs [job] [output.pdf]
//   job       name of jobs/<job>.yaml (default: "default")
//   output.pdf  PDF path (default: ../used-pdfs/<Name>-Resume[-<job>].pdf,
//               <Name> from profile.yaml's identity.full_name)
//
// The job file selects which bullets/projects/education appear and in what
// order, may override the language lists, and sets the skills line (final
// order); all content lives in profile.yaml. HTML intermediate is written to ./out-<job>.html; the PDF is
// produced via the skill's headless-Chrome script (same one used for cover
// letters).

import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import YAML from 'yaml';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

const profile = YAML.parse(readFileSync(resolve(ROOT, 'profile.yaml'), 'utf8'));
const jobName = process.argv[2] || 'default';
const jobPath = resolve(HERE, 'jobs', `${jobName}.yaml`);
const job = YAML.parse(readFileSync(jobPath, 'utf8'));
const template = readFileSync(resolve(HERE, 'template.html'), 'utf8');

const esc = (s) =>
  String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

// The profile stores handles bare (no protocol — some boards reject one). The
// printed TEXT stays bare, but the href must be a real absolute URL or the
// link is a dead relative path, so give the href a scheme when one is absent.
const hrefFor = (s) => {
  const v = String(s || '').trim();
  if (!v) return '';
  return /^[a-z][a-z0-9+.-]*:\/\//i.test(v) ? v : `https://${v}`;
};

const byId = (list) => Object.fromEntries(list.map((x) => [x.id, x]));
const workById = byId(profile.work);
const projById = byId(profile.projects);
const eduById = byId(profile.education);

function fail(msg) {
  console.error(`build: ${msg}`);
  process.exit(1);
}

// --- Education -------------------------------------------------------------
// The entry (title, dates, GPA, notes) renders whenever selected; the
// Relevant Coursework line is per-job: job.coursework maps education id ->
// ordered coursework ids (same pattern as `work`).
//
// Entries with a `degrees` map have a per-job selectable "main" degree: the job
// file's `degree:` picks an id from the map (default: the entry's
// `default_degree`), as a plain id or as `{<edu id>: <id>}` when several entries
// have a pool. `deanza_degree:` is the same key under its original name. The
// unchosen degrees render in the awards section via the {degree_pool: <edu id>}
// marker, so a degree appears exactly once per resume.
const selectedDegrees = {}; // education id -> chosen degree id
const education = (job.education || []).map((id) => {
  const e = eduById[id];
  if (!e) fail(`unknown education id: ${id} (check profile.yaml)`);
  let degree = e.degree;
  if (e.degrees) {
    const chosen = job.degree ?? job.deanza_degree;
    const sel = (chosen && typeof chosen === "object" ? chosen[id] : chosen)
      ?? e.default_degree;
    if (!e.degrees[sel])
      fail(
        `${jobName}.yaml: unknown degree selection "${sel}" for ${id} ` +
          `(expected one of: ${Object.keys(e.degrees).join(', ')})`,
      );
    degree = e.degrees[sel];
    selectedDegrees[id] = sel;
  }
  const honor = e.honor ? `<br><i>${esc(e.honor)}</i>` : '';
  const note = e.note ? `<div class="edu-note">${esc(e.note)}</div>` : '';
  const courseIds = (job.coursework || {})[id];
  if (e.coursework?.length && !Array.isArray(courseIds))
    fail(
      `${jobName}.yaml: selected ${id}, which has coursework in profile.yaml — ` +
        `add a coursework.${id} list (ordered ids; [] for no coursework line)`,
    );
  // Wrap each class in a nowrap span so a class name is never split across
  // lines — line breaks happen only between classes (at the commas).
  const course = courseIds?.length
    ? `<div class="sub">Relevant Coursework:<br>${courseIds
        .map((cid) => {
          const c = e.coursework?.find((x) => x.id === cid);
          if (!c)
            fail(
              `unknown coursework id: ${cid} for ${id} (check profile.yaml)`,
            );
          return `<span class="nowrap">${esc(c.text)}</span>`;
        })
        .join(', ')}</div>`
    : '';
  return `<div class="entry">
  <div class="entry-title"><b>${esc(e.school)},</b> ${esc(e.location)} &mdash; <i>${esc(degree)}</i></div>
  <div class="meta-row"><span class="meta-gpa">${esc(e.gpa)}${honor}</span><span class="meta-date">${esc(e.dates)}</span></div>
  ${note}${course}
</div>`;
}).join('\n');
// Coursework lists / degree picks for education entries that are not
// selected are dead config.
{
  const selectedEdu = new Set(job.education || []);
  for (const eid of Object.keys(job.coursework || {}))
    if (!selectedEdu.has(eid))
      fail(
        `${jobName}.yaml: coursework for "${eid}" but that education entry is not selected`,
      );
  // A degree pick for an entry this resume does not print is dead config.
  const picks = job.degree ?? job.deanza_degree;
  if (picks && typeof picks === 'object') {
    for (const pid of Object.keys(picks))
      if (!selectedEdu.has(pid))
        fail(
          `${jobName}.yaml: degree selection names "${pid}" but that education ` +
            `entry is not selected (dead config)`,
        );
  } else if (picks && ![...selectedEdu].some((eid) => eduById[eid]?.degrees)) {
    fail(
      `${jobName}.yaml: degree is set but no selected education entry has a ` +
        `degrees map (dead config)`,
    );
  }
}

// --- Projects ---------------------------------------------------------------
// Entry = project id (all of its bullets) OR a single-key map
// {id: [bullet ids]} (only those bullets, in order). Use the map form for
// projects that have specialized alternates, so a selection can never silently
// grow the resume.
const projects = (job.projects || []).map((entry) => {
  const [id, bulletIds] =
    typeof entry === 'string' ? [entry, null] : Object.entries(entry)[0];
  const p = projById[id];
  if (!p) fail(`unknown project id: ${id} (check profile.yaml)`);
  const ids = bulletIds ?? p.bullets.map((b) => b.id);
  const bullets = ids
    .map((bid) => {
      const b = p.bullets.find((x) => x.id === bid);
      if (!b) fail(`unknown bullet id: ${bid} for project ${id}`);
      return `<li>${esc(b.text)}</li>`;
    })
    .join('');
  const sub = p.subtitle ? ` &mdash; <i>${esc(p.subtitle)}</i>` : '';
  const link = p.link
    ? `<div class="link"><a href="${esc(hrefFor(p.link))}">${esc(p.link)}</a></div>`
    : '';
  return `<div class="entry">
  <div class="entry-title"><b>${esc(p.name)}</b>${sub}</div>
  ${link}
  <ul>${bullets}</ul>
</div>`;
}).join('\n');

// --- Experience ---------------------------------------------------------------
// job.work is an ordered map: work id -> list of bullet ids.
// Bullets flagged `always: true` in profile.yaml appear on EVERY resume
// (same contract as always_skills): the job file must list them under their
// parent entry, and a work entry that has always bullets must itself be
// selected.
const alwaysWorkBullets = {}; // work id -> [bullet ids]
for (const w of profile.work || []) {
  const ab = (w.bullets || []).filter((b) => b.always).map((b) => b.id);
  if (ab.length) alwaysWorkBullets[w.id] = ab;
}
const experience = Object.entries(job.work || {}).map(([wid, bulletIds]) => {
  const w = workById[wid];
  if (!w) fail(`unknown work id: ${wid} (check profile.yaml)`);
  const texts = bulletIds.map((bid) => {
    const b = w.bullets.find((x) => x.id === bid);
    if (!b) fail(`unknown bullet id: ${bid} for ${wid}`);
    return `<li>${esc(b.text)}</li>`;
  });
  for (const bid of alwaysWorkBullets[wid] || []) {
    if (!bulletIds.includes(bid))
      fail(
        `${jobName}.yaml: missing always bullet "${bid}" for ${wid} ` +
          `(bullets flagged always: true in profile.yaml appear on every resume)`,
      );
  }
  const note = w.note ? ` (${esc(w.note)})` : '';
  return `<div class="entry">
  <div class="entry-title"><b>${esc(w.company)},</b> ${esc(w.location)} &mdash; <i>${esc(w.title)}</i></div>
  <div class="meta-row"><span class="meta-date">${esc(w.start)} - ${esc(w.end)}${note}</span></div>
  <ul>${texts.join('')}</ul>
</div>`;
}).join('\n');
for (const [wid, bids] of Object.entries(alwaysWorkBullets)) {
  if (!(job.work || {})[wid])
    fail(
      `${jobName}.yaml: work entry "${wid}" is not selected but has always bullets ` +
        `(${bids.join(', ')}) — select the entry or remove the always flag`,
    );
}

// --- Languages / skills -------------------------------------------------------
// Per-job override: jobs/<job>.yaml may set languages.preferred /
// languages.knowledgeable (ordered lists of names). Names must already exist
// in profile.yaml — a job file reclassifies/reorders, never invents. Unset
// keys fall back to profile.yaml. Rules (enforced when writing job files,
// see SKILL.md): if the posting mentions a language the profile knows, the
// per-job preferred list must include at least one of them; Python stays
// first in preferred (user's favorite). Promotion is a MOVE: anything in
// preferred is dropped from knowledgeable at build time, so a language never
// appears in both lists — even if the job file leaves it in knowledgeable.
const dedupe = (list) => [...new Set(list)];
const langOverride = job.languages || {};
const knownLangs = new Set([
  ...profile.languages.preferred,
  ...profile.languages.knowledgeable,
]);
for (const key of ['preferred', 'knowledgeable']) {
  if (langOverride[key]) {
    for (const name of langOverride[key]) {
      if (!knownLangs.has(name))
        fail(`unknown language "${name}" in ${jobName}.yaml languages.${key} (check profile.yaml)`);
    }
  }
}
const preferred = dedupe(langOverride.preferred ?? profile.languages.preferred);
const knowledgeable = dedupe(
  (langOverride.knowledgeable ?? profile.languages.knowledgeable).filter(
    (name) => !preferred.includes(name),
  ),
);
const languages = {
  preferred: preferred.join(', '),
  knowledgeable: knowledgeable.join(', '),
};
// Skills: each job file sets `skills` — the final ordered list, most relevant
// to the posting first (jobs/default.yaml holds the plain-resume line). Pools
// in profile.yaml: always_skills (must appear in EVERY resume) and
// optional_skills (only when a job file lists them). A job file reorders and
// adds from the pools — never invents, never drops an always skill.
const alwaysSkills = profile.always_skills || [];
const optionalSkills = profile.optional_skills || [];
if (!alwaysSkills.length && !optionalSkills.length)
  fail('profile.yaml: expected always_skills / optional_skills (old `skills:` was split into the two pools)');
if (!job.skills)
  fail(`${jobName}.yaml: missing skills key (list the full ordered skills line; must include every always_skill)`);
const skillPool = new Set([...alwaysSkills, ...optionalSkills]);
const skillList = dedupe(job.skills);
for (const name of skillList) {
  if (!skillPool.has(name))
    fail(`unknown skill "${name}" in ${jobName}.yaml skills (check profile.yaml always_skills/optional_skills)`);
}
for (const name of alwaysSkills) {
  if (!skillList.includes(name))
    fail(`missing always skill "${name}" in ${jobName}.yaml skills (every always_skill must appear in every resume)`);
}
const skills = skillList.join(', ');

// --- Awards -------------------------------------------------------------------
// Awards entries carry a "From <label>:" line; certifications are label-less
// items in the same block (the section is already headed AWARDS / CERTIFICATIONS).
const certifications = (profile.certifications || [])
  .map((c) => {
    const t = typeof c === 'string' ? c : c.name;
    const y = typeof c === 'object' && c.year ? `, ${c.year}` : '';
    return `<div class="award-item">${esc(t)}${esc(y)}</div>`;
  })
  .join('\n');
const awards = [
  (profile.awards || [])
    .map((a) =>
      `<div class="award-label">From ${esc(a.label)}:</div>` +
        a.items.map((it) => {
          // {degree_pool: <edu id>} marker: render the entry's degrees map
          // minus the one on the education line (the job file's per-job main
          // degree), in pool order.
          if (typeof it === 'object' && it.degree_pool) {
            const pool = eduById[it.degree_pool];
            if (!pool?.degrees)
              fail(
                `awards: degree_pool "${it.degree_pool}" is not an education entry with a degrees map (check profile.yaml)`,
              );
            return Object.entries(pool.degrees)
              .filter(([did]) => did !== selectedDegrees[it.degree_pool])
              .map(([, text]) => `<div class="award-item">${esc(text)}</div>`)
              .join('');
          }
          const t = typeof it === 'string' ? it : it.text;
          let inner = esc(t);
          if (typeof it === 'object' && it.bold) inner = `<b>${inner}</b>`;
          if (typeof it === 'object' && it.italic) inner = `<i>${inner}</i>`;
          return `<div class="award-item">${inner}</div>`;
        }).join(''),
    )
    .join('\n'),
  certifications,
]
  .filter(Boolean)
  .join('\n');

// --- Header -------------------------------------------------------------------
const id = profile.identity;
// profile.yaml stores the phone dashed — strip non-digits, then format. Only a
// ten-digit number formats as xxx-xxx-xxxx (no parens, user preference); a
// shorter one from a half-filled profile, an extension, or another country
// prints AS WRITTEN rather than as a chopped-up guess like "555-014-2".
const phoneDigits = String(id.phone || '').replace(/\D/g, '');
const usDigits = phoneDigits.length === 11 && phoneDigits.startsWith('1') ? phoneDigits.slice(1) : phoneDigits;
const phone = usDigits.length === 10
  ? `${usDigits.slice(0, 3)}-${usDigits.slice(3, 6)}-${usDigits.slice(6)}`
  : String(id.phone || '').trim();
const headerRight = [esc(id.location), phone, `<b>${esc(id.email)}</b>`].join('<br>');
// The left contact line is github / linkedin as real links, joined by a
// separator; an absent field is dropped (no dangling dot, no empty anchor).
// The printed text stays bare, the href carries a scheme (see hrefFor).
const contactParts = [id.github, id.linkedin]
  .filter(Boolean)
  .map((v) => `<a href="${esc(hrefFor(v))}">${esc(v)}</a>`);
const contactLine = contactParts.join('<span class="contact-sep">&middot;</span>');

const html = template
  .replace(/\{\{NAME\}\}/g, esc(id.full_name))   // header AND the <title> (PDF /Title)
  .replace('{{CONTACT_LINE}}', contactLine)
  .replace('{{HEADER_RIGHT}}', headerRight)
  .replace('{{EDUCATION}}', education)
  .replace('{{PROJECTS}}', projects)
  .replace('{{EXPERIENCE}}', experience)
  .replace('{{LANG_PREFERRED}}', esc(languages.preferred))
  .replace('{{LANG_KNOWLEDGABLE}}', esc(languages.knowledgeable))
  .replace('{{SKILLS}}', esc(skills))
  .replace('{{AWARDS}}', awards);

const htmlPath = resolve(HERE, `out-${jobName}.html`);
writeFileSync(htmlPath, html);

const who =
  (id.full_name || 'resume').replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '') ||
  'resume';
const pdfPath =
  process.argv[3] ||
  resolve(
    ROOT,
    'used-pdfs',
    jobName === 'default' ? `${who}-Resume.pdf` : `${who}-Resume-${jobName}.pdf`,
  );

// The renderer lives beside this build (lib/jobs/apply/resume/), which in the
// guest has no fixed relation to the skill directory — it travels with the
// build it serves.
const pdfScript = resolve(HERE, 'render-pdf.sh');
const r = spawnSync('bash', [pdfScript, htmlPath, pdfPath], { stdio: 'inherit' });
if (r.status !== 0) process.exit(r.status ?? 1);
console.log(`HTML: ${htmlPath}`);
