#!/usr/bin/env python3
"""The table DDL of one platform.schema chunk (docs/port/EXECUTOR.md "Schema chunks"), as a migration statement file.

  schema_chunk.py <chunk id> <revision> [--functions <name>,...] [--late-functions <name>,...]
                  [--replace-functions <name>,...] [--views <name>,...] [--seed <table>:<key>,...]
                  [--drop-triggers <table>.<trigger>,...] [--drop-functions <name>,...] [--types <name>,...]

Reads the chunk's `table:` rows from docs/port/manifest/delta.csv and brings each table from what Fortknox's earlier
revisions created (the statement files under services/api/migrations/baseline/) to its definition in
docs/port/schema/accounted_public_schema.sql, rewritten as build_baseline.py rewrites the baseline (auth.users is
public.users, auth.uid() is app.current_user_id(); policies and RLS left out):

  - new: the table with its sequences, defaults, constraints, indexes, foreign keys and comments;
  - removed: DROP TABLE;
  - modified: ALTER TABLE for each column, CHECK, constraint, index and comment that differs.

Functions named with --functions (helpers a default, CHECK or index calls) are created before the tables, those
named with --late-functions (the chunk's own kept function rows, which may read its new tables) after them; each
also gets its live entity file under services/api/src/api/models/sql/functions/. Functions an earlier revision
created and the pin changed are named with --replace-functions: written last as `replace` statements, which the
revision applies with op.replace_entity (CREATE OR REPLACE). Within each list the functions are written in the order
given, so a LANGUAGE sql function (validated when created) can follow the function it calls. The views named with
--views (the manifest has no view rows) are created with their comments after the early functions. Triggers and seed rows are left
to their own rows, except the triggers named with --triggers (a later chunk's rows a table of this chunk cannot work
without), created last and added to services/api/src/api/models/sql/triggers/<table>.sql. A foreign key whose target
table does not exist yet at this revision (it is created by a later schema chunk) is left out and printed, so the
chunk that creates the target can add it. The triggers and functions named with --drop-triggers and --drop-functions
(removed by the pin) are dropped first and taken out of their live entity files. The composite types named with
--types (the manifest has no type rows), which a function's signature or body names, are created before the
functions. Writes
services/api/migrations/baseline/<revision>.sql.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_baseline  # noqa: E402
from build_baseline import BASELINE_DIR, PORT, parse_dump, rewrite, statement  # noqa: E402

TABLE_KINDS = {"TABLE", "SEQUENCE", "SEQUENCE OWNED BY", "DEFAULT", "CONSTRAINT", "FK CONSTRAINT", "CHECK CONSTRAINT", "INDEX", "COMMENT"}
OWNER = re.compile(
  r"^(?:CREATE TABLE|ALTER TABLE(?: ONLY)?|ALTER SEQUENCE \S+ OWNED BY|CREATE (?:UNIQUE )?INDEX \S+ ON(?: ONLY)? \S*?|"
  r"COMMENT ON TABLE|COMMENT ON COLUMN|COMMENT ON CONSTRAINT \S+ ON|COMMENT ON INDEX)\s+public\.(\w+)",
  re.S,
)
INDEX_ON = re.compile(r"\bON (?:ONLY )?public\.(\w+) ")
FK_TARGET = re.compile(r"REFERENCES public\.(\w+)\(")
ORDER = ["TABLE", "SEQUENCE", "SEQUENCE OWNED BY", "DEFAULT", "CONSTRAINT", "CHECK CONSTRAINT", "INDEX", "FK CONSTRAINT", "COMMENT"]


def owner(kind: str, sql: str) -> str | None:
  if kind == "INDEX":
    m = INDEX_ON.search(sql)
    return m.group(1) if m else None
  if kind == "SEQUENCE":
    m = re.search(r"ALTER TABLE public\.(\w+) ALTER COLUMN", sql)
    return m.group(1) if m else None
  m = OWNER.match(sql.strip())
  return m.group(1) if m else None


def head_blocks() -> dict[str, list[dict]]:
  by_table: dict[str, list[dict]] = defaultdict(list)
  seq_owner: dict[str, str] = {}
  blocks = parse_dump(build_baseline.SCHEMA_SQL.read_text())
  for b in blocks:
    if b["type"] == "SEQUENCE OWNED BY":
      m = re.search(r"ALTER SEQUENCE public\.(\w+) OWNED BY public\.(\w+)\.", b["sql"])
      seq_owner[m.group(1)] = m.group(2)
  for b in blocks:
    if b["type"] not in TABLE_KINDS:
      continue
    if b["type"] == "COMMENT" and not b["name"].split(" ")[0] in {"TABLE", "COLUMN", "CONSTRAINT", "INDEX"}:
      continue
    t = owner(b["type"], b["sql"])
    if b["type"] == "SEQUENCE" and t is None:
      t = seq_owner.get(b["name"])
    if t:
      by_table[t].append({**b, "sql": rewrite(b["sql"], b["name"])})
  return by_table


def fortknox_statements(exclude: Path) -> dict[str, list[tuple[str, str]]]:
  """(name, sql) of the table statements the earlier revisions run, per table."""
  by_table: dict[str, list[tuple[str, str]]] = defaultdict(list)
  statements = []
  for path in sorted(p for p in BASELINE_DIR.glob("*.sql") if p != exclude):
    for kind, name, sql in build_baseline_read(path):
      if kind == "sql":
        statements += [(name, one.strip().rstrip(";")) for one in re.split(r";\n(?=(?:CREATE|ALTER|COMMENT|DROP) )", sql)]
  seq_owner = dict(re.findall(r"ALTER SEQUENCE public\.(\w+) OWNED BY public\.(\w+)\.", "\n".join(s for _n, s in statements)))
  for name, one in statements:
    k = kind_of(one)
    t = owner(k, one) if k else None
    if k == "SEQUENCE" and t is None:
      t = seq_owner.get(re.match(r"CREATE SEQUENCE public\.(\w+)", one).group(1))
    if t:
      by_table[t].append((name, one))
  return by_table


def build_baseline_read(path: Path) -> list[tuple[str, str, str]]:
  text = path.read_text()
  marks = list(re.finditer(r"^-- fortknox: (\w+) (\S+)\n", text, re.M))
  return [(m.group(1), m.group(2), text[m.end() : (marks[i + 1].start() if i + 1 < len(marks) else len(text))].strip()) for i, m in enumerate(marks)]


def kind_of(sql: str) -> str | None:
  if sql.startswith("CREATE TABLE"):
    return "TABLE"
  if re.match(r"CREATE (UNIQUE )?INDEX", sql):
    return "INDEX"
  if sql.startswith("COMMENT ON"):
    return "COMMENT"
  if re.match(r"ALTER TABLE(?: ONLY)? public\.\w+\s+ADD CONSTRAINT \S+ FOREIGN KEY", sql):
    return "FK CONSTRAINT"
  if re.match(r"ALTER TABLE(?: ONLY)? public\.\w+\s+ADD CONSTRAINT", sql):
    return "CONSTRAINT"
  if re.match(r"ALTER TABLE(?: ONLY)? public\.\w+ ALTER COLUMN \S+ SET DEFAULT", sql):
    return "DEFAULT"
  if re.match(r"ALTER TABLE public\.\w+ ALTER COLUMN \S+ ADD GENERATED", sql) or sql.startswith("CREATE SEQUENCE"):
    return "SEQUENCE"
  if sql.startswith("ALTER SEQUENCE"):
    return "SEQUENCE OWNED BY"
  return None


def split_top(body: str) -> list[str]:
  out, depth, cur, quote = [], 0, "", False
  for ch in body:
    if ch == "'":
      quote = not quote
    if not quote:
      if ch == "(":
        depth += 1
      elif ch == ")":
        depth -= 1
      elif ch == "," and depth == 0:
        out.append(cur.strip())
        cur = ""
        continue
    cur += ch
  if cur.strip():
    out.append(cur.strip())
  return out


def table_items(sql: str) -> tuple[dict[str, str], dict[str, str]]:
  """Columns (name -> definition) and inline constraints (name -> definition) of a CREATE TABLE."""
  body = sql[sql.index("(") + 1 : sql.rindex(")")]
  cols, cons = {}, {}
  for item in split_top(body):
    if item.startswith("CONSTRAINT "):
      name, rest = item.removeprefix("CONSTRAINT ").split(" ", 1)
      cons[name] = rest
    else:
      name, rest = item.split(" ", 1)
      cols[name] = rest
  return cols, cons


COLUMN = re.compile(
  r"^(?P<type>.+?)(?: COLLATE (?P<collate>\S+))?(?: DEFAULT (?P<default>.+?))?(?: GENERATED ALWAYS AS \((?P<generated>.+)\) STORED)?(?P<notnull> NOT NULL)?$"
)


def parse_column(definition: str) -> dict:
  m = COLUMN.match(definition)
  if not m:
    raise SystemExit(f"cannot parse column {definition!r}")
  return m.groupdict()


def alter_columns(table: str, old: dict[str, str], new: dict[str, str]) -> list[str]:
  out = []
  t = f"public.{table}"
  for name in old:
    if name not in new:
      out.append(f"ALTER TABLE {t} DROP COLUMN {name}")
  for name, definition in new.items():
    if name not in old:
      out.append(f"ALTER TABLE {t} ADD COLUMN {name} {definition}")
      continue
    if old[name] == definition:
      continue
    a, b = parse_column(old[name]), parse_column(definition)
    if a["generated"] != b["generated"]:
      out.append(f"ALTER TABLE {t} DROP COLUMN {name}")
      out.append(f"ALTER TABLE {t} ADD COLUMN {name} {definition}")
      continue
    if a["type"] != b["type"] or a["collate"] != b["collate"]:
      collate = f" COLLATE {b['collate']}" if b["collate"] else ""
      out.append(f"ALTER TABLE {t} ALTER COLUMN {name} DROP DEFAULT" if a["default"] else "")
      out.append(f"ALTER TABLE {t} ALTER COLUMN {name} TYPE {b['type']}{collate} USING {name}::{b['type']}")
      a["default"] = None
    if a["default"] != b["default"]:
      out.append(f"ALTER TABLE {t} ALTER COLUMN {name} " + (f"SET DEFAULT {b['default']}" if b["default"] else "DROP DEFAULT"))
    if a["notnull"] != b["notnull"]:
      out.append(f"ALTER TABLE {t} ALTER COLUMN {name} " + ("SET NOT NULL" if b["notnull"] else "DROP NOT NULL"))
  return [s for s in out if s]


def key(kind: str, sql: str) -> str:
  """What identifies a non-table statement across the two sources."""
  s = norm(sql)
  if kind == "INDEX":
    return "INDEX " + re.match(r"CREATE (?:UNIQUE )?INDEX (\S+)", s).group(1)
  if kind == "COMMENT":
    return re.match(r"(COMMENT ON \w+ .+?) IS ", s, re.S).group(1)
  m = re.search(r"ADD CONSTRAINT (\S+)", s)
  if m:
    return "CONSTRAINT " + m.group(1)
  if kind == "DEFAULT":
    return "DEFAULT " + re.search(r"ALTER COLUMN (\S+)", s).group(1)
  return kind + " " + s


def drop(kind: str, k: str, table: str) -> str:
  if kind == "INDEX":
    return f"DROP INDEX public.{k.split(' ', 1)[1]}"
  if k.startswith("CONSTRAINT "):
    return f"ALTER TABLE public.{table} DROP CONSTRAINT {k.split(' ', 1)[1]}"
  if kind == "COMMENT":
    return f"{k} IS NULL"
  if kind == "DEFAULT":
    return f"ALTER TABLE public.{table} ALTER COLUMN {k.split(' ', 1)[1]} DROP DEFAULT"
  raise SystemExit(f"cannot drop {kind} {k} on {table}")


def norm(sql: str) -> str:
  return re.sub(r"\s+", " ", sql).strip().rstrip(";")


def seed(revision: str, tables: list[str]) -> None:
  """The chunk's tables' reference rows (docs/port/schema/accounted_seed_data.sql) as upserts on the key named after
  the table (`table:key`): a row that exists is brought to the head values, created_at kept."""
  keys = dict(t.split(":", 1) for t in tables)
  out = []
  for sql in build_baseline.copy_to_inserts(build_baseline.SEED_SQL.read_text()):
    table = re.match(r"INSERT INTO public\.(\w+) \((.*?)\)", sql)
    if table.group(1) not in keys:
      continue
    k = keys[table.group(1)]
    cols = [c.strip() for c in table.group(2).split(",")]
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in (k, "created_at", "updated_at"))
    out.append(statement("sql", f"seed.{table.group(1)}", f"{sql}\nON CONFLICT ({k}) DO " + (f"UPDATE SET {sets}" if sets else "NOTHING")))
  path = BASELINE_DIR / f"{revision}_seed.sql"
  header = f"-- Reference rows of revision {revision}, generated by docs/port/tools/schema_chunk.py --seed.\n\n"
  path.write_text(header + "\n".join(out))
  print(f"wrote {path.relative_to(build_baseline.REPO)}: {len(out)} tables")


def function_statements(dump: list[dict], names: list[str], kind: str = "function") -> list[str]:
  """The functions (rewritten) and their comments as statements, in the order named, and each one's live
  alembic_utils entity file."""
  out, bodies = [], defaultdict(list)
  for name in names:
    for b in dump:
      if b["type"] == "FUNCTION" and b["name"].split("(")[0] == name:
        sql = rewrite(b["sql"], name)
        out.append(statement(kind, name, sql))
        bodies[name].append(sql.strip())
  for b in dump:
    if b["type"] == "COMMENT" and b["name"].startswith("FUNCTION ") and b["name"].split(" ", 1)[1].split("(")[0] in names:
      out.append(statement("sql", b["name"].replace(" ", "_"), b["sql"]))
  for name in names:
    if name not in bodies:
      raise SystemExit(f"no function {name} in the head dump")
    (build_baseline.LIVE_DIR / "functions" / f"public.{name}.sql").write_text("\n\n".join(bodies[name]) + "\n")
  return out


def view_statements(dump: list[dict], names: list[str]) -> list[str]:
  """The views (rewritten) and their comments as statements, in the order named."""
  out = []
  for name in names:
    blocks = [b for b in dump if (b["type"] == "VIEW" and b["name"] == name) or (b["type"] == "COMMENT" and b["name"] == f"VIEW {name}")]
    if not any(b["type"] == "VIEW" for b in blocks):
      raise SystemExit(f"no view {name} in the head dump")
    out += [statement("sql", b["name"].replace(" ", "_"), rewrite(b["sql"], name)) for b in blocks]
  return out


def type_statements(dump: list[dict], names: list[str]) -> list[str]:
  """The composite types and their comments as statements, in the order named."""
  out = []
  for name in names:
    blocks = [b for b in dump if (b["type"] == "TYPE" and b["name"] == name) or (b["type"] == "COMMENT" and b["name"] == f"TYPE {name}")]
    if not any(b["type"] == "TYPE" for b in blocks):
      raise SystemExit(f"no type {name} in the head dump")
    out += [statement("sql", b["name"].replace(" ", "_"), rewrite(b["sql"], name)) for b in blocks]
  return out


def trigger_statements(dump: list[dict], names: list[str]) -> list[str]:
  """The triggers as statements, each also added to its table's live alembic_utils entity file (kept in name order)."""
  out = []
  for name in names:
    table, trigger = name.split(".", 1)
    sql = next((b["sql"] for b in dump if b["type"] == "TRIGGER" and b["name"] == f"{table} {trigger}"), None)
    if sql is None:
      raise SystemExit(f"no trigger {name} in the head dump")
    sql = rewrite(sql, trigger).strip()
    out.append(statement("trigger", trigger, sql))
    path = build_baseline.LIVE_DIR / "triggers" / f"{table}.sql"
    existing = [s.strip() for s in path.read_text().strip().split("\n\n")] if path.exists() else []
    if sql not in existing:
      existing.append(sql)
    path.write_text("\n\n".join(sorted(existing, key=lambda s: s.split()[2])) + "\n")
  return out


