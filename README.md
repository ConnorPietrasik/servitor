# Servitor

A home assistant with coding ability, not a pure coding agent: a
phone-first web chat UI driving Pi (`@earendil-works/pi-coding-agent`) in a
dedicated KVM VM. You hand it files — including far-beyond-context material
(photo binders, data dumps, video) — it writes and runs scripts to work on
them, searches the web, makes and edits pictures and video, and runs as long
as the task needs. A human can steer or abort at any point.

## Architecture

- **One KVM guest VM is the whole system.** Arch-based qcow2 image,
  `servitor` systemd service in `servitor.slice`, no docker inside.
- **App** (Python 3.14+, FastAPI, one asyncio process, root on the guest):
  HTTP/SSE API + control plane on one published port. It authenticates
  no user; when `SERVITOR_EDGE_KEY` is set (always in production) it
  admits only requests carrying the edge credential the proxy injects
  (invariant 3).
- **Agent**: one `pi --mode rpc` subprocess per session, spawned setuid to a
  slot uid from a static pool of 16. The app is privileged; the agent never
  is.
- **Isolation**: per-session overlay mounts on a fixed-size state volume
  (`/var/lib/servitor`, its own local disk — never overlayfs, which would
  refuse the per-session overlay uppers);
  config, `lib/`, `inbox/` (a session's uploads), and the toolkit are
  read-only to the agent; uploads are hash-verified, stored once in a
  content-addressed blob store, and delivered by hardlink — one copy of the
  bytes, all-or-nothing from the agent's view, and no session can rewrite or
  remove what a human sent; all cleanup goes through one `release()` that
  sweeps by owner.
- **Edge contract**: one reverse proxy routes one hostname to the VM's
  ingress port and is the only auth gate — it authenticates the user
  (Authelia 2FA) AND injects the edge credential on every request it
  proxies, which the app re-verifies (invariant 3). Production: the
  owner's portcullis (Traefik file-provider + Authelia 2FA). Dev runs
  bind loopback only, same code — the credential gate is active only
  when `SERVITOR_EDGE_KEY` is set: leave it empty in a dev `.env` (no
  gate, the bind is the control) or set it to exercise the same check.
- **Config** (`agent-config/`) and the library (`lib/`) are synced one-way
  from this repo to the guest — versioned, doctor-gated, swap-based with
  rollback. A config version is useful only as long as some session runs
  on it (config reaches a session only at spawn, invariant 9): unreferenced
  versions are pruned — by `release()` as a session's last lower goes, and
  by the GC tick for orphans — keeping `active`, the recorded rollback
  target (`.previous-active`), and every version a live session's mount or
  registry row pins.

## Invariants (load-bearing — a build that breaks these is wrong)

Privilege model: **the app is privileged (root on the guest); the agent
never is.** Each session's pi runs as a **slot uid** from a static pool of
16. The agent's uid is never the app's uid.

1. **No caps:** no path allow-lists, no iteration/wall-clock/vision
   limits. Reach is bounded only by the slot uid and read-only areas.
   Controls are meters (run state, current tool, outbox) + human
   `steer()`/`abort()`.
2. **The API authenticates no user — the edge is the gate, and it
   shows a credential.** When `SERVITOR_EDGE_KEY` is set, every request
   must carry `X-Servitor-Edge-Key` with the value the Traefik
   `servitor-edge` headers middleware injects after the auth chain
   (overwriting anything a client sends); the app constant-time-verifies
   it on every route (and on websocket upgrades — fail-closed — while
   lifespan passes through). The gate is active only when the key is set —
   unset/empty authenticates nobody (dev/standalone; the bind is the
   control) — while production is always keyed: baked into the image at
   build (first boot already gated), re-injected by the sync's key
   slice, certified by the doctor's keyed/keyless probes.
3. **The producer never awaits a client.** Dropped phone connections
   never cancel, slow, or stall a run. Delivery is a separate concern
   from the run.
4. **The key is env-only per subprocess.** `OMNISSIAH_API_KEY` is passed
   to each pi subprocess by env only — never on argv (visible in
   `/proc/*/cmdline` to every slot), never in the synced config, never
   in a transcript or app log.
5. **Session existence is the app's fact, not pi's.** The registry owns
   sessions and records pi's `sessionFile`; empty sessions are never
   persisted by pi, so the app must not guess.
6. **One process per session file at a time** — live run, respawn, or
   probe.
7. **Release is the only cleanup path**, used by all four triggers, and
   a slot is never handed out before its sweep verifies clean.
8. **The run does not need a client.** Zero subscribers ⇒ the log keeps
   growing; no stall, no cancel. Abort is an explicit POST, never a side
   effect of a socket dying.
9. **Config reaches a session only at spawn.** A live session keeps the
    config it started with (copy-up/overlay semantics) — do not "fix"
    hot-reload; pi does not support it. The version a session booted from
    is recorded on its registry row at spawn (a respawn — including one
    after a reboot, when the mount is gone — resolves the same lower),
    and the version is kept exactly until the session's last release
    (invariant 7's prune keeps it while the row or the mounted lower
    pins it; nothing older is retained).
10. **Artifacts leave through the outbox/download endpoint, a human keep,
    or `lib/`** — and only "keep this" / "save this into `lib/`" are ever
    human UI actions (as are rename, delete, and attach). There is no
    agent-reachable write to any durable area: the agent's writable areas are
    its overlay workdir, its `outbox/` bind, and `/tmp`. A keep is a hardlink
    to the app's copy of the bytes, so it costs nothing and no session can
    rewrite what was kept.
11. **The live process is the transcript's authority.** While a session's
    process is alive the app reads the transcript only through pi RPC;
    it parses the JSONL itself only when the process is dead — the boot
    crash signature (a run that never settled) and the dead-process
    reattach (the active branch from the file's tail). Compaction state
    is never reconstructed from the file — that is pi's contract.
12. **A session's files are its own, and root reads them only through that
    fact.** The app runs as root and CAN read any inode on the volume; every
    list/read/delete path requires `st_uid == slot.uid` — or, for a delivered
    upload (root-owned by design, which is what makes it un-deletable by the
    agent), that the inode *is* the blob for the sha the app computed at
    upload time. `find / -user` does not follow hardlinks and neither does
    "the path is inside the directory": without this gate, one `ln /etc/shadow
    outbox/x` would advertise, hash, and serve a file the session never wrote.
    (A session whose slot this host cannot resolve has no uid to bind to:
    interactive reads keep a dev/no-slot fallback, and the background sweep
    skips it rather than read unbounded.)
13. **A transfer is resumable, and an archive is streamed.** Uploads arrive in
    chunks written at the offset the client names — a lost response costs one
    chunk, not the file, and a resume that would splice two different files is
    refused. Directory downloads are deflated straight out of the session's
    gated listing with no staging copy: an archive must not need room for the
    archive. Both are byte-metered and cancellable, because the phone is on a
    metered link.
14. **The UI pays for change, not for waiting.** No route is polled: the
    session's stream carries file deltas, the app-wide stream carries
    lifecycle/run state, listings are ETag'd, per-version sha/MIME are
    computed once, and a hidden tab closes its stream. It pays for content
    only while it shows it: thinking text, tool bodies (a tool's pictures
    ride with its body — mime and size when withheld, the bytes when asked,
    so what the agent looked at costs nothing until a panel opens), and the
    compaction summary ride the stream and snapshot only for a subscriber
    that named the category (`?want=`); a collapsed panel gets the body's
    size. The ring keeps full events, so expanding is a resubscribe, not a
    rerun. Byte meters exist to be read, never to limit.
15. **A strict session is a launch-line boundary, set at creation.** The
    per-session strict opt-in pins the launch line: `--tools` restricted to
    the read-only builtins (`read,grep,find,ls`), `--exclude-tools mcp__*`,
    the replacement `--system-prompt <config>/STRICT_SYSTEM.md`, no search
    extension, no EXA/web-cache env — all on the argv (the one surface the
    agent cannot rewrite), recorded in the registry row, and re-applied
    identically on every respawn and probe. The model-inference connection
    is infrastructure, not session reach: with no bash and no web tool the
    slot has no code path that opens a socket.
16. **A build never predates its own gate.** The image is the venv and the
    sync is the app tree: the image's app venv (the service's interpreter —
    the agent toolkit keeps its own separate venv for workdir scripts) is
    installed from `pyproject.toml` (never a parallel hand-maintained list)
    and its record — python version + pip freeze — is written to the
    manifest entry. `make update` refuses
    to keep or swap an image whose record no longer satisfies the CURRENT
    pyproject (a dep added, or a python floor raised, since the build would
    otherwise surface only as a guest crash-loop after the swap), and
    `make sync` refuses to stage a restart for a tree that does not import
    under the guest's venv (the previous tree is restored, the service is
    never touched). A deployed world is always one the repo's contract
    describes — never a hybrid no single commit names.
