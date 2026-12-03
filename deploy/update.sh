#!/usr/bin/env bash
# Servitor update — the single day-2 command (portcullis parity).
#
# One command takes the guest to "current within the operator's slots",
# verified. The update FLOATS:
#
#   1. RESOLVE    pi + the extensions: the .env lines are EXACT versions
#                 (X.Y.Z) and FLOORS (a range could never round-trip a
#                 deploy: installed == env is doctor-asserted); the target
#                 is the newest npm release in the same MAJOR (the 0.x
#                 extensions float across minors). A newer out-of-major
#                 release is REPORTED (MAJOR AVAILABLE), never applied.
#   2. PRECHECK   the kept image carries the repo's venv contract (static:
#                 its manifest record — python + pip freeze, baked at build
#                 from pyproject.toml — must satisfy the CURRENT
#                 pyproject; the sync overlays the app tree on the image's
#                 venv in place, so a drifted record would compose a world
#                 the doctor rejects only after the swap), and the deployed
#                 doctor must be green before anything moves (a
#                 pre-existing failure would auto-revert the whole update);
#                 the doctor half is skipped only on a world-current run.
#   3. SELECT     the .env lines are floated to the resolved targets —
#                 bump before apply, portcullis order (build.sh reads the
#                 .env; the sync's key slice carries the values into the
#                 guest's 0600 env file).
#   4. PROVISION  only what moved: pi or stale userland => image rebuild
#                 (the Arch packages re-resolve — kernel/node/python float
#                 with it) + image swap (clean ACPI shutdown, domain
#                 retarget, start: explicit downtime, loudly reported);
#                 retention keeps exactly the new image + the previous one
#                 (the rollback target). extension => the sync's host stage.
#   5. DEPLOY     the sync's swap-based path (never blocks a run — an
#                 active run gets the update-waiting flag and the tick
#                 applies at the first idle moment).
#   6. VERIFY     doctor. Doctor red => AUTOMATIC ROLLBACK (image, the
#                 manifest's active and the .env back to what is actually
#                 running; the shape back to the retained previous TOO, but
#                 only when THIS run's sync deployed it), re-doctor, report.
#
# Version correctness is certified by the VERIFY doctor, not by a
# pre-deploy host-side suite: a red doctor triggers the automatic rollback
# above. The conformance suite stays on-demand (`make test`) — run it
# before accepting an out-of-major bump if you want the pre-deploy proof.
#
# No failure path leaves the world ahead of what is running, and no failure
# path leaves the machine NOT running: a BUILD failure restores the .env to
# the pre-run selections (nothing moved); a SWAP failure additionally swaps
# the domain BACK to the image that was running and brings the service up
# before it reports, then restores the manifest's active and the .env (the
# same-day forced rebuild excepted: its swap-back re-boots the same
# in-place-replaced file — the pre-rebuild world is gone, and the failure
# path says so). Only a failed swap-back needs a human — and it prints the
# exact commands.
#
# Re-run make update either way: a built-but-not-swapped candidate is
# REUSED (the swap is retried) — only the forced same-day rebuild replaces
# its file in place, and then only after the pre-build shutdown. That retry
# is for a TRANSIENT swap failure; when the new image itself will not come
# up over ssh, quarantine it first or the retry re-swaps the same broken
# image in.
#
# A world-current run (no in-major release newer, the image within the
# freshness floor, the shape unchanged) touches nothing, restarts nothing,
# and reports NO-OP.
#
# Runs as root only (the image build, the swap). Knobs —
# precedence: a non-empty .env line > the caller's environment > the
# default below (an empty .env line is "unset"). FORCE_IMAGE_REBUILD is
# the exception: the caller's environment only, never a .env line — a
# settled line would re-force a rebuild (a same-day one in place, with
# its downtime) on every run.
#   UPDATE_DOCTOR=1         precheck + verify doctor (0 = skip both)
#   IMAGE_MAX_AGE_DAYS=7    rebuild the image when its manifest built_at is
#                           older than this — the guest userland (kernel
#                           included) is no older than the floor after an
#                           update. 0 = rebuild as soon as the image is
#                           older than TODAY.
#   FORCE_IMAGE_REBUILD=0   rebuild the image this run regardless of the pi
#                           move and the age floor — the remedy for the
#                           venv-contract refusal (the kept record no longer
#                           satisfies the pyproject): the age floor cannot
#                           force it, a same-day image has age 0, within
#                           every floor. On a same-day running image the
#                           build's name IS the running image's: the VM is
#                           shut down first (explicit downtime) and the file
#                           is replaced in place — the pre-rebuild world has
#                           no rollback target.
#   SHUTDOWN_TIMEOUT=240    ACPI shutdown budget for the image swap
#
# Usage: sudo deploy/update.sh [--env .env] [--ssh root@<vm-edge-ip>] [--deploy-key K]
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO/.env"
SSH_TARGET=""
DEPLOY_KEY="${SERVITOR_DEPLOY_KEY:-${HOME:-/root}/.srv/deploy_key}"
IMAGES_DIR="$REPO/deploy/guest/images"
MANIFEST="$IMAGES_DIR/manifest.json"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env) ENV_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --deploy-key) DEPLOY_KEY="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[[ "$(id -u)" == "0" ]] || { echo "update runs as root (sudo make update): the image build and the swap need it" >&2; exit 1; }
[[ -f "$ENV_FILE" ]] || { echo "env file not found: $ENV_FILE" >&2; exit 1; }
# update-run knobs: a non-empty .env line (a settled choice) > the caller's
# environment (the portcullis update tail passes UPDATE_DOCTOR via sudo) >
# the default. The caller's values are captured BEFORE the source: an empty
# .env line means "unset here", and the source's empty assignment must not
# erase an explicit caller value.
IN_UPDATE_DOCTOR="${UPDATE_DOCTOR:-}"
IN_IMAGE_MAX_AGE_DAYS="${IMAGE_MAX_AGE_DAYS:-}"
IN_SHUTDOWN_TIMEOUT="${SHUTDOWN_TIMEOUT:-}"
IN_FORCE_IMAGE_REBUILD="${FORCE_IMAGE_REBUILD:-}"
set -a; source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE"); set +a
# The defaults are re-asserted AFTER the source (${VAR:-d} catches a
# set-BUT-EMPTY line, not just an unset one — the caller's value sits
# behind the .env's) — without it the failures are SILENT, in the wrong
# directions: an empty UPDATE_DOCTOR skips the doctor, an empty
# IMAGE_MAX_AGE_DAYS rebuilds EVERY run, an empty SHUTDOWN_TIMEOUT is a 0 s
# ACPI budget (force-destroy on sight).
UPDATE_DOCTOR="${UPDATE_DOCTOR:-${IN_UPDATE_DOCTOR:-1}}"
IMAGE_MAX_AGE_DAYS="${IMAGE_MAX_AGE_DAYS:-${IN_IMAGE_MAX_AGE_DAYS:-7}}"
SHUTDOWN_TIMEOUT="${SHUTDOWN_TIMEOUT:-${IN_SHUTDOWN_TIMEOUT:-240}}"
# per-command only (see header): a .env line, if any, is IGNORED — the
# source above may have set it, and the caller's value (or the default)
# is re-asserted over it.
FORCE_IMAGE_REBUILD="${IN_FORCE_IMAGE_REBUILD:-0}"
: "${SERVITOR_PI_VERSION:?SERVITOR_PI_VERSION missing}"
: "${SERVITOR_PI_WEB_ACCESS_VERSION:=0.48.0}"
: "${SERVITOR_PI_WRITE_PROSE_VERSION:=0.1.1}"
: "${SERVITOR_PLAYWRIGHT_CLI_VERSION:=0.1.25}"
# the .env version lines are FLOORS: exact versions (X.Y.Z), never ranges
# — a range hits the float rule's unparseable fail-safe (NO MOVEMENT), but
# its literal string still differs from what is deployed, so the run would
# float the .env line to the range and fail red at the guest's
# installed==env assert. The preflight turns that into a one-line error
# before anything moves (the rule itself: test/unit/test_update_resolve.py).
if ! python3 "$REPO/deploy/resolve_target.py" --exact "$SERVITOR_PI_VERSION" \
   || ! python3 "$REPO/deploy/resolve_target.py" --exact "$SERVITOR_PI_WEB_ACCESS_VERSION" \
   || ! python3 "$REPO/deploy/resolve_target.py" --exact "$SERVITOR_PI_WRITE_PROSE_VERSION" \
   || ! python3 "$REPO/deploy/resolve_target.py" --exact "$SERVITOR_PLAYWRIGHT_CLI_VERSION"; then
  echo "SERVITOR_PI_VERSION / SERVITOR_PI_WEB_ACCESS_VERSION / SERVITOR_PI_WRITE_PROSE_VERSION / SERVITOR_PLAYWRIGHT_CLI_VERSION must each be an exact version (X.Y.Z) — the lines are FLOORS the update floats in-major; a range, tag or prerelease is not accepted (pin the exact release; accepting a new major = editing the line to that major's release)" >&2
  exit 1
