#!/usr/bin/env bash
# Servitor host-side one-way sync.
#
# Fast config/app push for daily edits:
#   1. config  -> versioned dir under /var/lib/servitor/config + atomic
#                 active-pointer swap (the app picks it up at next spawn;
#                 live sessions keep their config until respawn)
#   2. lib/    -> /var/lib/servitor/lib (durable, git-backed; pushed
#                 ADDITIVELY when the repo's content moved since the last
#                 push — the guest's STAMP of the last push is the
#                 comparison, because the guest tree also holds UI saves:
#                 repo files always land (a save re-occupying a freed path
#                 is moved to a free suffixed name and survives), a file a
#                 human saved from the UI survives, and a repo deletion
#                 propagates through the previous push's manifest)
#   3. app     -> /opt/servitor/app (code only, re-pushed on every non-NO-OP
#                 sync; the venv is image-owned and preserved — the pushed
#                 tree must IMPORT under it before the restart is staged,
#                 or the previous tree is restored and the sync exits 1
#                 pre-deploy, the service untouched)
#   4. key slice -> the guest's 0600 env file (OMNISSIAH_API_KEY /
#                 EXA_API_KEY; rotation = edit host .env, re-run)
#   5. extensions -> pi-web-access + pi-write-prose at the .env selections
#                 (host npm stage, rename on the guest, installed versions
#                 stamped in the registry)
#
# Restart policy: when the deployed SHAPE changed, the sync writes
# the update-pending flag (restart + doctor) and NEVER blocks on a run:
#   - no run active  -> the app's tick restarts within a few seconds; the
#                       sync waits briefly, runs the doctor, and reports.
#                       A wait expiry with the flag still staged is NORMAL
#                       (a full apply outlives the wait) — the sync then
#                       distinguishes "tick mid-apply" (unit alive or
#                       transitioning -> OK) from "nothing will apply it"
#                       (unit failed/inactive -> exit 3: the update path
#                       rolls back)
#   - run active     -> the flag survives, the sync exits 0 immediately
#                       ("update-waiting": the tick applies at the first
#                       idle moment; doctor then runs on the new instance)
# When nothing changed: NO-OP — nothing is deployed, no restart, exit 0
# (a stale swap marker from a crashed sync is removed: it is debris no
# live run can own past the app's TTL).
#
# Usage (host, from a checkout with the .env):
#   deploy/sync.sh [--env .env] [--ssh root@<vm-edge-ip>] [--deploy-key ~/.srv/deploy_key]
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO/.env"
SSH_TARGET=""
# ${HOME:-/root}: panel-do's scrubbed env has no HOME (set -u would die on a
# bare $HOME); /root/.srv is the canonical root-side home.
DEPLOY_KEY="${SERVITOR_DEPLOY_KEY:-${HOME:-/root}/.srv/deploy_key}"
STAGING_WAIT_SECS="${STAGING_WAIT_SECS:-150}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env) ENV_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --deploy-key) DEPLOY_KEY="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[[ -f "$ENV_FILE" ]] || { echo "env file not found: $ENV_FILE" >&2; exit 1; }
set -a; source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE"); set +a
: "${OMNISSIAH_API_KEY:?OMNISSIAH_API_KEY missing in $ENV_FILE}"
# the edge credential rides the key slice: the app verifies
# every request against the guest env's value while it is set, so a .env
# that has it but a guest env that does not (or a drifted one) 403s the
# whole UI — the slice keeps them in lockstep on every sync
: "${SERVITOR_EDGE_KEY:?SERVITOR_EDGE_KEY missing in $ENV_FILE (the edge credential)}"
# The post-deploy healthz wait carries it on a quoted curl-config line via
# stdin (curl -K -), never argv: /proc/<pid>/cmdline is world-readable
# (unlike environ), so a secret on argv would leak to every local uid for
# the life of the probe — the same contract as portcullis's panel-do probe.
# The contract value is hex (openssl rand -hex 32); a quote, backslash or
# newline is a mis-set secret the config line can't carry — fail fast.
case "$SERVITOR_EDGE_KEY" in
  *\"*|*\\*|*$'\n'*) echo "SERVITOR_EDGE_KEY is not a plain value (quote/backslash/newline) — the curl config line can't carry it" >&2; exit 1 ;;
esac
: "${SERVITOR_PI_WEB_ACCESS_VERSION:=0.48.0}"
: "${SERVITOR_PI_WRITE_PROSE_VERSION:=0.1.1}"
# the browser CLI + the browser pool's port bases: defaults mirror app/env.py
# (the documented defaults) so an omitted .env line never changes the world.
: "${SERVITOR_PLAYWRIGHT_CLI_VERSION:=0.1.25}"
: "${SERVITOR_BROWSER_CDP_PORT_BASE:=9300}"
: "${SERVITOR_BROWSER_VNC_PORT_BASE:=5900}"
: "${SERVITOR_VM_IP:?SERVITOR_VM_IP missing in $ENV_FILE (the guest edge address)}"
# doctor.sh defaults the same way: the .env may omit settled-default lines
# ("the file may omit any non-REQUIRED line"), and a bare $SERVITOR_PORT
# under set -u would die mid-script (after the pushes, before the flag).
: "${SERVITOR_PORT:=8787}"
SSH_TARGET="${SSH_TARGET:-root@${SERVITOR_VM_IP}}"
[[ -f "$DEPLOY_KEY" ]] || { echo "deploy key not found: $DEPLOY_KEY" >&2; exit 1; }

SSH=(ssh -i "$DEPLOY_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
     -o ConnectTimeout=10 "$SSH_TARGET")
run_guest() { "${SSH[@]}" "$@"; }
# Guest state read with transport-failure detection. ssh exits with the
# REMOTE command's rc — except 255, which is ssh's own failure (connection
# dropped / host down). rc 255 means the guest is UNREADABLE, not "nothing
# deployed": the empty readings a dead ssh fakes look exactly like a fresh
# image and manufacture a shape diff — a needless deploy + restart of a
# healthy VM — so 255 aborts BEFORE anything is pushed (exit 1 =
# pre-deploy failure in update.sh's rc contract). Every other rc is a
# legitimate observation and is kept as-is (readlink 1 = no active version
# yet; node 127/1 = extension not installed; the find|…|cut pipelines
# always end 0 — the empty-input hash correctly forces a push).
# fail-fast ($4): the venv + app tree ship with the image, so a non-zero
# registry read is an anomaly, not a fresh-image state — abort with a
# reason on the line.
state_read() { # $1 = label, $2 = variable, $3 = remote command, $4 = fail-fast
  local -n _sr="$2"  # nameref: a quoted "$2"="…" would parse as a COMMAND, not an assignment
  local rc=0
  _sr="$(run_guest "$3")" || rc=$?
  if [[ $rc -eq 255 ]]; then
    echo "sync: FAIL — reading $1: ssh to $SSH_TARGET failed (the guest is unreadable — an empty reading would fake a fresh image and manufacture a shape diff); aborting before any change" >&2
    exit 1
  elif [[ -n "${4:-}" && $rc -ne 0 ]]; then
    echo "sync: FAIL — reading $1: remote command exited $rc (guest venv/registry unreadable — not a fresh-image state); aborting before any change" >&2
    exit 1
  fi
}

