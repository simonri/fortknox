"""Port of tests/pg/full-archive-coverage.pg.test.ts: the anti-rot guard for the full-archive backup (BFL 7-year
retention).

The säkerhetsbackup dumps company data table by table from an explicit list, which rotted once already (salary,
assets, dimensions, articles and rot/rut never joined the dump, and three child tables were queried by a company_id
column they do not have). Every public base table with a company_id column must be classified as DUMPED, COVERED
ELSEWHERE in the archive, or EXCLUDED with a reason, so a migration adding a company-scoped table fails here until its
author decides its place in the backup.

The contract lives in lib/reports/full-archive-export.ts. Platform stubs its three lists as typed values in
api.reports.full_archive_export (RULINGS 2026-11-15 #1, pinned to the TS by
tests/parity/platform/test_parity_full_archive.py), so these guards run against the Fortknox schema now; reports
ports the archive builder around them.
"""

import pytest
import pytest_asyncio
from api.reports import full_archive_export
from api.reports.full_archive_export import MasterDataTableSpec
from api.tests.port_manifest import pending_repin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio]


def pending_schema_tables() -> set[str]:
  """Tables a platform.schema chunk still has to create, change or drop (manifest/delta.csv). The stub follows the TS
  at the Accounted pin, so until then the checks against the schema leave them out."""
  return {k.removeprefix("table:") for k in pending_repin("db_objects") if k.startswith("table:")}


def contract(*, settled: bool = True) -> tuple[list[MasterDataTableSpec], dict[str, str], dict[str, str]]:
  pending = pending_schema_tables() if settled else set()
  return (
    [t for t in full_archive_export.MASTER_DATA_DUMP_TABLES if t.name not in pending and not (t.via and t.via.parent in pending)],
    {k: v for k, v in full_archive_export.ARCHIVE_COVERED_ELSEWHERE_TABLES.items() if k not in pending},
    {k: v for k, v in full_archive_export.ARCHIVE_EXCLUDED_TABLES.items() if k not in pending},
  )


@pytest_asyncio.fixture
async def columns_by_table(session: AsyncSession) -> dict[str, set[str]]:
  rows = await session.execute(
    text("""
      SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
       WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
    """)
  )
  out: dict[str, set[str]] = {}
  for table, column in rows:
    out.setdefault(table, set()).add(column)
  return out


def company_scoped_tables(columns_by_table: dict[str, set[str]]) -> list[str]:
  return sorted(name for name, cols in columns_by_table.items() if "company_id" in cols)


class TestFullArchiveCoverageContract:
  async def test_classifies_every_company_scoped_table_new_tables_must_be_triaged(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, covered, excluded = contract(settled=False)
    dumped = {t.name for t in dump}
    pending = pending_schema_tables()
    unclassified = [t for t in company_scoped_tables(columns_by_table) if t not in dumped and t not in covered and t not in excluded and t not in pending]
    # Add each to MASTER_DATA_DUMP_TABLES, ARCHIVE_COVERED_ELSEWHERE_TABLES or ARCHIVE_EXCLUDED_TABLES (with a reason).
    assert unclassified == []

  async def test_classifies_only_tables_that_actually_exist_catches_renames_and_drops(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, covered, excluded = contract()
    all_classified = [t.name for t in dump] + list(covered) + list(excluded)
    assert [t for t in all_classified if t not in columns_by_table] == []

  async def test_keeps_the_three_classification_buckets_disjoint(self) -> None:
    dump, covered, excluded = contract(settled=False)
    seen: set[str] = set()
    duplicates: list[str] = []
    for name in [t.name for t in dump] + list(covered) + list(excluded):
      if name in seen:
        duplicates.append(name)
      seen.add(name)
    assert duplicates == []

  async def test_dumps_direct_tables_by_an_existing_company_id_column(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    # A direct dump table without a company_id column: the query would error and the backup would hold an error stub.
    assert [t.name for t in dump if not t.via and "company_id" not in columns_by_table.get(t.name, set())] == []

  async def test_pages_every_dump_table_by_an_existing_unique_key(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    broken = [f"{t.name}.{t.page_key or 'id'}" for t in dump if (t.page_key or "id") not in columns_by_table.get(t.name, set())]
    assert broken == []

  async def test_fetches_via_tables_through_a_real_parent_fk_relationship(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    for t in dump:
      if not t.via:
        continue
      child_cols = columns_by_table.get(t.name)
      assert child_cols is not None, f"via-table {t.name} does not exist"
      assert t.via.fk in child_cols, f"via-table {t.name} has no column {t.via.fk}"
      assert "company_id" not in child_cols, f"via-table {t.name} HAS a company_id column: dump it directly instead"
      assert "company_id" in columns_by_table.get(t.via.parent, set()), f"via-parent {t.via.parent} of {t.name} has no company_id column"

  async def test_denormalizes_only_parent_columns_that_exist(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    broken = [
      f"{t.via.parent}.{column}"
      for t in dump
      if t.denormalize and t.via
      for column in t.denormalize.columns
      if column not in columns_by_table.get(t.via.parent, set())
    ]
    assert broken == []

  async def test_never_denormalizes_over_a_real_child_column(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    # The export keeps the DB column and silently drops the parent value.
    collisions = [
      f"{t.name}.{t.denormalize.prefix}{column}"
      for t in dump
      if t.denormalize
      for column in t.denormalize.columns
      if f"{t.denormalize.prefix}{column}" in columns_by_table.get(t.name, set())
    ]
    assert collisions == []

  async def test_gives_every_child_of_a_multi_currency_parent_its_own_unit(self, columns_by_table: dict[str, set[str]]) -> None:
    # A child line row carries money but no currency of its own, so the unit is unrecoverable from its JSON file
    # alone. Whenever the parent has a currency column, the child dump must copy it down.
    dump, _, _ = contract()
    missing = [
      t.name for t in dump if t.via and "currency" in columns_by_table.get(t.via.parent, set()) and not (t.denormalize and "currency" in t.denormalize.columns)
    ]
    assert missing == []

  async def test_orders_every_dump_query_by_columns_that_exist(self, columns_by_table: dict[str, set[str]]) -> None:
    dump, _, _ = contract()
    assert [f"{t.name}.{t.order_by}" for t in dump if t.order_by and t.order_by not in columns_by_table.get(t.name, set())] == []

  async def test_writes_each_table_to_a_unique_file(self) -> None:
    dump, _, _ = contract(settled=False)
    files = [t.file for t in dump]
    assert len(set(files)) == len(files)
