# Servitor — design rules

The invariants this repo enforces. A change that breaks one is wrong even
if it passes every gate; they exist because each names a way the system
fails that looks fine on paper. `AGENTS.md` carries the working copy for
code changes; this is the list with rationale.

Privilege model: **the app is privileged (root on the guest); the agent
never is.** Each session's pi runs as a **slot uid** from a static pool of
16. The agent's uid is never the app's uid.

- **No caps:** no path allow-lists, no iteration/wall-clock/vision
  limits. Reach is bounded only by the slot uid and read-only areas.
  Controls are meters (run state, current tool, outbox) + human
  `steer()`/`abort()`; the byte meters exist to be read, never to limit.

- **The API authenticates no user — the edge is the gate, and it
  shows a credential.** When `SERVITOR_EDGE_KEY` is set, every request
  (incl. websocket upgrades — fail-closed) must carry
  `X-Servitor-Edge-Key` with the value the Traefik `servitor-edge`
  middleware injects after the auth chain, and the app
  constant-time-verifies it on every route. Unset/empty authenticates
  nobody (dev/standalone; the bind is the control); production is
  always keyed.

- **The producer never awaits a client.** Dropped connections never
  cancel, slow, or stall a run: zero subscribers ⇒ the log keeps
  growing. Abort is an explicit POST, never a side effect of a socket
  dying.

- **The key is env-only per subprocess.** `OMNISSIAH_API_KEY` is passed
  to each pi subprocess by env only — never on argv (visible in
  `/proc/*/cmdline` to every slot), never in the synced config, never
  in a transcript or app log.

- **Session existence is the app's fact, not pi's.** The registry owns
  sessions and records pi's `sessionFile`; empty sessions are never
  persisted by pi, so the app must not guess. One process per session
  file at a time — live run, respawn, or probe.

- **Release is the only cleanup path**, used by all four triggers, and
  a slot is never handed out before its sweep verifies clean.

- **Config reaches a session only at spawn.** A live session keeps the
  config it started with — pi does not support hot-reload; do not
  "fix" this. The boot version is recorded on the registry row, so a
  respawn (including one after a reboot, when the mount is gone)
  resolves the same lower. A version is kept exactly while `active`,
  `.previous-active`, a live row's `config_version`, or a mounted
  overlay lowerdir pins it — release step 6.5 and the GC tick prune
  the rest, and nothing else.

- **Artifacts leave only through the outbox/download endpoint, a human
  keep, or `lib/`.** There is no agent-reachable write to any durable
  area: the agent's writable areas are its overlay workdir, its
  `outbox/` bind, and `/tmp`. A keep is a hardlink to the app's copy
  of the bytes, so no session can rewrite what was kept. The only other
  bytes the app writes to `lib/` are a human's accepted learnings, landed
  the same way: the store's root-owned inode.

- **The live process is the transcript's authority.** While a session's
  process is alive the app reads the transcript only through pi RPC;
  it parses the JSONL itself only when the process is dead (the boot
  crash signature, the dead-process reattach), and never reconstructs
  compaction state from the file.

- **A name is the human's, or a fork's — never the session's task.** A
  human's name (create-time or a rename) is final: the row carries the
  fact and nothing renames over it. An unnamed session left by its
  viewer is named by a short-lived pi fork (`--no-session`, tool-less,
  the transcript's opening on the RPC stdin; a reply that breaks the
  title contract goes back for correction in the same open process) — the
  naming task never rides the session's own process, so it never enters
  the context it is naming.

- **A session's files are its own, and root reads them only through that fact.**
  The app is root and CAN read any inode; every list/read/delete path
  requires `st_uid == slot.uid` — or, for a delivered upload
  (root-owned by design), that the inode *is* the blob for the sha the
  app computed at upload. Containment does not reject hardlinks:
  without this gate, one `ln /etc/shadow outbox/x` would advertise,
  hash, and serve a file the session never wrote. A session whose slot
  this host cannot resolve keeps a dev/no-slot fallback on interactive
  reads; the sweep skips it rather than read unbounded. The background
  sweeps that read agent-written bytes as root — a handoff marker, a staged
  learning ledger — share one gate: a regular file, not a symlink, one
  link, owned by that session's uid.

- **A learned fact is a proposal until a human accepts it.** An agent
  that verifies something writes one line to
  `outbox/learnings/ledger.jsonl` — its own, disposable. The app reads it
  through the root-read gate above and queues each fact in the registry,
  where it outlives the session that found it. Only a human's accept makes a
  fact durable, in the library:
  `lib/jobs/apply/learnings/<host>.jsonl`, one atomic replace per host,
  mounted read-only into every session granted the library as `./lib` — so
  an accept reaches the running ones too. There is no promote command, and
  the guest commits nothing. A fact's id is the hash of its command and the
  failure it avoids,
  so two sessions that met the same quirk make one row. The host is not part
  of the id either: one fact is filed under one host. A retarget at accept
  MOVES it — the copy under the old host is dropped in the same call — so the
  library never holds a fact that no queue row claims.

