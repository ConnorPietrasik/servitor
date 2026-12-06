---
name: job-apply
description: Apply to a job posting end to end in the session's own browser — capture the posting, build a targeted resume, fill the application form, stop for human review before submit, and leave the durable job record. Use when asked to apply to a job, fill an application, or prepare for an interview about a past application.
---

# Job apply

One application = a captured posting, a resume targeted at it, a filled form the
human approves, and a record that outlives the posting. `<skill>` below means
this skill's directory (where this file lives); every other path is relative to
the session workdir — including the resume toolchain, which is *invoked* from the
workdir copy (`work/job-applications/resume/…`) while its output paths stay
workdir-relative (`outbox/jobs/<slug>/…`). `references/resume-build.md` gives the
same commands after a `cd` into the copy, where the outbox is `../../outbox`.

## Preflight (fail loudly, do not improvise around a missing piece)

```bash
test -f lib/jobs/apply/profile.yaml && echo "profile ok"
test -n "$SERVITOR_BROWSER_CDP_URL" && echo "browser url ok"
command -v chromium playwright-cli node
curl -s --max-time 5 "$SERVITOR_BROWSER_CDP_URL/json/version" | head -c 120
```

- No `lib/jobs/apply/profile.yaml` → stop: "put your `profile.yaml` (and
  `answers.md`) in `lib/jobs/apply/` on the host and run `make sync`" — the shape
  to start from is `lib/jobs/apply/profile.example.yaml`. Never invent profile
  data and never write into `lib/` (it is read-only by design).
- No `playwright-cli` → the guest never got the CLI: "run `make sync` on the
  host". No `$SERVITOR_BROWSER_CDP_URL` at all → this session was created
  without a browser (the flag is create-time, like strict) or is strict; say so
  and stop rather than scraping with HTTP.
- URL set but `/json/version` does not answer → the browser is not up yet. Ask
  the human to open the session's **browser** tab (it starts it), then wait and
  retry a few times — it is a real headed browser starting a real profile.
  Never start or kill a browser yourself: it is the human's window too.
- `lib/jobs/apply/` is the **read-only source**. Copy it into the workdir and
  work on the copy (`cp -r lib/jobs/apply/. work/job-applications` — the
  trailing `/.` copies the *contents*, so the builder lands at
  `work/job-applications/resume/`, not one level deeper) — the copy is
  where `resume/jobs/<slug>.yaml`, `out-*.html` and `used-pdfs/` are written.

## Browser

The session owns one browser (its own display, its own loopback CDP port —
`$SERVITOR_BROWSER_CDP_URL` is the only one you can reach, and the firewall
keeps it that way). Its profile belongs to the **slot** and is durable: the
logins, cookies and saved credentials in it are still there for the next session
on this slot, and everything you change in them stays changed. Attach once per
session, reuse the session name for every later command:

```bash
<skill>/scripts/browser-attach.sh      # attaches via $SERVITOR_BROWSER_CDP_URL; prints the -s=<name>
PW="playwright-cli -s=<name>"        # from here on, every browser command goes through $PW
$PW tab-list
```

Command semantics and the measured gotchas are in
`<skill>/references/browser-cli.md` — read it before the first application, it is
short.

