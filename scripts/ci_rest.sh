#!/usr/bin/env bash
# What CI runs beyond scripts/check.sh --full, for when GitHub can't run it (scripts/land.sh calls this when Actions
# refuses to start jobs over billing): the API suite with every integration disabled, the whole web suite instead of
# the related tests, and the API compatibility check. Run check.sh --full first.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
BASE="$(git merge-base HEAD origin/master)"
changed() { [ -n "$(git diff --name-only "$BASE" HEAD -- "$@")" ]; }

if changed services/api pyproject.toml uv.lock; then
  echo "── api tests, every integration disabled"
  (cd services/api && FORTKNOX_ENV=testing FORTKNOX_INTEGRATIONS_ENABLED= uv run --quiet python -m pytest . -q -n auto --maxprocesses=15 -p no:cacheprovider)
fi
if changed apps/web packages pnpm-lock.yaml biome.json; then
  echo "── web types and tests, whole suite"
  (cd apps/web && node_modules/.bin/tsc --noEmit && node_modules/.bin/vitest run)
fi
if changed services/api packages/client scripts/generate_clients.sh scripts/check_clients.sh scripts/check_api_compat.sh; then
  echo "── generated clients and API compatibility"
  scripts/check_clients.sh
  scripts/check_api_compat.sh "$BASE"
fi
echo "All remaining CI checks passed."