- **The UI pays for change, not for waiting.** No route is polled (the
  phone UI at `/` and desktop console at `/desktop` are two shells over
  the same dist): file deltas and lifecycle events ride the existing SSE streams,
  listings are ETag'd, sha/MIME are per-version caches. It pays for
  content only while it shows it: thinking text, tool bodies, and the
  compaction summary arrive only for a subscriber that named them
  (`?want=`, one parameter per entry — a call id is not a member of a
  comma-joined list); a collapsed panel gets the size, and the ring
  keeps the full events, so a projection is delivery and never a cap.
  For tool bodies the "expanded by default" box is the whole policy:
  checked, the `tools` category is on the wire and every body streams
  as it happens; unchecked, an open panel names its call — `tool:<id>`
  buys that one call's bodies and sizes the rest of the run's. What the
  fetch earns is the branch's ROWS plus that call: the rows are what a
  re-attach is made of and travel together, and the named call's
  unfinished bodies ride the open stream as they land.
  Reasoning is negotiated at the granularity it has: one accumulator per
  message, so an open panel names the MESSAGE — `think:<entryId>` buys
  that row's reasoning and sizes the branch's other rows. Only the
  snapshot can honor it: pi mints an entry's id when it APPENDS the entry
  and no frame carries one, so a body a stream is still writing is the
  `thinking` category's alone, and the checkbox is what buys it. A panel
  therefore asks only for a message the transcript has named: a panel whose
  row is gone asks nothing, and a row this client minted asks nothing until
  a read names it — the tap spends that read, one per row, and never on a
  timer.
  Control content is never withheld — the call line's status and the row's
  size are what a lean view is made of. A derived view is drawn on the
  one request that shows it and revalidated by ETag, never pinned: an
  image's thumbnail is not stored, what the browser holds is a cache and
  not a store, so there is no view store to GC and no view that outlives
  the session it came from.

- **A capability set is a launch-line boundary, set at creation.** A
  session's surface is a create-time choice (a saved set, an explicit atom
  list, or nothing — the config's narrowest read-only set), resolved into
  the registry row as the grant and re-applied verbatim on every
  spawn/respawn/probe — re-materialized against the session's own config
  version, so editing or deleting a saved set cannot move a running
  session. `agent-config/capabilities.json` is the catalogue; an atom's
  meaning is code (`app/caps.py`). Not a network boundary (a session
  granted `bash` has egress).

- **A build never predates its own gate.** The image's app venv is
  installed from `pyproject.toml` — never a parallel hand-maintained
  pip list — and its record (python version + pip freeze) goes into
  the manifest. `make update` refuses an image whose record fails the
  current pyproject; `make sync` refuses to stage a restart for a
  tree that does not import under the guest's venv. The deployed
  world is always one the repo's contract describes.

- **A browser is a slot resource, and its profile is durable.** One headed
  chromium per session that asks, started **as the slot uid** — so
  `release()`'s uid kill is the only cleanup path, and stop finds the stack
  again by uid plus argv after an app restart empties the children list. It
  belongs to the session's process: raised with it, stopped through the same
  `stop()` the human's stop button calls — never a second teardown. Display,
  CDP/VNC ports and profile path derive from the registry row's slot, never
  a caller; every endpoint is loopback-only and the firewall pins it to that
  uid, so no session can drive another's browser (the standard VNC port is
  firewalled for everyone: x11vnc's libvncserver opens it on IPv6 whatever
  `-rfbport` says). The plan covers `slot1`–`slot16`; a wider pool is
  refused, not handed a port every other slot could reach. `browser/<slot>`
  is a durable profile — its logins are what warm the slot — so `release()`
  spares it and a human `wipe` is the only deletion; `browser/golden` is an
  optional seed, never written back to. Live frames are transient: a
  watching-only CDP client (observation verbs only — no input, navigation,
  or script evaluation) and a two-frame RAM ring, behind an explicit viewer
  ask, never on disk, in the registry, or in a transcript. The capability
  grant is the only browser decision. Window size is a human resize act
  through a separate one-shot CDP client (window bounds only — never the
  watcher's connection): live inside the framebuffer, and a re-raise of
  the stack at the new geometry past it (Xvfb's screen is set at spawn).
  The ceiling is the framebuffer the stack is *running on* — its recorded
  geometry, or, for a stack that outlived an app restart, the `-screen`
  its Xvfb carries — because a WM-less Chromium neither clamps a set to
  the display nor reports a clamp, so a read-back cannot be the judge.

- **A model is a session's choice, not the config's.** The default is
  a pin in `settings.json` (unpinned, pi takes the first model in
  file order). A session's catalog resolves against the config
  version it *boots*, never `active`; the switch is pi RPC
  `set_model` — a transcript `model_change`, surviving respawn, never
  moving a new session's default. No `--model` on the launch line:
  it would re-assert the boot model on every respawn.
