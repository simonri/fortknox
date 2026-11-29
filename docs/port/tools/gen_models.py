#!/usr/bin/env python3
"""Generate the SQLAlchemy models in services/api/src/api/models/<module>.py from a migrated database (PLAN 4.1 step 7).

Usage (from services/api, against a database built with `alembic upgrade head`):
  uv run python ../../docs/port/tools/gen_models.py --db postgresql://fortknox:fortknox@127.0.0.1:5442/<db> \
    --modules tenancy,bookkeeping

Models are done in batches (task 0.3b). Each run regenerates the group file of every module that is either named
with --modules or already has a file, so foreign keys and relationships into a newly modeled table appear on the
older side too. A table belongs to the group named by its `module` column in docs/port/manifest/db_objects.csv.

The curation lives here, not in the output: class names (CLASS_NAMES), one-to-many collections (COLLECTIONS) and the
StrEnum value sets taken from `col = ANY (ARRAY[...])` CHECKs. Once task 0.3b is complete the generated files are
edited by hand and this tool is retired, like build_baseline.py.

What a model carries: every column with its exact type, nullability, server default, generated expression and comment;
the primary key; foreign keys and many-to-one relationships to other modeled tables (a foreign key to a table that has
no model yet is left as a `# fk:` comment); unique constraints and indexes. CHECK and EXCLUDE constraints stay in the
migrations only; StrEnum mirrors the value-set CHECKs.
"""

from __future__ import annotations

import argparse
import csv
import json
import keyword
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "docs/port/manifest/db_objects.csv"
MODELS = ROOT / "services/api/src/api/models"
# Hand-written models the generator never touches; their tables can still be FK targets.
HANDWRITTEN = {"users": ("user", "User")}

CLASS_NAMES = {
  "agent_atom_registry": "AgentAtom",
  "agi_kvittenser": "AgiKvittens",
  "collection_cases": "CollectionCase",
  "company_grant_uses": "CompanyGrantUse",
  "booking_template_hidden": "BookingTemplateHidden",
  "booking_template_library": "BookingTemplate",
  "booking_template_usage": "BookingTemplateUsage",
  "chart_of_accounts": "Account",
  "company_agent_knowledge": "CompanyAgentKnowledge",
  "company_capability_config": "CompanyCapabilityConfig",
  "company_settings": "CompanySettings",
  "dimension_retag_log": "DimensionRetagLog",
  "journal_entry_no_doc_required": "JournalEntryNoDocRequired",
  "journal_entry_rattelse_log": "JournalEntryRattelseLog",
  "oauth_client_registrations": "OAuthClientRegistration",
  "oauth_flows": "OAuthFlow",
  "oauth_used_codes": "OAuthUsedCode",
}

# (parent table, attribute) -> (child table, child FK column): one-to-many collections, back-populated.
COLLECTIONS = {
  ("journal_entries", "lines"): ("journal_entry_lines", "journal_entry_id"),
  ("accrual_schedules", "installments"): ("accrual_schedule_installments", "schedule_id"),
  ("dimensions", "values"): ("dimension_values", "dimension_id"),
  ("teams", "members"): ("team_members", "team_id"),
  ("webhooks", "deliveries"): ("webhook_deliveries", "webhook_id"),
  ("assets", "depreciation_schedules"): ("depreciation_schedules", "asset_id"),
  ("employees", "benefits"): ("employee_benefits", "employee_id"),
  ("salary_runs", "employees"): ("salary_run_employees", "salary_run_id"),
  ("salary_run_employees", "line_items"): ("salary_line_items", "salary_run_employee_id"),
  ("parties", "identities"): ("party_identities", "party_id"),
  ("parties", "facts"): ("party_facts", "party_id"),
  ("bokio_supplier_completion_work", "entries"): ("bokio_supplier_completion_entries", "company_id"),
  ("invoices", "items"): ("invoice_items", "invoice_id"),
  ("invoices", "payments"): ("invoice_payments", "invoice_id"),
  ("invoice_completion_work", "entries"): ("invoice_completion_entries", "company_id"),
  ("sales_orders", "items"): ("sales_order_items", "sales_order_id"),
  ("recurring_invoice_schedules", "items"): ("recurring_invoice_schedule_items", "schedule_id"),
  ("rot_rut_payout_requests", "items"): ("rot_rut_payout_request_items", "request_id"),
  ("supplier_invoices", "items"): ("supplier_invoice_items", "supplier_invoice_id"),
  ("supplier_invoices", "payments"): ("supplier_invoice_payments", "supplier_invoice_id"),
  ("supplier_payment_batches", "items"): ("supplier_payment_batch_items", "batch_id"),
  ("document_attachments", "pages"): ("document_pages", "document_id"),
  ("receipts", "line_items"): ("receipt_line_items", "receipt_id"),
  ("migration_jobs", "chunks"): ("migration_job_chunks", "job_id"),
  ("sie_imports", "chunks"): ("sie_import_chunks", "import_id"),
  ("agent_conversations", "messages"): ("agent_messages", "conversation_id"),
  ("chat_sessions", "messages"): ("chat_messages", "session_id"),
  ("agreements", "obligations"): ("agreement_obligations", "agreement_id"),
  ("annual_report_versions", "validation_runs"): ("annual_report_validation_runs", "version_id"),
  ("peppol_deliveries", "events"): ("peppol_delivery_events", "delivery_id"),
  ("whatsapp_conversations", "messages"): ("whatsapp_messages", "conversation_id"),
}