mkdir -p /srv/servitor-sync
WORK="$(mktemp -d /srv/servitor-sync/XXXXXX)"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

# ---- test-only hooks (never set in a real deploy) -------------------------
# SERVITOR_TEST_CONFIG_DIR: sync this dir instead of agent-config/ (the
# update-waiting drill points the guest at the host's mock router).
# SERVITOR_TEST_CONFIG_FAULT=bork: corrupt models.json in the artifact
# (fault-injected doctor drill).
CONFIG_SRC="$REPO/agent-config"
[[ -n "${SERVITOR_TEST_CONFIG_DIR:-}" ]] && CONFIG_SRC="$SERVITOR_TEST_CONFIG_DIR"

# ---- what's deployed right now (guest) ----------------------------------
state_read "config active pointer" GUEST_ACTIVE "readlink /var/lib/servitor/config/active 2>/dev/null"
state_read "extension stamp (registry)" GUEST_EXT_STAMP "cd /opt/servitor/app && .venv/bin/python -c \"
from app.registry import Registry
r = Registry('/var/lib/servitor/registry.db')
print(r.get_version('pi_web_access') or '')
r.close()\"" 1
state_read "write-prose stamp (registry)" GUEST_WP_STAMP "cd /opt/servitor/app && .venv/bin/python -c \"
from app.registry import Registry
r = Registry('/var/lib/servitor/registry.db')
print(r.get_version('pi_write_prose') or '')
r.close()\"" 1
state_read "extension installed" GUEST_EXT_INSTALLED "node -e \"try{console.log(require('/opt/pi-ext/pi-web-access/package.json').version)}catch(e){console.log('')}\""
state_read "write-prose installed" GUEST_WP_INSTALLED "node -e \"try{console.log(require('/opt/pi-ext/pi-write-prose/package.json').version)}catch(e){console.log('')}\""
state_read "playwright cli installed" GUEST_PW_CLI "node -e \"try{console.log(require('/opt/playwright-cli/node_modules/@playwright/cli/package.json').version)}catch(e){console.log('')}\""
state_read "app tree hash" GUEST_APP_SHA "cd /opt/servitor/app && find app pyproject.toml -type f -not -path '*/__pycache__/*' 2>/dev/null | LC_ALL=C sort | xargs -r sha256sum 2>/dev/null | sha256sum | cut -d' ' -f1"
state_read "ui dist hash" GUEST_UI_SHA "cd /opt/servitor/app/ui/dist 2>/dev/null && find . -type f | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -d' ' -f1"
state_read "env key slice" GUEST_ENV_SHA "grep -E '^(OMNISSIAH_API_KEY|EXA_API_KEY|SERVITOR_EDGE_KEY|SERVITOR_PI_VERSION|SERVITOR_PI_WEB_ACCESS_VERSION|SERVITOR_PI_WRITE_PROSE_VERSION|SERVITOR_PI_WRITE_PROSE_DIR|SERVITOR_PLAYWRIGHT_CLI_VERSION|SERVITOR_BROWSER_CDP_PORT_BASE|SERVITOR_BROWSER_VNC_PORT_BASE|SERVITOR_GEN_BASE_URL)=' /etc/servitor/servitor.env | LC_ALL=C sort | sha256sum | cut -d' ' -f1"
# the stamp of the last lib push (NOT the guest tree — the library also
# holds UI saves, which must never re-trigger a push)
state_read "lib push stamp" GUEST_LIB_SHA "cat /var/lib/servitor/.lib-manifest.sha 2>/dev/null"

# ---- artifacts (host) ----------------------------------------------------
# config version: CONTENT-addressed (the directory's file set + bytes), so
# a second sync of an unchanged tree is a deterministic NO-OP.
mkdir -p "$WORK/config"
cp -a "$CONFIG_SRC/." "$WORK/config/"
if [[ -n "${SERVITOR_TEST_CONFIG_FAULT:-}" ]]; then
  echo "    TEST HOOK: fault-injecting the config artifact (${SERVITOR_TEST_CONFIG_FAULT})"
  printf 'NOT-JSON {{{{\n' >> "$WORK/config/models.json"
fi
# the identity is computed from the STAGED artifact (after the test fault
# hook): the version-dir name is the identity of what actually gets
# deployed. A faulted artifact must have its OWN name — hashed before the
# fault it would be indistinguishable from the clean baseline and the
# shape check would NO-OP the faulted deploy.
CONFIG_CONTENT_SHA="$(cd "$WORK/config" && find . -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
# purely content-addressed: the identity is the content alone. A commit
# prefix in the name would make EVERY commit "change" the config — re-stage
# + a service restart on every sync for nothing.
CONFIG_VERSION="c${CONFIG_CONTENT_SHA:0:12}"
# the test-only router URL must never ride to the guest: the live router
# comes from models.json (baseUrl) + the env key
if [[ -f "$WORK/config/models.json" ]] && grep -oE '"baseUrl": *"[^"]*"' "$WORK/config/models.json" | grep -vq '"baseUrl": *"https://' ; then
  echo "WARN: models.json has a non-https baseUrl (a local router?); check before deploying" >&2
fi

# content-addressed like the config (find|sort|sha256): independent of tar
# metadata (owner name vs numeric uid, mtime, traversal order).
APP_SHA="$(cd "$REPO" && find app pyproject.toml -type f -not -path '*/__pycache__/*' 2>/dev/null | LC_ALL=C sort | xargs -r sha256sum 2>/dev/null | sha256sum | cut -d' ' -f1)"

# lib: content-addressed like the app (find|sort|sha256). Compared against
# the stamp the last push wrote on the guest, not the guest tree: the
# library also holds UI saves (different inodes by design), and only a
# change in the REPO's files re-triggers a push.
LIB_SHA=""
if [[ -d "$REPO/lib" ]]; then
  LIB_SHA="$(cd "$REPO" && find lib -type f | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -d' ' -f1)"
fi

# UI: build host-side when the ui/ source moved since the last build
# (stamp: ui/.ui-src-sha), then hash the dist — the same content
# addressing as config/app. npm's DEFAULT script policy (no --ignore-scripts,
# unlike the pinned pi stage), but nothing may depend on a script having run:
# allowScripts can block one (esbuild's postinstall is) and the dist is still
# correct, because esbuild's binary rides the @esbuild/<platform> optional
# dependency. The dist is therefore CERTIFIED after the if-block, on the
# rebuilt and the cached path alike — a truncated dist left by an interrupted
# build would otherwise be content-hashed and pushed as truth. The app serves
# the dist on the same port; a UI-only change deploys here without an image
# rebuild. (The stamp and the demo/test trees are excluded from the source
# hash: only build inputs trigger a rebuild; the stamp is the hash's output.)
UI_SRC_SHA="$(cd "$REPO/ui" && find . -type f -not -path './node_modules/*' -not -path './dist/*' -not -path './demo/*' -not -path './test/*' -not -path './.ui-src-sha' | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -d' ' -f1)"
if [[ ! -f "$REPO/ui/dist/index.html" || ! -f "$REPO/ui/dist/desktop.html" || "$(cat "$REPO/ui/.ui-src-sha" 2>/dev/null || true)" != "$UI_SRC_SHA" ]]; then
  echo "sync: building ui (vite)…"
  ( cd "$REPO/ui" && npm ci --no-audit --no-fund >/dev/null && npm run build >/dev/null ) \
    || { echo "ui build failed (npm ci + npm run build in $REPO/ui)" >&2; exit 1; }
  echo "$UI_SRC_SHA" > "$REPO/ui/.ui-src-sha"
