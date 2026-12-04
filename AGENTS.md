# AGENTS.md — working rules for this repo

**Servitor** is a home assistant with coding ability: a phone-first web chat
UI (React/Vite, served by the app) driving `pi` (`@earendil-works/pi-coding-agent`)
in a dedicated KVM VM. One Python 3.14 asyncio process is the whole system:
HTTP/SSE API + control plane + isolation core, one `pi --mode rpc` subprocess
per session, setuid to a slot uid from a static pool of 16.

## Gates (run these; a gate is never silently green where root is unavailable)

```bash
cp .env.example .env   # if no .env; fill in per deploy/README.md
make venv              # file-backed venv (stamped; rebuilds only on dep/interpreter change)
make check             # contract + python lint — run after ANY change; fast, no root
make test              # unit + conformance vs the mock router
```

**Send suite output to a file, not the terminal**: `make test >/tmp/test.log 2>&1`
(same for `make check` and the root suites). Command tails are truncated — when
a suite fails, grep and page the file for the deep context instead of
re-running the suite to see what the tail cut off.

UI changes: `cd ui && npm ci && npm run build` (build is `tsc --noEmit && vite build`).
`ui/dist/` and `ui/.ui-src-sha` are git-ignored build outputs; `deploy/sync.sh`
rebuilds the dist host-side when the source hash moves. Do not hand-edit `dist/`.

## Hard invariants — a build that breaks these is wrong

The full list with rationale is README §Invariants. The ones that bite code
changes:

1. **No caps.** No path allow-lists, no iteration/wall-clock/vision limits.
   Reach is bounded by slot uid + read-only areas; controls are meters plus
   human `steer()`/`abort()`.
2. **The API authenticates no user.** The edge proxy is the gate; when
   `SERVITOR_EDGE_KEY` is set, every request (incl. websocket upgrades —
   fail-closed) must carry the credential the proxy injected, verified
   constant-time. Empty/unset key = gate off (dev only; production is always
   keyed).
3. **The producer never awaits a client.** Dropped connections never cancel,
   slow, or stall a run. Abort is an explicit POST, never a socket side effect.
4. **Keys are env-only per subprocess** — never on argv, never in synced
   config, never in a transcript or log.
5. **The registry is the session truth**, not pi. One process per session file
   at a time. `release()` is the *only* cleanup path (all four triggers go
   through it); a slot is never handed out before its sweep verifies clean.
6. **Config reaches a session only at spawn.** No hot-reload — pi does not
   support it. Do not "fix" this. A session's boot version is recorded on
   its registry row at spawn (a respawn — incl. after a reboot, when the
   mount is gone — must resolve the same lower). A version dir is kept only
   while pinned: `active`, the `.previous-active` rollback target, a
   live row's `config_version`, or a mounted overlay lowerdir. `release()`
   (step 6.5) and the GC tick prune the unreferenced rest — do not add a
   retention cap or a second copy of the pin set, and never prune a version
   a mount or a live row still names.
7. **The live process is the transcript's authority.** Read the transcript via
   pi RPC while the process is alive; parse the JSONL yourself only when it is
   dead. Never reconstruct compaction state from the file.
8. **Root reads a session file only if the session owns it.** Every
    list/read/delete path requires `st_uid == slot.uid`, or (for a delivered
    upload, root-owned by design) that the inode *is* the blob for the sha the
    app computed at upload. `resolve()`+containment does not reject hardlinks.
    One named exception: a session whose slot this host cannot resolve has no
    uid to bind to — interactive API reads keep a dev/no-slot fallback (gate
    inert), and the background sweep skips such sessions entirely rather than
    read unbounded.
9. **The UI pays for change, never for waiting.** No interval polling
    anywhere: session file deltas and app-wide lifecycle events ride the
    existing SSE, listings are ETag'd, sha/MIME are per-version caches only,
    and a hidden tab closes its stream. It also pays for content only while
    it shows it: thinking text, tool bodies (a read's pictures ride with
    their body — mime and size when withheld, the bytes when asked), and the
    compaction summary ride the stream only for a subscriber that named the
    category (`?want=`) — a collapsed panel gets the size, the ring keeps the
    full event, expanding is a resubscribe (README §14).
