#!/usr/bin/env bash
# Attach this session's playwright-cli session to this session's browser, once.
#
# Prints the `-s=<name>` to use for every later browser command. Re-running is
# safe: an already-attached session is reported, not re-attached (a second
# attach would leave two clients on one browser).
#
# The CDP endpoint comes from the environment and never appears here as a
# literal; the session name is derived from the slot user and the workdir, so
# `playwright-cli list --all` on the guest says which slot holds which browser.
set -euo pipefail

PW_BIN="$(command -v playwright-cli || true)"
[ -n "$PW_BIN" ] || { echo "error: playwright-cli not on PATH (the sync pipeline installs it)" >&2; exit 1; }
[ -n "${SERVITOR_BROWSER_CDP_URL:-}" ] || {
  echo "error: SERVITOR_BROWSER_CDP_URL is unset — this session has no browser." >&2
  echo "       A strict session never gets one; otherwise the browser pool is not up yet." >&2
  exit 1
}

NAME="$(printf '%s-%s' "${USER:-slot}" "$(basename "$PWD")" | tr -cs '[:alnum:]' '-' | sed 's/-*$//')"
if "$PW_BIN" -s="$NAME" tab-list >/dev/null 2>&1; then
  echo "already attached as $NAME"
  echo "PW=\"$PW_BIN -s=$NAME\""
  exit 0
fi

"$PW_BIN" attach --cdp="$SERVITOR_BROWSER_CDP_URL" -s="$NAME"
echo "PW=\"$PW_BIN -s=$NAME\""