fi
bash "$REPO/deploy/check_ui_dist.sh" "$REPO/ui/dist"
UI_DIST_SHA="$(cd "$REPO/ui/dist" && find . -type f | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -d' ' -f1)"
KEYS_SHA="$( { printf 'OMNISSIAH_API_KEY=%s\nEXA_API_KEY=%s\nSERVITOR_EDGE_KEY=%s\nSERVITOR_PI_VERSION=%s\nSERVITOR_PI_WEB_ACCESS_VERSION=%s\nSERVITOR_PI_WRITE_PROSE_VERSION=%s\nSERVITOR_PI_WRITE_PROSE_DIR=/opt/pi-ext/pi-write-prose\nSERVITOR_PLAYWRIGHT_CLI_VERSION=%s\nSERVITOR_BROWSER_CDP_PORT_BASE=%s\nSERVITOR_BROWSER_VNC_PORT_BASE=%s\nSERVITOR_GEN_BASE_URL=%s\n' "$OMNISSIAH_API_KEY" "${EXA_API_KEY:-}" "$SERVITOR_EDGE_KEY" "${SERVITOR_PI_VERSION:-}" "${SERVITOR_PI_WEB_ACCESS_VERSION:-}" "${SERVITOR_PI_WRITE_PROSE_VERSION:-}" "${SERVITOR_PLAYWRIGHT_CLI_VERSION:-}" "${SERVITOR_BROWSER_CDP_PORT_BASE:-}" "${SERVITOR_BROWSER_VNC_PORT_BASE:-}" "${SERVITOR_GEN_BASE_URL:-}"; } | LC_ALL=C sort | sha256sum | cut -d' ' -f1)"

