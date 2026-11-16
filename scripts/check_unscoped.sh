#!/usr/bin/env bash
# PLAN 4.2: `unscoped(` lifts the CompanyScoped hook, so it may only appear in the files of
# scripts/unscoped-allowlist.txt (and in tests).
set -euo pipefail
cd "$(dirname "$0")/.."
mapfile -t allowed < <(grep -v '^[[:space:]]*#' scripts/unscoped-allowlist.txt | grep -v '^[[:space:]]*$')
status=0
while IFS= read -r hit; do
  file="${hit%%:*}"
  case "$file" in services/api/src/api/tests/*) continue ;; esac
  ok=false
  for a in "${allowed[@]}"; do
    if [ "$file" = "$a" ]; then ok=true; fi
  done
  if ! $ok; then
    echo "unscoped( outside scripts/unscoped-allowlist.txt: $hit" >&2
    status=1
  fi
done < <(grep -rnE '\bunscoped\(' services/api/src --include='*.py' || true)
exit $status
