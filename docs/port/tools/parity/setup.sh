#!/usr/bin/env bash
# Builds the disposable Accounted copy the parity runner executes TS in (PLAN §6.2).
#
#   docs/port/tools/parity/setup.sh            sync the copy; npm ci when package-lock.json changed
#   docs/port/tools/parity/setup.sh --force    rerun npm ci even when it did not
#
# Source: $ACCOUNTED_SRC (default the pinned tree ~/.cache/fortknox/accounted-<head of docs/port/PIN>), only ever read.
# Copy:   $PARITY_DIR (default ${XDG_CACHE_HOME:-~/.cache}/fortknox/accounted-parity).
# No .env file is copied, and .git stays behind: the copy only ever runs pure functions.
set -euo pipefail

PIN_HEAD="$(sed -n 's/^head=//p' "$(dirname "${BASH_SOURCE[0]}")/../../PIN")"
SRC="${ACCOUNTED_SRC:-$HOME/.cache/fortknox/accounted-$PIN_HEAD}"
DEST="${PARITY_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/fortknox/accounted-parity}"
FORCE=false
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=true ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

[[ -f "$SRC/package-lock.json" ]] || { echo "no Accounted checkout at $SRC" >&2; exit 1; }
command -v rsync >/dev/null || { echo "rsync is required" >&2; exit 1; }
mkdir -p "$DEST"

# --delete keeps the copy a mirror of the source; the P filters protect what npm ci and this script made there.
# --chmod=u+w: the pinned trees are read-only (chmod -R a-w), the copy must stay writable for npm ci and --delete.
rsync -a --delete --chmod=u+w \
  --exclude='.env' --exclude='.env.*' --exclude='*.env' \
  --exclude='/.git' --exclude='node_modules' --exclude='/.next' \
  --filter='P node_modules' --filter='P /.parity-lock-sha' --filter='P /.parity-source-rev' \
  "$SRC/" "$DEST/"
# Which Accounted commit the recordings come from; run.mjs writes it into every expected file.
# A pinned tree is a git archive extraction without .git: its commit is the pin.
if ! git -C "$SRC" rev-parse HEAD > "$DEST/.parity-source-rev" 2>/dev/null; then
  if [[ "$SRC" == "$HOME/.cache/fortknox/accounted-$PIN_HEAD" ]]; then echo "$PIN_HEAD" > "$DEST/.parity-source-rev"; else echo unknown > "$DEST/.parity-source-rev"; fi
fi

leaked="$(find "$DEST" -path "$DEST/node_modules" -prune -o \( -name '.env' -o -name '.env.*' -o -name '*.env' \) -print)"
if [[ -n "$leaked" ]]; then
  echo "an .env file reached $DEST, refusing to continue:" >&2
  echo "$leaked" >&2
  exit 1
fi

lock_sha="$(sha256sum "$DEST/package-lock.json" | cut -d' ' -f1)"
if $FORCE || [[ ! -d "$DEST/node_modules/tsx" ]] || [[ "$(cat "$DEST/.parity-lock-sha" 2>/dev/null)" != "$lock_sha" ]]; then
  echo "── npm ci in $DEST"
  # No lifecycle scripts: they reach for git hooks, the network or env files, and tsx needs none of them.
  (cd "$DEST" && npm ci --ignore-scripts --no-audit --no-fund)
  echo "$lock_sha" > "$DEST/.parity-lock-sha"
else
  echo "── node_modules current (package-lock.json unchanged)"
fi
echo "Parity copy ready: $DEST"
