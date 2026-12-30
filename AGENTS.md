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
make check             # contract + python lint + openapi freshness + UI type-check
                       #  (loud-skips the UI step without ui/node_modules) — run
                       #  after ANY change; fast, no root
make test              # unit + conformance vs the mock router + UI unit
                       # tests (loud-skips the UI step without ui/node_modules)
```

`make openapi` writes `openapi.json` at the repo root — the HTTP contract, for
client codegen in another repo; `make check` fails if it is stale.

**Send suite output to a file, not the terminal**: `make test >/tmp/test.log 2>&1`
(same for `make check` and the root suites). Command tails are truncated — when
a suite fails, grep and page the file for the deep context instead of
re-running the suite to see what the tail cut off.

UI changes: `make check` type-checks the UI (`tsc --noEmit`, loud-skips without
`ui/node_modules`); `make test-ui` runs the UI unit tests (vitest, same
loud-skip); the full build is `cd ui && npm ci && npm run build`
(build is `tsc --noEmit && vite build`).
`ui/dist/` and `ui/.ui-src-sha` are git-ignored build outputs; `deploy/sync.sh`
rebuilds the dist host-side when the source hash moves. Do not hand-edit `dist/`.

## Hard invariants — a build that breaks these is wrong

The list with rationale is DESIGN.md. The ones that bite code changes:

- **No caps.** No path allow-lists, no iteration/wall-clock/vision limits.
  Reach is bounded by slot uid + read-only areas; controls are meters plus
  human `steer()`/`abort()`.
- **The API authenticates no user.** The edge proxy is the gate; when
  `SERVITOR_EDGE_KEY` is set, every request (incl. websocket upgrades —
  fail-closed) must carry the credential the proxy injected, verified
  constant-time. Empty/unset key = gate off (dev only; production is always
  keyed).
- **The producer never awaits a client.** Dropped connections never cancel,
  slow, or stall a run. Abort is an explicit POST, never a socket side effect.
- **Keys are env-only per subprocess** — never on argv, never in synced
  config, never in a transcript or log.
- **The registry is the session truth**, not pi. One process per session file
  at a time. `release()` is the *only* cleanup path (all four triggers go
  through it); a slot is never handed out before its sweep verifies clean.
- **Config reaches a session only at spawn.** No hot-reload — pi does not
  support it. Do not "fix" this. The boot version is recorded on the
  registry row, so a respawn — incl. after a reboot — resolves the same
  lower. Version retention belongs to release step 6.5 and the GC tick,
  and their pin set is theirs alone (DESIGN.md, "Config reaches a session
  only at spawn").
- **A learned fact is a proposal until a human accepts it.** The agent stages
  one line per fact in its own `outbox/learnings/ledger.jsonl`; the app queues
  it in the registry (the id is the hash of the fact, so a repeat is evidence,
  not a second row); only a human's accept in the UI publishes it — through the
  store — to `lib/jobs/apply/learnings/<host>.jsonl`, which the sessions
  granted the library read read-only at `./lib`. There is no CLI or git
  promotion path, and the guest commits nothing. DESIGN.md, "A learned fact
  is a proposal until a human accepts it".
- **The live process is the transcript's authority.** Read the transcript via
  pi RPC while the process is alive; parse the JSONL yourself only when it is
  dead. Never reconstruct compaction state from the file.
- **Root reads a session file only if the session owns it.** Every
  list/read/delete path requires `st_uid == slot.uid`, or (for a delivered
  upload, root-owned by design) that the inode *is* the blob for the sha the
  app computed at upload. `resolve()`+containment does not reject hardlinks.
  One named exception: a session whose slot this host cannot resolve keeps a
  dev/no-slot fallback on interactive reads; the background sweep skips such
  sessions entirely rather than read unbounded.
- **The UI pays for change, not for waiting.** No polling anywhere —
  deltas and lifecycle events ride the existing SSE, listings are ETag'd,
  sha/MIME are per-version caches (never re-hash or re-sniff a version a
  cache already knows) — and the UI pays for heavy content only while it
  shows it (a collapsed panel gets sizes). Mechanism: DESIGN.md, "The UI
  pays for change, not for waiting".
- **A capability set is a launch-line boundary.** A create-time choice — a
  saved set, an explicit atom list, or nothing — resolved to a grant in
  the registry row and re-applied identically on every spawn/respawn/probe.
  Not a network boundary (a session with `bash` has egress). (DESIGN.md,
  "A capability set is a launch-line boundary, set at creation")
- **A build never predates its own gate.** The image's app venv is installed
  from `pyproject.toml` (never a parallel hand-maintained pip line; the agent
  has no venv — its python is the image's, its libraries are Arch packages in
  `deploy/guest/pins.json`), and its record goes into the manifest:
  `update.sh` refuses an image whose record fails the current pyproject,
  `sync.sh` refuses to stage a restart for a tree that does not import under
  the guest's venv. The deployed world is always one the repo's contract
  describes (DESIGN.md, "A build never predates its own gate").
- **A browser is a slot resource, and its profile is durable.** One headed
  chromium per session, started **as the slot uid** — `release()`'s uid kill
  is the only cleanup path, and stop finds the stack by uid plus argv even
  after an app restart empties the children list. It belongs to the session's
  process: raised with it, stopped through the same `stop()` the stop button
  calls — never a second teardown, and never the profile. Display, CDP/VNC
  ports and profile path derive from the row's slot name, never a caller;
  endpoints are loopback-only and the firewall pins them to that uid.
  `browser/<slot>` is durable (its logins warm the slot): `release()` spares it
  and a human `wipe` is the only deletion. Live frames are a watching-only CDP
  client (observation verbs only) and a RAM ring — never disk, registry, or
  transcript. The capability grant is the only browser decision (DESIGN.md,
  "A capability set is a launch-line boundary, set at creation" and "A browser
  is a slot resource").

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
- **Capability catalogue sanity** (`agent-config/capabilities.json`): the
  check verifies the catalogue's atoms and presets against what the build
  actually implements (fields, extensions, built-ins, env keys, skill and
  prompt names), and that `LAUNCH_FLAGS` still closes discovery.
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
| `app/` | the guest-side app: `api/` (FastAPI, SSE, transcript, browser viewer WS), `iso/` (mounts, slots, spawn, sweep, release, config swap, model catalog, per-slot browser pool), `rpc/` (pi driver, framer, launch), `delivery/` (staging→blob store, keep shelf, library save, file watch, byte meters), `lifecycle.py`, `registry.py`, `caps.py` (the capability interpreter), `learn.py` (the learning queue), `doctor.py` |
| `ui/` | chat UI (React 18 / Vite / TS), static, served by the app same-port: phone UI at `/`, desktop console at `/desktop`, demo/screenshot harness in `ui/demo/`; `/api`, `/panel`, `/healthz` same-origin |
| `agent-config/` | system prompt, model config, skills, `capabilities.json` (the capability catalogue and shipped presets) — synced **read-only** to the guest, spawn-time only |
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

- Chown a shared (nlink > 1) inode to a slot.
- Switch a model by writing a transcript entry, resolve a catalog against
  `active` instead of the version it booted, or put `--model` on the launch
  line (it re-asserts the boot model on every respawn) — DESIGN.md, "A
  model is a session's choice, not the config's".