# (table, FK column) -> many-to-one attribute, where the derived name reads badly (event_type -> event_type_type).
RELATION_NAMES = {
  ("processing_history", "event_type"): "event_type_definition",
  ("articles", "currency"): "currency_definition",
  ("sales_orders", "currency"): "currency_definition",
  # The completion ledgers key their work row by company_id, so the derived name would be `company`.
  ("bokio_supplier_completion_entries", "company_id"): "work",
  ("invoice_completion_entries", "company_id"): "work",
  # profiles.id is the user's own id (a one-to-one extension of users), so the derived name would be `id_user`.
  ("profiles", "id"): "user",
  # Composite FKs, keyed by constraint name: import_id would derive `import_ref`, schema_type `schema_type_schema`.
  "sie_import_chunks_import_id_company_id_fkey": "sie_import",
  "sie_duplicate_repair_items_import_id_company_id_fkey": "sie_import",
  "document_extractions_schema_type_schema_version_fkey": "extraction_schema",
}

# FKs that close a cycle between tables (journal_entries -> fiscal_periods -> journal_entries, invoices -> sales_orders -> invoices). They get use_alter,
# so metadata can sort the tables, and their relationships post_update, so a flush can insert both rows.
CYCLE_BREAKERS = {
  "fiscal_periods_closing_entry_id_fkey",
  "fiscal_periods_opening_balance_entry_id_fkey",
  "fiscal_periods_opening_balance_review_entry_id_fkey",
  # invoices.sales_order_id -> sales_orders.source_invoice_id -> invoices (an order made from an invoice, and back).
  "sales_orders_source_invoice_id_fkey",
  # A SIE import is created before the fiscal period and opening balance entry it books, which point back at it.
  "sie_imports_fiscal_period_id_fkey",
  "sie_imports_opening_balance_entry_id_fkey",
  # Matching links a bank transaction and a receipt or supplier invoice both ways; the link set at matching time is the
  # deferred one: the transaction's to its receipt, and the supplier invoice's to its paying transaction.
  "fk_transactions_receipt",
  "supplier_invoices_transaction_id_fkey",
  # An inbound WhatsApp message is stored before the inbox item filed from it (which points at the message); the
  # message is then linked to its item, so the message side is the deferred one.
  "whatsapp_messages_inbox_item_id_fkey",
}