10. **A strict session is a launch-line boundary.** Create-time opt-in, set
    in the registry row, carried by the launch line itself: `--tools
    read,grep,find,ls`, `--exclude-tools mcp__*`, `--system-prompt
    STRICT_SYSTEM.md`, no search extension, no EXA key — the one surface
    the agent cannot rewrite, re-applied on every respawn/probe (README §15).
11. **A build never predates its own gate.** The image's app venv (the
    service's interpreter; the agent toolkit keeps its own separate venv
    for workdir scripts, not part of the app contract) is installed from
    `pyproject.toml` (never a parallel hand-maintained pip line) and its
    record (python version + pip freeze) is written to the manifest entry.
    `update.sh` refuses to keep or swap an image whose record fails the
    current pyproject (a reused candidate included), and `sync.sh` refuses
    to stage a restart for a tree that does not import under the guest's
    venv — it restores the previous tree and exits pre-deploy; the service
    is never touched (README §16).
12. **A browser is a slot resource, and its profile is durable.** One headed
    chromium per session, started **as the slot uid** — so release step 3's uid
    kill reaps it and there is no second cleanup path to get wrong (and an app
    restart, which empties the children list, still reaches it: stop finds the
    stack by uid plus argv). It belongs to the session's *process*: raised with it
    (start, every respawn), stopped with it by the idle kill through that same
    `stop()` — never a second teardown, and never the profile. A restart
    re-raises only the handoff-pending browser (no timer — and no restart —
    closes the door a human was called to); every other settled session stays
    quiet until its first pickup raises the stack with the process, and a
    "done, hand back" with the process reaped stops the browser through that
    same `stop()` — nothing else would ever stop it. Display, CDP port,
    VNC port and profile path are derived from the row's slot name, never supplied
    by a caller; every endpoint is loopback-only and the guest firewall pins it to
    that uid (`meta skuid`) — for `slot1`–`slot16`, the only range a browser is
    planned for, so a wider pool gets a refusal instead of a port every other slot
    can reach. `browser/<slot>` is a real, long-lived profile — its logins are
    what make the slot warm for the next session — so `release()` EXCLUDES it from the owner sweep and a human
    `wipe` is the only deletion; `browser/golden` is an optional seed, owned by
    the `browser` user at 0700, edited only by a human and never written back
    to. The human viewer rides the app's own port. Live frames are a second,
    watching-only CDP client and a two-frame RAM ring — never disk, never the
    transcript — behind an explicit ask: the preference is the viewer's, the
    stream the session's (any viewer's off stops it for all, and a viewer that did
    not ask never pays for another's). A strict session gets no browser and no
    CDP URL (README §15, §17).

## Coding contracts (enforced by `make check`: AST + parse lint + pyflakes)

- **Env vars**: app code reads env *only* through `app/env.py` — never
  `os.environ`/`os.getenv` directly. A new var must be added to `.env.example`
  **and** exactly one of the name tuples in `app/env.py`: `ENV_NAMES` (app),
  `HOST_DEPLOY_ENV_NAMES` (host scripts only), or `TEST_SCOPED_ENV_NAMES`
  (suite-internal, test code only). The name sets must stay disjoint and equal
  to `.env.example`'s.
- **Nothing hardcodes an address/port/path.** No IPv4 literals in `app/` or
  `deploy/` code; no loopback/any-address literal in `app/`. Bind/port/subnet
  come from env, full stop. (The UI vite dev-proxy is exempt — `ui/` is not
  linted.)
- **`agent-config/` sanity**: `models.json` has a literal `baseUrl` (no `$VAR`
  interpolation), `apiKey: "$OMNISSIAH_API_KEY"` (env-only), every model declares
  `contextWindow` + `maxTokens`, and `settings.json` pins the default to
  `omnissiah:default` (an undeclared pair is a config error — pi falls back to
  another model silently); no
  `auth.json`/`models-store.json` (a stale stored credential silently beats the
  env var), no context-file names, and `SYSTEM.md` carries the config-gate
  marker.
- **The portcullis route yml** (`deploy/portcullis/traefik-dynamic/`) must
  parse with the expected shape (one router, auth-chain middleware, the
  servitor-edge credential middleware, SSE flush setting, no `readTimeout`).
- **Python hygiene**: pyflakes over `app/`, `test/`, `deploy/` — no unused
  imports, no undefined names, no dead local assignments. Forward references
  use `if TYPE_CHECKING:` imports.

## Style