Because the profile outlives you, treat it as the human's long-lived identity and
not scratch space: never delete or clear browsing data, and never save, change, or export a password — a
browser that is not logged in is a handoff (`outbox/HANDOFF.md`), not a problem
you solve.
`$PW detach` at the very end leaves the browser running for the human; never
`close` (that ends the human's session too).

### Handing the browser to a human

Logins, captchas, 2FA, and any field you are not sure about belong to the
human. Say so with one file — it puts a badge on their session list and on the
browser tab, and it is the only summoning channel a session has (the API
authenticates no user, so no credential for it could ever be handed to you):

```bash
printf '%s\n' "captcha on the login at greenhouse.example — take over, then tell me to continue" > outbox/HANDOFF.md
```

Then stop touching the browser and wait for the next message. One line, said
plainly: it is what they read on a phone. Writing the file again calls them
again. While a handoff is up, the human may be filling the very form you were on:
re-`$PW snapshot` before you type anything rather than trusting old refs.

## Workflow

1. Read `work/job-applications/profile.yaml` and `answers.md` (the copy).
2. **Capture the posting first**: `node <skill>/scripts/capture-posting.mjs
   <post-url> outbox/jobs/<slug>`. Exit 3 means the board renders with JS: read
   the posting text out of the open tab (`$PW eval "() =>
   document.querySelector(<description container>).innerText"
   --filename=post.txt`) and re-run with `--from-file` — and a 3 from THAT run
   means the text you gave is under 1200 chars (a fragment, not a posting):
   pull a wider container, don't re-loop the same one. The capture, not your
   memory of the page, is
   the record. Slug = `<company>-<role>`; it names the dossier, the resume job
   file and every PDF.
3. **Tailor the resume — always**. Read the captured text,
   write `work/job-applications/resume/jobs/<slug>.yaml` (ids only, never bullet
   text), build and verify into the dossier:
   `node work/job-applications/resume/build.mjs <slug> outbox/jobs/<slug>/resume.pdf &&
   node work/job-applications/resume/verify.mjs <slug> outbox/jobs/<slug>/resume.pdf`.
   Rules that bind: `<skill>/references/resume-build.md`.
4. `$PW tab-select <n>` the application tab (or `tab-new <apply-url>`), then
   `$PW run-code "(page) => page.bringToFront()"` so the human's viewer shows it.
5. **Upload the resume first, on every step that has an upload** — it prefills
   (and on some boards *replaces*) the profile fields, so anything typed before
   the parse is wasted. Then re-snapshot and see what got filled.
6. Map every remaining field to profile/answer data. Fill with `fill` where a
   plain value commits, `type` (real keystrokes) wherever a framework has to see
   keyboard input, `select <ref> <raw-value>` for native selects. Re-snapshot
   before touching refs on any step that re-rendered.
7. Multi-step forms: scroll the next control into view, `click` it, re-snapshot.
   Record every non-standard question **verbatim** (the form's own label) with
   the exact answer sent → `outbox/jobs/<slug>/questions.md`.
8. Verify the fill from the page's own state, not from your commands: read values
   back (`eval`), and check the network for rejected saves
   (`$PW requests --filter "/(validate|applySubmit|submit)/"` then `request
   <n>` / `response-body <n>` for 400s).
9. **Review — the single approval gate.** Snapshot + `screenshot --filename
   outbox/jobs/<slug>/review-<step>.png`, then a table of every field → value
   entered; long free-form fields shown in full, never summarized; each uploaded
   PDF opened in its own tab and left open until submission (the `run-code`
   recipe in `resume-build.md` — `tab-new file://` is refused by the CLI). Flag
   anything guessed, closest-match, or absent from the profile. **Then stop and
   wait for explicit approval.** The human submits: write the handoff file
   (above) with one line saying what is on screen and what you need them to
   press, and put the review tab in front. Never click Submit unapproved, and never re-click it
   "to be sure".
10. When the human says it is submitted, take their word (do not re-verify the
    confirmation page — it wastes a turn and invites a rabbit hole). Finish
    the record per `<skill>/references/job-record.md`: `README.md`, `job.yaml`,
    `application.json`, `questions.md`, the PDFs — and **ask for the library
    save** (`lib/jobs/<slug>/`). Append the `log.md` row.

## Cover letter

The draft is a `write_prose` call, but the writer emits **plain prose, not
HTML** — the letter's structure (header, date, typesetting) is
deterministic, because it must print like the resume. The prose is the
complete letter body: the salutation ("Dear …,"), the paragraphs, and the
sign-off ("Sincerely," with the full name on the NEXT line — one line
break, not a blank one). No date, no name block, no header: the script adds
those, and the date is the script's, not the model's (a model-dated letter
is a letter with a made-up date).

The writer cannot see this conversation, so the call carries everything:
`paths` = `work/job-applications/profile.yaml` (its `cover_letter` notes
bind — length, tone, opening, always_mention, forbidden),
`work/job-applications/answers.md` and `outbox/jobs/<slug>/post.md` (the
posting in the employer's own words). The letter is drafted fresh from the
posting — never from a previous letter's phrasing, which is how letters turn
generic. `task`: cover letter for `<slug>`; `format`: plain text, no markup,
the prose contract above; `output_path`:
`work/job-applications/cover-letters/<slug>.txt`; `words`: the TOP of the
length note (the tool's budget is a ceiling only) — the profile's full range
is `wc -w`'d on the prose and flagged at review if out of range;
`thorough: true` (it is published, and it must be exactly right). Writer
model unavailable → draft the same prose yourself from the same inputs and
say so at review.

Then the builder, which adds the resume's header (same derivation as the
resume — the pair must print identically) and today's date, and renders via
the shared renderer:
`node work/job-applications/resume/cover-letter.mjs work/job-applications/cover-letters/<slug>.txt outbox/jobs/<slug>/cover-letter.pdf`.
Upload that PDF and show it in full at review. `$PW pdf` does **not** work
against the attached headed browser (headless-only) — use the renderer.

## Per-board mechanics

`<skill>/references/ats.md` — read the section for the board you are on.

## Learning

You will meet a form that is not in `<skill>/references/ats.md`, or a board that behaves
differently than documented. When you verify what actually works, you can
record it with `<skill>/scripts/learn.mjs` (`<skill>/references/learning.md`
has the full loop):

```bash
node <skill>/scripts/learn.mjs add --host <host> --title "..." \
  --verified "<the command or selector that worked>" --because "<the failure it avoids>"
```

That writes `outbox/learnings/ledger.jsonl`, which is a proposal: a human's
accept on the **Findings** screen publishes it. Mention at the end of the run
what is waiting there. `lib/` and the installed skill are read-only, so the
outbox ledger is the only thing you can write. Before touching an unfamiliar
host, read what is known: `node <skill>/scripts/learn.mjs show <host>`.

## Rules

- **Never invent data.** No matching profile value → ask, or leave the field for
  the human and list it under gaps in `outbox/gaps.md`.
- **Never logins, passwords, 2FA, or CAPTCHAs** — including "Continue with
  Google/Apple/GitHub". A sign-in the human has to finish is a
  handoff, not a step to attempt. Hand those to the human through the viewer
  (`$PW run-code "(page) => page.bringToFront()"`, then say what you need);
  continue after they confirm.
- **Pushback is an answer, not a puzzle.** A "too many requests", a captcha where
  there was none, a session that dumps you back to step 1 — stop, report exactly
  what you saw, hand off if a human is needed. Retrying a throttled flow turns a
  soft block into a hard one, and the reputation being spent is this profile's and
  the shared IP's, both of which outlive your session.
- **Going in circles is not fixed by more turns** — re-reading the same page,
  contradicting an earlier read, a ref that never settles. Say so and ask the human
  to refresh you.
- Dropdowns: pick the closest real option and **flag it** in the review table.
  Never auto-pick a near-match from a taxonomy list without saying so.
- Essays/behavioral questions: draft from the profile + the captured posting; the
  human reads the full text at review.
- On a dead end, stop and report what blocks you. A wrong value committed
  silently is worse than an unfinished form.
