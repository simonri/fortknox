#!/usr/bin/env bash
# Rebuild the Accounted schema snapshot (docs/port/schema/README.md) from a pinned Accounted tree.
#
#   docs/port/tools/schema_snapshot.sh <accounted tree> <out dir> [port]
#
# Starts a throwaway supabase/postgres:15.8.1.060 container on 127.0.0.1:<port> (default 55449), replays
# tests/pg/bootstrap.sql, supabase/bootstrap.sql and every supabase/migrations/*.sql in filename order with
# ON_ERROR_STOP, then writes into <out dir>: accounted_public_schema.sql, accounted_seed_data.sql, tables.psv,
# functions.psv, triggers.psv, policies.psv, pg_cron.psv and rpc_calls.txt. Failed files are listed in
# <out dir>/replay_failures.txt (empty when the replay is clean). The container is removed at the end unless
# KEEP=1. Never point it at the fortknox compose stack or the api-db-1 container.
set -euo pipefail

ACC="$(cd "$1" && pwd)"
OUT="$2"
PORT="${3:-55449}"
NAME="fk-schema-snapshot-$PORT"
U="postgresql://postgres:postgres@127.0.0.1:$PORT/postgres"
# Rows a migration derives from the replay date (a backfill relative to now()), not reference data.
SEED_EXCLUDE="agent_telemetry_rollup_days"
mkdir -p "$OUT"

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -e POSTGRES_PASSWORD=postgres -p "127.0.0.1:$PORT:5432" supabase/postgres:15.8.1.060 >/dev/null
cleanup() { [ "${KEEP:-0}" = 1 ] || docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
# The image restarts Postgres once during its init; wait for the second start.
for _ in $(seq 1 90); do psql "$U" -Atc 'select 1' >/dev/null 2>&1 && break; sleep 2; done
sleep 8
for _ in $(seq 1 30); do psql "$U" -Atc 'select 1' >/dev/null 2>&1 && break; sleep 2; done

: > "$OUT/replay_failures.txt"
LOG="$(mktemp)"
for f in "$ACC/tests/pg/bootstrap.sql" "$ACC/supabase/bootstrap.sql" "$ACC"/supabase/migrations/*.sql; do
  if ! psql "$U" -X -v ON_ERROR_STOP=1 -q -f "$f" >"$LOG" 2>&1; then
    echo "${f#"$ACC/"}: $(grep -m1 ERROR "$LOG")" >> "$OUT/replay_failures.txt"
  fi
done
rm -f "$LOG"

q() { psql "$U" -X -At -F'|' -v ON_ERROR_STOP=1 -c "$1"; }

pg_dump "$U" --schema-only --no-owner --no-privileges -n public > "$OUT/accounted_public_schema.sql"

# name|language|security definer|trigger fn|triggers using it|references auth.*|source length|md5(pg_get_functiondef)
q "
WITH trg AS (
  SELECT t.tgfoid, string_agg(c.relname || '.' || t.tgname, ';' ORDER BY c.relname, t.tgname) AS used_by
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE NOT t.tgisinternal GROUP BY t.tgfoid)
SELECT p.proname, l.lanname, p.prosecdef, p.prorettype = 'trigger'::regtype, coalesce(trg.used_by, ''),
       p.prosrc ~ 'auth\.(uid|jwt|role|users)', length(p.prosrc), md5(pg_get_functiondef(p.oid))
FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang LEFT JOIN trg ON trg.tgfoid = p.oid
WHERE p.pronamespace = 'public'::regnamespace AND p.prokind IN ('f', 'p')
ORDER BY p.proname COLLATE \"C\", pg_get_function_identity_arguments(p.oid) COLLATE \"C\"" > "$OUT/functions.psv"

# table|trigger|function|md5(pg_get_triggerdef)
q "
SELECT c.relname, t.tgname, p.proname, md5(pg_get_triggerdef(t.oid))
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid
WHERE NOT t.tgisinternal AND c.relnamespace = 'public'::regnamespace
ORDER BY c.relname COLLATE \"C\", t.tgname COLLATE \"C\"" > "$OUT/triggers.psv"

# table|policy|command|USING + WITH CHECK|md5(permissive, roles, command, USING, WITH CHECK)
q "
SELECT tablename, policyname, cmd, replace(concat(qual, ' ', with_check), E'\n', ' '),
       md5(concat_ws('|', permissive, roles::text, cmd, qual, with_check))
FROM pg_policies WHERE schemaname = 'public'
ORDER BY tablename COLLATE \"C\", policyname COLLATE \"C\"" > "$OUT/policies.psv"

q "SELECT jobname, schedule, command FROM cron.job ORDER BY jobname COLLATE \"C\"" > "$OUT/pg_cron.psv"

# table|columns|seeded rows|md5(columns, constraints, indexes)|md5(seeded rows without volatile columns)
: > "$OUT/tables.psv"
SEEDED=()
while read -r t; do
  rows="$(q "SELECT count(*) FROM public.\"$t\"")"
  [[ " $SEED_EXCLUDE " == *" $t "* ]] && rows=0
  def="$(q "
  SELECT md5(concat_ws(E'\n',
    (SELECT string_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod) || ' ' || a.attnotnull::text || ' '
                       || a.attgenerated::text || ' ' || coalesce(pg_get_expr(d.adbin, d.adrelid), ''), E'\n' ORDER BY a.attnum)
       FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
       WHERE a.attrelid = 'public.\"$t\"'::regclass AND a.attnum > 0 AND NOT a.attisdropped),
    (SELECT string_agg(k.conname || ' ' || pg_get_constraintdef(k.oid), E'\n' ORDER BY k.conname COLLATE \"C\")
       FROM pg_constraint k WHERE k.conrelid = 'public.\"$t\"'::regclass),
    (SELECT string_agg(pg_get_indexdef(i.indexrelid), E'\n' ORDER BY pg_get_indexdef(i.indexrelid) COLLATE \"C\")
       FROM pg_index i WHERE i.indrelid = 'public.\"$t\"'::regclass)))")"
  cols="$(q "SELECT count(*) FROM pg_attribute WHERE attrelid = 'public.\"$t\"'::regclass AND attnum > 0 AND NOT attisdropped")"
  seed=""
  if [ "$rows" != 0 ]; then
    SEEDED+=("$t")
    volatile="$(q "
    SELECT coalesce(string_agg(quote_literal(a.attname), ','), '''''') FROM pg_attribute a
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE a.attrelid = 'public.\"$t\"'::regclass AND a.attnum > 0 AND NOT a.attisdropped
      AND (a.attname IN ('created_at', 'updated_at')
           OR pg_get_expr(d.adbin, d.adrelid) ~* '(now\(\)|current_|clock_timestamp|random|uuid_generate|gen_random_uuid)')")"
    seed="$(q "SELECT md5(string_agg((to_jsonb(r) - ARRAY[$volatile]::text[])::text, E'\n' ORDER BY (to_jsonb(r) - ARRAY[$volatile]::text[])::text COLLATE \"C\")) FROM public.\"$t\" r")"
  fi
  echo "$t|$cols|$rows|$def|$seed" >> "$OUT/tables.psv"
done < <(q "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND NOT c.relispartition ORDER BY c.relname COLLATE \"C\"")

pg_dump "$U" --data-only --no-owner --no-privileges $(printf -- '-t public.%s ' "${SEEDED[@]}") > "$OUT/accounted_seed_data.sql"

(cd "$ACC" && grep -rhoE "\.rpc\(['\"][a-z0-9_]+['\"]" --include=*.ts --include=*.tsx --include=*.mts --include=*.mjs --include=*.js src scripts \
  | sed -E "s/^\.rpc\(['\"]//; s/['\"]$//" | sort | uniq -c | sort -rn) > "$OUT/rpc_calls.txt"

echo "replayed $(ls "$ACC"/supabase/migrations/*.sql | wc -l) migrations, $(wc -l < "$OUT/replay_failures.txt") failures; $(wc -l < "$OUT/tables.psv") tables, $(wc -l < "$OUT/functions.psv") functions"