fi
# the PRE-FLOAT lines, captured before anything mutates the .env: the
# automatic rollback restores the .env (and the guest env file) to exactly
# these.
PI_FLOOR_ORIG="$SERVITOR_PI_VERSION"
EXT_FLOOR_ORIG="$SERVITOR_PI_WEB_ACCESS_VERSION"
WP_FLOOR_ORIG="$SERVITOR_PI_WRITE_PROSE_VERSION"
PWCLI_FLOOR_ORIG="$SERVITOR_PLAYWRIGHT_CLI_VERSION"
: "${SERVITOR_VM_IP:?SERVITOR_VM_IP missing in $ENV_FILE (the guest edge address)}"
: "${SERVITOR_PORT:=8787}"
# the edge credential: the post-swap /healthz wait carries it
# (the app 403s keyless requests — an unkeyed wait would time out on a
# perfectly healthy VM). It rides a quoted curl-config line on stdin
# (curl -K -), not argv: /proc/<pid>/cmdline is world-readable (unlike
# environ), so a secret on argv would leak to every local uid for the life
# of the wait — the same contract as portcullis's panel-do probe. The
# contract value is hex (openssl rand -hex 32); a quote, backslash or
# newline is a mis-set secret the config line can't carry — fail fast.
: "${SERVITOR_EDGE_KEY:?SERVITOR_EDGE_KEY missing in $ENV_FILE (the edge credential)}"
case "$SERVITOR_EDGE_KEY" in
  *\"*|*\\*|*$'\n'*) echo "SERVITOR_EDGE_KEY is not a plain value (quote/backslash/newline) — the curl config line can't carry it" >&2; exit 1 ;;
esac
SSH_TARGET="${SSH_TARGET:-root@${SERVITOR_VM_IP}}"
[[ -f "$DEPLOY_KEY" ]] || { echo "deploy key not found: $DEPLOY_KEY" >&2; exit 1; }
[[ -f "$MANIFEST" ]] || { echo "no image manifest at $MANIFEST — the first deploy is INSTALL.md (image + domain + first sync), not this command (sudo make guest builds the image and writes the manifest)" >&2; exit 1; }

# one update at a time (a manual run and a future timer would race the swap)
exec 9>/var/lock/servitor-update.lock
flock -n 9 || { echo "another servitor update is already running (lock: /var/lock/servitor-update.lock)" >&2; exit 1; }

SSH=(ssh -i "$DEPLOY_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$SSH_TARGET")
run_guest() { "${SSH[@]}" "$@"; }

WORK="$(mktemp -d /tmp/servitor-update.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

jsonget() {
  python3 - "$MANIFEST" "$1" 2>/dev/null <<'EOF' || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    for k in sys.argv[2].split("."):
        d = d[k]
    print(d)
except Exception:
    pass
EOF
}

# per-image field: the image NAME contains dots (servitor-pi1.5.2-<date>.qcow2),
# so it must arrive as a SINGLE argument — a dotted path like
# "images.<name>.built_at" cannot encode it (the split would break the name
# apart and the lookup would silently return nothing => age 0 => the
# freshness floor would never fire).
image_field() { # $1 = image name  $2 = field (e.g. built_at)
  python3 - "$MANIFEST" "$1" "$2" 2>/dev/null <<'EOF' || true
import json, sys
try:
    print(json.load(open(sys.argv[1]))["images"][sys.argv[2]][sys.argv[3]])
except Exception:
    pass
EOF
}

# package lookup by name: EXACT name first, then the first <name>-* variant
# (the kernel is the package named exactly `linux`; a bare startswith would
# report `linux-api-headers` as the kernel).
manifest_pkg() {
  python3 - "$MANIFEST" "$1" "$2" 2>/dev/null <<'EOF' || true
import json, sys
try:
    pkgs = json.load(open(sys.argv[1])).get("images", {}).get(sys.argv[2], {}).get("packages", [])
    want = sys.argv[3]
    if want in pkgs:
        print(want)
    else:
        for p in pkgs:
            if p.startswith(want + "-"):
                print(p)
                break
except Exception:
    pass
EOF
}

# newest npm stable release in the declared version's MAJOR (the declaration
# is a floor, never a ceiling) — 1.5.2 -> 1.9.7 (2.0.0 out); 0.48.0 ->
# 0.49.0 in. prints "<target> <latest-overall>". The rule itself is the
# unit-tested pure function deploy/resolve_target.py, and the npm JSON
# arrives at it via ARGV, never stdin: `cmd | python3 - <<EOF` gives the
# heredoc the stdin fight (stdin is the program, the pipe is discarded) and
# the versions list would never arrive — a silent degrade to exact-pin.
resolve_target() { # $1=pkg  $2=declared
  local json
  json="$(npm view "$1" versions --json 2>/dev/null || true)"
  python3 "$REPO/deploy/resolve_target.py" "$2" "$json"
}

# rewrite one .env line in place (mode kept, ATOMIC: temp + rename in the
# same dir — a crash mid-write must not corrupt the .env, the version
# source of truth). The file is never sourced as shell by this script's
# callers, only re-read.
float_env_line() { # $1=key $2=value
  python3 - "$ENV_FILE" "$1" "$2" <<'EOF'
import os, sys, tempfile
path, key, val = sys.argv[1:4]
lines = open(path).read().splitlines()
out, done = [], False
for l in lines:
    if not done and l.startswith(key + "="):
        out.append(key + "=" + val)
        done = True
    else:
        out.append(l)
if not done:
    out.append(key + "=" + val)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
try:
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
EOF
}

# .env back to the PRE-RUN selections. Used by every failure path that
# exits AFTER the .env was floated: a floated .env over a guest still on
# the old versions is ahead of the world — the next servitor-sync would
# push the floated line into the guest's 0600 env file (installed != env
# -> the doctor's versions.* red). GUARDED: callers run in `||` contexts
# where set -e is suppressed.
restore_env_floors() {
  float_env_line SERVITOR_PI_VERSION "$PI_FLOOR_ORIG" \
    || { echo "    WARNING: could not restore SERVITOR_PI_VERSION in $ENV_FILE — re-set it to $PI_FLOOR_ORIG by hand (until then a servitor-sync pushes the floated line into the guest — installed != env, doctor red)" >&2; return 1; }
  float_env_line SERVITOR_PI_WEB_ACCESS_VERSION "$EXT_FLOOR_ORIG" \
    || { echo "    WARNING: could not restore SERVITOR_PI_WEB_ACCESS_VERSION in $ENV_FILE — re-set it to $EXT_FLOOR_ORIG by hand (until then a servitor-sync pushes the floated line into the guest — installed != env, doctor red)" >&2; return 1; }
  float_env_line SERVITOR_PI_WRITE_PROSE_VERSION "$WP_FLOOR_ORIG" \
    || { echo "    WARNING: could not restore SERVITOR_PI_WRITE_PROSE_VERSION in $ENV_FILE — re-set it to $WP_FLOOR_ORIG by hand (until then a servitor-sync pushes the floated line into the guest — installed != env, doctor red)" >&2; return 1; }
  float_env_line SERVITOR_PLAYWRIGHT_CLI_VERSION "$PWCLI_FLOOR_ORIG" \
    || { echo "    WARNING: could not restore SERVITOR_PLAYWRIGHT_CLI_VERSION in $ENV_FILE — re-set it to $PWCLI_FLOOR_ORIG by hand (until then a servitor-sync pushes the floated line into the guest — installed != env, doctor red)" >&2; return 1; }
  return 0
}

