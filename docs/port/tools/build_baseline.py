#!/usr/bin/env python3
"""Build Fortknox's database baseline from the Accounted schema snapshot (PLAN.md section 4.1).

Usage:
  python3 docs/port/tools/build_baseline.py [--check]

Reads docs/port/schema/accounted_public_schema.sql, accounted_seed_data.sql and the function dispositions in
docs/port/manifest/db_objects.csv, and writes:

  services/api/migrations/baseline/0001_baseline.sql        the frozen statements of revision 0001_baseline
  services/api/migrations/baseline/0002_reference_data.sql  the seed as INSERTs, for revision 0002_reference_data
  services/api/src/api/models/sql/functions/*.sql            the live alembic_utils entities (autogenerate compares
  services/api/src/api/models/sql/triggers/*.sql             against these)
  docs/port/manifest/status/platform.csv                     manifest status of the functions and triggers
  docs/port/tools/schema_diff_pending.txt                    triggers left out until their function is decided

What is kept: tables, sequences, defaults, the view, every constraint, index and comment; the functions with
disposition sql_integrity or sql_keep, plus every function those (or a table default or CHECK) call; and the
triggers whose function is kept. Policies and RLS go. Supabase auth references are rewritten to the `app`
session context (REWRITES, PATCHES). The build fails if a kept object still mentions auth.*, request.jwt.* or
gnubok.actor_*.

Until 0.3 lands, the baseline is regenerated whenever a disposition changes (task 0.3c). Once revision
0001_baseline is on master it is frozen: later changes are new revisions, made by editing the live entity
files and running `alembic revision --autogenerate`.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

PORT = Path(__file__).resolve().parent.parent
REPO = PORT.parent.parent
SCHEMA_SQL = PORT / "schema" / "accounted_public_schema.sql"
SEED_SQL = PORT / "schema" / "accounted_seed_data.sql"
DB_OBJECTS = PORT / "manifest" / "db_objects.csv"
STATUS_CSV = PORT / "manifest" / "status" / "platform.csv"
PENDING_TXT = PORT / "tools" / "schema_diff_pending.txt"
API = REPO / "services" / "api"
BASELINE_DIR = API / "migrations" / "baseline"
LIVE_DIR = API / "src" / "api" / "models" / "sql"

KEPT_DISPOSITIONS = {"sql_integrity", "sql_keep"}
MARKER = "-- fortknox:"

# The session context that replaces Supabase's JWT (PLAN 4.1 step 3). Each setting is unset or '' outside a
# request, and the functions return NULL then, as auth.uid() does for a service-role caller.
APP_FUNCTIONS = [
  """CREATE FUNCTION app.current_user_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.user_id', true), '')::uuid $$;""",
  """CREATE FUNCTION app.current_company_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.company_id', true), '')::uuid $$;""",
  """CREATE FUNCTION app.actor_type() RETURNS text
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.actor_type', true), '') $$;""",
  """CREATE FUNCTION app.actor_label() RETURNS text
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.actor_label', true), '') $$;""",
]

PRELUDE = [
  "CREATE SCHEMA IF NOT EXISTS extensions",
  'CREATE EXTENSION IF NOT EXISTS "uuid-ossp" WITH SCHEMA extensions',
  "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions",
  "CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions",
  "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA extensions",
  "CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public",
  "CREATE SCHEMA app",
  """CREATE TABLE public.users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    auth0_sub text NOT NULL,
    email text,
    email_verified boolean DEFAULT false NOT NULL,
    has_password boolean DEFAULT false NOT NULL,
    timezone text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    CONSTRAINT users_pkey PRIMARY KEY (id),
    CONSTRAINT users_auth0_sub_key UNIQUE (auth0_sub)
)""",
  "COMMENT ON TABLE public.users IS 'Fortknox accounts, keyed by our own id (replaces auth.users). Erased accounts stay as tombstones: email cleared, the row kept for the foreign keys.'",
]

# The JWT role as Fortknox sees it: a request with a user is an end-user request ('authenticated'); one without
# (worker, cron, system) is Supabase's service role. Expressed through app.* only.
REQUEST_ROLE = "(CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END)"
REQUEST_CLAIMS = (
  "(CASE WHEN app.current_user_id() IS NOT NULL THEN "
  "jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END)"
)

REWRITES: list[tuple[str, str]] = [
  (r"nullif\(current_setting\('request\.jwt\.claims', true\), ''\)::jsonb", REQUEST_CLAIMS),
  (r"nullif\(current_setting\('request\.jwt\.claim\.role', true\), ''\)", REQUEST_ROLE),
  (r"nullif\(current_setting\('gnubok\.actor_type', true\), ''\)", "app.actor_type()"),
  (r"nullif\(current_setting\('gnubok\.actor_label', true\), ''\)", "app.actor_label()"),
  (r"\bauth\.uid\(\)", "app.current_user_id()"),
  (r"\bauth\.role\(\)", REQUEST_ROLE),
  (r"\bauth\.users\b", "public.users"),
]

