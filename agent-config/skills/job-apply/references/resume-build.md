# Resume build contract

The resume is **generated**; the PDF is never hand-edited and the HTML
intermediate is never the artifact. All content lives in
`work/job-applications/profile.yaml` (the session's copy of
`lib/jobs/apply/profile.yaml`); a per-job file selects from it.

## Content model

- `profile.yaml` holds identity, work history (bullets with ids), projects,
  education, languages, skills, form defaults, agent notes, cover-letter notes.
  Every key is in `lib/jobs/apply/profile.example.yaml`, which builds end to end
  against `resume/jobs/example.yaml` — read it before inventing a key.
- Bullets flagged `always: true` appear on **every** resume (user preference:
  `expanded-scope` = growth, `gifts-20k` = soft skills). `build.mjs` enforces the
  same contract as `always_skills`: a job file that drops an always bullet, or that
  does not select the bullet's parent work entry, is rejected.
- Several bullets are role-specialized (classified per group in profile.yaml):
  same-fact alternates of a generic bullet never appear together, while
  complementary facets may coexist with it when the one-pager allows. When a
  posting needs different wording (e.g. to avoid a duplicated figure), add the
  variant to `profile.yaml` as a classified same-fact alternate and select it —
  **job files never contain bullet text**.

## Per-job targeting — always

`work/job-applications/resume/jobs/<slug>.yaml` picks, in order: education ids,
projects, bullet ids, the `coursework:` map, `degree:`, optional
`languages.preferred` / `languages.knowledgeable`, and `skills`.

- A projects entry is a bare id (= all its bullets) or `{project: [bullet ids]}`
  for a selection. **Use the selection form for any project with specialized
  alternates or the resume silently grows.**
- `coursework:` maps education id → ordered coursework ids for that entry's
  Relevant Coursework line. Education entries render whenever selected; only the
  coursework line is per-job. Default is to include every class — cut only the
  clearly irrelevant ones (the pools are already curated; when undecided, include:
  e.g. cut Advanced C Programming for a frontend web role). A selected entry that
  has coursework in profile.yaml **requires** a list (`[]` = no line); `build.mjs`
  rejects unknown ids and lists for unselected entries.
- `degree:` picks the main degree of an education entry that has a `degrees` map
  (a map form `degree: {<edu id>: <degree id>}` when more than one entry has a
  pool; `deanza_degree:` is the same key under its original name). De Anza's pool:
  `network-programming` / `systems-programming` / `business-programming` (default
  `network-programming`) — match the posting's domain
  (networking/infrastructure → network; embedded/low-level C++/systems → systems;
  business/data/analytics → business). The unchosen degrees move to that entry's
  awards block via the `degree_pool` marker, so no degree appears twice; `build.mjs`
  rejects unknown ids and the key when no selected entry has a degree pool.
- `languages.preferred` / `knowledgeable` may be overridden (ordered names; any
  name outside profile.yaml is rejected — reclassify/reorder only, never add).
  Promotion is a **move**: the builder drops anything in `preferred` from
  `knowledgeable`, so a language never appears in both. Keep `Python` first
  (favorite), promoted languages after it, **max 3** in `preferred`. If the posting
  names a language the profile knows, `preferred` must include at least one.
- `skills` is the full final order, most posting-relevant first (build fails if
  missing). It must keep every `always_skills` entry and may add `optional_skills`
  (frameworks, LLM tools, soft skills) only when the posting supports them —
  `build.mjs` rejects names outside the two pools and any dropped always skill.

Write the job file from the **captured posting text** (`outbox/jobs/<slug>/post.md`),
build it, and only then fill the form. Upload the per-job PDF, never the default.

## Build and verify

```bash
cd work/job-applications
node resume/build.mjs <slug> ../../outbox/jobs/<slug>/resume.pdf
node resume/verify.mjs <slug> ../../outbox/jobs/<slug>/resume.pdf
```

Rendering is headless-chromium print-to-pdf via `resume/render-pdf.sh` (next to
`build.mjs`; it uses a throwaway `--user-data-dir`, so it never collides with the
session's live browser profile). The HTML intermediate lands at
`resume/out-<job>.html` — regenerable scratch, delete it once verify passes.
`verify.mjs` needs only the same `yaml` that `build.mjs` already requires.

**Units (verified by CTM-scaled extraction):** Chrome lays out in a 300-dpi user
space (2550×3300 for letter) under a 0.24× CTM, so **1 CSS px = 0.75 PDF pt** (1
CSS pt = 1 PDF pt; the ×4/3 pt→px conversion is standard CSS and nets 1:1).
`template.html` is written in px = target-pt × 4/3 (name 44 / titles 13.33 / body
12 / meta 10.67) — keep it in px. **Do not read raw `Tf` numbers in the PDF content
stream as pt**: they equal the CSS px value (the name shows as 44) and must be
×0.75 for the true size (33 pt).

`verify.mjs` checks: the content CTM is still ≈0.24×, exactly 1 page, letter
MediaBox, every expected font family embedded, and every size inside its
family's exact scale (the ×0.75 factor is baked in; the scale is documented at the
top of the script).

**Failure signature — 2 pages:** the `.columns` block did not fit. Either it jumps
to page 2 (page 1 = header only) or it splits — trim content; **do not reflow the
CSS**. Never infer print headroom from the HTML: on-screen slack is not printable
slack (a build with ~2 in of visible room went to 2 pages on a 3-line addition).
Add, rebuild, verify, then look. The long column is always the **left** (the right
fits one page even with every optional block enabled) — trim left-column content
(bullets / projects / education), not the right.

## Look at the render before uploading

Open the built PDF in its own tab and `screenshot` it. `tab-new file://…` does
not work — playwright-core refuses the `file:` protocol in every URL-taking
command — so open it through raw Playwright, which has no such rule:

```bash
<pw> run-code "async (page) => { const p = await page.context().newPage(); \
  await p.goto('file:///abs/outbox/jobs/<slug>/resume.pdf'); return p.url(); }"
```

The tab shows up in `tab-list` like any other. The application tab must stay the
one the human sees, so `tab-select` it back and
`run-code "(page) => page.bringToFront()"` afterwards.
Chrome's new PDF viewer ignores keyboard scroll/zoom (shortcuts never reach it) —
to get a whole page in one frame, snapshot and click the viewer toolbar iframe's
"Fit to page". If PDF-tab screenshots keep timing out, raster the HTML instead:
`chromium --headless --screenshot=out.png file://<abs out-<slug>.html>` (the
chromium binary itself takes `file:` — same binary and flags as the renderer).
Reload a PDF tab after any rebuild.

## Preference, not a bug — do not "fix" it away

- Dense body is Open Sans for readability at 9 pt.
- Name, entry titles and italics stay Merriweather (no Open Sans italic file is
  shipped; Chrome's synthesized italic looks bad).
- The 9 pt bullet dots render in Liberation Sans (the Open Sans subset lacks ●).
- The phone renders `216-555-0142` — xxx-xxx-xxxx, no parens — when the profile
  holds ten digits; anything else (another country, an extension, a half-filled
  profile) prints **as written**, because a chopped-up `555-014-2` is worse than
  the seven digits a profile actually has. `verify.mjs` reads the header.