# the manifest's 'active' is the single source of "which image runs" —
# every path that changes the running image re-points it ATOMICALLY
# (temp + rename): $1 = the new active, $2 = its retained_previous (the
# pair that is actually on disk). Without this after a swap failure the
# next run would read the NOT-running image's built_at (the freshness
# floor would go blind) and retention would keep the wrong pair.
manifest_set_active() { # $1 = new active image name  $2 = its retained_previous
  python3 - "$MANIFEST" "$1" "$2" <<'EOF'
import json, os, sys, tempfile
path, active, prev = sys.argv[1:4]
m = json.load(open(path))
# equal args (the same-day forced rebuild lands on the running image's own
# name): retained_previous would be the entry itself — a self-referential
# dict the dump below cannot serialize.
if active != prev and active in m["images"] and prev in m["images"]:
    m["images"][active]["retained_previous"] = m["images"][prev]
m["active"] = active
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
try:
    with os.fdopen(fd, "w") as fh:
        json.dump(m, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
EOF
}

# Bring the domain to "shut off": ACPI first, force-destroy past the
# budget, a crashed domain destroyed outright (it holds its disk files
# open — overwriting them in place would race the live reader). $1 = the
# label for the downtime line. A missing or already-off domain succeeds
# (nothing to shut); any other failure returns 1 for the caller to treat
# as fatal. Callers run in conditional contexts where set -e is suppressed
# — every state change is guarded explicitly, as in swap_image.
shutdown_vm() { # $1 = label
  local label="$1" state0
  state0="$(virsh domstate servitor 2>/dev/null || echo none)"
  case "$state0" in
    "shut off"|none|"")
      return 0
      ;;
    crashed)
      echo "    WARNING: the VM is crashed — destroying before the $label" >&2
      virsh destroy servitor || { echo "$label: could not destroy the crashed VM — manual attention (virsh console servitor)" >&2; return 1; }
      ;;
    *)
      echo "    $label: shutting down the VM (downtime; the app's abort-then-drain is up to 120 s, budget ${SHUTDOWN_TIMEOUT} s)"
      if ! virsh shutdown servitor; then
        # the REQUEST was refused (set -e is suppressed for the callers).
        # Still wait: a refusal is not proof the guest will not finish
        # (a shutdown already in flight, a spurious libvirt error) — the
        # loop gives it the full ACPI budget, then the same force-destroy.
        echo "    WARNING: virsh shutdown was refused (its error is above) — waiting out the ACPI budget anyway, then forcing" >&2
      fi
      local t=0 state=""
      while (( t < SHUTDOWN_TIMEOUT )); do
        state="$(virsh domstate servitor 2>/dev/null || true)"
        if [[ "$state" == "shut off" ]]; then break; fi
        sleep 5; t=$((t + 5))
      done
      if [[ "$state" != "shut off" ]]; then
        echo "    WARNING: ACPI shutdown did not finish in ${SHUTDOWN_TIMEOUT} s — forcing (virsh destroy)" >&2
        virsh destroy servitor || { echo "$label: could not destroy the hung VM — manual attention (virsh console servitor)" >&2; return 1; }
      fi
      ;;
  esac
  return 0
}

# image swap: retarget the LIVE domain definition (the operator's sizing is
# preserved — the template is only the first-deploy input) to the named
# image, across a clean ACPI shutdown. The old image file is untouched on
# disk — it is the rollback target. The manifest name IS the file
# basename (including .qcow2 — build.sh writes the boot files alongside it).
swap_image() { # $1 = image name (manifest name, includes .qcow2)
  # This function is only called in conditional contexts (if ! swap_image …),
  # where set -e is suppressed for the WHOLE function body — every state
  # change below is guarded explicitly. Invariant: the domain is never
  # left UNDEFINED (the pre-undefine dump is the restore source).
  local name="$1" stem="${1%.qcow2}"
  local qcow2="$IMAGES_DIR/$name" kern="$IMAGES_DIR/${stem}.vmlinuz" initrd="$IMAGES_DIR/${stem}.initramfs.img"
  if [[ ! -f "$qcow2" || ! -f "$kern" || ! -f "$initrd" ]]; then
    echo "swap: image files missing for $name" >&2
    return 1
  fi
  # detect the autostart flag NOW: the virsh undefine below drops it, and
  # it is NOT re-applied — autostart is superseded (it fires before the
  # edge bridge exists and never boots the VM; the servitor-vm-boot host
  # unit owns boot-start). An old install may still carry it; the loss
  # must not be SILENT. `virsh dominfo`: `virsh autostart` has no
  # --query option.
  local autostart=0
  if virsh dominfo servitor 2>/dev/null | grep -q '^Autostart:.*enable'; then autostart=1; fi
  local state0
  state0="$(virsh domstate servitor 2>/dev/null || echo unknown)"
  if [[ -z "$state0" || "$state0" == "unknown" ]]; then
    echo "swap: no 'servitor' domain (virsh domstate: ${state0:-empty}) — nothing to swap (define it first)" >&2
    return 1
  fi
  # shut off / paused / crashed / running -> "shut off" (see shutdown_vm)
  shutdown_vm "image swap" || return 1
  # dump the XML only once the domain is "shut off" (a running-domain dump
  # carries runtime-only state); the dump doubles as the restore source.
  virsh dumpxml servitor > "$WORK/domain.xml" \
    || { echo "swap: virsh dumpxml failed — the domain is untouched" >&2; return 1; }
  python3 - "$WORK/domain.xml" "$WORK/domain.new.xml" "$qcow2" "$kern" "$initrd" <<'EOF' \
    || { echo "swap: the domain XML rewrite failed (unexpected layout — missing os/kernel/initrd, or not exactly one qcow2 disk) — the domain is untouched" >&2; return 1; }
import sys, xml.etree.ElementTree as ET
src, dst, qcow2, kern, initrd = sys.argv[1:6]
# Match by LOCAL name, not by path: the domain root may or may not carry
# a default xmlns (libvirt keeps what the define XML declared), and
# ElementTree's "./os/kernel" lookup is namespace-EXACT: with a default
# xmlns it returns None and the rewrite would fail on a perfectly good
# domain. (Serialization re-declares any namespaces it finds; virsh define
# accepts both.)
def local(tag):
    return tag.rsplit("}", 1)[-1]
t = ET.parse(src)
r = t.getroot()
os_el = next((c for c in r if local(c.tag) == "os"), None)
kern_el = next((c for c in os_el if local(c.tag) == "kernel"), None) if os_el is not None else None
initrd_el = next((c for c in os_el if local(c.tag) == "initrd"), None) if os_el is not None else None
devices = next((c for c in r if local(c.tag) == "devices"), None)
disks = [c for c in devices if local(c.tag) == "disk"] if devices is not None else []
if kern_el is None or initrd_el is None:
    sys.exit("missing os/kernel or os/initrd in the domain definition (this image boots via kernel/initrd, no bootloader)")
n = 0
for d in disks:
    if d.get("device") != "disk":
        continue
    s = next((c for c in d if local(c.tag) == "source"), None)
    if s is not None and (s.get("file") or "").endswith(".qcow2"):
        s.set("file", qcow2)
        n += 1
if n != 1:
    sys.exit(f"expected exactly one qcow2 root disk in the domain definition, found {n}")
kern_el.text = kern
initrd_el.text = initrd
t.write(dst, xml_declaration=True)
EOF
  # undefine only once the rewrite is verified: an undefined domain is
  # unbootable and invisible until re-defined.
  virsh undefine servitor \
    || { echo "swap: virsh undefine failed — the old definition is still in place" >&2; return 1; }
  virsh define "$WORK/domain.new.xml" > /dev/null \
    || { echo "swap: the re-definition failed — restoring the previous definition" >&2
        if virsh define "$WORK/domain.xml" > /dev/null 2>&1; then
          echo "    previous definition restored — the VM is shut off on the pre-swap image (re-run make update to retry, or virsh start servitor to run it as-is)" >&2
        else
          # the EXIT trap deletes $WORK — leave the dump at a stable path
          # (the latest failed swap's definition) for manual recovery.
          cp -f "$WORK/domain.xml" "$IMAGES_DIR/servitor-domain-restore.xml" 2>/dev/null || true
          echo "    RESTORE FAILED — the previous domain XML is at $IMAGES_DIR/servitor-domain-restore.xml (virsh define it)" >&2
        fi
        return 1; }
  if (( autostart )); then
    # the flag is dropped, not preserved: it never booted the VM on this
    # host anyway (it fires before the edge bridge exists) — boot-start is
    # owned by the servitor-vm-boot host unit. The swap is unaffected; the
    # note is the loud half of not losing the flag SILENTLY.
    echo "    NOTE: the domain had autostart set — the flag is DROPPED, not preserved:" >&2
    echo "          autostart fires before the edge bridge exists and never boots the VM." >&2
    echo "          Boot-start is owned by the servitor-vm-boot host unit (deploy/servitor-vm-boot.service, INSTALL.md §6)." >&2
    echo "          Install/enable it if not present — otherwise the VM will not start on the next host boot." >&2
  fi
  virsh start servitor \
    || { echo "swap: virsh start failed — the domain is defined on $name (check: virsh console servitor, journalctl -u libvirtd; re-run make update retries the swap)" >&2; return 1; }
  # every rebuilt image bakes FRESH ssh host keys (build.sh runs
  # ssh-keygen -A in the chroot), so the swap ROTATES the guest's host key
  # — and accept-new accepts only ABSENT entries, never CHANGED ones. Drop
  # the recorded key first, or every later ssh (sync, doctor, the next
  # run's probes) would fail host-key verification against a healthy guest.
  # Dropping it on every swap covers both directions: the swap forward AND
  # the rollback swap-back to the old image's keys.
  ssh-keygen -R "$SERVITOR_VM_IP" >/dev/null 2>&1 || true
  echo "    waiting for the VM (ssh, then /healthz — up to 300 s each)…"
  local ok=0 t2=0
  while (( t2 < 300 )); do
    if run_guest "true" 2>/dev/null; then ok=1; break; fi
    sleep 5; t2=$((t2 + 5))
  done
  if [[ "$ok" != "1" ]]; then
    echo "swap: the VM did not come back over ssh within 300 s (check: virsh console servitor)" >&2
    return 1
  fi
  ok=0; t2=0
  while (( t2 < 300 )); do
    if printf '%s\n' "header = \"X-Servitor-Edge-Key: ${SERVITOR_EDGE_KEY}\"" \
        | curl -sf -m 5 -K - "http://${SERVITOR_VM_IP}:${SERVITOR_PORT}/healthz" > /dev/null 2>&1; then ok=1; break; fi
    sleep 5; t2=$((t2 + 5))
  done
  if [[ "$ok" != "1" ]]; then
    echo "swap: /healthz did not answer within 300 s (check: virsh console servitor, journalctl -u servitor)" >&2
    return 1
  fi
  echo "    swapped to $name — the VM is up"
}

