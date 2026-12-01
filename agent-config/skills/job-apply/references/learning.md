# Learning: how this skill gets better

The board notes in `ats.md` are worth more than any reasoning you can do mid-run,
and they were all paid for by someone who got stuck first. Keep paying.

## Before you touch an unfamiliar host

```bash
node <skill>/scripts/learn.mjs show <host>     # installed notes + anything this session already recorded
node <skill>/scripts/learn.mjs list            # what exists at all, and how big it is
```

`show` prints both stores and marks what is **staged, not yet promoted** — treat
staged entries as hints from your own earlier work, not as established fact.

## When to record

Record the moment a fact is **verified** (the command ran, the page state proved
it), not at the end of the run when you are reconstructing it:

- a selector, ref-resolution or command that worked where the obvious one silently
  did not;
- a control that only commits to real keystrokes, or only to a JS click;
- a hidden `input[type=file]`, a decorative button, a picker that needs Enter;
- a taxonomy/option-value surprise (labels shown, numeric codes submitted);
- an endpoint whose `200` does not mean what it looks like it means;
- a dialog, banner or consent gate that blocks the flow;
- a documented note that turned out to be **wrong** — record the correction and say
  so in `--because`, then propose the `ats.md` edit.

Do **not** record: timings you happened to use, anything about *this* job, generic
tool usage, a fact you did not verify, or a restatement of something already in
`ats.md` (the tool refuses those — one fact, one home).

## Recording

```bash
node <skill>/scripts/learn.mjs add \
  --host careers.example.com --board workday-cxs \
  --title "Experience picker commits on Enter, not click" \
  --url "https://careers.example.com/…/JR00000000-1" \
  --verified 'eval "() => window.__wdAddExperience(role, company)"' \
  --because 'plain li.click() leaves the row empty; only Enter commits'
```

`--verified` is a command or selector someone else can run; `--because` is the
failure it avoids. Both are one line, ≤240 chars. Entries are content-hashed, so
the same fact found twice costs nothing — but note the command you *expected* to
work inside `--because`; that contrast is what makes a note teachable. Prefer
`generate-locator <ref>` output over raw refs: refs die with their snapshot,
locators do not.

Write target is always `outbox/learnings/<host>.md`. **Never edit the installed
skill**: it is a read-only config lower, so an edit there is per-session scratch
that every other session and every future session never sees, and it is gone at
`release()`. Config reaches a session only at spawn — by design.

## Promotion (the human's action)

At the end of an application, mention what you recorded and that it is in the
dossier's `outbox/learnings/`. The human keeps it, then on the host:

```bash
node agent-config/skills/job-apply/scripts/learn.mjs merge <kept-file> \
  --dest agent-config/skills/job-apply/references/learnings
```

`merge` drops entries already installed, warns about near-duplicates (same command,
different reason — keep one), and writes one file per host under git. Review it,
commit, `make sync`; the next session boots knowing it. Facts that belong in the
hand-written `ats.md` section for the board — because they are structural, not
incidental — go there instead, and are *not* duplicated into the ledger.