# Function bodies that need more than a token rewrite. Each `old` must occur exactly once.
PATCHES: dict[str, list[tuple[str, str]]] = {
  "erase_user_personal_data": [
    (
      """  -- GoTrue-managed rows (header, point 5). refresh_tokens.user_id is varchar.
  IF to_regclass('auth.refresh_tokens') IS NOT NULL THEN
    EXECUTE 'DELETE FROM auth.refresh_tokens WHERE user_id = $1' USING target_user_id::text;
  END IF;

  FOREACH auth_table IN ARRAY ARRAY[
    'auth.sessions', 'auth.mfa_factors', 'auth.flow_state', 'auth.one_time_tokens', 'auth.identities'
  ] LOOP
    IF to_regclass(auth_table) IS NOT NULL THEN
      EXECUTE format('DELETE FROM %s WHERE user_id = $1', auth_table) USING target_user_id;
    END IF;
  END LOOP;

""",
      """  -- Sessions, MFA factors and identities live in Auth0; the erasure service deletes the Auth0 user.

""",
    ),
    ("DECLARE\n  auth_table text;\nBEGIN", "BEGIN"),
    (
      """  -- Only after identities are gone (header, point 5). email_change stays a
  -- string: GoTrue scans it into a non-nullable field.
  UPDATE auth.users
     SET email              = NULL,
         email_change       = '',
         raw_user_meta_data = '{}'::jsonb,
         raw_app_meta_data  = coalesce(raw_app_meta_data, '{}'::jsonb) - 'bankid_linked' - 'has_password'
   WHERE id = target_user_id;""",
      """  -- The account row stays as a tombstone for the foreign keys.
  UPDATE public.users
     SET email        = NULL,
         has_password = false
   WHERE id = target_user_id;""",
    ),
  ],
}

FORBIDDEN = re.compile(r"\bauth\.[a-z_]+|request\.jwt|gnubok\.actor_")

STRUCTURAL = {"TABLE", "SEQUENCE", "SEQUENCE OWNED BY", "DEFAULT", "VIEW", "CONSTRAINT", "FK CONSTRAINT",
              "CHECK CONSTRAINT", "INDEX"}
DROPPED = {"POLICY", "ROW SECURITY", "SCHEMA"}

HEADER = re.compile(r"^--\n-- Name: (.*?); Type: (.*?); Schema: (.*?); Owner: .*\n--\n", re.M)
CALL = re.compile(r"\b(?:public\.)?([a-z_][a-z0-9_]*)\s*\(")
LITERAL = re.compile(r"'(?:[^']|'')*'")
LINE_COMMENT = re.compile(r"--[^\n]*")
TRIGGER_FN = re.compile(r"EXECUTE (?:FUNCTION|PROCEDURE) (?:public\.)?([a-z_0-9]+)\(")


def parse_dump(text: str) -> list[dict]:
  heads = list(HEADER.finditer(text))
  blocks = []
  for i, m in enumerate(heads):
    end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
    body = text[m.end():end]
    body = "\n".join(line for line in body.split("\n") if not line.startswith(("\\restrict", "\\unrestrict")))
    body = re.sub(r"\n--\n-- PostgreSQL database dump complete\n--\s*$", "", body.strip()).strip()
    body = re.sub(r"\n*SET default_(tablespace|table_access_method) = [^;]*;", "", body).strip()
    blocks.append({"name": m.group(1), "type": m.group(2), "sql": body})
  return blocks


def calls(sql: str, known: set[str]) -> set[str]:
  """Functions a statement calls. String literals don't count, except a 'public.fn(...)' regprocedure cast."""

  def literal(m: re.Match) -> str:
    named = re.match(r"'public\.([a-z_0-9]+)\(", m.group(0))
    return f" {named.group(1)}( " if named else "''"

  cleaned = LITERAL.sub(literal, LINE_COMMENT.sub("", sql))
  return {m.group(1) for m in CALL.finditer(cleaned)} & known


def fn_name(block: dict) -> str:
  return block["name"].split("(")[0]


def rewrite(sql: str, name: str) -> str:
  for old, new in PATCHES.get(name, []):
    if sql.count(old) != 1:
      raise SystemExit(f"patch for {name} does not match exactly once: {old[:60]!r}")
    sql = sql.replace(old, new)
  for pattern, new in REWRITES:
    sql = re.sub(pattern, lambda _m, new=new: new, sql)
  leftover = FORBIDDEN.search(sql)
  if leftover:
    raise SystemExit(f"{name}: unrewritten Supabase reference {leftover.group(0)!r}")
  return sql