# --------------------------------------------------------------------------
echo "==> [1/8] state + resolve (.env floor -> newest in major)"
GUEST_PI="$(run_guest "node -e \"try{console.log(require('/usr/lib/node_modules/@earendil-works/pi-coding-agent/package.json').version)}catch(e){console.log('')}\"" || true)"
GUEST_EXT="$(run_guest "node -e \"try{console.log(require('/opt/pi-ext/pi-web-access/package.json').version)}catch(e){console.log('')}\"" || true)"
GUEST_WP="$(run_guest "node -e \"try{console.log(require('/opt/pi-ext/pi-write-prose/package.json').version)}catch(e){console.log('')}\"" || true)"
GUEST_PWCLI="$(run_guest "node -e \"try{console.log(require('/opt/playwright-cli/node_modules/@playwright/cli/package.json').version)}catch(e){console.log('')}\"" || true)"
OLD_IMAGE="$(jsonget active)"
[[ -n "$OLD_IMAGE" ]] || { echo "manifest has no active image — the first deploy is INSTALL.md, not this command" >&2; exit 1; }
OLD_KERNEL="$(manifest_pkg "$OLD_IMAGE" linux)"
IMAGE_AGE_DAYS="$(python3 - "$(image_field "$OLD_IMAGE" built_at)" <<'EOF'
import datetime, sys
try:
    t = datetime.datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    print(max(0, int((now - t).total_seconds() // 86400)))
except Exception:
    print(0)
EOF
)"

PI_LINE="$(resolve_target "@earendil-works/pi-coding-agent" "$SERVITOR_PI_VERSION")"
PI_TARGET="${PI_LINE%% *}"; PI_LATEST="${PI_LINE##* }"
if [[ -n "$SERVITOR_PI_WEB_ACCESS_VERSION" ]]; then
  EXT_LINE="$(resolve_target "pi-web-access" "$SERVITOR_PI_WEB_ACCESS_VERSION")"
  EXT_TARGET="${EXT_LINE%% *}"; EXT_LATEST="${EXT_LINE##* }"
else
  EXT_TARGET=""; EXT_LATEST=""
fi
if [[ -n "$SERVITOR_PI_WRITE_PROSE_VERSION" ]]; then
  WP_LINE="$(resolve_target "@cpzombie/pi-write-prose" "$SERVITOR_PI_WRITE_PROSE_VERSION")"
  WP_TARGET="${WP_LINE%% *}"; WP_LATEST="${WP_LINE##* }"
else
  WP_TARGET=""; WP_LATEST=""
fi
# the browser CLI is a 0.x package: its major is 0, so "in-major" floats across
# its minors exactly as it does for the 0.x extension
PWCLI_LINE="$(resolve_target "@playwright/cli" "$SERVITOR_PLAYWRIGHT_CLI_VERSION")"
PWCLI_TARGET="${PWCLI_LINE%% *}"; PWCLI_LATEST="${PWCLI_LINE##* }"

MAJOR_NOTES=()
if [[ "$PI_LATEST" != "$PI_TARGET" ]]; then
  MAJOR_NOTES+=("pi: $PI_LATEST available (out of major for $SERVITOR_PI_VERSION) — NOT applied; set SERVITOR_PI_VERSION to accept")
fi
if [[ -n "$EXT_TARGET" && "$EXT_LATEST" != "$EXT_TARGET" ]]; then
  MAJOR_NOTES+=("pi-web-access: $EXT_LATEST available (out of major for $SERVITOR_PI_WEB_ACCESS_VERSION) — NOT applied; set SERVITOR_PI_WEB_ACCESS_VERSION to accept")
fi
if [[ -n "$WP_TARGET" && "$WP_LATEST" != "$WP_TARGET" ]]; then
  MAJOR_NOTES+=("@cpzombie/pi-write-prose: $WP_LATEST available (out of major for $SERVITOR_PI_WRITE_PROSE_VERSION) — NOT applied; set SERVITOR_PI_WRITE_PROSE_VERSION to accept")
fi
if [[ "$PWCLI_LATEST" != "$PWCLI_TARGET" ]]; then
  MAJOR_NOTES+=("@playwright/cli: $PWCLI_LATEST available (out of major for $SERVITOR_PLAYWRIGHT_CLI_VERSION) — NOT applied; set SERVITOR_PLAYWRIGHT_CLI_VERSION to accept")
fi

PI_MOVE=0;  if [[ "$PI_TARGET" != "$GUEST_PI" ]]; then PI_MOVE=1; fi
EXT_MOVE=0; if [[ -n "$EXT_TARGET" && "$EXT_TARGET" != "$GUEST_EXT" ]]; then EXT_MOVE=1; fi
WP_MOVE=0; if [[ -n "$WP_TARGET" && "$WP_TARGET" != "$GUEST_WP" ]]; then WP_MOVE=1; fi
PWCLI_MOVE=0; if [[ "$PWCLI_TARGET" != "$GUEST_PWCLI" ]]; then PWCLI_MOVE=1; fi
AGE_OUT=0;  if (( IMAGE_AGE_DAYS > IMAGE_MAX_AGE_DAYS )); then AGE_OUT=1; fi
FORCED=0;   if [[ "$FORCE_IMAGE_REBUILD" == "1" ]]; then FORCED=1; fi
REBUILD=0;  if (( PI_MOVE || AGE_OUT || FORCED )); then REBUILD=1; fi

echo "    pi:    ${GUEST_PI:-none} -> $PI_TARGET  (newest overall: $PI_LATEST)"
echo "    ext:   ${GUEST_EXT:-none} -> ${EXT_TARGET:-none}  (newest overall: ${EXT_LATEST:-none})"
echo "    wp:    ${GUEST_WP:-none} -> ${WP_TARGET:-none}  (newest overall: ${WP_LATEST:-none})"
echo "    pwcli: ${GUEST_PWCLI:-none} -> $PWCLI_TARGET  (newest overall: $PWCLI_LATEST)"
if (( REBUILD )); then
  echo "    image: $OLD_IMAGE (built ${IMAGE_AGE_DAYS}d ago; freshness floor ${IMAGE_MAX_AGE_DAYS}d) -> REBUILD"
  if (( FORCED )); then
    echo "        forced by FORCE_IMAGE_REBUILD=1 (the age floor cannot name a same-day image)"
  fi
else
  echo "    image: $OLD_IMAGE (built ${IMAGE_AGE_DAYS}d ago; freshness floor ${IMAGE_MAX_AGE_DAYS}d) -> keep"
fi

# --------------------------------------------------------------------------
# pre-swap venv contract: the kept image must carry the venv the CURRENT
# repo's pyproject declares. The sync overlays the app tree on the image's
# venv in place (the venv is image-owned), so a dep added to the repo, or a
# python floor raised, since the image was built would surface only as a
# guest crash-loop AFTER the swap. The record is the manifest entry the
# build writes; a rebuild bakes a fresh record, so only the KEPT image is
# checked here (a reused candidate — built from an earlier run's repo state
# — is checked where it is adopted). Static: no live probe, a world-current
# run pays nothing but the read of two local files.
if (( ! REBUILD )); then
  echo "==> [2/8] precondition: the kept image carries the repo's venv contract (static — no live probe)"
  if ! python3 "$REPO/deploy/venv_contract.py" --manifest "$MANIFEST" --image "$OLD_IMAGE" --pyproject "$REPO/pyproject.toml"; then
    echo "refusing to compose a world the synced app's doctor would reject (nothing was touched; the .env is not yet floated). Rebuild the image to bake the current contract: FORCE_IMAGE_REBUILD=1 make update (an age floor cannot force it — a same-day image has age 0, within every floor; on a same-day running image that rebuild shuts the VM down first — its file is replaced in place, downtime)" >&2
    exit 1
  fi
else
  echo "==> [2/8] precondition: the kept image carries the repo's venv contract (skipped — the rebuild bakes a fresh record; a reused candidate is checked at adoption)"
fi
if (( REBUILD || EXT_MOVE || WP_MOVE || PWCLI_MOVE )) && [[ "$UPDATE_DOCTOR" == "1" ]]; then
  echo "==> [3/8] precondition: deployed doctor must be green before anything moves"
  if ! bash "$REPO/deploy/doctor.sh" --env "$ENV_FILE" --ssh "$SSH_TARGET" --deploy-key "$DEPLOY_KEY"; then
    echo "doctor is not green — the failures above are pre-existing (nothing was touched); fix them, then re-run" >&2
    exit 1
  fi
else
  echo "==> [3/8] precondition doctor (skipped)"
  if (( ! REBUILD && ! EXT_MOVE && ! WP_MOVE && ! PWCLI_MOVE )); then
    echo "    nothing versioned moves — a world-current run spends no live model run on a precheck"
  else
    echo "    UPDATE_DOCTOR=0"
  fi
fi

# --------------------------------------------------------------------------
if (( PI_MOVE || EXT_MOVE || WP_MOVE || PWCLI_MOVE )); then
  echo "==> [4/8] selections: float the .env to the resolved targets"
  # bump before apply — portcullis order: the rebuild reads the .env for
  # the pi install, and the sync's key slice carries these into the
  # guest's 0600 env file.
  if (( PI_MOVE )); then
    float_env_line SERVITOR_PI_VERSION "$PI_TARGET"
    echo "    .env: SERVITOR_PI_VERSION -> $PI_TARGET"
  fi
  if (( EXT_MOVE )); then
    float_env_line SERVITOR_PI_WEB_ACCESS_VERSION "$EXT_TARGET"
    echo "    .env: SERVITOR_PI_WEB_ACCESS_VERSION -> $EXT_TARGET"
  fi
  if (( WP_MOVE )); then
    float_env_line SERVITOR_PI_WRITE_PROSE_VERSION "$WP_TARGET"
    echo "    .env: SERVITOR_PI_WRITE_PROSE_VERSION -> $WP_TARGET"
  fi
  if (( PWCLI_MOVE )); then
    float_env_line SERVITOR_PLAYWRIGHT_CLI_VERSION "$PWCLI_TARGET"
    echo "    .env: SERVITOR_PLAYWRIGHT_CLI_VERSION -> $PWCLI_TARGET"
  fi
else
  echo "==> [4/8] selections (skipped: nothing versioned moves)"
fi

# --------------------------------------------------------------------------
SWAPPED=0
NEW_IMAGE="$OLD_IMAGE"
# the rebuild's name is pi-version + UTC day: a same-day age-out rebuild
# is impossible to trigger (built-today means age 0, within any floor >= 0)
# and any rebuild that does run carries a fresh name — the running
# image's file is never overwritten in place.
if (( REBUILD )); then
  # retry path: a candidate from an earlier run with THIS run's exact
  # deterministic name (servitor-pi<pi>-<UTC day>). The manifest's active
  # is the RUNNING image (the swap-failure exit restores it), so a
  # same-named, manifest-listed image is a built-but-not-running candidate
  # — reuse it: a rebuild would just re-convert the same deterministic name
  # over the finished image, re-paying the ~40-min build. The manifest
  # listing is required: a kill mid-convert leaves a partial file at the
  # final name with NO manifest entry.
  CANDIDATE=0
  cand="servitor-pi${PI_TARGET}-$(date -u +%Y%m%d).qcow2"
  if [[ "$cand" != "$OLD_IMAGE" && -f "$IMAGES_DIR/$cand" \
       && -n "$(image_field "$cand" built_at)" \
       && -f "$IMAGES_DIR/${cand%.qcow2}.vmlinuz" \
       && -f "$IMAGES_DIR/${cand%.qcow2}.initramfs.img" ]]; then
    NEW_IMAGE="$cand"
    CANDIDATE=1
    echo "    reusing the previously built candidate $NEW_IMAGE (a swap failed after it built) — retrying the swap without a rebuild"
    # the candidate was built from the repo state of THAT run: a contract
    # move since (a dep added to pyproject, a raised python floor) would
    # make the reuse swap in a stale venv record — fall back to the fresh
    # build below. The reuse is an optimization, never a preflight bypass.
    if ! python3 "$REPO/deploy/venv_contract.py" --manifest "$MANIFEST" --image "$NEW_IMAGE" --pyproject "$REPO/pyproject.toml"; then
      echo "    the candidate's venv record no longer satisfies the current pyproject — rebuilding fresh instead" >&2
      CANDIDATE=0
    fi
  fi
  # the forced rebuild's deterministic name (pi + UTC day) is the running
  # image's EXACTLY when there is no pi move and the image was built
  # today — the venv-contract remedy's common case. The build replaces
  # that file in place, so the domain must be shut off FIRST (explicit
  # downtime, budget ${SHUTDOWN_TIMEOUT} s): build.sh refuses the in-place
  # replacement while the domain is up, and the post-build swap then boots
  # the fresh file (its retarget is the same path). A candidate can never
  # carry this name (it is excluded when it equals OLD_IMAGE), so the
  # reuse path never triggers this.
  PREBUILD_SHUTDOWN=0
  if [[ "$cand" == "$OLD_IMAGE" ]]; then
    echo "    the forced rebuild's name is the running image's (same pi, same day) — its file is replaced in place: shutting the VM down before the build (downtime)"
    if ! shutdown_vm "pre-build shutdown"; then
      echo "pre-build shutdown failed — nothing deployed (the VM is untouched; the .env is restored to the pre-run selections)" >&2
      restore_env_floors
      exit 1
    fi
    PREBUILD_SHUTDOWN=1
  fi
  if (( ! CANDIDATE )); then
    echo "==> [5/8] provision: image rebuild (the Arch packages re-resolve — kernel/node/python float to the current repo state, recorded in the manifest)"
    unshare -m bash "$REPO/deploy/guest/build.sh" --env "$ENV_FILE" --deploy-key "${DEPLOY_KEY}.pub" \
      || { if [[ "$PREBUILD_SHUTDOWN" == "1" ]]; then
             echo "image build failed — nothing deployed (the VM was shut down by this run and is still OFF — virsh start servitor to bring it back; the .env is restored to the pre-run selections)" >&2
           else
             echo "image build failed — nothing deployed (the VM is untouched; the .env is restored to the pre-run selections)" >&2
           fi
           restore_env_floors
           exit 1; }
    NEW_IMAGE="$(jsonget active)"
    if [[ -z "$NEW_IMAGE" ]]; then
      echo "build did not set the manifest's active (unexpected — the manifest must name the build's output) — aborting" >&2
      restore_env_floors
      exit 1
    fi
    if [[ "$NEW_IMAGE" == "$OLD_IMAGE" && "$PREBUILD_SHUTDOWN" != "1" ]]; then
      echo "build did not set the manifest's active to a NEW image (unexpected — only a same-day forced rebuild may land on the running image's name, and that path shuts the VM down first) — aborting" >&2
      restore_env_floors
      exit 1
    fi
    if [[ "$NEW_IMAGE" == "$OLD_IMAGE" ]]; then
      echo "    new image: $NEW_IMAGE (in-place replacement after the pre-build shutdown — the pre-rebuild world is gone: this run has no rollback target)"
    else
      echo "    new image: $NEW_IMAGE (previous retained: $OLD_IMAGE — the rollback target)"
    fi
  fi
  if ! swap_image "$NEW_IMAGE"; then
    # The domain is DEFINED ON $NEW_IMAGE and that boot is what just failed.
    # Leaving it there is an outage with a misleading error message: nothing
    # serves, and the next run's precheck doctor can never go green while the
    # guest is down — a deadlock no automated path escapes and only a human
    # notices. So put the running image back and bring the service up BEFORE
    # reporting anything.
    echo "    swapping the domain back to $OLD_IMAGE (the service comes back up before this run reports)" >&2
    if swap_image "$OLD_IMAGE"; then
      # restored: the manifest + .env describe the world that is running
      # again, and a re-run reuses the built image and retries the swap.
      manifest_set_active "$OLD_IMAGE" "$NEW_IMAGE" \
        || echo "    WARNING: could not restore the manifest's active to $OLD_IMAGE — fix by hand (set 'active' to $OLD_IMAGE in $MANIFEST), or the next update measures the wrong image" >&2
      restore_env_floors
      if [[ "$PREBUILD_SHUTDOWN" == "1" ]]; then
        # in-place: the swap-back above re-booted the SAME file, so the
        # generic "retry the swap / quarantine the candidate" advice does
        # not apply — quarantining $NEW_IMAGE would orphan the defined
        # domain, and there is no pre-rebuild file to retry against.
        echo "IMAGE SWAP FAILED — the just-built $NEW_IMAGE is running again (the file was replaced IN PLACE under the same name: the 'swap-back' above re-booted that same file — the pre-rebuild world is gone, there is nothing to swap back to; manifest + .env restored). If the guest will not come up over ssh, the image is the suspect: read the console (virsh console servitor) and recover with another FORCE_IMAGE_REBUILD=1 make update (it shuts the VM down first) or by hand: virsh shutdown servitor, make guest, make update." >&2
      else
        echo "IMAGE SWAP FAILED — $OLD_IMAGE is running again (manifest + .env restored to it). $NEW_IMAGE is built and retained: re-run make update to retry the swap. If the guest will not come up over ssh, the image is the suspect, not the swap — read the console (virsh console servitor) and quarantine the candidate (mv it out of $IMAGES_DIR) before re-running, or the retry swaps the same broken image back in." >&2
      fi
      exit 1
    fi
    # nothing is serving and the domain still names $NEW_IMAGE: the manifest
    # stays pointing at what the domain definition actually carries (it is the
    # record of "which image the domain boots", not of "which image is good").
    restore_env_floors
    if [[ "$PREBUILD_SHUTDOWN" == "1" ]]; then
      echo "IMAGE SWAP FAILED AND THE SWAP-BACK FAILED — nothing is serving. This run replaced the image file IN PLACE (same name — the pre-rebuild world is gone): the only copy is the just-built $NEW_IMAGE at $IMAGES_DIR/$NEW_IMAGE. Recover by hand: virsh destroy servitor, then rebuild (make guest with the VM off, or FORCE_IMAGE_REBUILD=1 make update), then make update." >&2
      exit 1
    fi
    echo "IMAGE SWAP FAILED AND THE SWAP-BACK FAILED — nothing is serving. The domain is defined on $NEW_IMAGE; $OLD_IMAGE is intact at $IMAGES_DIR/$OLD_IMAGE. Restore by hand:" >&2
    echo "    virsh destroy servitor; virsh dumpxml servitor > /tmp/dom.xml" >&2
    echo "    sed -i 's#servitor-pi[^/]*\\.qcow2#$OLD_IMAGE#g; s#servitor-pi[^/]*\\.vmlinuz#${OLD_IMAGE%.qcow2}.vmlinuz#g; s#servitor-pi[^/]*\\.initramfs.img#${OLD_IMAGE%.qcow2}.initramfs.img#g' /tmp/dom.xml" >&2
    echo "    virsh define /tmp/dom.xml && virsh start servitor && deploy/doctor.sh" >&2
    exit 1
  fi
  if (( CANDIDATE )); then
    # reuse path: the build that made the candidate pointed the manifest
    # at it once, and that run's swap-failure exit restored it —
    # re-point it at the image that now runs.
    manifest_set_active "$NEW_IMAGE" "$OLD_IMAGE" \
      || echo "    WARNING: could not set the manifest's active to $NEW_IMAGE — fix by hand (set 'active' to $NEW_IMAGE in $MANIFEST), or the next update measures the wrong image" >&2
  fi
  SWAPPED=1
else
  echo "==> [5/8] provision (skipped: no pi move and the image is within the freshness floor)"
fi

# --------------------------------------------------------------------------
echo "==> [6/8] deploy the shape (app/config/lib/extension/key slice — the sync's swap-based path)"
SYNC_LOG="$WORK/sync.log"
set +e
bash "$REPO/deploy/sync.sh" --env "$ENV_FILE" --ssh "$SSH_TARGET" --deploy-key "$DEPLOY_KEY" 2>&1 | tee "$SYNC_LOG"
SYNC_RC=${PIPESTATUS[0]}
set -e
SYNC_NOOP=0; SYNC_GREEN=0; SYNC_WAITING=0; SYNC_DEPLOYED=0
if grep -q "sync: NO-OP" "$SYNC_LOG"; then SYNC_NOOP=1; fi
if grep -q "doctor GREEN" "$SYNC_LOG"; then SYNC_GREEN=1; fi
if grep -q "update-WAITING" "$SYNC_LOG"; then SYNC_WAITING=1; fi
# "THIS run's sync changed (or staged) the shape" — the ONLY case the
# rollback's shape half is legitimate (the retained previous artifacts
# hold an EARLIER deploy's shape, not this run's).
if [[ "$SYNC_RC" -eq 3 ]] || grep -q "shape deployed" "$SYNC_LOG" || (( SYNC_WAITING )); then
  SYNC_DEPLOYED=1
fi

# sync rc contract: 0 = NO-OP / deployed + doctor green / update-waiting
# (the service was confirmed alive or transitioning); 3 = deploy LANDED
# but red — the doctor failed, or the service is not serving to apply the
# staged flag; 1+ = pre-deploy failure: nothing to
# roll back when the image did NOT swap; when it did, the guest is a
# consistent new-image + unchanged-shape state — the IMAGE rolls back
# anyway; the shape rolls back only if THIS run's sync deployed it.
ROLLBACK_NEEDED=0
if [[ "$SYNC_RC" -eq 3 ]]; then
  ROLLBACK_NEEDED=1
elif [[ "$SYNC_RC" -ne 0 ]]; then
  if [[ "$SWAPPED" == "1" ]]; then
    ROLLBACK_NEEDED=1
  else
    echo "sync failed before deploy (rc=$SYNC_RC) — nothing to roll back on the guest" >&2
    # the .env lines may already be FLOATED (step 3 floats before the sync —
    # the extension-only move: no pi move, image within the floor): restore
    # the pre-run selections so no failure path leaves the world ahead of
    # what is running (a floated .env over an unchanged guest would leak
    # into the guest's env file on the next servitor-sync — installed !=
    # env, doctor red).
    restore_env_floors
    exit 1
  fi
fi

# --------------------------------------------------------------------------
FINAL_OK=1
if [[ "$ROLLBACK_NEEDED" == "0" && "$SWAPPED" == "1" && "$SYNC_GREEN" == "0" && "$SYNC_WAITING" == "0" && "$UPDATE_DOCTOR" == "1" ]]; then
  echo "==> [7/8] verify: doctor on the new image (after a pure swap the sync may have NO-OP'd: shape unchanged, nothing deployed, no doctor — the new image is certified here)"
  if ! bash "$REPO/deploy/doctor.sh" --env "$ENV_FILE" --ssh "$SSH_TARGET" --deploy-key "$DEPLOY_KEY"; then
    FINAL_OK=0
  fi
else
  echo "==> [7/8] verify (the doctor already ran on the deployed state, or nothing changed)"
fi

rollback_all() { # $1 = 1 when the image must go back too  $2 = 1 when THIS
  # run's sync deployed/staged a shape change — the only case the
  # guest-side shape rollback is legitimate (the retained previous
  # artifacts hold the PREVIOUS deploy's shape; reverting them when this
  # run's sync deployed nothing would roll an earlier deploy back a
  # generation and leave the doctor red on a healthy world)
  local img_back="$1" shape_back="${2:-0}"
  local what=""
  if [[ "$shape_back" == "1" ]]; then what="shape"; fi
  if [[ "$img_back" == "1" ]]; then what="${what:+$what + }image"; fi
  echo "update: AUTOMATIC ROLLBACK ($what)" >&2
  if [[ "$shape_back" == "1" ]]; then
  # guest-side shape rollback (the sync's retained previous artifacts).
  # single-quoted: every expansion happens on the GUEST.
  run_guest '
    set -e
    # previous extension (retained at /opt/pi-ext/.previous)
    if test -d /opt/pi-ext/.previous; then
      rm -rf /opt/pi-ext/pi-web-access
      mv /opt/pi-ext/.previous /opt/pi-ext/pi-web-access
    fi
    # previous write-prose extension (retained at /opt/pi-ext/.previous-wp)
    if test -d /opt/pi-ext/.previous-wp; then
      rm -rf /opt/pi-ext/pi-write-prose
      mv /opt/pi-ext/.previous-wp /opt/pi-ext/pi-write-prose
    fi
    # re-stamp the registry to what is actually installed (the stamp is
    # doctor-asserted against the install; a new stamp over a restored
    # extension would keep the rollback red)
    if test -d /opt/pi-ext/pi-web-access; then
      # NO single quote may appear anywhere in this run_guest block: it
      # rides inside a host-side single-quoted string, where any such
      # character closes the host quote and the guest receives a mangled
      # script (silently). The JS and python string literals therefore
      # use backslash+quote — the backslash survives host-side
      # single-quoting literally, and the GUEST double-quoting turns it
      # back into a plain quote.
      V="$(node -e "try{console.log(require(\"/opt/pi-ext/pi-web-access/package.json\").version)}catch(e){console.log(\"\")}" || true)"
      if [ -n "$V" ]; then
        cd /opt/servitor/app && .venv/bin/python -c "
from app.registry import Registry
r = Registry(\"/var/lib/servitor/registry.db\")
r.set_version(\"pi_web_access\", \"$V\")
r.close()"
      fi
    fi
    if test -d /opt/pi-ext/pi-write-prose; then
      V="$(node -e "try{console.log(require(\"/opt/pi-ext/pi-write-prose/package.json\").version)}catch(e){console.log(\"\")}" || true)"
      if [ -n "$V" ]; then
        cd /opt/servitor/app && .venv/bin/python -c "
from app.registry import Registry
r = Registry(\"/var/lib/servitor/registry.db\")
r.set_version(\"pi_write_prose\", \"$V\")
r.close()"
      fi
    fi
    # previous config version (recorded by the sync at swap time)
    PREV_CFG="$(cat /var/lib/servitor/config/.previous-active 2>/dev/null || true)"
    if [ -n "$PREV_CFG" ] && [ -d "/var/lib/servitor/config/$PREV_CFG" ]; then
      ln -s "$PREV_CFG" /var/lib/servitor/config/.active-tmp-rollback
      mv -T /var/lib/servitor/config/.active-tmp-rollback /var/lib/servitor/config/active
      echo "config rolled back to $PREV_CFG"
    else
      echo "WARN: no .previous-active marker — config pointer left as-is" >&2
    fi
    # previous app tree (retained by the sync, refreshed flat before every push)
    if test -d /opt/servitor/app.previous.app; then
      rm -rf /opt/servitor/app/app
      mv /opt/servitor/app.previous.app /opt/servitor/app/app
      if test -f /opt/servitor/app.previous.pyproject; then
        mv /opt/servitor/app.previous.pyproject /opt/servitor/app/pyproject.toml
      fi
      rm -f /opt/servitor/app.previous
    fi
    # the unit may sit in a start-limit failed state (the just-rolled-back
    # tree crash-looped at boot and systemd gave up): while the start-rate
    # counter is hot a plain restart is REFUSED, and the || true below
    # would swallow that refusal — the service never comes back and the
    # doctor reads red. reset-failed clears the counter + failed state so
    # the restart is startable; a no-op when the unit is not failed.
    systemctl reset-failed servitor 2>/dev/null || true
    systemctl restart servitor || true
  ' || echo "    WARNING: the guest-side shape rollback hit an error (continuing; manual check needed)" >&2
  sleep 5
  else
    echo "    shape: left as-is (this run's sync deployed nothing — the retained previous artifacts hold an EARLIER deploy's shape, which is not this run's to roll back)" >&2
  fi
  if [[ "$img_back" == "1" ]]; then
    echo "    rolling the image back to $OLD_IMAGE (downtime)…" >&2
    swap_image "$OLD_IMAGE" || return 1
    # the manifest must describe the restored world: active = the image the
    # domain points at again (the restored image's retained_previous becomes
    # the just-failed image: the pair that is actually on disk).
    manifest_set_active "$OLD_IMAGE" "$NEW_IMAGE" \
      || { echo "    WARNING: could not restore the manifest's active image to $OLD_IMAGE — the next update would measure/keep the wrong image; fix by hand: set 'active' to $OLD_IMAGE in $MANIFEST" >&2; return 1; }
    # the shape-rollback re-stamp above ran on the NEW image: it stamped the
    # registry to the NEW image's installed extension. The registry lives on
    # the state disk, the extension dir on the root disk — and the swap-back
    # just restored the pre-run root disk (the old image FILE is the pre-run
    # live disk — the swap only retargets the domain, it never re-bakes — so
    # it carries the pre-run extension). Re-stamp to what is ACTUALLY
    # installed now: without this, versions.extension stays red on every
    # doctor, the next update's precheck refuses to move, and a bare
    # servitor-sync NO-OPs (the shape looks consistent — the stamp is not in
    # its change detection).
    run_guest '
      if test -d /opt/pi-ext/pi-web-access; then
        V="$(node -e "try{console.log(require(\"/opt/pi-ext/pi-web-access/package.json\").version)}catch(e){console.log(\"\")}" || true)"
        if [ -n "$V" ]; then
          cd /opt/servitor/app && .venv/bin/python -c "
from app.registry import Registry
r = Registry(\"/var/lib/servitor/registry.db\")
r.set_version(\"pi_web_access\", \"$V\")
r.close()"
          echo "stamp: pi-web-access re-set to installed $V (the swap-back restored the pre-run extension)"
        fi
      fi
      if test -d /opt/pi-ext/pi-write-prose; then
        V="$(node -e "try{console.log(require(\"/opt/pi-ext/pi-write-prose/package.json\").version)}catch(e){console.log(\"\")}" || true)"
        if [ -n "$V" ]; then
          cd /opt/servitor/app && .venv/bin/python -c "
from app.registry import Registry
r = Registry(\"/var/lib/servitor/registry.db\")
r.set_version(\"pi_write_prose\", \"$V\")
r.close()"
          echo "stamp: pi-write-prose re-set to installed $V (the swap-back restored the pre-run extension)"
        fi
      fi
    ' || echo "    WARNING: could not re-stamp the extension registries after the swap-back — the doctor will read versions.extension/versions.write_prose red until the next sync that pushes the extensions (manual check needed)" >&2
  fi
  # the guest's 0600 env file must describe the restored world again: the
  # failed sync's key slice wrote the FLOATED selections into it, and the
  # guest doctor asserts installed == env — a floated line over a
  # rolled-back guest stays red on every later run (and the next update's
  # precheck would refuse to move). The swap-back case already carries the
  # pre-update file from the old image; rewriting the same lines keeps one
  # uniform path. (Single-quoted heredoc on the guest side: the program is
  # literal, the values ride in as argv — the same stdin rule as
  # resolve_target above.)
  run_guest "
    cd /opt/servitor/app && .venv/bin/python - \"$PI_FLOOR_ORIG\" \"$EXT_FLOOR_ORIG\" \"$WP_FLOOR_ORIG\" <<'PYEOF'
import os, sys, tempfile
pi, ext, wp = sys.argv[1], sys.argv[2], sys.argv[3]
path = '/etc/servitor/servitor.env'
out, seen = [], set()
for line in open(path).read().splitlines():
    key = line.split('=', 1)[0]
    if key == 'SERVITOR_PI_VERSION' and 'pi' not in seen:
        out.append('SERVITOR_PI_VERSION=' + pi); seen.add('pi')
    elif key == 'SERVITOR_PI_WEB_ACCESS_VERSION' and 'ext' not in seen:
        out.append('SERVITOR_PI_WEB_ACCESS_VERSION=' + ext); seen.add('ext')
    elif key == 'SERVITOR_PI_WRITE_PROSE_VERSION' and 'wp' not in seen:
        out.append('SERVITOR_PI_WRITE_PROSE_VERSION=' + wp); seen.add('wp')
    else:
        out.append(line)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, 'w') as fh:
    fh.write('\n'.join(out) + '\n')
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print('env: version lines re-floated to the restored world')
PYEOF" || { echo "    WARNING: could not re-inject the guest env version lines — servitor-sync will (until then the doctor reads versions.* red)" >&2; return 1; }
  # the .env must describe what is actually deployed again: restore the
  # pre-run lines (a floated .env over a rolled-back guest is red on every
  # later run — the guest doctor asserts installed == env). GUARDED: this
  # function runs in a `||` context, where set -e is suppressed.
  restore_env_floors || return 1
  # the service must be SERVING before the verify doctor: the shape
  # rollback's restart (often from a start-limit failed state — a full
  # cold boot) and the swap-back's VM start both precede the doctor, but
  # doctor.sh's host probes are one-shot — a still-binding app would read
  # red and turn a good rollback into a false ROLLBACK FAILED. Wait on
  # the real edge port (keyed: the gate 403s keyless), mirroring the
  # sync's post-clear boot budget; the swap-back case passes instantly
  # (swap_image already waited for the same port).
  local pok=0 tw=0
  while (( tw < 90 )); do
    if printf '%s\n' "header = \"X-Servitor-Edge-Key: ${SERVITOR_EDGE_KEY}\"" \
        | curl -sf -m 2 -K - "http://${SERVITOR_VM_IP}:${SERVITOR_PORT}/healthz" >/dev/null 2>&1; then
      pok=1
      break
    fi
    sleep 2; tw=$((tw + 2))
  done
  if [[ "$pok" != "1" ]]; then
    echo "    WARNING: the service is not answering on ${SERVITOR_VM_IP}:${SERVITOR_PORT} after the post-rollback boot wait (~90 s when refused fast; ≤ ~180 s when each probe holds for its 2 s timeout) (check: journalctl -u servitor) — the doctor will read red" >&2
  fi
}

if [[ "$ROLLBACK_NEEDED" == "1" || "$FINAL_OK" == "0" ]]; then
  RB_OK=1
  rollback_all "$SWAPPED" "$SYNC_DEPLOYED" || RB_OK=0
  if [[ "$RB_OK" == "1" ]] && { [[ "$UPDATE_DOCTOR" != "1" ]] || bash "$REPO/deploy/doctor.sh" --env "$ENV_FILE" --ssh "$SSH_TARGET" --deploy-key "$DEPLOY_KEY"; }; then
    if [[ "$UPDATE_DOCTOR" == "1" ]]; then
      echo "update: ROLLED BACK — previous versions restored, service healthy, doctor GREEN"
    else
      echo "update: ROLLED BACK — previous versions restored (UPDATE_DOCTOR=0: the verify doctor was skipped — cert it: deploy/doctor.sh)"
    fi
    exit 0
  fi
  if [[ "${PREBUILD_SHUTDOWN:-0}" == "1" ]]; then
    echo "update: ROLLBACK FAILED — manual intervention required (previous artifacts retained on the guest; the pre-rebuild image is GONE — the in-place-replaced file at $IMAGES_DIR/$NEW_IMAGE is the only copy)" >&2
  else
    echo "update: ROLLBACK FAILED — manual intervention required (previous artifacts retained on the guest; the old image is at $IMAGES_DIR/$OLD_IMAGE)" >&2
  fi
  exit 1
fi

# --------------------------------------------------------------------------
echo "==> [8/8] report"
NEW_KERNEL="$(manifest_pkg "$NEW_IMAGE" linux)"
if (( SWAPPED )); then
  if [[ "$PREBUILD_SHUTDOWN" == "1" ]]; then
    IMG_REPORT="$NEW_IMAGE (in-place rebuild over the same name — the pre-rebuild file is gone)"
  else
    IMG_REPORT="$OLD_IMAGE -> $NEW_IMAGE (kernel: ${OLD_KERNEL:-?} -> ${NEW_KERNEL:-?})"
  fi
else
  IMG_REPORT="$OLD_IMAGE (unchanged; kernel ${OLD_KERNEL:-?}; built ${IMAGE_AGE_DAYS}d ago)"
fi
if (( SYNC_WAITING )); then
  echo "update: OK — update-WAITING (the service is up and the tick applies the staged restart + doctor at the first idle moment — nothing was interrupted; certify with deploy/doctor.sh once it settles)"
elif (( SYNC_NOOP )) && (( ! SWAPPED )) && (( ! PI_MOVE )) && (( ! EXT_MOVE )) && (( ! WP_MOVE )) && (( ! PWCLI_MOVE )); then
  echo "update: NO-OP (world current: pi $PI_TARGET, ext ${GUEST_EXT:-none}, wp ${GUEST_WP:-none}, pwcli ${GUEST_PWCLI:-none}, image age ${IMAGE_AGE_DAYS}d (floor ${IMAGE_MAX_AGE_DAYS}d), shape unchanged — nothing touched, no restart)"
else
  echo "update: OK — pi ${GUEST_PI:-none} -> $PI_TARGET; ext ${GUEST_EXT:-none} -> ${EXT_TARGET:-none}; wp ${GUEST_WP:-none} -> ${WP_TARGET:-none}; pwcli ${GUEST_PWCLI:-none} -> $PWCLI_TARGET; image: $IMG_REPORT"
fi
if (( ${#MAJOR_NOTES[@]} )); then
  echo "update: MAJOR AVAILABLE — not applied (accept by editing the .env line to that major):"
  for n in "${MAJOR_NOTES[@]}"; do
    echo "    $n"
  done
fi
exit 0
