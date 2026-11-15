#!/usr/bin/env python3
"""The wave-0 schema gate (PLAN.md section 4.1 step 9). Run it through schema_diff.sh, which builds the databases.

  schema_diff.py ref-sql <out.sql>          the Accounted dump, loadable into plain Postgres (no policies)
  schema_diff.py compare <ref db> <new db>  diff the two catalogs; exit 1 on any undocumented difference

The catalogs are compared as normalized lines: tables, columns (type, nullability, default, identity),
constraints, indexes, triggers, functions (signature, language, security, volatility, settings), views and
extensions. A difference is allowed only when it is a documented removal or addition:

  - functions the baseline does not keep (ported to Python, pg_cron jobs, RLS helpers, undecided review rows),
    per docs/port/manifest/db_objects.csv as read by build_baseline.py;
  - triggers whose function 0.3c decided python_service, python_event_handler or drop (they leave SQL with it);
  - triggers whose function is still python_or_sql_review (schema_diff_pending.txt, until task 0.3c);
  - the additions and rewrites in schema_diff.allow (users, the app schema, alembic_version).

RLS policies, roles and grants are not compared: the reference is loaded without them, and Fortknox must have
none (checked). Every function in Fortknox must be free of auth.*, request.jwt and gnubok.actor_* references.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_baseline  # noqa: E402

TOOLS = Path(__file__).resolve().parent
ALLOW = TOOLS / "schema_diff.allow"
PENDING = TOOLS / "schema_diff_pending.txt"

REF_PRELUDE = """
CREATE SCHEMA auth;
CREATE TABLE auth.users (id uuid PRIMARY KEY);
CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$ SELECT NULL::uuid $$;
CREATE FUNCTION auth.role() RETURNS text LANGUAGE sql STABLE AS $$ SELECT NULL::text $$;
CREATE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $$ SELECT NULL::jsonb $$;
CREATE SCHEMA extensions;
CREATE EXTENSION "uuid-ossp" WITH SCHEMA extensions;
CREATE EXTENSION pgcrypto WITH SCHEMA extensions;
CREATE EXTENSION vector WITH SCHEMA extensions;
CREATE EXTENSION pg_trgm WITH SCHEMA extensions;
CREATE EXTENSION btree_gist WITH SCHEMA public;
"""

OWN = "('public', 'app')"
NOT_EXTENSION = "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = {oid} AND d.deptype = 'e')"
QUERIES = {
  "relation": f"""
    SELECT 'relation ' || c.oid::regclass || ' ' || c.relkind::text FROM pg_class c
    WHERE c.relnamespace::regnamespace::text IN {OWN} AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
      AND {NOT_EXTENSION.format(oid="c.oid")}""",
  "column": f"""
    SELECT 'column ' || a.attrelid::regclass || '.' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
      || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
      || coalesce(' default ' || pg_get_expr(ad.adbin, ad.adrelid), '')
      || CASE a.attidentity WHEN 'a' THEN ' identity always' WHEN 'd' THEN ' identity by default' ELSE '' END
      || CASE a.attgenerated WHEN 's' THEN ' generated' ELSE '' END
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
    WHERE c.relnamespace::regnamespace::text IN {OWN} AND c.relkind IN ('r', 'p', 'v') AND a.attnum > 0
      AND NOT a.attisdropped AND {NOT_EXTENSION.format(oid="c.oid")}""",
  "constraint": f"""
    SELECT 'constraint ' || co.conrelid::regclass || '.' || co.conname || ' ' || pg_get_constraintdef(co.oid)
      || CASE WHEN co.condeferrable THEN ' deferrable' ELSE '' END
      || CASE WHEN co.condeferred THEN ' initially deferred' ELSE '' END
    FROM pg_constraint co WHERE co.connamespace::regnamespace::text IN {OWN} AND co.conrelid <> 0
      AND co.contype <> 't'""",
  "index": f"""
    SELECT 'index ' || pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relnamespace::regnamespace::text IN {OWN}""",
  "trigger": f"""
    SELECT 'trigger ' || t.tgrelid::regclass || '.' || t.tgname || ' ' || pg_get_triggerdef(t.oid)
    FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
    WHERE NOT t.tgisinternal AND c.relnamespace::regnamespace::text IN {OWN}""",
  "function": f"""
    SELECT 'function ' || p.oid::regprocedure || ' returns ' || pg_get_function_result(p.oid) || ' ' || l.lanname
      || CASE WHEN p.prosecdef THEN ' security definer' ELSE '' END || ' volatility ' || p.provolatile::text
      || coalesce(' set ' || array_to_string(p.proconfig, ','), '')
    FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
    WHERE p.pronamespace::regnamespace::text IN {OWN} AND {NOT_EXTENSION.format(oid="p.oid")}""",
  "view": f"""
    SELECT 'view ' || c.oid::regclass || ' ' || regexp_replace(pg_get_viewdef(c.oid), '\\s+', ' ', 'g')
    FROM pg_class c WHERE c.relkind = 'v' AND c.relnamespace::regnamespace::text IN {OWN}""",
  "extension": "SELECT 'extension ' || e.extname || ' ' || e.extnamespace::regnamespace FROM pg_extension e",
}
REF_REWRITES = [(re.compile(r"\bauth\.users\b"), "public.users"), (re.compile(r"\bauth\.uid\(\)"), "app.current_user_id()")]
FORBIDDEN = build_baseline.FORBIDDEN


def psql(db: str, sql: str) -> list[str]:
  out = subprocess.run(
    ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", "SET search_path = ''", "-c", sql],
    capture_output=True,
    text=True,
    env=os.environ,
  )
  if out.returncode != 0:
    raise SystemExit(f"psql on {db} failed: {out.stderr.strip()}")
  return [line for line in out.stdout.split("\n") if line]


def catalog(db: str, normalize: bool) -> set[str]:
  lines: set[str] = set()
  for sql in QUERIES.values():
    for line in psql(db, sql):
      if normalize:
        for pattern, new in REF_REWRITES:
          line = pattern.sub(new, line)
      lines.add(line)
  return lines


def ref_sql(out: Path) -> None:
  blocks = build_baseline.parse_dump(build_baseline.SCHEMA_SQL.read_text())
  keep = [b["sql"] for b in blocks if b["type"] not in {"POLICY", "ROW SECURITY", "SCHEMA"} and not b["name"].startswith("SCHEMA ")]
  out.write_text("SET check_function_bodies = false;\n" + REF_PRELUDE + "\n\n".join(keep) + "\n")


def load_allow() -> list[tuple[str, re.Pattern]]:
  rules = []
  for raw in ALLOW.read_text().split("\n"):
    line = raw.split("  #", 1)[0].strip()
    if not line or line.startswith("#"):
      continue
    sign, pattern = line.split(" ", 1)
    rules.append((sign, re.compile(pattern)))
  return rules


def compare(ref_db: str, new_db: str) -> int:
  analysis = build_baseline.analyse()
  pending = {line.split(" ")[0] for line in PENDING.read_text().split("\n") if line and not line.startswith("#")}
  rules = load_allow()

  ref, new = catalog(ref_db, normalize=True), catalog(new_db, normalize=False)
  failures: list[str] = []
  removed_functions: dict[str, int] = {}
  pending_seen = 0
  removed_triggers = {t.replace(" ", ".") for t in analysis.removed_triggers}
  removed_trigger_seen = 0

  for line in sorted(ref - new):
    kind, rest = line.split(" ", 1)
    if kind == "function":
      name = rest.split("(")[0].removeprefix("public.")
      if name not in analysis.keep:
        disposition = analysis.disposition.get(name, "?")
        removed_functions[disposition] = removed_functions.get(disposition, 0) + 1
        continue
    if kind == "trigger" and rest.split(" ")[0].removeprefix("public.") in removed_triggers:
      removed_trigger_seen += 1
      continue
    if kind == "trigger" and rest.split(" ")[0].removeprefix("public.") in pending:
      pending_seen += 1
      continue
    if any(sign == "-" and p.search(line) for sign, p in rules):
      continue
    failures.append(f"- {line}")
  for line in sorted(new - ref):
    if any(sign == "+" and p.search(line) for sign, p in rules):
      continue
    failures.append(f"+ {line}")

  policies = psql(new_db, "SELECT count(*) FROM pg_policy")[0]
  rls = psql(new_db, "SELECT count(*) FROM pg_class WHERE relrowsecurity")[0]
  if policies != "0" or rls != "0":
    failures.append(f"+ row level security: {policies} policies, {rls} tables with RLS enabled")
  bodies = psql(
    new_db,
    f"SELECT p.oid::regprocedure || ' ' || replace(pg_get_functiondef(p.oid), E'\\n', ' ') FROM pg_proc p "
    f"WHERE p.pronamespace::regnamespace::text IN {OWN} AND p.prokind = 'f' AND {NOT_EXTENSION.format(oid='p.oid')}",
  )
  for body in bodies:
    m = FORBIDDEN.search(body)
    if m:
      failures.append(f"+ function {body.split(' ')[0]} still reads {m.group(0)}")

  print(f"compared {len(ref)} reference and {len(new)} Fortknox catalog lines")
  print("documented removals: " + ", ".join(f"{n} {d} functions" for d, n in sorted(removed_functions.items())))
  print(f"triggers removed with their function (0.3c decisions): {removed_trigger_seen}")
  print(f"pending 0.3c: {pending_seen} triggers on undecided python_or_sql_review functions (schema_diff_pending.txt)")
  if failures:
    print(f"\n{len(failures)} undocumented differences (- only in Accounted, + only in Fortknox):")
    print("\n".join(failures))
    return 1
  print("schema diff clean")
  return 0


if __name__ == "__main__":
  if len(sys.argv) == 3 and sys.argv[1] == "ref-sql":
    ref_sql(Path(sys.argv[2]))
  elif len(sys.argv) == 4 and sys.argv[1] == "compare":
    sys.exit(compare(sys.argv[2], sys.argv[3]))
  else:
    sys.exit(__doc__)
