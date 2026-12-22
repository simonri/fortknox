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

Revision 0001_baseline holds what the inventory's own dispositions keep. Task 0.3c settles each
python_or_sql_review function with a `disposition=<d> <reason>` note in manifest/status/platform.csv (d is
sql_integrity, sql_keep, python_service, python_event_handler or drop). The functions it keeps in SQL, with
their callees and triggers, go in revision 0003_reviewed_functions
(services/api/migrations/baseline/0003_reviewed_functions.sql), so 0001 does not change. Triggers of functions
decided python_* or drop are documented removals for schema_diff.py; triggers still undecided are listed in
schema_diff_pending.txt. platform.csv is merged, not overwritten: decided rows and rows of other manifest tables
are kept as written.

Until 0.3 lands, 0003 is regenerated whenever a decision changes. Once the revisions are on master they are
frozen: later changes are new revisions, made by editing the live entity files and running
`alembic revision --autogenerate`.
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
DECISIONS = KEPT_DISPOSITIONS | {"python_service", "python_event_handler", "drop"}
DECIDED = re.compile(r"disposition=([a-z_]+)\b")
REVIEW_REVISION = "0003_reviewed_functions"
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
  # The user a service-role RPC acts for: in Fortknox the service runs with that user in the session context.
  (r"nullif\(current_setting\('gnubok\.actor_user_id', true\), ''\)::uuid", "app.current_user_id()"),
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
  # GoTrue's email_confirmed_at is Fortknox's email_verified (Auth0's verified address).
  "join_byra_team_on_allowlist_role": [("      AND u.email_confirmed_at IS NOT NULL\n", "      AND u.email_verified\n")],
  "join_byra_teams_for_user": [("    AND u.email_confirmed_at IS NOT NULL;", "    AND u.email_verified;")],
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


def read_schema_sql() -> str:
  """The dump as written: a carriage return inside a literal must not become a line feed."""
  with SCHEMA_SQL.open(newline="") as f:
    return f.read()


def rewrite(sql: str, name: str) -> str:
  for old, new in PATCHES.get(name, []):
    if sql.count(old) != 1:
      raise SystemExit(f"patch for {name} does not match exactly once: {old[:60]!r}")
    sql = sql.replace(old, new)
  for pattern, new in REWRITES:
    sql = re.sub(pattern, lambda _m, new=new: new, sql, flags=re.I)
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
  disposition: dict[str, str]  # effective: a 0.3c decision wins over the inventory's classification
  decided: dict[str, str]  # 0.3c decisions from platform.csv
  keep: set[str]  # every function kept in SQL (0001 and 0003)
  base_keep: set[str]  # the functions of 0001_baseline
  reason: dict[str, str]
  trigger_fn: dict[str, str]
  kept_triggers: set[str]  # every trigger kept (0001 and 0003)
  base_triggers: set[str]  # the triggers of 0001_baseline
  removed_triggers: set[str]  # triggers whose function was decided python_* or drop


def read_status() -> list[dict]:
  if not STATUS_CSV.exists():
    return []
  with STATUS_CSV.open() as f:
    return list(csv.DictReader(f))


def decisions(status: list[dict]) -> dict[str, str]:
  """The 0.3c decisions: function name -> disposition, from `disposition=<d>` notes in platform.csv."""
  out: dict[str, str] = {}
  for r in status:
    m = DECIDED.match(r.get("notes") or "")
    if r["table"] == "db_objects" and r["key"].startswith("function:") and m:
      if m.group(1) not in DECISIONS:
        raise SystemExit(f"{r['key']}: unknown disposition {m.group(1)!r}")
      out[r["key"].removeprefix("function:")] = m.group(1)
  return out


