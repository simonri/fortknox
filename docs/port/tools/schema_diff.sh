#!/usr/bin/env bash
# The wave-0 schema gate (PLAN.md section 4.1 step 9): Fortknox's migrated schema against Accounted's snapshot.
#
#   docs/port/tools/schema_diff.sh            build both databases on the dev stack, diff, drop them
#   docs/port/tools/schema_diff.sh --keep     leave the two databases for inspection
#
# Builds two scratch databases on Fortknox's dev Postgres (127.0.0.1:5442 unless FORTKNOX_POSTGRES_* say
# otherwise), never the `fortknox` database itself: one from docs/port/schema/accounted_public_schema.sql with
# stand-ins for Supabase's auth schema, one by `alembic upgrade head`. schema_diff.py compares their catalogs and
# allows only the documented removals and additions. Exits non-zero on any other difference.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
TOOLS="$ROOT/docs/port/tools"
KEEP=false
[ "${1:-}" = "--keep" ] && KEEP=true

export PGHOST="${FORTKNOX_POSTGRES_HOST:-127.0.0.1}"
export PGPORT="${FORTKNOX_POSTGRES_PORT:-5442}"
export PGUSER="${FORTKNOX_POSTGRES_USER:-fortknox}"
export PGPASSWORD="${FORTKNOX_POSTGRES_PASSWORD:-fortknox}"
SUFFIX="$$"
REF="fortknox_schemadiff_ref_$SUFFIX"
NEW="fortknox_schemadiff_new_$SUFFIX"
WORK="$(mktemp -d)"

cleanup() {
  rm -rf "$WORK"
  if ! $KEEP; then
    psql -X -q -d postgres -c "DROP DATABASE IF EXISTS \"$REF\"" -c "DROP DATABASE IF EXISTS \"$NEW\"" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

psql -X -q -d postgres -c "CREATE DATABASE \"$REF\"" -c "CREATE DATABASE \"$NEW\""

echo "── Accounted reference ($REF)"
python3 "$TOOLS/schema_diff.py" ref-sql "$WORK/ref.sql"
psql -X -q -v ON_ERROR_STOP=1 -d "$REF" -f "$WORK/ref.sql" >/dev/null

echo "── Fortknox: alembic upgrade head ($NEW)"
(cd "$ROOT/services/api" && FORTKNOX_POSTGRES_DB="$NEW" uv run --quiet alembic upgrade head 2>&1 | grep -v '^INFO' || true)
if [ "$(psql -X -At -d "$NEW" -c 'SELECT count(*) FROM alembic_version' 2>/dev/null || echo 0)" != "1" ]; then
  echo "alembic upgrade head failed" >&2
  exit 1
fi

echo "── diff"
python3 "$TOOLS/schema_diff.py" compare "$REF" "$NEW"
if $KEEP; then
  echo "kept: $REF $NEW"
fi