17. **A browser is a slot resource, and its profile is that slot's.**
    A session that asks for one gets a real headed chromium (plus its own Xvfb
    and x11vnc) started **as the slot uid** — which is what makes cleanup free:
    `release()` step 3 kills the uid's browser, and there is no second lifecycle
    to get wrong. It belongs to its session's *process*: raised with the process
    (start, and every respawn, including the first one after a reboot) and
    stopped with it when the idle kill finds a settled session nobody is watching
    — a headed chromium held for hours by an idle session is a pool of them held
    against the guest's RAM. That teardown is the same `stop()` the human's stop
    button calls, never a second one, and it never touches the profile. A
    restart re-raises only the handoff-pending browser — no timer, and no
    restart, closes the door a human was called to — and a "done, hand back"
    with the process already reaped stops the browser through the same
    `stop()`, since nothing else would ever stop it. An app
    restart empties the in-process children list while the browser (whose profile
    is durable) stays up, so stop finds the stack again by uid plus argv: a
    browser nobody can stop is a browser nobody can wipe, and a wipe is the only
    way out of a rotted profile. Ports, display and profile path are derived from
    the slot name in the registry row and never supplied by a caller; each
    endpoint is loopback-only and the guest firewall pins it to that uid
    (`meta skuid`), so no session can drive another session's logged-in browser.
    The pin covers `slot1`–`slot16`, so that is the range a browser can be
    planned for: a pool wider than it (or a row on a renamed slot) is refused a
    browser with the reason rather than handed a port every other slot can reach.
    The one port outside the pin is still closed: x11vnc's libvncserver opens
    the VNC standard port (5900, display 0) on IPv6 (all interfaces) in
    addition to the slot's own port — `-rfbport` moves only the IPv4 port,
    the v6 listener keeps the library's default — and the first instance to
    start holds it, a second door to that slot's screen that x11vnc's own
    allow-list still admits (`::1` counts as `127.0.0.1`): every slot uid
    could walk through. The firewall drops the standard port for everyone,
    root included — not the pool base, so a moved base cannot move the door
    (the env gate refuses a base whose slot pool would reach it) — and that
    rule is what closes it: x11vnc is started without IPv6, but the flag is
    x11vnc's, not libvncserver's, and reaches only its own same-port
    listener. `browser/<slot>`
    is a **durable** Chrome profile — its logins, saved credentials and autofill
    are what make a slot warm for the next session — so `release()` excludes it
    from the owner sweep and an explicit human **wipe** is the only thing that
    ever deletes it; `browser/golden` is an optional seed for a slot that has
    never had one, owned by the unprivileged `browser` user at mode 0700 so no
    agent can read it, and nothing writes back into it. The human viewer rides
    the app's own published port as a proxied websocket; nothing new is exposed.
    Live frames of the agent's tab are **transient**: the app is a
    second, watching-only CDP client, the frames live in a two-frame RAM ring
    behind an explicit ask, and they never reach disk, the registry, or a
    transcript. The ask is the viewer's (a preference in that viewer), the stream
    the session's — there is no viewer identity to key a cast on, so the first
    viewer to ask starts it for the session and any one of them saying off stops
    it for all. A viewer that did not ask pays nothing: the frames another
    viewer's ask produces are dropped unread, never fetched. A viewer on the
    live screen pays nothing either — a frame there would be a picture of
    what already fills the tab, so its ask pauses while the screen is up
    (and sends no "off"). Chrome sends no
    screencast frame until a page renders (and stops three frames in unless every
    one is acknowledged, on the page it came from), so the watcher captures one
    itself when it takes a subject — a viewer sees the tab, not an empty box. A strict session gets no browser and no CDP URL (invariant 15's
    launch-line boundary).