def copy_to_inserts(text: str) -> list[str]:
  """pg_dump COPY blocks as INSERT statements, so they run through any driver."""
  out: list[str] = []
  lines = text.split("\n")
  i = 0
  while i < len(lines):
    m = re.match(r"^COPY (\S+) \((.*)\) FROM stdin;$", lines[i])
    i += 1
    if not m:
      continue
    table, cols = m.group(1), m.group(2)
    rows = []
    while lines[i] != "\\.":
      rows.append("(" + ", ".join(copy_value(v) for v in lines[i].split("\t")) + ")")
      i += 1
    # One statement per table: a self-referencing foreign key (agent_atom_registry.parent_atom_id) is checked at
    # the end of the statement.
    out.append(f"INSERT INTO {table} ({cols}) VALUES\n" + ",\n".join(rows))
  return out


COPY_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\"}


def copy_value(raw: str) -> str:
  if raw == "\\N":
    return "NULL"
  value = re.sub(r"\\(.)", lambda m: COPY_ESCAPES.get(m.group(1), m.group(1)), raw)
  return "'" + value.replace("'", "''") + "'"


def statement(kind: str, name: str, sql: str) -> str:
  return f"{MARKER} {kind} {name}\n{sql.strip().rstrip(';')};\n"


@dataclass
class Analysis:
  blocks: list[dict]
  rows: list[dict]
  disposition: dict[str, str]
  keep: set[str]
  reason: dict[str, str]
  trigger_fn: dict[str, str]
  kept_triggers: set[str]


def analyse() -> Analysis:
  """Which functions and triggers the baseline keeps, and why each function beyond the kept dispositions is in."""
  blocks = parse_dump(SCHEMA_SQL.read_text())
  rows = list(csv.DictReader(DB_OBJECTS.open()))
  disposition = {r["name"]: r["disposition"] for r in rows if r["type"] == "function"}

  functions: dict[str, list[dict]] = defaultdict(list)
  for b in blocks:
    if b["type"] == "FUNCTION":
      functions[fn_name(b)].append(b)
  known = set(functions)

  keep = {n for n in known if disposition.get(n) in KEPT_DISPOSITIONS}
  reason: dict[str, str] = {}
  for b in blocks:
    if b["type"] in STRUCTURAL:
      for f in sorted(calls(b["sql"], known) - keep):
        keep.add(f)
        reason[f] = f"used by {b['type'].lower()} {b['name']}"
  todo = sorted(keep)
  while todo:
    f = todo.pop(0)
    for b in functions[f]:
      for g in sorted(calls(b["sql"].split(" AS $", 1)[-1], known) - keep - {f}):
        keep.add(g)
        reason[g] = f"called by {f}"
        todo.append(g)

  trigger_fn = {b["name"]: TRIGGER_FN.search(b["sql"]).group(1) for b in blocks if b["type"] == "TRIGGER"}
  kept_triggers = {t for t, f in trigger_fn.items() if f in keep}

  return Analysis(blocks, rows, disposition, keep, reason, trigger_fn, kept_triggers)


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--check", action="store_true", help="fail if the generated files are out of date")
  args = parser.parse_args()

  a = analyse()
  blocks, rows, keep, reason = a.blocks, a.rows, a.keep, a.reason
  trigger_fn, kept_triggers = a.trigger_fn, a.kept_triggers

  baseline: list[str] = [statement("sql", "prelude", s) for s in PRELUDE]
  baseline += [statement("function", re.search(r"app\.(\w+)", s).group(1), s) for s in APP_FUNCTIONS]
  live_functions: dict[str, list[str]] = defaultdict(list)
  live_triggers: dict[str, list[str]] = defaultdict(list)
  for s in APP_FUNCTIONS:
    live_functions["app." + re.search(r"app\.(\w+)", s).group(1)].append(s)

  for b in blocks:
    kind, name, sql = b["type"], b["name"], b["sql"]
    if kind in DROPPED:
      continue
    if kind == "FUNCTION":
      if fn_name(b) not in keep:
        continue
      sql = rewrite(sql, fn_name(b))
      baseline.append(statement("function", fn_name(b), sql))
      live_functions["public." + fn_name(b)].append(sql)
    elif kind == "TRIGGER":
      if name not in kept_triggers:
        continue
      sql = rewrite(sql, name)
      baseline.append(statement("trigger", name.replace(" ", "."), sql))
      live_triggers[name.split(" ")[0]].append(sql)
    elif kind == "COMMENT":
      if name.startswith("FUNCTION ") and name.split(" ", 1)[1].split("(")[0] not in keep:
        continue
      if name.startswith("SCHEMA "):
        continue
      baseline.append(statement("sql", name.replace(" ", "_"), rewrite(sql, name)))
    elif kind in STRUCTURAL:
      baseline.append(statement("sql", name.replace(" ", "."), rewrite(sql, name)))
    else:
      raise SystemExit(f"unhandled dump object {kind} {name}")

  seed = [statement("sql", "seed", s) for s in copy_to_inserts(SEED_SQL.read_text())]

  outputs: dict[Path, str] = {
    BASELINE_DIR / "0001_baseline.sql": baseline_header("0001_baseline") + "\n".join(baseline),
    BASELINE_DIR / "0002_reference_data.sql": baseline_header("0002_reference_data") + "\n".join(seed),
  }
  for name, defs in live_functions.items():
    outputs[LIVE_DIR / "functions" / f"{name}.sql"] = "\n\n".join(d.strip().rstrip(";") + ";" for d in defs) + "\n"
  for table, defs in live_triggers.items():
    outputs[LIVE_DIR / "triggers" / f"{table}.sql"] = "\n\n".join(d.strip().rstrip(";") + ";" for d in defs) + "\n"

  omitted = sorted(t for t in trigger_fn if t not in kept_triggers)
  outputs[PENDING_TXT] = (
    "# Triggers left out of the baseline because their function is python_or_sql_review and nothing kept calls it.\n"
    "# Task 0.3c decides each; schema_diff.sh allows these to be missing until then. Generated by build_baseline.py.\n"
    + "".join(f"{t.replace(' ', '.')} {trigger_fn[t]}\n" for t in omitted)
  )
  outputs[STATUS_CSV] = status_csv(rows, keep, reason, kept_triggers, trigger_fn, blocks)

  stale = []
  for path, content in outputs.items():
    if not path.exists() or path.read_text() != content:
      stale.append(path)
      if not args.check:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
  for d in (LIVE_DIR / "functions", LIVE_DIR / "triggers"):
    for f in d.glob("*.sql") if d.exists() else []:
      if f not in outputs:
        stale.append(f)
        if not args.check:
          f.unlink()
  if args.check and stale:
    sys.exit("out of date: " + ", ".join(str(p.relative_to(REPO)) for p in stale))

  extra = sorted(n for n in keep if a.disposition.get(n) not in KEPT_DISPOSITIONS)
  print(f"functions kept: {len(keep)} ({len(extra)} beyond sql_integrity/sql_keep), triggers kept: "
        f"{len(kept_triggers)}/{len(trigger_fn)}")
  for f in extra:
    print(f"  {f} [{a.disposition.get(f)}] {reason[f]}")


