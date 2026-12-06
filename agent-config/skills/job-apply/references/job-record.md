# The job record (per-application dossier)

One directory per job, one slug everywhere. The slug is `<company>-<role>` in
kebab-case (`astranis-flight-software-engineer`) and it names the dossier, the
resume job file (`resume/jobs/<slug>.yaml`) and every PDF in it. Never a second
naming scheme for the same job.

**Why it exists.** Postings get taken down, edited, and re-posted under new ids.
The interview happens weeks after the apply, and the interviewer's questions are
about *the posting you answered* and *the resume you sent* — which is targeted,
so the base resume is not evidence of what they saw. The dossier is what you
sent and what it was answering, held together by a hash. It is also the input
for the cover letter: a drafting pass gets the employer's own words instead of a
paraphrase, so it can mirror their language without inventing facts.

## Layout

Everything is staged under `outbox/jobs/<slug>/` (the only place this session
may write durable-bound bytes). Files, all of them:

| file | what it is | who writes it |
|---|---|---|
| `README.md` | **the one-file record**: posting verbatim + what was answered + the targeting rationale. Written to be read cold, months later, by you or by a fresh session. | the agent (it is `post.md` extended) |
| `post.md` / `post.json` / `post.raw.html` / `capture.json` | the captured posting, exactly as produced by `<skill>/scripts/capture-posting.mjs` (format and hash owned by that script — never hand-edit it, re-run it with `--from-file`) | the script |
| `post.pdf` | dated PDF copy of the posting page — the form a human reads years later, and the one that still exists after the board 404s | `render-pdf.sh` on the **URL**, while the page is still up — it gives an SPA a virtual-time budget to paint before it prints (the exact command is in Capture below); a saved **file** works too (`render-pdf.sh` prefixes `file://` itself) for when the tab is already gone |
| `job.yaml` | the copy of `resume/jobs/<slug>.yaml` this application used — the targeting record (which bullets, why, in the header comments) | the agent (copy, never move) |
| `resume.pdf` | the per-job PDF **as uploaded** | the agent |
| `cover-letter.pdf` | ditto, if the form took one | the agent |
| `questions.md` | every non-standard question **verbatim** (form label, not a summary) + the exact answer sent | the agent, during the fill |
| `review-*.png` | the pre-submit review screenshot | the agent |
| `submitted.png` | the confirmation page, with any reference number visible | the agent |
| `application.json` | `{slug, url, apply_url, ats, req_id, application_ref, status, submitted_at, session, account}` | the agent, at submit |

`README.md` is the file a human saves to the library in one tap (the save
endpoint is per-file), so it must stand alone: binaries next to it are
supporting evidence, never the only copy of anything readable.

## Learnings travel with it

Anything verified about the *board* is recorded with `learn.mjs add` into
`outbox/learnings/ledger.jsonl` (`learning.md`) — the app sweeps it into the
human's review queue on its own, so the note survives this session without
anyone keeping a file. At the end of the run, mention what is waiting in
**Findings**: the human's accept there is what makes a note durable for
every session.

## Capture (`<skill>/scripts/capture-posting.mjs`)

```
node <skill>/scripts/capture-posting.mjs <post-url> outbox/jobs/<slug>
```

- **Board JSON API** (Greenhouse, Ashby, Lever, SmartRecruiters) → full text
  plus metadata the page hides: req id, board timestamps, Ashby compensation.
  Exit 0, `capture.json.confidence: high`.
- **JS-rendered boards** (Workday CXS, Phenom, iCIMS, SuccessFactors, Oracle
  HCM) return a script shell to a plain fetch — no text. The script says
  `RENDER-REQUIRED` and exits **3** (or 1 for nothing at all). Then capture from
  the tab you already snapshotted and re-run into the same directory:

```
$PW eval "() => document.querySelector(<description container>).innerText" --filename=post.txt
node <skill>/scripts/capture-posting.mjs --from-file post.txt outbox/jobs/<slug> \
  --url <post-url> --ats workday --title "…" --company "…" --req-id JR2024620-1 \
  --locations "Santa Clara, CA; Remote" --compensation "$130K–$175K" --posted "…"
```

Then render the page while it is still up — `render-pdf.sh` takes a URL and gives
an SPA a virtual-time budget to paint before it prints:

```
lib/jobs/apply/resume/render-pdf.sh <post-url> outbox/jobs/<slug>/post.pdf
```

`--from-file` takes plain text or HTML (the description container's text or
innerHTML from the open tab is fine). It re-hashes, so the record stays honest; hand-editing
`post.md` breaks the hash promise and is not allowed.

Capture **before** building the resume: `job.yaml` is written from the posting
text, and the sha256 in `capture.json` is the fingerprint of the text you
targeted.

Capture is *never* interpretation: absent fields say `not stated` and are listed
under "Not stated". Keyword lists, fit analysis and other inference belong in
`job.yaml`, next to the selection they justify.

## `README.md` sections (fixed order, so a later session can grep it)

1. `# <company> — <role>` then the apply facts: URL, ATS, req id, board job id,
   location, comp as posted, status (`staged / submitted / interview / rejected /
   abandoned`), submitted-at, application reference number, which account was
   used to apply.
2. `## Posting (verbatim)` — copied from `post.md` (same text, same sha; cite
   the sha).
3. `## What I sent` — resume slug + why those bullets (the `job.yaml` header
   reasoning, quoted, not re-derived), cover letter present or not, PDF names.
4. `## Questions they asked` — every bespoke question verbatim with the answer
   sent, from `questions.md`. This is the interview's best preview.
5. `## Flags raised at review` — every value that was closest-match, guessed, or
   absent from the profile (the review table's flagged rows). Interviewers ask
   about these.
6. `## Questions this posting leaves open` — from `post.md`, extended with what
   the form revealed (team, on-call, process).
7. `## Follow-ups` — referral, recruiter, where it was found, dates of each
   contact. Append-only.

## Making it durable (the human's action, never the agent's)

`outbox/` belongs to the session and goes away at `release()`; the keep shelf and
the library are **human UI actions** and the only durable areas. So the last step
of every application is: stage the dossier, say it out loud in the transcript, and
ask for the save — "keep these" or "save to library" on `README.md` (plus
`resume.pdf` if the human wants the artifact itself).

Save to **`lib/jobs/<slug>/`**, not just the keep shelf: `lib/` is mounted
read-only into every future session, which is what makes "prep me for the
Acme interview" work a week later with no re-fetch — the session reads the same
bytes you saved, and `make pull` mirrors library saves off the guest.

## Using a record later

- **Interview prep**: read `lib/jobs/<slug>/README.md` first (posting verbatim,
  questions asked, flags), then the resume slug's `job.yaml` for what was
  emphasized, then the canonical prep docs.
- **A second application to the same company**: the previous `questions.md` is
  the form's question set; `application.json.application_ref` and the account
  used are already known.
- A record with `status: rejected` stays: reapply windows and the same question
  sets recur.
