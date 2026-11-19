"""Port of src/lib/transactions/__tests__/migration-coverage.test.ts (5): fetch_migration_coverage_end
(api.transactions.migration_coverage), against the migrated database.

The TS's recording chain queued the arm-gate row (sie_imports) and the max row (journal_entries) and asserted the
filters it was built with. Here both are real rows: a completed sie_imports row arms the gate, and the verifikat are
posted entries with the source type and description each case needs, so each asserted filter is a row the query must
leave out. The recorded calls are the statements the session sent (`statements()`).
"""

from datetime import date
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import statements
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.migration_coverage import fetch_migration_coverage_end
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period: UUID | None = None

  async def sie_import(self, status: str = "completed", fiscal_year_end: date | None = date(2026, 12, 31)) -> None:
    await insert_row(
      self.session,
      "sie_imports",
      user_id=self.user.id,
      company_id=self.company,
      filename="export.se",
      file_hash="h" * 64,
      sie_type=4,
      status=status,
      fiscal_year_start=date(2026, 1, 1),
      fiscal_year_end=fiscal_year_end,
    )

  async def entry(self, entry_date: date, *, source_type: str = "import", description: str = "Verifikat", status: str = "posted") -> None:
    self.period = self.period or await insert_period(self.session, self.company, self.user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))
    # Triggers off: an imported verifikat carries the SIE batch identity (guard_sie_entry_provenance), which these
    # cases do not need to build.
    async with replica(self.session):
      await insert_entry(
        self.session,
        self.company,
        self.user.id,
        self.period,
        [("1930", 100, 0), ("3001", 0, 100)],
        entry_date=entry_date,
        source_type=source_type,
        description=description,
        status=status,
      )


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


class TestFetchMigrationCoverageEnd:
  async def test_returns_the_latest_imported_entry_date_for_a_migrated_company(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.sie_import()
    await world.entry(date(2026, 3, 31))
    await world.entry(date(2026, 6, 30))
    assert await fetch_migration_coverage_end(session, company) == "2026-06-30"

  async def test_returns_null_without_a_completed_sie_import_even_if_import_typed_entries_exist(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    # Arm gate: source_type='import' is accepted from API clients, so a company that never migrated must never get a
    # cutoff from such entries.
    await world.sie_import(status="failed")
    await world.entry(date(2026, 12, 31))
    async with statements(session) as seen:
      assert await fetch_migration_coverage_end(session, company) is None
    reads = [s for s in seen if "FROM " in s]
    assert len(reads) == 1 and "FROM sie_imports" in reads[0]

  async def test_returns_null_when_a_migrated_company_has_no_imported_entries(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.sie_import()
    await world.entry(date(2026, 5, 1), source_type="manual")
    assert await fetch_migration_coverage_end(session, company) is None

  async def test_arms_on_completed_imports_and_takes_the_max_over_posted_import_entries_excluding_the_omforingsverifikation(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    await world.sie_import()
    await world.entry(date(2026, 4, 30))
    # Each later row is one the filters must leave out: a draft, a manual entry, and the importer's
    # omföringsverifikation dated at fiscal year end. Without that exclusion a mid-year migration with skipped
    # vouchers would get a future cutoff again (the bug this module exists to fix). Excluded by its hardcoded
    # description prefix, NOT by voucher series: imported vouchers keep the source file's series, and real files use
    # series M.
    await world.entry(date(2026, 9, 30), status="draft")
    await world.entry(date(2026, 10, 31), source_type="manual")
    await world.entry(date(2026, 12, 31), description="Omföringsverifikation: 3 överhoppade verifikationer")
    async with statements(session) as seen:
      assert await fetch_migration_coverage_end(session, company) == "2026-04-30"
    reads = [s for s in seen if "FROM " in s]
    assert ["FROM sie_imports" in reads[0], "FROM journal_entries" in reads[1]] == [True, True]
    assert "status = 'completed'" in reads[0] and "company_id = " in reads[0]
    for fragment in ("company_id = ", "status = 'posted'", "source_type = 'import'", "NOT (description LIKE ", "ORDER BY entry_date DESC", "LIMIT 1"):
      assert fragment in reads[1], fragment
    assert "voucher_series" not in reads[1]

  async def test_never_reads_sie_imports_fiscal_year_end_as_the_cutoff(self, session: AsyncSession, company: UUID, world: World) -> None:
    # Regression guard for the original bug: the cutoff value must come from actual imported data, never the
    # #RAR-declared fiscal year. sie_imports is consulted only as the arm gate (select id).
    await world.sie_import(fiscal_year_end=date(2026, 12, 31))
    await world.entry(date(2026, 8, 15))
    async with statements(session) as seen:
      assert await fetch_migration_coverage_end(session, company) == "2026-08-15"
    selects = [s.split("FROM")[0].replace("SELECT", "").strip() for s in seen if s.lstrip().startswith("SELECT")]
    assert selects == ["id", "entry_date"]