def analyse() -> Analysis:
  """Which functions and triggers the baseline keeps, and why each function beyond the kept dispositions is in."""
  blocks = parse_dump(read_schema_sql())
  rows = list(csv.DictReader(DB_OBJECTS.open()))
  decided = decisions(read_status())
  listed = {r["name"]: r["disposition"] for r in rows if r["type"] == "function"}
  # inventory.py writes a decision into the disposition column; 0001 is built as if it were still undecided.
  original = {n: ("python_or_sql_review" if n in decided else d) for n, d in listed.items()}
  disposition = {n: decided.get(n, d) for n, d in listed.items()}
  for n, d in decided.items():
    # The column holds an earlier decision once inventory.py has run; 0001 --check catches a decided original.
    if n in listed and listed[n] != "python_or_sql_review" and listed[n] not in DECISIONS:
      raise SystemExit(f"function:{n}: decided {d} but db_objects.csv says {listed[n]}, not python_or_sql_review")

  functions: dict[str, list[dict]] = defaultdict(list)
  for b in blocks:
    if b["type"] == "FUNCTION":
      functions[fn_name(b)].append(b)
  known = set(functions)
  reason: dict[str, str] = {}

  def close(keep: set[str]) -> set[str]:
    todo = sorted(keep)
    while todo:
      f = todo.pop(0)
      for b in functions[f]:
        for g in sorted(calls(b["sql"].split(" AS $", 1)[-1], known) - keep - {f}):
          keep.add(g)
          reason[g] = f"called by {f}"
          todo.append(g)
    return keep

  base_keep = {n for n in known if original.get(n) in KEPT_DISPOSITIONS}
  for b in blocks:
    if b["type"] in STRUCTURAL:
      for f in sorted(calls(b["sql"], known) - base_keep):
        base_keep.add(f)
        reason[f] = f"used by {b['type'].lower()} {b['name']}"
  base_keep = close(base_keep)
  keep = close(set(base_keep) | {n for n in known if disposition.get(n) in KEPT_DISPOSITIONS})

  for n in sorted(keep):
    if decided.get(n, "sql_integrity") not in KEPT_DISPOSITIONS:
      raise SystemExit(f"function:{n}: decided {decided[n]}, but kept SQL needs it ({reason.get(n)})")

  trigger_fn = {b["name"]: TRIGGER_FN.search(b["sql"]).group(1) for b in blocks if b["type"] == "TRIGGER"}
  kept_triggers = {t for t, f in trigger_fn.items() if f in keep}
  base_triggers = {t for t, f in trigger_fn.items() if f in base_keep}
  removed_triggers = {t for t, f in trigger_fn.items() if f in decided and f not in keep}

  return Analysis(blocks, rows, disposition, decided, keep, base_keep, reason, trigger_fn, kept_triggers,
                  base_triggers, removed_triggers)


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--check", action="store_true", help="fail if the generated files are out of date")
  args = parser.parse_args()

  a = analyse()
  blocks, keep, base_keep = a.blocks, a.keep, a.base_keep
  trigger_fn, kept_triggers, base_triggers = a.trigger_fn, a.kept_triggers, a.base_triggers

  baseline: list[str] = [statement("sql", "prelude", s) for s in PRELUDE]
  reviewed: list[str] = []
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
      (baseline if fn_name(b) in base_keep else reviewed).append(statement("function", fn_name(b), sql))
      live_functions["public." + fn_name(b)].append(sql)
    elif kind == "TRIGGER":
      if name not in kept_triggers:
        continue
      sql = rewrite(sql, name)
      (baseline if name in base_triggers else reviewed).append(statement("trigger", name.replace(" ", "."), sql))
      live_triggers[name.split(" ")[0]].append(sql)
    elif kind == "COMMENT":
      if name.startswith("FUNCTION ") and name.split(" ", 1)[1].split("(")[0] not in keep:
        continue
      if name.startswith("SCHEMA "):
        continue
      in_review = name.startswith("FUNCTION ") and name.split(" ", 1)[1].split("(")[0] not in base_keep
      (reviewed if in_review else baseline).append(statement("sql", name.replace(" ", "_"), rewrite(sql, name)))
    elif kind in STRUCTURAL:
      baseline.append(statement("sql", name.replace(" ", "."), rewrite(sql, name)))
    else:
      raise SystemExit(f"unhandled dump object {kind} {name}")

  seed = [statement("sql", "seed", s) for s in copy_to_inserts(SEED_SQL.read_text())]

  outputs: dict[Path, str] = {
    BASELINE_DIR / "0001_baseline.sql": baseline_header("0001_baseline") + "\n".join(baseline),
    BASELINE_DIR / "0002_reference_data.sql": baseline_header("0002_reference_data") + "\n".join(seed),
    BASELINE_DIR / f"{REVIEW_REVISION}.sql": baseline_header(REVIEW_REVISION) + "\n".join(reviewed),
  }
  for name, defs in live_functions.items():
    outputs[LIVE_DIR / "functions" / f"{name}.sql"] = "\n\n".join(d.strip().rstrip(";") + ";" for d in defs) + "\n"
  for table, defs in live_triggers.items():
    outputs[LIVE_DIR / "triggers" / f"{table}.sql"] = "\n\n".join(d.strip().rstrip(";") + ";" for d in defs) + "\n"

  omitted = sorted(t for t in trigger_fn if t not in kept_triggers and t not in a.removed_triggers)
  outputs[PENDING_TXT] = (
    "# Triggers left out of the baseline because their function is python_or_sql_review and nothing kept calls it.\n"
    "# Task 0.3c decides each; schema_diff.sh allows these to be missing until then. Generated by build_baseline.py.\n"
    + "".join(f"{t.replace(' ', '.')} {trigger_fn[t]}\n" for t in omitted)
  )
  outputs[STATUS_CSV] = status_csv(a)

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
  print(f"functions kept: {len(keep)} ({len(keep - base_keep)} in {REVIEW_REVISION}; {len(extra)} beyond "
        f"sql_integrity/sql_keep), triggers kept: {len(kept_triggers)}/{len(trigger_fn)}, removed with their "
        f"function: {len(a.removed_triggers)}, pending: {len(omitted)}")
  for f in extra:
    print(f"  {f} [{a.disposition.get(f)}] {a.reason[f]}")
  undecided = sorted(n for n, d in a.disposition.items() if d == "python_or_sql_review")
  print(f"python_or_sql_review functions still undecided: {len(undecided)}")


