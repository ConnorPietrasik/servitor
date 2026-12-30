# Servitor — gates.
#
# Gate vocabulary:
#   check          contract + python lint + UI type-check (fast once the
#                  venv exists; needs venv; the UI check loud-skips without
#                  ui/node_modules)
#   test           unit + conformance vs mock router + UI unit tests
#                  (conformance loud-skips without root; the UI step
#                  loud-skips without ui/node_modules)
#   test-stage2    lifecycle drills over the stdio app (root, server)
#   sandbox-smoke  root (server): overlays, EROFS, sweep walk,
#                  config/credential/context-file gates, protocol suite
#   doctor         guest-side certification
#
# The root suites run on the server (sudo make <target>); a gate is
# NEVER silently green where root is unavailable.

PY := .venv/bin/python
PY_BOOT := python3
# venv is file-backed (stamped), not .PHONY: rebuild happens only when the
# interpreter version or the declared deps change. Keeps `make check` fast
# and offline-capable once the venv has been built once (first build needs
# network for pip). The stamp lives inside .venv so wiping the venv forces
# a rebuild.
PYVER := $(shell $(PY_BOOT) -V 2>/dev/null | tr ' ' '_')
VENV_STAMP := .venv/.stamp_$(PYVER)

# The suites parameterize on the .env version selections (env-only, no
# default — a missing selection fails loud inside the suite). Source the
# repo .env the way the deploy scripts do — only strict KEY=value lines
# (cf. deploy/update.sh) — so the targets need no exported env. The temp
# file keeps this POSIX-sh safe (no process substitution) and mktemp keeps
# the keys out of the tracked tree and out from under concurrent runs.
ENV_LOAD := if [ -f .env ]; then set -a; tmp=$$(mktemp); grep -E '^[A-Za-z_][A-Za-z0-9_]*=' ./.env > "$$tmp"; . "$$tmp"; rm -f "$$tmp"; set +a; fi

.PHONY: venv check check-ui test test-ui test-stage2 sandbox-smoke openapi guest sync pull update doctor deploy demo demo-shots

$(VENV_STAMP): pyproject.toml
	$(PY_BOOT) -m venv .venv
	$(PY) -m pip install --upgrade pip
	$(PY) -m pip install -e '.[dev]'
	@true > $(VENV_STAMP)

venv: $(VENV_STAMP)

## contract + python lint + HTTP-contract freshness + UI type-check (env
## names, no hardcoded address/port/path, route parse, agent-config sanity,
## pyflakes over app/ test/ deploy/, openapi.json == what the routes build,
## tsc --noEmit over ui/)
check: venv check-ui
	$(PY) test/check_contract.py
	$(PY) test/lint_python.py
	$(PY) test/export_openapi.py --check

## the HTTP contract for client codegen: the app built over an empty stand-in,
## so the schema comes from the route annotations with no guest and no .env.
## Committed — the diff of this file is the review surface for an API change.
openapi: venv
	$(PY) test/export_openapi.py

## UI type-check. Loud-skip without a usable ui/node_modules (the tsc
## binary, not just the dir — a half-installed tree must not fail cryptic):
## npm ci is a network step and `make check` stays offline-capable —
## sync.sh/build.sh still build and certify the dist, so a break surfaces
## at the first sync, not silently.
check-ui:
	@if [ -x ui/node_modules/.bin/tsc ]; then \
	  ( cd ui && ./node_modules/.bin/tsc --noEmit ) \
	    && echo "check-ui: tsc --noEmit clean"; \
	else \
	  echo "check-ui: LOUD-SKIP — no usable ui/node_modules/.bin/tsc; run (cd ui && npm ci) for a real UI gate" >&2; \
	fi

## unit + conformance vs mock router (needs pi install into a
## scratch prefix — the runner handles it; version-parameterized per .env)
## plus the UI unit tests — both always run, so a failure in one does not
## hide the other's result
test: venv
	$(ENV_LOAD); rc=0; \
	  $(PY) -m pytest test/unit test/conformance -v || rc=1; \
	  $(MAKE) --no-print-directory test-ui || rc=1; \
	  exit $$rc