18. **A model is a session's choice, not the config's.** The default is a
    **pin** in `settings.json` (`omnissiah/default`): unpinned, pi starts the
    first available model and the default moves with the file's order. A
    session's catalog is the config version it **runs**, never `active` — a
    session that predates a swap is offered only what its own process can
    resolve. The switch is pi RPC `set_model`: it appends a `model_change` to
    the transcript, so it survives respawn and a reboot with no app-side state
    and never moves a new session's default; it is not a restart or an
    interrupt — a run in flight is untouched, the next request uses the new
    model. The launch line carries no `--model` (it would re-assert the boot
    model on every respawn). A pair pi refuses is an answer (502), never a
    spawn fault. The live model comes from `get_state`; the transcript's last
    switch only when the process is dead (a resume pi could not honor fell back
    silently). An offline row reports `model: null` — finding one out would
    cost a spawn or a file read per row. `model_changed` rides the session's
    stream, never the app-wide one.

## Repo layout

| path | what |
|---|---|
| `app/` | the guest-side app: API, lifecycle, isolation core, pi rpc driver, delivery (blob store, keep shelf, library save, file watch, byte meters), doctor |
| `ui/` | chat UI (React/Vite, static, served by the app on the same port) |
| `agent-config/` | agent system prompt, model config, skills — synced read-only |
| `lib/` | durable human-curated library — synced read-only to the agent, mounted RO in every session's workdir; the UI can save an outbox/upload file there |
| `deploy/` | guest image build, systemd units, firewall, sync/update/doctor, portcullis install |
| `test/` | the gate stack: contract + python lint, unit, conformance, stage2, sandbox-smoke |