def baseline_header(revision: str) -> str:
  return (f"-- Statements of revision {revision}, generated by docs/port/tools/build_baseline.py from the Accounted\n"
          f"-- schema snapshot. Each statement follows a '{MARKER} <kind> <name>' line.\n\n")


def status_csv(a: Analysis) -> str:
  """platform.csv: the rows for functions and triggers this script owns, merged into the file as it stands.

  A row with a `disposition=` note is kept as written, with its status set from the decision; rows of other
  manifest tables (models, ...) are kept unchanged."""
  existing = read_status()
  by_key = {(r["table"], r["key"]): r for r in existing}
  dump_functions = {b["name"].split("(")[0] for b in a.blocks if b["type"] == "FUNCTION"}
  out: list[tuple[str, str, str, str]] = []
  for r in a.rows:
    key = r["key"]
    if r["type"] == "function":
      name = r["name"]
      if name in a.decided:
        d, prev = a.decided[name], by_key[("db_objects", key)]
        if d in KEPT_DISPOSITIONS:
          status = "done"
        elif d == "drop":
          status = "dropped"
        else:
          # The module's executor closes a python_* row once it has ported the function.
          status = prev["status"] if prev["status"] in ("done", "replaced", "dropped") else "todo"
        out.append(("db_objects", key, status, prev["notes"]))
      elif name not in dump_functions:
        out.append(("db_objects", key, "replaced", "btree_gist extension member, created by CREATE EXTENSION btree_gist"))
      elif name in a.base_keep and a.disposition[name] in KEPT_DISPOSITIONS:
        out.append(("db_objects", key, "done", "0001_baseline (alembic_utils PGFunction), auth/JWT rewritten to app.*"))
      elif name in a.keep:
        where = "0001_baseline" if name in a.base_keep else REVIEW_REVISION
        if r["disposition"] not in ("python_service", "python_job"):
          note = f"kept in {where} for now ({a.reason[name]}); disposition {r['disposition']} still to settle in 0.3c"
        else:
          # Kept SQL needs it, so it stays in SQL as well; its own port (the RPC) is still the module's.
          note = f"also kept in SQL in {where} ({a.reason[name]}); the {r['disposition']} port stays todo"
        out.append(("db_objects", key, "todo", note))
    elif r["type"] == "trigger":
      table, trigger = r["name"].split(".", 1) if "." in r["name"] else (None, r["name"])
      tkey = f"{table} {trigger}" if table else r["name"]
      fn = a.trigger_fn.get(tkey)
      if tkey in a.base_triggers:
        out.append(("db_objects", key, "done", f"0001_baseline (alembic_utils PGTrigger) -> {fn}"))
      elif tkey in a.kept_triggers:
        out.append(("db_objects", key, "done", f"{REVIEW_REVISION} (alembic_utils PGTrigger) -> {fn}"))
      elif tkey in a.removed_triggers:
        d = a.decided[fn]
        status = "dropped" if d == "drop" else "todo"
        out.append(("db_objects", key, status, f"follows {fn} (disposition={d}): not in SQL, goes with the function"))
  seen: set[tuple[str, str]] = set()
  lines = [",".join(("table", "key", "status", "notes"))]
  for row in out + [(r["table"], r["key"], r["status"], r["notes"]) for r in existing]:
    if (row[0], row[1]) in seen:
      continue
    seen.add((row[0], row[1]))
    lines.append(",".join(csv_field(v) for v in row))
  return "\n".join(lines) + "\n"


def csv_field(v: str) -> str:
  return '"' + v.replace('"', '""') + '"' if any(c in v for c in ',"\n') else v


if __name__ == "__main__":
  main()
