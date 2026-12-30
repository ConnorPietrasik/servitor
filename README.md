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
  no user — the edge contract below is the gate (DESIGN.md, "The API
  authenticates no user").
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
- **Transfer**: uploads arrive resumable (chunks written at the offset the
  client names; a resume that would splice two different files is refused)
  and directory downloads stream straight out of the session's gated
  listing with no staging copy — an archive never needs room for itself.
  Both are byte-metered and cancellable; the phone is on a metered link.
- **Edge contract**: one reverse proxy routes one hostname to the VM's
  ingress port and is the only auth gate — it authenticates the user
  (Authelia 2FA) AND injects the edge credential on every request it
  proxies, which the app re-verifies (DESIGN.md, "The API authenticates no
  user"). Production: the
  owner's portcullis (Traefik file-provider + Authelia 2FA). Dev runs
  bind loopback only, same code — the credential gate is active only
  when `SERVITOR_EDGE_KEY` is set: leave it empty in a dev `.env` (no
  gate, the bind is the control) or set it to exercise the same check.
- **Config** (`agent-config/`) and the library (`lib/`) are synced one-way
  from this repo to the guest — versioned, doctor-gated, swap-based with
  rollback. Config reaches a session only at spawn (DESIGN.md), so a
  version lives exactly as long as a session's boot or mount pins it.

## Design rules

The system is built around a few hard rules — the list with rationale
is [DESIGN.md](DESIGN.md). The ones that shape everything else:

- **No capability caps.** No path allow-lists, no rate/iteration limits —
  reach is bounded by the slot uid and read-only areas, and the human's
  meters and `steer()`/`abort()` are the controls.
- **The edge is the only gate.** The app authenticates no user; the reverse
  proxy authenticates and injects a credential the app re-verifies.
- **The producer never awaits a client.** Dropped connections never cancel
  or stall a run; abort is an explicit action, never a socket side effect.
- **The registry is the session truth**, one cleanup path (`release()`),
  and config reaches a session only at spawn.
- **Root reads a session's files only if the session owns them** — hardlink-
  proof, not containment-proof.
- **A learned fact is a proposal until a human accepts it.** The agent stages
  what it verifies in its own outbox; a human's accept on the **Findings**
  screen is the only thing that makes it durable, and it lands in `lib/` — which
  the sessions granted the library already read read-only, running ones included.
- **A capability set is a launch-line boundary**: a create-time choice — a
  saved set, an explicit atom list, or nothing — resolved into the registry
  row and re-applied verbatim on every spawn/respawn/probe. The argv is the
  one surface the agent cannot rewrite.

## Repo layout

| path | what |
|---|---|
| `app/` | the guest-side app: API, lifecycle, isolation core, pi rpc driver, delivery (blob store, keep shelf, library save, file watch, byte meters), doctor |
| `ui/` | chat UI (React/Vite, static, served by the app on the same port): phone-first UI at `/`, separate desktop console at `/desktop`; demo/screenshot harness in `ui/demo/` |
| `agent-config/` | agent system prompt, model config, skills, `capabilities.json` (the capability catalogue) — synced read-only |
| `lib/` | durable human-curated library — synced read-only to the agent, mounted RO in the workdir of every session granted the library; the UI can save an outbox/upload file there, and it holds the accepted learning ledgers (`lib/jobs/apply/learnings/`, app-written, never repo-pushed) |
| `deploy/` | guest image build, systemd units, firewall, sync/update/doctor, portcullis install |
| `test/` | the gate stack: contract + python lint, unit, conformance, stage2, sandbox-smoke |

## Dev loop

Dev happens in a plain checkout (no root needed):

```bash
cp .env.example .env   # fill in per deploy/README.md
make venv
make check             # contract + python lint + UI type-check (loud-skips
                       # the UI step without ui/node_modules)
make test              # unit + conformance vs the mock router
                       # (conformance loud-skips without root)
make demo              # mock-fixture UI review server (phone + desktop)
make demo-shots        # headless screenshots at 1920×1080 / 390×844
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
- **Updates**: `make update` — float pi/extension within the current major,
  rebuild the guest image when the userland outgrows its freshness floor, then
  deploy swap-based → doctor → automatic rollback on failure. The image's venv
  record must satisfy the current `pyproject.toml` before anything moves, and
  `make sync` (config-only pushes) refuses to stage a restart for a tree that
  does not import under the guest's venv (DESIGN.md, "A build never
  predates its own gate").