# extension: host npm stage at the .env selection (the same command the
# conformance suite uses — --ignore-scripts, absolute prefix)
EXT_VERSION=""
if [[ -n "$SERVITOR_PI_WEB_ACCESS_VERSION" ]]; then
  EXT_STAGING="$WORK/ext-prefix"
  mkdir -p "$EXT_STAGING"
  if [[ ! -f "$EXT_STAGING/node_modules/pi-web-access/package.json" ]]; then
    npm install --ignore-scripts --no-audit --no-fund \
      "--prefix=$EXT_STAGING" "pi-web-access@$SERVITOR_PI_WEB_ACCESS_VERSION" >/dev/null \
      || { echo "extension stage failed (pi-web-access@$SERVITOR_PI_WEB_ACCESS_VERSION)" >&2; exit 1; }
  fi
  # self-contain the extension: npm hoists its deps — including its
  # auto-installed `*` peers (the pi stack) — to SIBLINGS under
  # node_modules/, but only pi-web-access/ ships to the guest (single-dir
  # tar). Move every entry into pi-web-access/node_modules/ so Node's
  # resolution finds them on the guest (peers included — the guest never
  # resolves them from the pi host) and the tar below is complete.
  NM="$EXT_STAGING/node_modules"
  mkdir -p "$NM/pi-web-access/node_modules"
  shopt -s dotglob nullglob
  for entry in "$NM"/*; do
    [ "$(basename "$entry")" = "pi-web-access" ] && continue
    mv "$entry" "$NM/pi-web-access/node_modules/"
  done
  shopt -u dotglob nullglob
  EXT_VERSION="$(node -e "console.log(require('$EXT_STAGING/node_modules/pi-web-access/package.json').version)")"
fi

# the write-prose extension: staged the same way as the search extension.
# npm auto-installs its `*` peerDependencies (the pi stack) as SIBLINGS,
# and the self-containment loop below moves them INTO the package dir: the
# guest ships the single-dir tar only, so the extension resolves its peer
# imports from those nested copies — never from the pi host. The loop is
# load-bearing for exactly that reason: no --omit=peers, no "tidying" it
# away (a peer-less tar has nothing to resolve from /opt/pi-ext).
WP_VERSION=""
if [[ -n "$SERVITOR_PI_WRITE_PROSE_VERSION" ]]; then
  WP_STAGING="$WORK/wp-prefix"
  mkdir -p "$WP_STAGING"
  WP_PKG="$WP_STAGING/node_modules/@cpzombie/pi-write-prose"
  if [[ ! -f "$WP_PKG/package.json" ]]; then
    npm install --ignore-scripts --no-audit --no-fund \
      "--prefix=$WP_STAGING" "@cpzombie/pi-write-prose@$SERVITOR_PI_WRITE_PROSE_VERSION" >/dev/null \
      || { echo "write-prose stage failed (@cpzombie/pi-write-prose@$SERVITOR_PI_WRITE_PROSE_VERSION)" >&2; exit 1; }
  fi
  # self-contain: npm hoists deps to SIBLINGS under node_modules/, but only
  # the package ships to the guest (single-dir tar)
  WNM="$WP_STAGING/node_modules"
  mkdir -p "$WP_PKG/node_modules"
  shopt -s dotglob nullglob
  for entry in "$WNM"/*; do
    [ "$(basename "$entry")" = "@cpzombie" ] && continue
    mv "$entry" "$WP_PKG/node_modules/"
  done
  shopt -u dotglob nullglob
  WP_VERSION="$(node -e "console.log(require('$WP_PKG/package.json').version)")"
fi

# the browser CLI (@playwright/cli): staged the same way and installed GLOBALLY
# in the guest, linked into /usr/local/bin — which is on every session's PATH.
# Never `npx` at spawn: a registry round-trip per command. --ignore-scripts
# also skips playwright's browser download: the agent attaches to the guest's
# own chromium over CDP and needs no bundled browser.
PW_CLI_VERSION=""
if [[ -n "$SERVITOR_PLAYWRIGHT_CLI_VERSION" ]]; then
  PW_STAGING="$WORK/pw-prefix"
  mkdir -p "$PW_STAGING"
  PW_PKG="$PW_STAGING/node_modules/@playwright/cli"
  if [[ ! -f "$PW_PKG/package.json" ]]; then
    npm install --ignore-scripts --no-audit --no-fund \
      "--prefix=$PW_STAGING" "@playwright/cli@$SERVITOR_PLAYWRIGHT_CLI_VERSION" >/dev/null \
      || { echo "browser CLI stage failed (@playwright/cli@$SERVITOR_PLAYWRIGHT_CLI_VERSION)" >&2; exit 1; }
  fi
  # self-contain it (npm hoists deps to siblings; only @playwright/ ships)
  PNM="$PW_STAGING/node_modules"
  mkdir -p "$PNM/@playwright/cli/node_modules"
  shopt -s dotglob nullglob
  for entry in "$PNM"/*; do
    [ "$(basename "$entry")" = "@playwright" ] && continue
    mv "$entry" "$PNM/@playwright/cli/node_modules/"
  done
  shopt -u dotglob nullglob
  [[ -x "$PW_PKG/playwright-cli.js" ]] \
    || { echo "browser CLI stage has no executable playwright-cli.js — the package layout changed under us" >&2; exit 1; }
  PW_CLI_VERSION="$(node -e "console.log(require('$PW_PKG/package.json').version)")"
fi

# ---- shape change? --------------------------------------------------------
CHANGED=()
[[ "$CONFIG_VERSION" != "$(basename "${GUEST_ACTIVE:-}")" ]] && CHANGED+=("config")
[[ "$EXT_VERSION" != "${GUEST_EXT_INSTALLED:-}" ]] && CHANGED+=("extension")
[[ "$WP_VERSION" != "${GUEST_WP_INSTALLED:-}" ]] && CHANGED+=("write-prose")
[[ "$PW_CLI_VERSION" != "${GUEST_PW_CLI:-}" ]] && CHANGED+=("browser-cli")
[[ "$APP_SHA" != "$GUEST_APP_SHA" ]] && CHANGED+=("app")
[[ "$UI_DIST_SHA" != "$GUEST_UI_SHA" ]] && CHANGED+=("ui")
[[ "$KEYS_SHA" != "$GUEST_ENV_SHA" ]] && CHANGED+=("env")
# no lib/ in the repo: nothing to push, the guest keeps its library — the
# comparison is skipped, not "empty != stamp" (which would re-push forever)
[[ -n "$LIB_SHA" && "$LIB_SHA" != "$GUEST_LIB_SHA" ]] && CHANGED+=("lib")

if [[ ${#CHANGED[@]} -eq 0 ]]; then
  # crash debris: a sync that died after its pointer flip but before its
  # own `rm -f .swapping-*` leaves the marker behind, and a same-content
  # re-sync is exactly the NO-OP that never re-runs the config block —
  # remove it once it is past the app's TTL (a FRESH one may belong to a
  # concurrent live run; no swap takes an hour, so -mmin +60 — strictly
  # older than the TTL — never removes what the app still fences on). The
  # app ignores stale markers itself; this keeps config/ clean.
  run_guest "find /var/lib/servitor/config -maxdepth 1 -name '.swapping-*' -mmin +60 -delete 2>/dev/null || true"
  echo "sync: NO-OP (config=$CONFIG_VERSION ext=${EXT_VERSION:-none} wp=${WP_VERSION:-none} app+env unchanged) — nothing deployed, no restart"
  exit 0
fi
echo "sync: shape changed: ${CHANGED[*]}"

# ---- push artifacts --------------------------------------------------------
echo "sync: pushing artifacts to $SSH_TARGET"
SCp() { scp -i "$DEPLOY_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -q "$@"; }

# app first (previous tree retained for rollback). Refresh it BEFORE every
# push, flat: rm-then-copy, because `cp -a` into an EXISTING dir nests the
# package one level too deep (a rolled-back tree then lands at
# /opt/servitor/app/app/app — the rollback's doctor would run stale code).
# The image may ship stale app.previous* from its own build-time sync.
run_guest '
  rm -rf /opt/servitor/app.previous.app /opt/servitor/app.previous.pyproject /opt/servitor/app.previous
  cp -a /opt/servitor/app/app /opt/servitor/app.previous.app
  cp /opt/servitor/app/pyproject.toml /opt/servitor/app.previous.pyproject 2>/dev/null || true
  touch /opt/servitor/app.previous
' || true
# replace the package: rm first, then extract — a bare tar -x over an
# existing tree keeps stale files and GUEST_APP_SHA (which hashes the whole
# tree) would never match the repo, forcing an app re-push on every sync
run_guest "rm -rf /opt/servitor/app/app"
tar -C "$REPO" --exclude='app/__pycache__' --exclude='app/*/__pycache__' -cf "$WORK/app.tar" app pyproject.toml
SCp "$WORK/app.tar" "$SSH_TARGET:/tmp/servitor-app.tar"
run_guest "tar -xf /tmp/servitor-app.tar -C /opt/servitor/app && rm -f /tmp/servitor-app.tar"

# import gate: the pushed tree must import under the guest's venv BEFORE
# the restart is staged — on EVERY non-NO-OP sync, not only when the app
# content moved: the tree is re-pushed (rm + extract) on every push and a
# restart is staged for it. A raised python floor (new syntax the guest's
# interpreter cannot compile), a module-level import the venv lacks, or a
# broken venv/.pth fails this — the previous tree is restored, no flag is
# staged, and the running service never notices. The smoke mirrors the
# unit's environment: cwd / (the unit has NO WorkingDirectory) and the
# absolute venv path — from the app root the package would resolve via cwd
# (sys.path[0]) and a broken .pth would pass the gate yet crash-loop the
# unit, which imports through the .pth only. (The build bakes the same
# check — an image whose app cannot import never gets a name; this is the
# gate for the in-place half.) It does NOT catch a venv missing a dep the
# app imports only deferred — the app defers every third-party import
# (function-level), so `import app.main` passes even on a venv with no
# fastapi/uvicorn, and that breakage dies at the restart instead (a dep
# ADDED to pyproject over a stale image is the common case: update.sh's
# venv-contract preflight refuses that skew pre-swap; a standalone sync of
# it deploys a tree whose new dep is first exercised at runtime). The
# smoke sources the guest env file like the doctor does, and -B keeps the
# pushed tree pristine (no pycache, the content hash is the identity).
# restore_previous_tree — the previous tree back over the pushed one (the
# retain above the push is its source). Best-effort by contract: a second
# ssh failure leaves the pushed tree on disk, and the message says so.
restore_previous_tree() {
  run_guest '
    set -e
    if test -d /opt/servitor/app.previous.app; then
      rm -rf /opt/servitor/app/app
      mv /opt/servitor/app.previous.app /opt/servitor/app/app
      if test -f /opt/servitor/app.previous.pyproject; then
        mv /opt/servitor/app.previous.pyproject /opt/servitor/app/pyproject.toml
      fi
      rm -f /opt/servitor/app.previous
      echo "    previous tree restored"
    else
      echo "    WARNING: no previous tree retained — the pushed tree stays on disk (no flag staged: the running service never sees it)"
    fi
  ' || echo "    WARNING: could not restore the previous tree (manual: see /opt/servitor/app.previous*)" >&2
}
SMOKE_RC=0
run_guest 'set -a; . /etc/servitor/servitor.env; set +a; cd / && exec /opt/servitor/app/.venv/bin/python -B -c "import app.main"' || SMOKE_RC=$?
if [[ "$SMOKE_RC" -ne 0 ]]; then
  restore_previous_tree
  if [[ "$SMOKE_RC" -eq 255 ]]; then
    # ssh's own failure, not the remote command's verdict (the 255 rule
    # from state_read): the guest is UNREADABLE here — nothing is
    # certified, so the tree is not called bad.
    echo "sync: FAIL — the guest was unreachable for the import check (ssh rc 255 — the guest is unreadable; the tree is not certified either way) — previous tree restored best-effort, no flag staged, the service was never touched. Re-run once ssh to $SSH_TARGET works" >&2
  else
    echo "sync: FAIL — the pushed app does not import under the guest venv (rc=$SMOKE_RC — a raised python floor, a module-level import the venv lacks, or a broken venv/.pth; a dep merely added to pyproject only fails this gate if imported at module level — the app defers every third-party import) — previous tree restored, no flag staged, the service was never touched. If the repo's pyproject moved since the image was built, rebuild it to carry the contract: FORCE_IMAGE_REBUILD=1 make update (an age floor cannot force it — a same-day image has age 0, within every floor; on a same-day running image that rebuild shuts the VM down first — its file is replaced in place, downtime); otherwise the tree names a module no venv provides (an undeclared import) — fix the tree" >&2
  fi
  exit 1