ON_ACTION = {"a": None, "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}


@dataclass
class Column:
  name: str
  type: str
  notnull: bool
  default: str | None
  generated: str | None
  identity: str
  comment: str | None
  enum: str | None = None


@dataclass
class ForeignKey:
  name: str
  columns: list[str]
  ref_table: str
  ref_columns: list[str]
  ondelete: str | None
  onupdate: str | None
  deferrable: bool
  deferred: bool


@dataclass
class Table:
  name: str
  module: str
  comment: str | None
  columns: list[Column] = field(default_factory=list)
  pk_name: str = ""
  pk: list[str] = field(default_factory=list)
  fks: list[ForeignKey] = field(default_factory=list)
  uniques: list[tuple[str, list[str], bool, bool]] = field(default_factory=list)
  indexes: list[str] = field(default_factory=list)
  enums: dict[str, list[str]] = field(default_factory=dict)


def singular(word: str) -> str:
  for suffix, repl in (("ies", "y"), ("eases", "ease"), ("sses", "ss"), ("ses", "s"), ("xes", "x"), ("ches", "ch"), ("shes", "sh")):
    if word.endswith(suffix):
      return word[: -len(suffix)] + repl
  if word.endswith("s") and not word.endswith("ss"):
    return word[:-1]
  return word


def pascal(name: str) -> str:
  return "".join(p[:1].upper() + p[1:] for p in re.split(r"[_\W]+", name) if p)


def enum_name(cls: str, column: str) -> str:
  """Class name + column, without repeating a word: Account.account_type -> AccountType, not AccountAccountType."""
  last = re.findall(r"[A-Z][a-z0-9]*", cls)[-1].lower()
  if column.startswith(last + "_"):
    column = column[len(last) + 1 :]
  return f"{cls}{pascal(column)}"


def class_name(table: str) -> str:
  if table in CLASS_NAMES:
    return CLASS_NAMES[table]
  if table in HANDWRITTEN:
    return HANDWRITTEN[table][1]
  parts = table.split("_")
  parts[-1] = singular(parts[-1])
  return pascal("_".join(parts))


def member_name(value: str) -> str:
  s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
  s = re.sub(r"\W+", "_", s).strip("_").upper() or "EMPTY"
  if s[0].isdigit():
    s = "V_" + s
  return s


def attr_name(column: str) -> str:
  # `text` would shadow sqlalchemy.text, which the later columns' server defaults call in the class body.
  if column == "metadata" or keyword.iskeyword(column) or column in {"registry", "type_annotation_map", "text"}:
    return column + "_"
  return column


# ---- introspection ----


def load(db: str, modules: dict[str, str], wanted: set[str]) -> dict[str, Table]:
  conn = psycopg2.connect(db)
  cur = conn.cursor()
  tables: dict[str, Table] = {}
  cur.execute(
    """SELECT c.relname, obj_description(c.oid, 'pg_class') FROM pg_class c
       WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND c.relname = ANY(%s)""",
    (sorted(wanted),),
  )
  for name, comment in cur.fetchall():
    tables[name] = Table(name, modules[name], comment)
  missing = wanted - tables.keys()
  if missing:
    raise SystemExit(f"not in the database: {sorted(missing)}")

  cur.execute(
    """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
              CASE WHEN a.attgenerated = '' THEN pg_get_expr(d.adbin, d.adrelid) END,
              CASE WHEN a.attgenerated <> '' THEN pg_get_expr(d.adbin, d.adrelid) END,
              a.attidentity, col_description(c.oid, a.attnum)
       FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
       LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
       WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
       ORDER BY c.relname, a.attnum""",
    (sorted(wanted),),
  )
  for t, name, typ, notnull, default, generated, identity, comment in cur.fetchall():
    tables[t].columns.append(Column(name, typ, notnull, default, generated, identity, comment))

  cur.execute(
    """SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid),
              ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY u(n, i)
                    JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.n ORDER BY u.i),
              f.relname,
              ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY u(n, i)
                    JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = u.n ORDER BY u.i),
              k.confdeltype, k.confupdtype, k.condeferrable, k.condeferred
       FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid LEFT JOIN pg_class f ON f.oid = k.confrelid
       WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s)
       ORDER BY c.relname, k.conname""",
    (sorted(wanted),),
  )
  for t, name, kind, definition, cols, ref, ref_cols, deltype, updtype, deferrable, deferred in cur.fetchall():
    table = tables[t]
    if kind == "p":
      table.pk_name, table.pk = name, list(cols)
    elif kind == "f":
      ondelete = ON_ACTION[deltype]
      # ON DELETE SET NULL (col): only some of a composite key's columns are cleared.
      partial = re.search(r"ON DELETE (SET NULL|SET DEFAULT) (\([^)]*\))", definition)
      if partial:
        ondelete = f"{partial.group(1)} {partial.group(2)}"
      table.fks.append(ForeignKey(name, list(cols), ref, list(ref_cols), ondelete, ON_ACTION[updtype], deferrable, deferred))
    elif kind == "u":
      table.uniques.append((name, list(cols), "NULLS NOT DISTINCT" in definition, deferrable))
    elif kind == "c":
      m = re.fullmatch(r"CHECK \(+(?:\((\w+) IS NULL\) OR \()?(\w+) = ANY \(ARRAY\[(.*?)\]\)\)+", definition)
      if m and (m.group(1) is None or m.group(1) == m.group(2)):
        values = re.findall(r"'((?:[^']|'')*)'::text", m.group(3))
        if values and m.group(3).count("::") == len(values):
          table.enums[m.group(2)] = [v.replace("''", "'") for v in values]

  cur.execute(
    """SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i
       JOIN pg_class c ON c.oid = i.indrelid JOIN pg_class ic ON ic.oid = i.indexrelid
       WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s)
         AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid AND k.contype IN ('p', 'u', 'x'))
       ORDER BY c.relname, ic.relname""",
    (sorted(wanted),),
  )
  for t, definition in cur.fetchall():
    tables[t].indexes.append(definition)
  conn.close()
  return tables


# ---- rendering ----


def split_top(s: str) -> list[str]:
  out, depth, cur, quote = [], 0, "", False
  for ch in s:
    if ch == "'":
      quote = not quote
    elif not quote and ch == "(":
      depth += 1
    elif not quote and ch == ")":
      depth -= 1
    if ch == "," and depth == 0 and not quote:
      out.append(cur.strip())
      cur = ""
    else:
      cur += ch
  if cur.strip():
    out.append(cur.strip())
  return out


def matching_paren(s: str, start: int) -> int:
  depth, quote = 0, False
  for i in range(start, len(s)):
    ch = s[i]
    if ch == "'":
      quote = not quote
    elif not quote and ch == "(":
      depth += 1
    elif not quote and ch == ")":
      depth -= 1
      if depth == 0:
        return i
  raise ValueError(s)


def py(value: object) -> str:
  """A Python literal of a str, or a list or dict of them, in double quotes (JSON's escapes are Python's)."""
  return json.dumps(value, ensure_ascii=False)


class Imports:
  def __init__(self) -> None:
    self.names: dict[str, set[str]] = defaultdict(set)

  def add(self, module: str, *names: str) -> None:
    self.names[module].update(names)


IDENT = re.compile(r'^"?([a-z_][a-z0-9_]*)"?$')


def render_index(definition: str, imp: Imports) -> str:
  m = re.match(r"CREATE (UNIQUE )?INDEX (\S+) ON (?:ONLY )?\S+ USING (\w+) ", definition)
  assert m, definition
  unique, name, using = bool(m.group(1)), m.group(2), m.group(3)
  open_at = m.end()
  close_at = matching_paren(definition, open_at)
  elements = split_top(definition[open_at + 1 : close_at])
  rest = definition[close_at + 1 :].strip()
  include: list[str] = []
  where = None
  nulls_not_distinct = False
  if rest.startswith("INCLUDE ("):
    end = matching_paren(rest, len("INCLUDE "))
    include = [e.strip() for e in rest[len("INCLUDE (") : end].split(",")]
    rest = rest[end + 1 :].strip()
  if rest.startswith("NULLS NOT DISTINCT"):
    nulls_not_distinct = True
    rest = rest[len("NULLS NOT DISTINCT") :].strip()
  storage: dict[str, str] = {}
  if rest.startswith("WITH ("):
    end = matching_paren(rest, len("WITH "))
    storage = dict(p.strip().split("=", 1) for p in rest[len("WITH (") : end].split(","))
    rest = rest[end + 1 :].strip()
  if rest.startswith("WHERE "):
    where = rest[len("WHERE ") :]
    if where.startswith("(") and matching_paren(where, 0) == len(where) - 1:
      where = where[1:-1]
    rest = ""
  assert not rest, definition
  args = [py(name)]
  ops: dict[str, str] = {}
  for element in elements:
    parts = element.rsplit(" ", 1)
    if len(parts) == 2 and IDENT.match(parts[0]) and parts[1].endswith("_ops"):
      ops[IDENT.match(parts[0]).group(1)] = parts[1]
      element = parts[0]
    ident = IDENT.match(element)
    if ident:
      args.append(py(ident.group(1)))
    else:
      imp.add("sqlalchemy", "text")
      args.append(f"text({py(element)})")
  if unique:
    args.append("unique=True")
  if using != "btree":
    args.append(f"postgresql_using={py(using)}")
  if ops:
    args.append(f"postgresql_ops={py(ops)}")
  if include:
    args.append(f"postgresql_include={py(include)}")
  if nulls_not_distinct:
    args.append("postgresql_nulls_not_distinct=True")
  if storage:
    args.append(f"postgresql_with={py(storage)}")
  if where:
    imp.add("sqlalchemy", "text")
    args.append(f"postgresql_where=text({py(where)})")
  imp.add("sqlalchemy", "Index")
  return f"Index({', '.join(args)})"


def sa_type(col: Column, imp: Imports) -> tuple[str, str]:
  """(SQLAlchemy type expression, python annotation)."""
  t = col.type
  array = t.endswith("[]")
  base = t[:-2] if array else t
  m = re.fullmatch(r"(numeric|character varying|character|extensions\.vector)\((.*)\)", base)
  if base == "text":
    expr, ann = "Text", "str"
    imp.add("sqlalchemy", "Text")
  elif base == "uuid":
    expr, ann = "Uuid", "UUID"
    imp.add("sqlalchemy", "Uuid")
    imp.add("uuid", "UUID")
  elif base in ("timestamp with time zone", "timestamp without time zone"):
    expr = f"TIMESTAMP(timezone={base.endswith('with time zone')})"
    ann = "datetime"
    imp.add("sqlalchemy", "TIMESTAMP")
    imp.add("datetime", "datetime")
  elif base == "date":
    expr, ann = "Date", "date"
    imp.add("sqlalchemy", "Date")
    imp.add("datetime", "date")
  elif base == "time without time zone":
    expr, ann = "Time", "time"
    imp.add("sqlalchemy", "Time")
    imp.add("datetime", "time")
  elif base == "boolean":
    expr, ann = "Boolean", "bool"
    imp.add("sqlalchemy", "Boolean")
  elif base in ("integer", "smallint", "bigint"):
    expr = {"integer": "Integer", "smallint": "SmallInteger", "bigint": "BigInteger"}[base]
    ann = "int"
    imp.add("sqlalchemy", expr)
  elif base == "real":
    expr, ann = "REAL", "float"
    imp.add("sqlalchemy", "REAL")
  elif base == "double precision":
    expr, ann = "Double", "float"
    imp.add("sqlalchemy", "Double")
  elif base == "numeric":
    expr, ann = "Numeric", "Decimal"
    imp.add("sqlalchemy", "Numeric")
    imp.add("decimal", "Decimal")
  elif base == "jsonb" or base == "json":
    expr = base.upper()
    default = col.default or ""
    ann = "list[Any]" if default.startswith("'[]'") else "dict[str, Any]" if default.startswith("'{}'") else "Any"
    imp.add("sqlalchemy.dialects.postgresql", expr)
    imp.add("typing", "Any")
  elif base == "bytea":
    expr, ann = "LargeBinary", "bytes"
    imp.add("sqlalchemy", "LargeBinary")
  elif base == "tsvector":
    expr, ann = "TSVECTOR", "str"
    imp.add("sqlalchemy.dialects.postgresql", "TSVECTOR")
  elif base == "inet":
    expr, ann = "INET", "str"
    imp.add("sqlalchemy.dialects.postgresql", "INET")
  elif base == "interval":
    expr, ann = "INTERVAL", "timedelta"
    imp.add("sqlalchemy.dialects.postgresql", "INTERVAL")
    imp.add("datetime", "timedelta")
  elif m and m.group(1) == "numeric":
    expr, ann = f"Numeric({m.group(2).replace(',', ', ')})", "Decimal"
    imp.add("sqlalchemy", "Numeric")
    imp.add("decimal", "Decimal")
  elif m and m.group(1) == "character varying":
    expr, ann = f"String({m.group(2)})", "str"
    imp.add("sqlalchemy", "String")
  elif m and m.group(1) == "character":
    expr, ann = f"CHAR({m.group(2)})", "str"
    imp.add("sqlalchemy", "CHAR")
  elif m and m.group(1) == "extensions.vector":
    expr, ann = f"Vector({m.group(2)})", "str"
    imp.add("api.models.base", "Vector")
  else:
    raise SystemExit(f"no type mapping for {col.name}: {t}")
  if col.enum and not array:
    imp.add("api.models.base", "TextEnum")
    expr, ann = f"TextEnum({col.enum})", col.enum
  if array:
    imp.add("sqlalchemy", "ARRAY")
    expr, ann = f"ARRAY({expr})", f"list[{ann}]"
  return expr, ann


@dataclass
class Relation:
  attr: str
  target: str
  fk: ForeignKey
  nullable: bool
  viewonly: bool
  back: str | None = None


def render_group(module: str, group: list[Table], all_tables: dict[str, Table], owner: dict[str, tuple[str, str]], fk_targets: set[str]) -> str:
  imp = Imports()
  imp.add("sqlalchemy.orm", "Mapped", "mapped_column")
  imp.add("api.models.base", "Model")
  type_only: dict[str, set[str]] = defaultdict(set)
  enums_out: list[str] = []
  classes_out: list[str] = []

  # Collections pointing into each table, keyed by (child table, fk column).
  back_refs = {(child, col): (parent, attr) for (parent, attr), (child, col) in COLLECTIONS.items()}

  for table in sorted(group, key=lambda t: class_name(t.name)):
    cls = class_name(table.name)
    for col in table.columns:
      if col.name in table.enums:
        col.enum = enum_name(cls, col.name)
        imp.add("enum", "StrEnum")
        members = "\n".join(f"  {member_name(v)} = {py(v)}" for v in table.enums[col.name])
        enums_out.append(f"class {col.enum}(StrEnum):\n{members}")

    single_fk: dict[str, ForeignKey] = {}
    table_args: list[str] = []
    dangling: dict[str, list[str]] = defaultdict(list)
    colnames = {c.name for c in table.columns}
    for fk in table.fks:
      if fk.ref_table not in fk_targets:
        for c in fk.columns:
          dangling[c].append(f"{fk.ref_table}.{','.join(fk.ref_columns)}" + (f" ({fk.name})" if len(fk.columns) > 1 else ""))
        continue
      if len(fk.columns) == 1 and fk.columns[0] not in single_fk:
        single_fk[fk.columns[0]] = fk
      else:
        imp.add("sqlalchemy", "ForeignKeyConstraint")
        imp.add("sqlalchemy.sql.elements", "conv")
        table_args.append(
          f"ForeignKeyConstraint({py(fk.columns)}, {py([f'{fk.ref_table}.{c}' for c in fk.ref_columns])}, name=conv({py(fk.name)}){fk_options(fk)})"
        )
    relations = relations_of(table, fk_targets)
    for r in relations:
      key = (table.name, r.fk.columns[0])
      if key in back_refs and back_refs[key][0] == r.target:
        r.back = back_refs[key][1]

    for name, cols, nnd, deferrable in table.uniques:
      imp.add("sqlalchemy", "UniqueConstraint")
      imp.add("sqlalchemy.sql.elements", "conv")
      extra = ", postgresql_nulls_not_distinct=True" if nnd else ""
      extra += ", deferrable=True" if deferrable else ""
      table_args.append(f"UniqueConstraint({', '.join(py(c) for c in cols)}, name=conv({py(name)}){extra})")
    for definition in table.indexes:
      table_args.append(render_index(definition, imp))

    lines = [f"class {cls}({'CompanyScoped, ' if 'company_id' in colnames else ''}Model):"]
    if "company_id" in colnames:
      imp.add("api.models.base", "CompanyScoped")
    if table.comment:
      lines.append(f"  {docstring(table.comment)}")
      lines.append("")
    lines.append(f"  __tablename__ = {py(table.name)}")
    if table.pk_name != f"{table.name}_pkey":
      imp.add("sqlalchemy", "PrimaryKeyConstraint")
      imp.add("sqlalchemy.sql.elements", "conv")
      table_args.insert(0, f"PrimaryKeyConstraint({', '.join(py(c) for c in table.pk)}, name=conv({py(table.pk_name)}))")
    if table_args or table.comment:
      args = "".join(f"\n    {a}," for a in table_args)
      comment = f"\n    {{'comment': {py(table.comment)}}}," if table.comment else ""
      if not table_args:
        lines.append(f"  __table_args__ = {{'comment': {py(table.comment)}}}")
      else:
        lines.append(f"  __table_args__ = ({args}{comment}\n  )")
    lines.append("")

    # A column named like a datetime type (transactions.date) shadows it for the annotations after it in the class
    # body, so that class spells the type through the module.
    shadowed = colnames & {"date", "time", "datetime", "timedelta"}
    for col in table.columns:
      expr, ann = sa_type(col, imp)
      if shadowed and re.search(rf"\b({'|'.join(shadowed)})\b", ann):
        ann = re.sub(rf"\b({'|'.join(shadowed)})\b", r"dt.\1", ann)
        imp.add("import", "datetime as dt")
      args = []
      attr = attr_name(col.name)
      if attr != col.name:
        args.append(py(col.name))
      args.append(expr)
      fk = single_fk.get(col.name)
      if fk:
        imp.add("sqlalchemy", "ForeignKey")
        imp.add("sqlalchemy.sql.elements", "conv")
        args.append(f"ForeignKey({py(fk.ref_table + '.' + fk.ref_columns[0])}, name=conv({py(fk.name)}){fk_options(fk)})")
      if col.generated:
        imp.add("sqlalchemy", "Computed")
        args.append(f"Computed({py(col.generated)}, persisted=True)")
      if col.identity:
        imp.add("sqlalchemy", "Identity")
        args.append(f"Identity(always={col.identity == 'a'})")
      if col.name in table.pk:
        args.append("primary_key=True")
      args.append(f"nullable={not col.notnull}")
      if col.default is not None:
        imp.add("sqlalchemy", "text")
        args.append(f"server_default=text({py(col.default)})")
      if col.comment:
        args.append(f"comment={py(col.comment)}")
      note = f"  # fk: {'; '.join(dangling[col.name])} (no model yet)" if col.name in dangling else ""
      optional = " | None" if not col.notnull else ""
      lines.append(f"  {attr}: Mapped[{ann}{optional}] = mapped_column({', '.join(args)}){note}")

    rel_lines = []
    for r in relations:
      target_cls = class_name(r.target)
      target_module = owner[r.target][0]
      if target_module != module:
        type_only[target_module].add(target_cls)
      args = [py(target_cls)]
      if r.target == table.name:
        args.append(f"remote_side=lambda: [{target_cls}.{attr_name(r.fk.ref_columns[0])}]")
      args.append(f"foreign_keys=lambda: [{', '.join(f'{cls}.{attr_name(c)}' for c in r.fk.columns)}]")
      if r.back:
        args.append(f"back_populates={py(r.back)}")
      if r.fk.name in CYCLE_BREAKERS:
        args.append("post_update=True")
      if r.viewonly:
        args.append("viewonly=True")
      args.append('lazy="raise"')
      imp.add("sqlalchemy.orm", "relationship")
      optional = " | None" if r.nullable else ""
      rel_lines.append(f"  {r.attr}: Mapped[{target_cls}{optional}] = relationship({', '.join(args)})")
    for (parent, attr), (child, col) in COLLECTIONS.items():
      if parent != table.name or child not in all_tables:
        continue
      child_table = all_tables[child]
      child_cls = class_name(child)
      if owner[child][0] != module:
        type_only[owner[child][0]].add(child_cls)
      back = next(r for r in relations_of(child_table, fk_targets) if r.fk.columns[0] == col and r.target == parent)
      fk, rel_name = back.fk, back.attr
      viewonly = ", viewonly=True" if back.viewonly else ""
      imp.add("sqlalchemy.orm", "relationship")
      fk_cols = f"[{', '.join(f'{child_cls}.{attr_name(c)}' for c in fk.columns)}]"
      # A child in another group is imported for type checking only, so its columns are named in a string the
      # registry resolves (chat_sessions.messages, whose ChatMessage lives in platform).
      fk_arg = f"lambda: {fk_cols}" if owner[child][0] == module else py(fk_cols)
      rel_lines.append(
        f"  {attr}: Mapped[list[{child_cls}]] = relationship({py(child_cls)}, foreign_keys={fk_arg}, back_populates={py(rel_name)}{viewonly}, lazy=\"raise\")"
      )
    if rel_lines:
      lines.append("")
      lines.extend(rel_lines)
    classes_out.append("\n".join(lines))

  header = f'"""{module_doc(module)}\n\nGenerated by docs/port/tools/gen_models.py (task 0.3b); curate there until the batches are done."""\n\n'
  # Comments, defaults and index predicates are copied verbatim from the database, so some lines run long.
  imp_lines = ["# ruff: noqa: E501", "", "from __future__ import annotations", ""]
  if type_only:
    imp.add("typing", "TYPE_CHECKING")
  if "import" in imp.names:
    imp_lines.append("import datetime as dt")
  for mod in ["datetime", "decimal", "enum", "typing", "uuid"]:
    if mod in imp.names:
      imp_lines.append(f"from {mod} import {', '.join(sorted(imp.names[mod]))}")
  imp_lines.append("")
  for mod in sorted(m for m in imp.names if m.startswith("sqlalchemy")):
    imp_lines.append(f"from {mod} import {', '.join(sorted(imp.names[mod]))}")
  imp_lines.append("")
  imp_lines.append(f"from api.models.base import {', '.join(sorted(imp.names['api.models.base']))}")
  if type_only:
    imp_lines.append("")
    imp_lines.append("if TYPE_CHECKING:")
    for mod in sorted(type_only):
      imp_lines.append(f"  from api.models.{mod} import {', '.join(sorted(type_only[mod]))}")
  body = "\n\n\n".join(enums_out + classes_out)
  return header + "\n".join(imp_lines) + "\n\n\n" + body + "\n"


def relations_of(table: Table, fk_targets: set[str]) -> list[Relation]:
  """A many-to-one relationship per FK into a modeled table. Composite FKs overlap the columns of other FKs
  (company_id), so their relationships are read-only."""
  colnames = {c.name for c in table.columns}
  out: list[Relation] = []
  single = {(fk.columns[0], fk.ref_table) for fk in table.fks if len(fk.columns) == 1}
  for fk in table.fks:
    if fk.ref_table not in fk_targets:
      continue
    first = fk.columns[0]
    # A same-company composite FK beside a plain FK on the same column (sales_order_items) adds no relationship.
    if len(fk.columns) > 1 and (first, fk.ref_table) in single:
      continue
    if fk.name in RELATION_NAMES:
      base = RELATION_NAMES[fk.name]
    elif len(fk.columns) == 1 and (table.name, first) in RELATION_NAMES:
      base = RELATION_NAMES[(table.name, first)]
    elif first.endswith("_id"):
      base = first[:-3]
    elif fk.ref_table == "users":
      base = f"{first}_user"
    else:
      base = f"{first}_{singular(fk.ref_table.split('_')[-1])}"
    if base in colnames or keyword.iskeyword(base) or base == "metadata":
      base = f"{base}_ref"
    nullable = any(not next(c for c in table.columns if c.name == n).notnull for n in fk.columns)
    out.append(Relation(base, fk.ref_table, fk, nullable, len(fk.columns) > 1))
  seen: dict[str, int] = defaultdict(int)
  for r in out:
    seen[r.attr] += 1
    if seen[r.attr] > 1:
      r.attr = f"{r.attr}_{seen[r.attr]}"
  return out


def fk_options(fk: ForeignKey) -> str:
  out = ""
  if fk.ondelete:
    out += f", ondelete={py(fk.ondelete)}"
  if fk.onupdate:
    out += f", onupdate={py(fk.onupdate)}"
  if fk.deferrable:
    out += ", deferrable=True"
  if fk.deferred:
    out += ', initially="DEFERRED"'
  if fk.name in CYCLE_BREAKERS:
    out += ", use_alter=True"
  return out


def docstring(comment: str) -> str:
  text = comment.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
  return f'"""{text}"""'


MODULE_DOCS = {
  "tenancy": "Companies, their members, settings and teams (tenancy).",
  "bookkeeping": "Journal entries, fiscal periods, voucher series and booking templates (bookkeeping).",
  "ledger": "The chart of accounts, dimensions, cost centers and projects (ledger).",
  "events": "Outgoing webhooks and their deliveries (events).",
  "reconciliation": "Account reconciliations (reconciliation).",
  "onboarding": "Sandbox seeding (onboarding).",
  "platform": "Shared platform tables: activity and audit logs, operations, idempotency, currencies and exchange rates, brands, AI usage and metering (platform).",
  "salary": "Employees, salary runs, payslips, absence, vacation and AGI declarations (salary).",
  "assets": "Fixed assets and their depreciation schedules (assets).",
  "billing": "Company subscriptions and web push subscriptions (billing).",
  "parties": "Customers, suppliers, articles and the party register with its identities, facts and aliases (parties).",
  "invoicing": "Customer invoices, their items, payments, reminders and deliveries, sales orders, recurring invoices and ROT/RUT payout requests (invoicing).",
  "purchasing": "Supplier invoices and payments, payment batches, the invoice inbox, expense claims and mileage trips (purchasing).",
  "company_lookup": "Bolagsverket subscriptions and agreement acceptances (company_lookup).",
  "skatteverket": "Skatteverket API connections, tokens and the API audit log (skatteverket).",
  "banking": "Bank connections, cash accounts, bank transactions and their voucher links and payment matches (banking).",
  "documents": "Document attachments and their pages, extractions, classifications and links, receipts and inbound Peppol documents (documents).",
  "import_export": "SIE imports, chunks, account mappings and duplicate repairs, bank file imports, provider migrations and register imports (import_export).",
  "tax": "Deadlines, calendar feeds and the skattekonto with its file imports, rules and transactions (tax).",
  "integrations_core": "Extension toggles and their per-company data (integrations_core).",
  "agent": "Agents, their conversations, messages, memory and atom registry, pending operations and WhatsApp conversations (agent).",
  "auth": "Profiles and preferences, API keys, BankID identities and sessions, chat sessions and used OAuth codes (auth).",
  "closing": "Annual report profiles, versions, validation runs and submissions, and the bokslut checklist (closing).",
  "arkiv": "Agreements and their obligations, findings, graph snapshots and usage (arkiv).",
  "peppol": "Peppol access, registrations, deliveries with their events and evidence, and alerts (peppol).",
  "webshops": "Shopify, WooCommerce, Zettle and Stripe connections, Stripe payouts and events, and webshop orders (webshops).",
  "channels": "Mail connections, notifications and their settings, email change requests and the WhatsApp phone links and messages (channels).",
  "mcp": "Connector keys, connections, usage and upstream counters, Peppol submissions, MCP tasks and OAuth flows (mcp).",
}


def module_doc(module: str) -> str:
  return MODULE_DOCS.get(module, f"Models of the {module} module.")


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--db", required=True)
  parser.add_argument("--modules", default="")
  args = parser.parse_args()

  # Tables an Accounted re-pin dropped have no model (a platform.schema chunk drops them).
  with (MANIFEST.parent / "delta.csv").open() as f:
    removed = {r["key"].removeprefix("table:") for r in csv.DictReader(f) if r["key"].startswith("table:") and r["change"] == "removed"}
  modules: dict[str, str] = {}
  with MANIFEST.open() as f:
    for row in csv.DictReader(f):
      if row["type"] == "table" and row["name"] not in removed:
        modules[row["name"]] = row["module"]
  requested = {m for m in args.modules.split(",") if m}
  existing = {p.stem for p in MODELS.glob("*.py")} & set(modules.values())
  groups = requested | existing
  unknown = requested - set(modules.values())
  if unknown:
    raise SystemExit(f"unknown modules: {sorted(unknown)}")
  wanted = {t for t, m in modules.items() if m in groups}
  tables = load(args.db, modules, wanted)
  owner = {t: (tables[t].module, class_name(t)) for t in tables} | HANDWRITTEN
  fk_targets = set(tables) | set(HANDWRITTEN)
  by_module: dict[str, list[Table]] = defaultdict(list)
  for t in tables.values():
    by_module[t.module].append(t)
  written = []
  for module, group in sorted(by_module.items()):
    path = MODELS / f"{module}.py"
    path.write_text(render_group(module, group, tables, owner, fk_targets))
    written.append(path)
  # The package imports every model, so Model.metadata (Alembic's target) and the mapper registry see them all.
  exports = {"base": ["Model"]}
  for module, (stem, cls) in sorted(HANDWRITTEN.items()):
    exports.setdefault(stem, []).append(cls)
  for module, group in sorted(by_module.items()):
    exports[module] = sorted(class_name(t.name) for t in group)
  init = MODELS / "__init__.py"
  lines = [f"from .{stem} import {', '.join(names)}" for stem, names in sorted(exports.items())]
  names = sorted(n for ns in exports.values() for n in ns)
  init.write_text("\n".join(lines) + "\n\n__all__ = [\n" + "".join(f'  "{n}",\n' for n in names) + "]\n")
  written.append(init)
  subprocess.run(["ruff", "check", "-q", "--fix", *map(str, written)], check=False)
  subprocess.run(["ruff", "format", "-q", *map(str, written)], check=True)
  for path in written:
    source = path.read_text()
    if "# ruff: noqa: E501\n" in source and all(len(line) <= 160 for line in source.splitlines()):
      path.write_text(source.replace("# ruff: noqa: E501\n\n", "", 1))
  for path in written:
    print(path.relative_to(ROOT))


if __name__ == "__main__":
  main()