def baseline_header(revision: str) -> str:
  return (f"-- Statements of revision {revision}, generated by docs/port/tools/build_baseline.py from the Accounted\n"
          f"-- schema snapshot. Each statement follows a '{MARKER} <kind> <name>' line.\n\n")


def status_csv(rows, keep, reason, kept_triggers, trigger_fn, blocks) -> str:
  dump_functions = {b["name"].split("(")[0] for b in blocks if b["type"] == "FUNCTION"}
  out = [("table", "key", "status", "notes")]
  for r in rows:
    if r["type"] == "function":
      name = r["name"]
      if name not in dump_functions:
        out.append(("db_objects", r["key"], "replaced", "btree_gist extension member, created by CREATE EXTENSION btree_gist"))
      elif name in keep and r["disposition"] in KEPT_DISPOSITIONS:
        out.append(("db_objects", r["key"], "done", "0001_baseline (alembic_utils PGFunction), auth/JWT rewritten to app.*"))
      elif name in keep:
        note = f"kept in 0001_baseline for now ({reason[name]}); disposition {r['disposition']} still to settle in 0.3c"
        out.append(("db_objects", r["key"], "todo", note))
    elif r["type"] == "trigger":
      table, trigger = r["name"].split(".", 1) if "." in r["name"] else (None, r["name"])
      key = f"{table} {trigger}" if table else r["name"]
      if key in kept_triggers:
        out.append(("db_objects", r["key"], "done", f"0001_baseline (alembic_utils PGTrigger) -> {trigger_fn[key]}"))
  lines = []
  for row in out:
    lines.append(",".join(csv_field(v) for v in row))
  return "\n".join(lines) + "\n"


def csv_field(v: str) -> str:
  return '"' + v.replace('"', '""') + '"' if any(c in v for c in ',"\n') else v


if __name__ == "__main__":
  main()