def drop_statements(triggers: list[str], functions: list[str]) -> list[str]:
  """DROP statements for the triggers and functions the pin removed, each also taken out of its live entity file."""
  out = []
  for name in triggers:
    table, trigger = name.split(".", 1)
    out.append(statement("sql", f"drop.{name}", f"DROP TRIGGER {trigger} ON public.{table}"))
    path = build_baseline.LIVE_DIR / "triggers" / f"{table}.sql"
    kept = [s.strip() for s in path.read_text().strip().split("\n\n") if not s.startswith(f"CREATE TRIGGER {trigger} ")]
    if kept:
      path.write_text("\n\n".join(kept) + "\n")
    else:
      path.unlink()
  for name in functions:
    out.append(statement("sql", f"drop.{name}", f"DROP FUNCTION public.{name}"))
    (build_baseline.LIVE_DIR / "functions" / f"public.{name}.sql").unlink(missing_ok=True)
  return out


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("chunk")
  parser.add_argument("revision")
  parser.add_argument("--functions", default="", help="SQL functions the tables' defaults or CHECKs call, created first")
  parser.add_argument("--late-functions", default="", help="SQL functions kept by the chunk's own rows, created after the tables they read")
  parser.add_argument("--replace-functions", default="", help="SQL functions an earlier revision created that the pin changed, replaced last")
  parser.add_argument("--views", default="", help="views kept SQL needs, created after the early functions")
  parser.add_argument("--triggers", default="", help="<table>.<trigger>,... a later chunk's triggers the chunk's tables need, created last")
  parser.add_argument("--seed", default="", help="<table>:<key>,... whose reference rows the chunk upserts")
  parser.add_argument("--drop-triggers", default="", help="<table>.<trigger>,... an earlier revision created that the pin removed, dropped first")
  parser.add_argument("--drop-functions", default="", help="functions an earlier revision created that the pin removed, dropped after the triggers")
  parser.add_argument("--types", default="", help="composite types the chunk's functions name, created before the functions")
  args = parser.parse_args()
  if args.seed:
    seed(args.revision, args.seed.split(","))
  chunk, revision = args.chunk, args.revision
  out_path = BASELINE_DIR / f"{revision}.sql"
  with (PORT / "manifest" / "delta.csv").open() as f:
    rows = [r for r in csv.DictReader(f) if r["chunk"] == chunk and r["key"].startswith("table:")]
  head = head_blocks()
  have = fortknox_statements(exclude=out_path)
  # Tables that exist at this revision: the earlier revisions' plus this chunk's new ones.
  existing = {t for t in have if any(kind_of(s) == "TABLE" for _n, s in have[t])} | {"users"}
  new_tables = {r["key"].removeprefix("table:") for r in rows if r["change"] == "new"}
  existing |= new_tables
  removed = {r["key"].removeprefix("table:") for r in rows if r["change"] == "removed"}
  existing -= removed

  phases: dict[str, list[tuple[str, str]]] = defaultdict(list)
  deferred: list[str] = []

  def add_fk(table: str, name: str, sql: str) -> None:
    target = FK_TARGET.search(sql)
    if target and target.group(1) not in existing:
      deferred.append(f"{table} {name} -> {target.group(1)}")
      return
    phases["fk"].append((name, sql))

  for r in rows:
    table, change = r["key"].removeprefix("table:"), r["change"]
    if change == "removed":
      phases["drop"].append((table, f"DROP TABLE public.{table} CASCADE"))
      continue
    blocks = sorted(head[table], key=lambda b: ORDER.index(b["type"]))
    if change == "new":
      for b in blocks:
        name = b["name"].replace(" ", ".")
        if b["type"] == "FK CONSTRAINT":
          add_fk(table, name, b["sql"])
        elif b["type"] == "COMMENT":
          phases["comment"].append((name, b["sql"]))
        elif b["type"] in ("TABLE", "SEQUENCE", "SEQUENCE OWNED BY", "DEFAULT"):
          phases["table"].append((name, b["sql"]))
        else:
          phases["constraint"].append((name, b["sql"]))
      continue
    old = have[table]
    old_table = next(s for _n, s in old if kind_of(s) == "TABLE")
    new_table = next(b["sql"] for b in blocks if b["type"] == "TABLE")
    old_cols, old_cons = table_items(old_table)
    new_cols, new_cons = table_items(new_table)
    for name in old_cons:
      if name not in new_cons or old_cons[name] != new_cons[name]:
        phases["predrop"].append((f"{table}.{name}", f"ALTER TABLE public.{table} DROP CONSTRAINT {name}"))
    for s in alter_columns(table, old_cols, new_cols):
      phases["columns"].append((table, s))
    for name, definition in new_cons.items():
      if name not in old_cons or old_cons[name] != definition:
        phases["constraint"].append((f"{table}.{name}", f"ALTER TABLE public.{table} ADD CONSTRAINT {name} {definition}"))
    old_other = {key(kind_of(s), s): (kind_of(s), s) for _n, s in old if kind_of(s) != "TABLE"}
    new_other = {key(b["type"], b["sql"]): b for b in blocks if b["type"] != "TABLE"}
    for k, (kind, s) in old_other.items():
      if k not in new_other or norm(new_other[k]["sql"]) != norm(s):
        if kind == "COMMENT" and k in new_other:
          continue
        if kind == "COMMENT" and any(k == f"COMMENT ON COLUMN public.{table}.{c}" for c in old_cols if c not in new_cols):
          continue
        phases["predrop"].append((k, drop(kind, k, table)))
    for k, b in new_other.items():
      if k in old_other and norm(old_other[k][1]) == norm(b["sql"]):
        continue
      name = b["name"].replace(" ", ".")
      if b["type"] == "FK CONSTRAINT":
        add_fk(table, name, b["sql"])
      elif b["type"] == "COMMENT":
        phases["comment"].append((name, b["sql"]))
      elif b["type"] in ("SEQUENCE", "SEQUENCE OWNED BY", "DEFAULT"):
        phases["columns"].append((name, b["sql"]))
      else:
        phases["constraint"].append((name, b["sql"]))

  # Foreign keys of tables outside the chunk into its new tables: an earlier chunk could not add them (its run
  # printed them as deferred). Added when the referencing columns exist at this revision.
  chunk_tables = {r["key"].removeprefix("table:") for r in rows}
  earlier = "\n".join(p.read_text() for p in sorted(BASELINE_DIR.glob("*.sql")) if p != out_path)
  for table, blocks in sorted(head.items()):
    if table in chunk_tables or table not in existing or table not in have:
      continue
    old_table = next((s for _n, s in have[table] if kind_of(s) == "TABLE"), None)
    old_cols = set(table_items(old_table)[0] if old_table else ()) | set(re.findall(rf"ALTER TABLE public\.{table} ADD COLUMN (\w+)", earlier))
    added = {s for _n, s in have[table]} | {s for _n, s in phases["fk"]}
    for b in blocks:
      target = FK_TARGET.search(b["sql"]) if b["type"] == "FK CONSTRAINT" else None
      if not target or target.group(1) not in new_tables or b["sql"].strip().rstrip(";") in added:
        continue
      columns = re.search(r"FOREIGN KEY \((.*?)\)", b["sql"]).group(1).split(", ")
      if all(c in old_cols for c in columns):
        phases["fk"].append((b["name"].replace(" ", "."), b["sql"]))
      else:
        deferred.append(f"{table} {b['name']} -> {target.group(1)} (column added by a later chunk)")

  lines = [
    f"-- Statements of revision {revision}: the tables of {chunk} brought to the Accounted pin, generated by",
    "-- docs/port/tools/schema_chunk.py. Each statement follows a '-- fortknox: <kind> <name>' line.",
    "",
  ]
  dump = parse_dump(build_baseline.SCHEMA_SQL.read_text())
  lines += drop_statements([t for t in args.drop_triggers.split(",") if t], [f for f in args.drop_functions.split(",") if f])
  lines += type_statements(dump, [t for t in args.types.split(",") if t])
  early = [f for f in args.functions.split(",") if f]
  late = [f for f in args.late_functions.split(",") if f]
  lines += function_statements(dump, early)
  lines += view_statements(dump, [v for v in args.views.split(",") if v])
  for phase in ("predrop", "drop", "table", "columns", "constraint", "fk", "comment"):
    for name, sql in phases[phase]:
      lines.append(statement("sql", name.replace(" ", "."), sql))
  lines += function_statements(dump, late)
  lines += function_statements(dump, [f for f in args.replace_functions.split(",") if f], kind="replace")
  lines += trigger_statements(dump, [t for t in args.triggers.split(",") if t])
  out_path.write_text("\n".join(lines))
  print(f"wrote {out_path.relative_to(build_baseline.REPO)}: {sum(len(v) for v in phases.values())} statements")
  for d in deferred:
    print(f"deferred foreign key: {d}")


if __name__ == "__main__":
  main()