fi

# ui (the static dist; the app serves it on the same port — rm+extract
# like the app: a tar -x over the old tree keeps deleted asset files).
# The app resolves <app root>/ui/dist (app/api/app.py) — the tar holds the
# dist's CONTENTS, so the target is the dist dir itself, one level below ui/.
tar -C "$REPO/ui/dist" -cf "$WORK/ui.tar" .
SCp "$WORK/ui.tar" "$SSH_TARGET:/tmp/servitor-ui.tar"
run_guest "
  set -e
  rm -rf /opt/servitor/app/ui
  mkdir -p /opt/servitor/app/ui/dist
  tar -xf /tmp/servitor-ui.tar -C /opt/servitor/app/ui/dist
  rm -f /tmp/servitor-ui.tar
"

# config: versioned stage + atomic active-pointer swap. The version dir is
# the CONTENT-ADDRESSed name (== CONFIG_VERSION): the directory IS the
# identity, which is what makes the NO-OP check above stable. (The app's
# boot-time _stage_config uses its own vN naming only when NO version
# exists yet: first boot stages v1; the first sync replaces it.) The
# previous active version is recorded in .previous-active; the update's
# automatic rollback flips back to it — and the app's version prune keeps
# exactly that (plus active, plus every version a live session's mount or
# registry row pins): the unreferenced rest is reclaimed, so old versions
# do not accumulate. This script's flip is another process's, so it fences
# the prune with a .swapping-<version> marker around the rename-then-flip
# (the app skips a prune pass while a fresh marker exists; a crash-stale
# one stops blocking after the app's one-hour TTL — a re-sync that pushes
# anything re-runs this block and removes it, the rm -rf below replacing
# the half-swapped version, and the NO-OP cleanup removes it once it is
# stale when nothing pushes).
PREV_ACTIVE="$(run_guest "readlink /var/lib/servitor/config/active 2>/dev/null" || true)"
tar -C "$WORK/config" -cf "$WORK/config.tar" .
SCp "$WORK/config.tar" "$SSH_TARGET:/tmp/servitor-config.tar"
run_guest "
  set -e
  ROOT=/var/lib/servitor/config
  if [[ -n '$PREV_ACTIVE' ]]; then echo '$PREV_ACTIVE' > \$ROOT/.previous-active; fi
  rm -rf \$ROOT/.incoming && mkdir -p \$ROOT/.incoming
  tar -xf /tmp/servitor-config.tar -C \$ROOT/.incoming
  rm -f /tmp/servitor-config.tar
  rm -rf \$ROOT/$CONFIG_VERSION   # idempotent: replace any same-named version
  touch \$ROOT/.swapping-$CONFIG_VERSION   # fence: the app's config prune skips its pass while this is fresh
  mv \$ROOT/.incoming \$ROOT/$CONFIG_VERSION   # atomic: same filesystem
  ln -s $CONFIG_VERSION \$ROOT/.active-tmp-\$\$ && mv -T \$ROOT/.active-tmp-\$\$ \$ROOT/active
  rm -f \$ROOT/.swapping-$CONFIG_VERSION
"
NEW_VERSION="$CONFIG_VERSION"
echo "    config active -> $NEW_VERSION"