## Dev loop

Dev happens in a plain checkout (no root needed):

```bash
cp .env.example .env   # fill in per deploy/README.md
make venv
make check             # contract + python lint
make test              # unit + conformance vs the mock router
                       # (conformance loud-skips without root; pi +
                       # extension versions come from .env — sourced by
                       # the Makefile, no default pin)
```

The root suites run on the server (the host the VM lives on):

```bash
sudo make test-stage2   # lifecycle drills over the stdio app
sudo make sandbox-smoke # isolation gates (overlays, sweep, protocol)
sudo make guest         # build the guest image
```

## Deploy

- **Production** (portcullis server): one-time install in
  `deploy/portcullis/INSTALL.md`; day-2 ops in `deploy/portcullis/RUNBOOK.md`.
- **Updates**: `make update` — float pi/extension to the newest release in
  the same major (out-of-major releases are reported, not applied), rebuild
  the guest image when the userland outgrows the freshness floor (the guest
  kernel updates with it), deploy swap-based (image swap included) → doctor
  → automatic rollback on failure (a versioned deploy is certified by that
  doctor; the conformance suite stays on-demand — `make test`, e.g. before
  accepting an out-of-major bump). Before anything moves, the kept image's
  app venv record (python + pip freeze, baked at build from `pyproject.toml`)
  must satisfy the current pyproject — the image is the venv, the sync is
  the app tree (invariant 16). Config-only pushes: `make sync` (the pushed
  app must import under the guest's venv before a restart is staged —
  otherwise the previous tree is restored and nothing is touched).
