# lib/jobs/apply — the job-apply system's data and build

The durable half of the job-application workflow: your profile, your stock
answers, the resume builder. `lib/` is mounted **read-only** into every session as
`./lib`, so a session reads this tree and copies it into its own workdir before
writing anything. Nothing in here is agent-writable.

The instructions half lives in the skill (`agent-config/skills/job-apply/`),
synced separately as part of the guest config.

## What is here

| path | what |
|---|---|
| `profile.yaml` | single source of truth: identity, work history with per-bullet ids, projects, education, languages, skills, form defaults, agent and cover-letter notes |
| `answers.md` | stock answers for the questions every form asks |
| `log.md` | one row per application attempt, oldest first |
| `resume/build.mjs` | renders the one-page resume PDF from `profile.yaml` + a per-job selection file |
| `resume/jobs/<slug>.yaml` | per-job selections — ids and order only, never bullet text |
| `resume/verify.mjs` | the build gate: 1 page, letter MediaBox, expected fonts embedded, exact type scale |
| `resume/render-pdf.sh` | the headless-chromium renderer; also takes a URL, for a dated PDF of a posting |
| `resume/template.html`, `resume/fonts/` | the layout and the four font files |
| `profile.example.yaml` + `resume/jobs/example.yaml` | the shapes, without the personal data — the pair builds and verifies end to end (`node build.mjs example /tmp/x.pdf && node verify.mjs example /tmp/x.pdf`), so a fresh checkout can prove its toolchain before any real data exists |

## Where results land

An application's artifacts never come back into this tree: they are staged in the
session's `outbox/jobs/<slug>/`, and the human saves them into
`lib/jobs/<slug>/` from the UI. So `apply/` is what you push *down* and
`lib/jobs/<slug>/` is what accumulates *up* — interview prep reads the latter
("prep me for the Acme interview" opens `lib/jobs/acme-…/README.md`, which holds
the posting verbatim, the resume you sent, and every question they asked).