# lib/ (durable, human-curated; pushed ADDITIVELY over the guest's tree,
# and only when the repo's content moved since the last push — see LIB_SHA)
# The rm-then-extract of the old shape made the guest's lib an exact copy of
# the repo — anything the repo did not hold died on the next sync. The UI's
# save-to-lib needs the opposite (a save must SURVIVE the next sync), so the
# push is additive: the repo's files always land, a file never pushed
# from the repo survives, and a repo deletion propagates through the
# PREVIOUS push's manifest. A deletion never touches a LINK at the freed
# path (a tar file is nlink 1; a save is the store's inode, nlink >= 2 —
# a save that re-occupied the freed path survives), and a re-land moves a
# save out of the way to a free suffixed name instead of clobbering it
# (the repo keeps its path). The manifest lives OUTSIDE the lib dir: the agent's ./lib view
# is exactly the library, and the state root is app territory, not session
# territory. First run after the shape change has no manifest: a plain
# additive extract (the old rm-then-extract guarantees guest == repo).
# The stamp (.lib-manifest.sha, beside the manifest) records the repo's
# CONTENT for the next NO-OP comparison: a UI save moves no stamp, a repo
# edit does.
if [[ -d "$REPO/lib" && "$LIB_SHA" != "$GUEST_LIB_SHA" ]]; then
  tar -C "$REPO" -cf "$WORK/lib.tar" lib
  SCp "$WORK/lib.tar" "$SSH_TARGET:/tmp/servitor-lib.tar"
  run_guest "
    set -e
    ROOT=/var/lib/servitor/lib
    MAN=/var/lib/servitor/.lib-manifest
    mkdir -p \$ROOT
    # verify the archive is READABLE before anything is deleted: a corrupt
    # scp must abort here, not after the deletion pass ran on an empty list
    tar -tf /tmp/servitor-lib.tar > /dev/null
    NEW=\$(mktemp)
    # || true: an empty lib (no file entries) makes the last grep exit 1 —
    # legitimate, and not a failure to die on
    tar -tf /tmp/servitor-lib.tar | sed -n 's|^lib/||p' | grep -v '/\$' | grep -v '^\$' > \$NEW || true
    if [[ -f \$MAN ]]; then
      # a path the repo freed dies only if it still holds the PLAIN tar
      # file (nlink 1) this mechanism writes. A link there is a human
      # save (the store's inode, nlink >= 2) that took the freed path —
      # the save survives, as the additive push promises
      comm -23 <(LC_ALL=C sort \$MAN) <(LC_ALL=C sort \$NEW) | while IFS= read -r p; do
        [[ -n \$p ]] || continue
        if [[ ! -e \"\$ROOT/\$p\" ]]; then
          continue  # already gone: nothing to do
        fi
        if [[ \$(stat -c %h \"\$ROOT/\$p\") -eq 1 ]]; then
          rm -f \"\$ROOT/\$p\"
        else
          echo \"    lib: kept \$p (a human save holds the path the repo freed)\"
        fi
      done
    fi
    # a repo file landing on a path a HUMAN SAVE re-occupied (the repo freed
    # it, the save took it, the repo puts a file back) would be clobbered by
    # the extract, which overwrites whatever is there. Move the save to a
    # free suffixed name (the app's x.1.ext scheme) so the repo file lands
    # and the save survives. Fails closed: no free name aborts BEFORE the
    # extract, never a silent clobber
    /opt/servitor/app/.venv/bin/python - \$ROOT \$NEW <<'PYEOF'
import os, stat, sys

root, new_path = sys.argv[1], sys.argv[2]
for line in open(new_path):
    p = line.strip()
    if not p:
        continue
    t = os.path.join(root, p)
    try:
        st = os.lstat(t)
    except OSError:
        continue
    if not stat.S_ISREG(st.st_mode) or st.st_nlink <= 1:
        continue  # nothing, or the plain tar file the extract replaces
    d, base = os.path.split(p)
    stem, dot, ext = base.partition('.')
    for i in range(1, 100_000):
        cand = os.path.join(d, f'{stem}.{i}{dot}{ext}')
        if not os.path.lexists(os.path.join(root, cand)):
            os.rename(t, os.path.join(root, cand))
            print(f'    lib: save at {p} moved to {cand} so the repo file can land')
            break
    else:
        raise SystemExit(f'lib: no free name for the save at {p} — aborting before the clobber')
PYEOF
    tar -xf /tmp/servitor-lib.tar -C /var/lib/servitor
    # AFTER the extract: the tar records the checkout's empty dirs (an
    # uncommitted file deletion leaves the dir on the host), so a pre-extract
    # prune would be undone by it. Only empties go — a dir a save still fills
    # is never touched, and -mindepth 1 keeps the lib root itself
    find \$ROOT -mindepth 1 -depth -type d -empty -delete 2>/dev/null || true
    mv \$NEW \$MAN && chmod 600 \$MAN
    printf '%s' $LIB_SHA > \$MAN.sha && chmod 600 \$MAN.sha
    rm -f /tmp/servitor-lib.tar
  "
fi

# key slice + version selections: merge into the 0600 env file (atomic).
# The selections ride here too (not just the keys): the guest-side doctor
# compares the installed extension against the .env selection, and the
# guest env is the deployment's source of truth — so an extension bump
# must land there or the post-deploy doctor goes red. So does the
# write-prose DIR line: an image built before it was baked lacks the line,
# and without it the app and doctor would never see the installed
# extension (a permanent red that rolls back every update).
# Write the key slice to a real temp file first: modern OpenSSH scp (SFTP)
# rejects a process substitution ("/dev/fd/N is not a regular"). The file
# lives in $WORK (0700 mktemp dir, removed by the trap).
KEYS_TMP="$WORK/servitor-keys.$$"
{ printf 'OMNISSIAH_API_KEY=%s\nEXA_API_KEY=%s\nSERVITOR_EDGE_KEY=%s\nSERVITOR_PI_VERSION=%s\nSERVITOR_PI_WEB_ACCESS_VERSION=%s\nSERVITOR_PI_WRITE_PROSE_VERSION=%s\nSERVITOR_PI_WRITE_PROSE_DIR=/opt/pi-ext/pi-write-prose\nSERVITOR_PLAYWRIGHT_CLI_VERSION=%s\nSERVITOR_BROWSER_CDP_PORT_BASE=%s\nSERVITOR_BROWSER_VNC_PORT_BASE=%s\nSERVITOR_GEN_BASE_URL=%s\n' "$OMNISSIAH_API_KEY" "${EXA_API_KEY:-}" "$SERVITOR_EDGE_KEY" "${SERVITOR_PI_VERSION:-}" "${SERVITOR_PI_WEB_ACCESS_VERSION:-}" "${SERVITOR_PI_WRITE_PROSE_VERSION:-}" "${SERVITOR_PLAYWRIGHT_CLI_VERSION:-}" "${SERVITOR_BROWSER_CDP_PORT_BASE:-}" "${SERVITOR_BROWSER_VNC_PORT_BASE:-}" "${SERVITOR_GEN_BASE_URL:-}"; } > "$KEYS_TMP"
chmod 600 "$KEYS_TMP"
SCp "$KEYS_TMP" "$SSH_TARGET:/tmp/servitor-keys"
run_guest "
  cd /opt/servitor/app && .venv/bin/python - <<'PYEOF'
import os, tempfile
lines = open('/tmp/servitor-keys').read().splitlines()
new = {l.split('=', 1)[0]: l for l in lines if '=' in l}
path = '/etc/servitor/servitor.env'
out = []
seen = set()
for raw in open(path):
    line = raw.rstrip('\n')  # normalize: the write adds exactly one '\n' per line
    if not line or line.lstrip().startswith('#'):
        continue  # drop blank/comment lines (systemd ignores them; keeping
                  # them lets the file grow past execve's env limit over
                  # repeated syncs)
    k = line.split('=', 1)[0]
    if k in new:
        out.append(new[k]); seen.add(k)
    else:
        out.append(line)
for k, l in new.items():
    if k not in seen:
        out.append(l)
fd, tmp = tempfile.mkstemp(dir='/etc/servitor')
open(tmp, 'w').write(''.join(l + '\n' for l in out))
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PYEOF
  rm -f /tmp/servitor-keys"

# host name pinning (hairpin NAT): the model router's hostname is pinned to
# a LAN IP in the host's /etc/hosts (panel-hosts block). The guest has no
# such entry, so its DNS returns a public IP and traffic from the guest —
# which exits through the host's NAT — hairpins and dies; the real-router
# prompt then comes back with empty assistant turns. Mirror the host's
# pinned lines into the guest's /etc/hosts (managed between markers,
# re-synced idempotently; public-only setup writes nothing).
HOSTS_LINES="$(awk '/# BEGIN panel-hosts/,/# END panel-hosts/' /etc/hosts | grep -E '^[0-9]+(\.[0-9]+)+[[:space:]]')"
if [[ -n "$HOSTS_LINES" ]]; then
  printf '%s\n' "$HOSTS_LINES" > "$WORK/servitor-hosts"
  SCp "$WORK/servitor-hosts" "$SSH_TARGET:/tmp/servitor-hosts"
  run_guest "
    awk '/# BEGIN servitor-hosts/,/# END servitor-hosts/{next} {print}' /etc/hosts > /tmp/hosts.clean
    {
      cat /tmp/hosts.clean
      echo '# BEGIN servitor-hosts (mirrored from the host /etc/hosts)'
      cat /tmp/servitor-hosts
      echo '# END servitor-hosts'
    } > /tmp/hosts.new
    mv /tmp/hosts.new /etc/hosts && rm -f /tmp/hosts.clean /tmp/servitor-hosts
  "
fi

# self-heal the edge gateway on images built before the build.sh fix:
# they bake in a 5-octet invalid gateway (the subnet's zero-base + ".1")
# which systemd-networkd silently drops — the guest boots with no default
# route. Rewrite + restart networkd only when the line is wrong (a networkd
# restart briefly flaps the ssh link; the `|| true` swallows that).
if [[ -n "${SERVITOR_EDGE_SUBNET:-}" ]]; then
  GOOD_GW="$(cut -d. -f1-3 <<<"${SERVITOR_EDGE_SUBNET%%/*}").1"
  run_guest "grep -qx 'Gateway=${GOOD_GW}' /etc/systemd/network/10-servitor.network || { sed -i 's/^Gateway=.*/Gateway=${GOOD_GW}/' /etc/systemd/network/10-servitor.network; systemctl restart systemd-networkd; sleep 1; }" || true
fi

# self-heal the guest wall clock on images built before the build.sh fix:
# they bake the Arch default (UTC), but the resume/letter builders date from
# the system clock — a letter drafted before Pacific midnight in a UTC guest
# would carry the previous day. The kernel clock is UTC either way; only the
# userspace localtime moves. Idempotent; the staged restart re-reads the link.
run_guest "ln -sfn /usr/share/zoneinfo/America/Los_Angeles /etc/localtime && printf 'America/Los_Angeles\n' > /etc/timezone" || true

# extension: stage + rename (the previous install retained at .previous)
if [[ -n "$EXT_VERSION" ]]; then
  tar -C "$EXT_STAGING/node_modules" -cf "$WORK/ext.tar" pi-web-access
  SCp "$WORK/ext.tar" "$SSH_TARGET:/tmp/servitor-ext.tar"
  run_guest "
    set -e
    cd /opt/pi-ext
    if test -d pi-web-access; then rm -rf .previous; mv pi-web-access .previous; fi
    rm -rf .staging && mkdir .staging
    tar -xf /tmp/servitor-ext.tar -C .staging
    mv .staging/pi-web-access pi-web-access && rmdir .staging
    rm -f /tmp/servitor-ext.tar
    cd /opt/servitor/app && .venv/bin/python -c \"
from app.registry import Registry
r = Registry('/var/lib/servitor/registry.db')
r.set_version('pi_web_access', '$EXT_VERSION')
r.close()
print('stamp: pi-web-access $EXT_VERSION')
\""
fi

# write-prose: same stage/rename shape (the previous install retained at
# .previous-wp)
if [[ -n "$WP_VERSION" ]]; then
  tar -C "$WP_STAGING/node_modules" -cf "$WORK/wp.tar" @cpzombie
  SCp "$WORK/wp.tar" "$SSH_TARGET:/tmp/servitor-wp.tar"
  run_guest "
    set -e
    cd /opt/pi-ext
    if test -d pi-write-prose; then rm -rf .previous-wp; mv pi-write-prose .previous-wp; fi
    rm -rf .staging-wp && mkdir .staging-wp
    tar -xf /tmp/servitor-wp.tar -C .staging-wp
    mv .staging-wp/@cpzombie/pi-write-prose pi-write-prose && rm -rf .staging-wp
    rm -f /tmp/servitor-wp.tar
    cd /opt/servitor/app && .venv/bin/python -c \"
from app.registry import Registry
r = Registry('/var/lib/servitor/registry.db')
r.set_version('pi_write_prose', '$WP_VERSION')
r.close()
print('stamp: pi-write-prose $WP_VERSION')
\""
fi

# browser CLI: same stage/rename shape, plus the link that puts it on PATH
if [[ -n "$PW_CLI_VERSION" ]]; then
  tar -C "$PW_STAGING/node_modules" -cf "$WORK/pw.tar" @playwright
  SCp "$WORK/pw.tar" "$SSH_TARGET:/tmp/servitor-pw.tar"
  run_guest "
    set -e
    mkdir -p /opt/playwright-cli/node_modules
    cd /opt/playwright-cli/node_modules
    if test -d @playwright; then rm -rf .previous; mv @playwright .previous; fi
    rm -rf .staging && mkdir .staging
    tar -xf /tmp/servitor-pw.tar -C .staging
    mv .staging/@playwright @playwright && rmdir .staging
    rm -f /tmp/servitor-pw.tar
    chmod +x @playwright/cli/playwright-cli.js
    ln -sfn /opt/playwright-cli/node_modules/@playwright/cli/playwright-cli.js /usr/local/bin/playwright-cli
    cd /opt/servitor/app && .venv/bin/python -c \"
from app.registry import Registry
r = Registry('/var/lib/servitor/registry.db')
r.set_version('playwright_cli', '$PW_CLI_VERSION')
r.close()
print('stamp: @playwright/cli $PW_CLI_VERSION')
\""
fi

# ---- the restart (flag, never a block) ------------------------------------
run_guest "cd /opt/servitor/app && .venv/bin/python -c \"
from app.update_pending import UpdatePending, save
save('/var/lib/servitor/update-pending.json', UpdatePending(
    reason='sync $(date -u +%Y-%m-%dT%H:%M:%SZ) config=$NEW_VERSION ext=$EXT_VERSION wp=$WP_VERSION',
    restart=True, doctor=True))
print('update-pending flag written')
\""

# If a run is ACTIVE right now, exit 0 IMMEDIATELY (never block on a
# run). The flag survives; the app's tick applies restart+doctor at the
# first idle moment. Query the app over the edge (the port is open from
# the edge subnet by design). The edge gate 403s a keyless request (the
# app enforces the credential on EVERY request while it is set —
# production is always keyed), so the probe carries the credential on a
# quoted curl-config line via stdin (curl -K -), never argv — the same
# contract as the healthz probe below: an unkeyed probe would silently
# read "no session" and defeat this branch.
# Busy is read FROM THE LISTING (per row, from the in-memory live state —
# the probe endpoint computes the identical value) — never a per-session
# probe: a probe of a parked session (transcript, no live driver) would
# spawn a short-lived pi RPC as the slot uid just to answer what the
# listing already answers, and a curl that gives up (-m 5) would leave
# that spawn running on the guest.
RUN_ACTIVE=0
SESS_JSON="$(printf '%s\n' "header = \"X-Servitor-Edge-Key: ${SERVITOR_EDGE_KEY}\"" \
    | curl -sf -m 5 -K - "http://${SERVITOR_VM_IP}:${SERVITOR_PORT}/api/v1/sessions" 2>/dev/null || true)"
if [[ -n "$SESS_JSON" ]]; then
  # malformed/empty JSON -> empty output -> no run detected (the tick's
  # own active check is authoritative at apply time; a miss here only
  # delays the WAITING verdict, never interrupts a run)
  RUN_ACTIVE="$(printf '%s' "$SESS_JSON" \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print(1 if any(s.get("busy") for s in d.get("sessions",[])) else 0)' 2>/dev/null || true)"
fi
if [[ "$RUN_ACTIVE" == "1" ]]; then
  echo "sync: OK — update-WAITING (a run is active; the flag survives and the tick applies restart+doctor at the first idle moment). Nothing was interrupted."
  exit 0
fi

echo "sync: flag written; waiting up to ${STAGING_WAIT_SECS}s for the app's tick to apply it (never blocks a run)…"
APPLIED=0
for ((i = 0; i < STAGING_WAIT_SECS; i += 5)); do
  rc=0
  run_guest "test -f /var/lib/servitor/update-pending.json" 2>/dev/null || rc=$?
  # rc is the REMOTE test's exit status only when the ssh itself succeeded:
  # 0 = the flag is still staged, 1 = it has been cleared. Any other rc
  # (255 = an ssh hiccup) is NOT "applied" — a transient ssh failure read as
  # "applied" would race the healthy restart into a false exit 3.
  if [[ $rc -eq 1 ]]; then
    APPLIED=1; break
  fi
  sleep 5
done

if [[ "$APPLIED" == "1" ]]; then
  echo "sync: flag cleared by the new instance; confirming the edge port before the doctor…"
  # APPLIED means the flag FILE is gone — and the file outlives the restart:
  # the tick's consume_restart() only drops the restart bit (crash-safe,
  # pre-restart) and the NEW instance's tick unlinks it only AFTER its
  # post-restart doctor runs. So the service has already been up long
  # enough to survive a full in-guest doctor: the drain (≤ 90 s grace) +
  # boot happen while the file still EXISTS (the update-WAITING path,
  # where the tick certifies in-guest). The one way the port can be down
  # here is a post-doctor crash that systemd is cycling — the probe budget
  # is therefore a BOOT budget (≤ TimeoutStartSec + imports), not
  # drain+boot. Probe the real bind address over the edge (the app binds
  # SERVITOR_BIND — a localhost probe can never see it), and never run the
  # doctor against a dead port: a refused-port doctor yields a mixed
  # report that misreads "still starting" as a broken deploy.
  READY=0
  for ((i = 0; i < 90; i += 2)); do
    if printf '%s\n' "header = \"X-Servitor-Edge-Key: ${SERVITOR_EDGE_KEY}\"" \
        | curl -sf -m 3 -K - "http://${SERVITOR_VM_IP}:${SERVITOR_PORT}/healthz" >/dev/null 2>&1; then
      READY=1
      break
    fi
    sleep 2
  done
  if [[ "$READY" != "1" ]]; then
    echo "sync: FAIL — service not answering on ${SERVITOR_VM_IP}:${SERVITOR_PORT} after the edge-probe window (~90 s when refused fast; ≤ ~225 s when each probe holds for its 3 s timeout) — exit 3: deploy landed; the update path must roll back" >&2
    exit 3
  fi
  if bash "$(dirname "${BASH_SOURCE[0]}")/doctor.sh" --env "$ENV_FILE" --ssh "$SSH_TARGET" --deploy-key "$DEPLOY_KEY"; then
    echo "sync: OK — shape deployed, doctor GREEN"
    exit 0
  else
    # exit 3 = deploy LANDED but the doctor is red: deploy/update.sh owns
    # the automatic rollback for this outcome. exit 1 is reserved for
    # pre-deploy failures (nothing to roll back).
    echo "sync: FAIL — doctor RED after deploy (exit 3: deploy landed; the update path must roll back)" >&2
    exit 3
  fi
else
  # Not applied within the wait. Two very different worlds look the same
  # to the file test above:
  #   (a) the tick is MID-APPLY: pre-restart doctor + restart + post-restart
  #       doctor, each doctor capped at 600 s — a full apply routinely runs
  #       past the 150 s staging wait (worst case ~24 min: two doctor caps
  #       plus the ≤90 s drain and the ≤60 s boot). The unit is active, or
  #       deactivating (drain) / activating (boot) around the restart —
  #       never failed.
  #   (b) NOTHING will apply it: the service was down when the flag was
  #       written, or the NEW tree dies at boot and systemd's restart loop
  #       has hit its start limit (unit failed). The doctor-only flag a
  #       failed boot leaves behind reads exactly like (a) to `test -f`.
  # A healthz probe cannot discriminate: the port is genuinely down
  # through (a)'s drain + boot, so one probe (or a short budget) would
  # roll back a healthy tree. The unit's STATE is the discriminator —
  # sample it a few times: the ~2 s RestartSec "failed" window of a
  # legitimate one-off crash of the old instance must not be read as (b).
  #   alive or transitioning -> (a): keep the OK-WAITING outcome; the flag
  #       survives, the tick finishes the job, the post-restart doctor
  #       certifies in-guest.
  #   persistently failed/inactive — or the unit unreadable across the
  #       whole window (the VM itself is gone) — or NO SUCH UNIT (rc 4,
  #       definitive on the first read: the unit is not installed) ->
  #       (b): nothing will ever clear the flag; exit 3, the update path
  #       rolls back.
  APPLIER_ALIVE=0
  UNIT_STATE=""
  for ((i = 0; i < 4; i++)); do
    if (( i > 0 )); then sleep 5; fi   # pace the samples; never after the last
    rc=0
    UNIT_STATE="$(run_guest "systemctl is-active servitor" 2>/dev/null)" || rc=$?
    # is-active: rc 0 = active, rc 3 = a valid NOT-active state (text in
    # UNIT_STATE), rc 4 = no such unit — a DEFINITIVE read, not an
    # unreadable sample: the unit is not installed, nothing will ever
    # apply the flag, so break without burning the window. Anything else
    # (255 = ssh hiccup) is an UNREADABLE sample — it must not count as
    # (b), or a transient ssh failure races a healthy apply into a false
    # exit 3 (the same contract as the flag-file loop above).
    if [[ $rc -eq 4 ]]; then
      # is-active prints "inactive" for a missing unit — relabel so the
      # verdict below says what it means
      UNIT_STATE="no such unit"
      break
    fi
    if [[ $rc -ne 0 && $rc -ne 3 ]]; then
      continue
    fi
    case "$UNIT_STATE" in
      active|activating|deactivating|reloading) APPLIER_ALIVE=1; break ;;
    esac
  done
  if [[ "$APPLIER_ALIVE" != "1" ]]; then
    echo "sync: FAIL — the update-pending flag is still staged and the service is not applying it (systemd unit: ${UNIT_STATE:-unreadable}) — exit 3: deploy landed; the update path must roll back" >&2
    exit 3
  fi
  echo "sync: OK — update-WAITING (no run active; the tick is still applying the staged restart + doctor — that can take well past the staging wait: two doctor runs, each capped at 600 s, plus the drain and boot). The post-restart doctor certifies in-guest; verify with deploy/doctor.sh once it settles."
  exit 0
fi
