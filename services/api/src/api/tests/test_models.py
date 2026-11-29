"""The SQLAlchemy models against the database Alembic builds (PLAN.md section 4.1 step 7, task 0.3b).

Alembic owns the schema and the models mirror it, so every check here reads the migrated database and compares.
Models are added in batches: a table without a model must still be open (not `done`) in the port manifest, and a
table marked done (or `delta`: done at the previous Accounted pin) must have its model.
"""

import csv
import re
import warnings
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic_utils.replaceable_entity import registry as alembic_utils_registry
from api.models import Account, Company, Model, User
from api.models.base import CompanyScoped, TextEnum
from api.models.ledger import AccountNormalBalance, AccountPlanType, AccountType
from api.models.tenancy import CompanyEntityType
from pytest_mock import MockerFixture
from sqlalchemy import Column, Connection, ForeignKeyConstraint, Index, Table, UniqueConstraint, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SAWarning
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import configure_mappers

PORT = Path(__file__).resolve().parents[5] / "docs/port"
TABLES = Model.metadata.tables

DB_TABLES = """
  SELECT c.relname FROM pg_class c
  WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND NOT c.relispartition AND c.relname <> 'alembic_version'
"""
DB_COLUMNS = """
  SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attgenerated <> '', pg_get_expr(d.adbin, d.adrelid)
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
  LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
  WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(:tables) AND a.attnum > 0 AND NOT a.attisdropped
"""
DB_CONSTRAINTS = """
  SELECT c.relname, k.conname, k.contype::text, f.relname,
         ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY u(n, i) JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.n ORDER BY u.i),
         ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY u(n, i) JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = u.n ORDER BY u.i),
         k.confdeltype::text, pg_get_constraintdef(k.oid)
  FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid LEFT JOIN pg_class f ON f.oid = k.confrelid
  WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(:tables)
"""
DB_INDEXES = """
  SELECT c.relname, ic.relname, i.indisunique FROM pg_index i
  JOIN pg_class c ON c.oid = i.indrelid JOIN pg_class ic ON ic.oid = i.indexrelid
  WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(:tables)
    AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid AND k.contype IN ('p', 'u', 'x'))
"""
ON_DELETE = {"a": None, "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
VALUE_SET = re.compile(r"CHECK \(+(?:\((\w+) IS NULL\) OR \()?(\w+) = ANY \(ARRAY\[(.*?)\]\)\)+")


def _type(sql: str) -> str:
  """One spelling for a type as format_type() prints it and as the PG dialect compiles it."""
  sql = sql.lower().replace(", ", ",").replace("character varying", "varchar").replace("character(", "char(")
  return re.sub(r"\bnumeric\(", "numeric(", sql)


def _model_type(column: Column) -> str:
  return _type(column.type.compile(dialect=postgresql.dialect()))


def _table_statuses() -> dict[str, str]:
  """Each Accounted table's manifest status, a module's status overlay winning as inventory.py merges them."""
  with (PORT / "manifest/db_objects.csv").open() as f:
    status = {row["name"]: row["status"] for row in csv.DictReader(f) if row["type"] == "table"}
  for overlay in sorted((PORT / "manifest/status").glob("*.csv")):
    with overlay.open() as f:
      for row in csv.DictReader(f):
        if row.get("table") == "db_objects" and row["key"].startswith("table:") and row["key"].removeprefix("table:") in status:
          status[row["key"].removeprefix("table:")] = row["status"]
  return status


def _tables_changed_upstream(change: str) -> set[str]:
  """Tables the last re-pin found `new` or `removed` upstream (manifest/delta.csv); their platform.schema chunk
  creates or drops them."""
  path = PORT / "manifest/delta.csv"
  if not path.exists():
    return set()
  with path.open() as f:
    return {row["key"].removeprefix("table:") for row in csv.DictReader(f) if row["key"].startswith("table:") and row["change"] == change}


async def _rows(session: AsyncSession, sql: str) -> list[tuple]:
  return [tuple(r) for r in (await session.execute(text(sql), {"tables": sorted(TABLES)})).all()]


def _mapped_tables() -> Counter[str]:
  configure_mappers()
  return Counter(m.local_table.name for m in Model.registry.mappers if isinstance(m.local_table, Table))


class TestModelRegistry:
  def test_mappers_configure_and_tables_sort(self) -> None:
    # SQLAlchemy only warns about an FK cycle (add the FK to CYCLE_BREAKERS in gen_models.py) or overlapping
    # relationships; either would misorder or double-write a flush.
    with warnings.catch_warnings():
      warnings.simplefilter("error", SAWarning)
      configure_mappers()
      assert len(Model.metadata.sorted_tables) == len(TABLES)

  def test_each_table_has_one_model(self) -> None:
    twice = {t: n for t, n in _mapped_tables().items() if n > 1}
    assert not twice

  def test_company_scoped_is_exactly_the_models_with_company_id(self) -> None:
    for mapper in Model.registry.mappers:
      has_company = "company_id" in mapper.local_table.c
      assert issubclass(mapper.class_, CompanyScoped) == has_company, mapper.class_.__name__

  def test_a_value_outside_the_set_is_refused_before_the_database(self) -> None:
    column = TextEnum(CompanyEntityType)
    assert column.process_bind_param("aktiebolag", postgresql.dialect()) == "aktiebolag"
    with pytest.raises(ValueError, match="'limited' is not a valid CompanyEntityType"):
      column.process_bind_param("limited", postgresql.dialect())


@pytest.mark.asyncio
class TestModelsMatchTheDatabase:
  async def test_every_table_has_a_model_or_is_still_open(self, session: AsyncSession) -> None:
    if not (PORT / "manifest/db_objects.csv").exists():
      pytest.skip("needs the port manifest (docs/port)")
    db = {r[0] for r in await _rows(session, DB_TABLES)}
    modeled = set(_mapped_tables())
    status = _table_statuses()
    new, removed = _tables_changed_upstream("new"), _tables_changed_upstream("removed")
    assert modeled - db == set(), "models without a table"
    # users is Fortknox's own table (PLAN 4.1 step 2); the manifest lists only Accounted's. A table added upstream
    # exists once its schema chunk closed it; one dropped upstream may stay until its schema chunk removes it.
    expected = {t for t, s in status.items() if t not in new or s == "done"} - removed
    assert expected <= db - {"users"} <= expected | removed
    # A delta table was done at the previous pin, so its model exists.
    pending = {t for t in db - removed if t in status and status[t] not in ("done", "delta")}
    assert db - modeled - removed == pending, "a table without a model must be open in the manifest, and a done one must have a model"

  async def test_columns(self, session: AsyncSession) -> None:
    db: dict[str, dict[str, tuple]] = defaultdict(dict)
    for table, name, typ, notnull, generated, default in await _rows(session, DB_COLUMNS):
      db[table][name] = (_type(typ), not notnull, (generated, default))
    for name, table in TABLES.items():
      model = {}
      for c in table.columns:
        source = c.computed.sqltext if c.computed is not None else getattr(c.server_default, "arg", None)
        expr = None if source is None else str(source)
        model[c.name] = (_model_type(c), c.nullable, (c.computed is not None, expr))
      assert model == db[name], name

  async def test_primary_and_foreign_keys(self, session: AsyncSession) -> None:
    db_pk: dict[str, tuple] = {}
    db_fk: dict[str, set] = defaultdict(set)
    db_uq: dict[str, set] = defaultdict(set)
    for table, name, kind, ref, cols, ref_cols, on_delete, definition in await _rows(session, DB_CONSTRAINTS):
      if kind == "p":
        db_pk[table] = (name, tuple(cols))
      elif kind == "f" and ref in TABLES:
        # PG 15's SET NULL (column) nulls only the listed columns; the model spells it the same way.
        set_null_columns = re.search(r"ON DELETE SET NULL (\(.*?\))", definition)
        action = f"SET NULL {set_null_columns[1]}" if set_null_columns else ON_DELETE[on_delete]
        db_fk[table].add((name, tuple(cols), ref, tuple(ref_cols), action))
      elif kind == "u":
        db_uq[table].add((name, tuple(cols)))
    for name, table in TABLES.items():
      assert (table.primary_key.name, tuple(c.name for c in table.primary_key.columns)) == db_pk[name], name
      fks = {
        (fk.name, tuple(c.name for c in fk.columns), fk.referred_table.name, tuple(e.column.name for e in fk.elements), fk.ondelete)
        for fk in table.constraints
        if isinstance(fk, ForeignKeyConstraint)
      }
      assert fks == db_fk[name], name
      uqs = {(u.name, tuple(c.name for c in u.columns)) for u in table.constraints if isinstance(u, UniqueConstraint)}
      assert uqs == db_uq[name], name

  async def test_indexes(self, session: AsyncSession) -> None:
    db: dict[str, set] = defaultdict(set)
    for table, name, unique in await _rows(session, DB_INDEXES):
      db[table].add((name, unique))
    for name, table in TABLES.items():
      assert {(i.name, bool(i.unique)) for i in table.indexes if isinstance(i, Index)} == db[name], name

  async def test_autogenerate_finds_nothing_to_do(self, session: AsyncSession, mocker: MockerFixture) -> None:
    """`alembic check` after `upgrade head`, for the tables (types, keys, indexes, comments). The kept SQL
    functions and triggers are compared by count in test_db_baseline.py: alembic_utils takes minutes over all of
    them, so the full `alembic check` runs by hand (docs/port/tools/schema_diff.sh is the schema gate)."""
    # alembic_utils' comparator runs whenever it is imported, over whatever entities migrations/env.py registered
    # in this process (it does when a worker builds the template database).
    mocker.patch.object(alembic_utils_registry, "entities", return_value=[])

    def diff(connection: Connection) -> list:
      opts = {"compare_type": True, "target_metadata": Model.metadata, "include_schemas": False}
      context = MigrationContext.configure(connection, opts=opts)
      with warnings.catch_warnings():
        # pgvector's columns: SQLAlchemy cannot reflect extensions.vector, so their types are not compared.
        warnings.filterwarnings("ignore", message="Did not recognize type 'extensions.vector'", category=SAWarning)
        warnings.filterwarnings("ignore", message="Can't validate argument 'dialect_options'", category=SAWarning)
        return compare_metadata(context, Model.metadata)

    assert await (await session.connection()).run_sync(diff) == []

  async def test_enums_mirror_the_value_set_checks(self, session: AsyncSession) -> None:
    checks: dict[tuple[str, str], list[str]] = {}
    for table, _, kind, _, _, _, _, definition in await _rows(session, DB_CONSTRAINTS):
      m = VALUE_SET.fullmatch(definition) if kind == "c" else None
      values = re.findall(r"'((?:[^']|'')*)'::text", m.group(3)) if m and m.group(1) in (None, m.group(2)) else []
      # Text value sets only: a numeric set (default_vat_rate IN (0, 0.06, ...)) stays a CHECK.
      if m and values and m.group(3).count("::") == len(values):
        checks[(table, m.group(2))] = [v.replace("''", "'") for v in values]
    enums = {(t.name, c.name): [e.value for e in c.type.enum] for t in TABLES.values() for c in t.columns if isinstance(c.type, TextEnum)}
    modeled_checks = {k: v for k, v in checks.items() if k[0] in TABLES}
    assert enums == modeled_checks

  async def test_a_model_round_trips_through_the_orm(self, session: AsyncSession) -> None:
    user = User(auth0_sub=f"auth0|{uuid4()}", email="kim@example.se")
    session.add(user)
    await session.flush()
    company = Company(name="Acme AB", entity_type=CompanyEntityType.AKTIEBOLAG, created_by=user.id)
    session.add(company)
    await session.flush()
    account = Account(
      company_id=company.id,
      user_id=user.id,
      account_number="1930",
      account_name="Företagskonto",
      account_class=1,
      account_type=AccountType.ASSET,
      normal_balance="debit",
    )
    session.add(account)
    await session.flush()
    session.expunge_all()
    loaded = (await session.execute(select(Account).where(Account.id == account.id))).scalar_one()
    assert loaded.normal_balance is AccountNormalBalance.DEBIT
    assert loaded.account_number == "1930"
    assert loaded.plan_type is AccountPlanType.K1  # the server default, read back