## UI unit tests (the blocks manifest logic — ui/src/blocks.ts). Same
## loud-skip rule as check-ui: offline-capable, never silently green.
test-ui:
	@if [ -x ui/node_modules/.bin/vitest ]; then \
	  ( cd ui && ./node_modules/.bin/vitest run ) ; \
	else \
	  echo "test-ui: LOUD-SKIP — no usable ui/node_modules/.bin/vitest; run (cd ui && npm ci) for a real UI gate" >&2; \
	fi

## lifecycle (spawn/settle/respawn/idle-kill/crash drills) over the
## JSON-over-stdio app (root, server).
test-stage2: venv
	$(ENV_LOAD); $(PY) -m pytest test/stage2 -v

## isolation gates as root (server): overlay mounts, EROFS, whiteouts,
## upper paths, teardown order, sweep walk, config/credential/context-file
## gates, the whole protocol suite
sandbox-smoke: venv
	$(ENV_LOAD); $(PY) -m pytest test/sandbox_smoke -v

## guest qcow2 build (host-side, root; unshare -m keeps the
## build's mount churn in a private mount namespace — see build.sh header)
guest:
	unshare -m deploy/guest/build.sh --env $(abspath .env) --deploy-key $(if $(DEPLOY_KEY),$(DEPLOY_KEY),$(HOME)/.srv/deploy_key.pub)

## host-side one-way sync (config/lib -> guest, key slice, doctor)
sync:
	deploy/sync.sh

## host-side pull of the durable bytes — the kept shelf and the library's
## UI saves (guest -> host, one-way, rsync).
## Flags ride a variable: `make pull -- flag` cannot work, because make
## parses everything after `--` as more goals — so the flag is a value,
## not a goal:  make pull ARGS=--dry-run
pull:
	deploy/pull.sh $(ARGS)

## single day-2 update path (float in-major + freshness-floor image
## rebuild + swap + automatic rollback, image included)
update:
	deploy/update.sh

## guest-side certification (via host wrapper)
doctor:
	deploy/doctor.sh

## server deploy: NO SCRIPT BY DESIGN — prints where the one-time
## documented install lives. There is no deploy/deploy.sh on purpose:
## the operator decisions (VM IP, image build, first-boot
## console watch) are load-bearing, and a scripted one-shot would hide them.
deploy:
	@echo "no deploy script on purpose (one-time documented install — the"
	@echo "operator decisions must stay visible). Follow, in order:"
	@echo "  this repo:    deploy/portcullis/INSTALL.md (host work, .env, image,"
	@echo "                state disk, domain, first sync, portcullis merge, verify)"
	@echo "  portcullis:   docs/RUNBOOK.md (Servitor agent VM section)"

## UI demo: build ui/dist, then serve mock fixtures on DEMO_PORT (default
## 8472) so the phone UI (/) and desktop console (/desktop) can be opened
## and reviewed without a guest, VM, or pi process.
demo:
	cd ui && if [ ! -x node_modules/.bin/vite ] || [ ! -x node_modules/.bin/tsc ]; then npm ci --no-audit --no-fund; fi && npm run --silent build >/dev/null && node demo/mock-server.mjs

## screenshot harness: headless Chromium over CDP captures the desktop
## console at 1920×1080 and the phone UI at 390×844 into
## ui/demo/screenshots/ (or OUT=…). Rebuilds first so shots never come from
## a stale dist.
demo-shots:
	cd ui && if [ ! -x node_modules/.bin/vite ] || [ ! -x node_modules/.bin/tsc ]; then npm ci --no-audit --no-fund; fi && npm run --silent build >/dev/null
	node ui/demo/screenshot.mjs $(if $(OUT),--out "$(OUT)",)
