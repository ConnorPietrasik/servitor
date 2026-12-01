#!/usr/bin/env bash
# Render HTML (or a remote page) to PDF with headless chromium — the resume and
# cover-letter renderer, called by build.mjs and by the job-apply skill.
#
# Usage: render-pdf.sh <input.html|https://url> <output.pdf>
#
# A URL input exists for one purpose: a dated PDF copy of a job posting, which is
# the only form that survives the posting being taken down. Remote pages get a
# virtual-time budget so an SPA has painted before the print; the local path gets
# no extra flags at all, because the resume's verified type scale depends on the
# exact print settings.
#
# Lives beside build.mjs (not in the skill) because the library tree has no
# fixed relation to the skill directory in the guest: the renderer travels with
# the build it serves.
#
# The flags are a verified set — the resume's exact type scale depends on
# Chrome's 300-dpi print user space, so "tidying" them changes the PDF. Two
# servitor-specific additions:
#   * a fresh --user-data-dir: a throwaway profile (the trap removes it), so a
#     render never shares or locks a profile directory anything else is using.
#   * --no-sandbox, and ONLY when this script runs as root: that is the test
#     container, where the chromium sandbox cannot start at all. As a normal
#     uid (the slot user on the guest) the flag is absent and the sandbox
#     stays on — the same way the session's browser stack never passes it.
set -euo pipefail

IN="${1:?usage: render-pdf.sh <input.html|https://url> <output.pdf>}"
OUT="${2:?usage: render-pdf.sh <input.html> <output.pdf>}"

case "$IN" in
  http://*|https://*) SRC="$IN"; EXTRA=(--virtual-time-budget=15000) ;;
  *)
    SRC="file://$(readlink -f "$IN")"
    [ -f "$IN" ] || { echo "error: input not found: $IN" >&2; exit 1; }
    EXTRA=()
    ;;
esac

CHROME="$(command -v chromium || command -v chromium-browser || command -v google-chrome-stable || command -v google-chrome || true)"
[ -n "$CHROME" ] || { echo "error: no chromium binary found" >&2; exit 1; }

# the sandbox cannot run as root (the test-container case); as a normal uid it
# works and is kept
SANDBOX=()
if [ "$(id -u)" = "0" ]; then SANDBOX=(--no-sandbox); fi

mkdir -p "$(dirname "$OUT")"
PROFILE="$(mktemp -d)"
trap 'rm -rf "$PROFILE"' EXIT

"$CHROME" --headless --disable-gpu "${SANDBOX[@]}" \
  --user-data-dir="$PROFILE" \
  --no-pdf-header-footer \
  "${EXTRA[@]}" \
  --print-to-pdf="$OUT" \
  "$SRC" >/dev/null 2>&1

[ -s "$OUT" ] || { echo "error: PDF was not created" >&2; exit 1; }
echo "Wrote $OUT"