- Module docstrings state the design contract ("the registry is the only
  session truth", "one per LIVE session", …); keep them accurate when the
  design moves. Comments are terse and load-bearing, not narration.
- Docstrings and comments explain *invariants and why*, not what the next line
  does. Avoid any history or wordy prose. Bug history explanations are forbidden; if you see a date in a comment, it should probably be deleted.
- Version selections (pi, extensions) are floors in `.env` — no default pins
  in code; `deploy/update.sh` floats them in-major.

## Layout

| path | what |
|---|---|
| `app/` | the guest-side app: `api/` (FastAPI, SSE, transcript, browser viewer WS), `iso/` (mounts, slots, spawn, sweep, release, config swap, model catalog, per-slot browser pool), `rpc/` (pi driver, framer, launch), `delivery/` (staging→blob store, keep shelf, library save, file watch, byte meters), `lifecycle.py`, `registry.py`, `doctor.py` |
| `ui/` | chat UI (React 18 / Vite / TS), static, served by the app same-port; `/api`, `/panel`, `/healthz` same-origin |
| `agent-config/` | system prompt, model config, skills — synced **read-only** to the guest, spawn-time only |
| `lib/` | durable human-curated library — synced RO to the agent, never agent-writable, never GC'd |
| `deploy/` | guest image build, systemd units, firewall, `sync.sh`/`update.sh`/`doctor.sh`, `venv_contract.py` (the venv-record gate), portcullis install/runbook |
| `test/` | `check_contract.py` (the lint), `unit/`, `conformance/` (mock router), `stage2/` (root, stdio lifecycle), `sandbox_smoke/` (root, isolation) |

## Deploy

- `.env` is the single source of truth (guest copy: `/etc/servitor/servitor.env`,
  0600). The host-deploy section at the bottom of `.env.example` is never read
  by the app and never synced.
- Day-2: `make sync` (config/lib push, key slice) or `make update` (float +
  doctor-certified deploy + auto-rollback, image included).
- `make pull` mirrors the guest's durable bytes to the host — the kept
  shelf (`/var/lib/servitor/keep` → `<dest>/`) and the library's UI saves
  (`lib/` → `<dest>/lib/`; the repo-pushed half of the library is the
  checkout's own `lib/`, already the source of truth) — one-way, host-side,
  over the deploy key. These are the only files with no session attached and
  no expiry; this is their backup path.
- `make deploy` deliberately prints instructions instead of running a script —
  the one-time install (`deploy/portcullis/INSTALL.md`) keeps operator
  decisions visible. Do not add a deploy script.
- `deploy/portcullis/` files are operator-merged into a separate repo; keep
  them in their record form.

## Never

- Put credentials in the guest or on any argv.
- Add capability caps, path allow-lists, or rate/iteration limits.
- Give the app a way to trust a client-sent edge credential when a key is set.
- Let session cleanup bypass `release()`.
- Prune a config version a mounted lower or a live row still pins (or
  `active` / `.previous-active`): the pin set is release step 6.5's, and a
  mount outlives the process and the app.
- Parse the transcript JSONL while a session process is alive.
- Switch a model by writing a transcript entry, resolve a session's catalog
  against `active` instead of the version it booted, or put `--model` on the
  launch line (it re-asserts the boot model on every respawn).
- Start, restart, or kill a browser as anyone but its slot uid, or take a
  browser endpoint from a caller instead of deriving it from the row's slot.
- Sweep or delete a browser profile outside `wipe`: `release()` spares
  `browser/<slot>` because those logins are the slot's, and nothing else may
  un-make them.
- Let the frame watcher send anything but observation: `Target.*`, `Page.enable`,
  `Page.startScreencast`/`…FrameAck`/`…stopScreencast`, `setWebLifecycleState`,
  and `Page.getLayoutMetrics`/`Page.captureScreenshot` (the frame it takes itself,
  because Chrome sends none until a page paints). Never input, navigation, or
  script evaluation — and never a frame on disk, in the registry, or in a
  transcript.
- Chown a shared (nlink > 1) inode to a slot, or read/serve a session file the
  session's uid does not own.
- Poll from the UI, or re-hash/re-sniff a file version a cache already knows.
- Install the app venv from a hand-maintained pip list, or ship an image
  whose app does not import under its own venv (the build's smoke is the
  gate — a failure is a build failure, not a guest crash-loop).
