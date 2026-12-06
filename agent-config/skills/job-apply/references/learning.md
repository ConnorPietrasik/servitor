# Learning a board

A useful note is something someone else could check: a command, a selector, or
a sequence, plus the failure it avoids. `click the experience row, then press
Enter — a plain li.click() highlights the row and saves nothing` is that;
"Workday is finicky" is not.

## Where a fact goes

| where | what | who writes |
|---|---|---|
| `outbox/learnings/ledger.jsonl` | what **this session** verified — proposals waiting for a human | you, via `learn.mjs` |
| `lib/jobs/apply/learnings/<host>.jsonl` | **accepted** facts: every session reads them at `./lib` | a human, in the app |
| `<skill>/references/ats.md` | per-ATS **strategy** — prose, with gotchas and sequences | a human, in the repo |

The outbox is the one you can write; the other two are read-only from a session.

```bash
node <skill>/scripts/learn.mjs add  --host <host> --title "Enter commits the row" \
  --verified 'eval "() => window.__wdAddExperience(role, company)"' \
  --because 'li.click() highlights the row and saves nothing' \
  [--board <ats-key>] [--job <slug>] [--url <application url>] [--force]
node <skill>/scripts/learn.mjs show <host> | --all     # what is known about a board
node <skill>/scripts/learn.mjs list                    # per host: installed vs staged
```

`add` refuses a fact that is already installed (same id) — the id IS the
content, so there is nothing new to stage; prune the stale one from
**Findings** first, or reword it (a different command or reason is a
different fact). `--force` only re-stages this session's own repeat, and
the writer warns — without refusing — on near-duplicates and on tokens
shared with `ats.md`.

Before inventing a workaround for a host, read its notes: `learn.mjs show
<host>`. Entries marked `⚠ STAGED` are this session's own earlier work —
treat them as hints, not established fact.

## The loop

```
you verify a fact          → learn.mjs add → outbox/learnings/ledger.jsonl
the app sweeps the outbox  → the human's review queue (registry-backed, survives you)
a human taps Accept        → lib/jobs/apply/learnings/<host>.jsonl
every session reads that   → ./lib, read-only, running sessions included
```

Accepting happens on the Findings screen; there is no CLI for it.

## Notes

- `lib/` and the installed skill are read-only: stage in the outbox ledger and
  tell the human what is waiting in **Findings**.
- Keep credentials and tokens out of notes — installed ledgers are read by
  every session.
- Profile-specific facts ("their roles need X") are library material a human
  keeps (`lib/jobs/<slug>/`), not ledger entries.
- The writer caps fields, so a long observation will not fit; that kind of
  prose belongs in `ats.md`.

## When a board changes under you

The board's current behaviour beats any note. When an installed note turns out
to be wrong, say so in your report and record the corrected fact — a different
command or reason makes it a different id, so `add` takes it as-is; the human
prunes the stale one from the Findings screen.
