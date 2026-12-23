"""Port of src/lib/transactions/__tests__/migration-coverage.test.ts (11) at f55bc8614: fetch_migration_coverage_end,
pre_migration_scan_account and fetch_open_pre_migration_rows (api.transactions.migration_coverage), against the
migrated database.

The TS's recording chain queued the arm-gate row (sie_imports) and the max row (journal_entries) and asserted the
filters it was built with. Here both are real rows: a completed sie_imports row arms the gate, and the verifikat are
posted entries with the source type and description each case needs, so each asserted filter is a row the query must
leave out. The recorded calls are the statements the session sent (`statements()`).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.migration_coverage import fetch_migration_coverage_end, fetch_open_pre_migration_rows, pre_migration_scan_account
from sqlalchemy.ext.asyncio import AsyncSession


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period: UUID | None = None

  async def sie_import(self, status: str = "completed", fiscal_year_end: date | None = date(2026, 12, 31), **job: Any) -> None:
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
      **job,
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


@pytest.mark.asyncio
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
    # Armed only by an import in place: not one being undone, not a repair row (the parametrized case below).
    assert "status = 'completed' AND (job_state IS NULL OR (job_state = 'completed' AND job_kind = 'import'))" in reads[0]
    assert "company_id = " in reads[0]
    for fragment in (
      "company_id = ",
      "status = 'posted'",
      "source_type = 'import'",
      "description NOT LIKE 'Omföringsverifikation:%'",
      "ORDER BY entry_date DESC",
      "LIMIT 1",
    ):
      assert fragment in reads[1], fragment
    assert "voucher_series" not in reads[1]

  @pytest.mark.parametrize(
    ("job_state", "job_kind", "armed"),
    [("completed", "import", True), ("undoing", "import", False), ("completed", "duplicate_repair", False)],
  )
  async def test_only_an_import_in_place_arms(self, session: AsyncSession, company: UUID, world: World, job_state: str, job_kind: str, armed: bool) -> None:
    await world.sie_import(job_state=job_state, job_kind=job_kind, job_phase="undo" if job_state == "undoing" else "finalize")
    await world.entry(date(2026, 4, 30))
    assert await fetch_migration_coverage_end(session, company) == ("2026-04-30" if armed else None)

  async def test_never_reads_sie_imports_fiscal_year_end_as_the_cutoff(self, session: AsyncSession, company: UUID, world: World) -> None:
    # Regression guard for the original bug: the cutoff value must come from actual imported data, never the
    # #RAR-declared fiscal year. sie_imports is consulted only as the arm gate (select id).
    await world.sie_import(fiscal_year_end=date(2026, 12, 31))
    await world.entry(date(2026, 8, 15))
    async with statements(session) as seen:
      assert await fetch_migration_coverage_end(session, company) == "2026-08-15"
    selects = [s.split("FROM")[0].replace("SELECT", "").strip() for s in seen if s.lstrip().startswith("SELECT")]
    assert selects == ["1", "entry_date"]


class TestPreMigrationScanAccount:
  def test_widens_every_bank_account_and_a_missing_ledger_to_the_whole_bank_range(self) -> None:
    # crm#1239: the cash account's ledger mapping is set up after the old system booked, so the movement may sit on
    # another bank account.
    for account in ("1930", "1940", "1910", "1949", None, "", "  "):
      assert pre_migration_scan_account(account) is None, account

  def test_keeps_any_other_settlement_account_exactly_itself(self) -> None:
    for account in ("1686", "2890", "1950", "19300"):
      assert pre_migration_scan_account(account) == account


@pytest.mark.asyncio
class TestFetchOpenPreMigrationRows:
  END = "2026-10-16"

  async def row(self, session: AsyncSession, company: UUID, user: User, day: date, amount: str, **columns: Any) -> str:
    async with replica(session):
      return str(await insert_transaction(session, company, user.id, tx_date=day, amount=Decimal(amount), **columns))

  async def test_reads_the_open_inbox_rows_on_or_before_the_coverage_end_in_a_stable_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    last = await self.row(session, company, user, date(2026, 10, 16), "-100")
    same_day = [await self.row(session, company, user, date(2026, 9, 18), "-27500") for _ in range(3)]
    await self.row(session, company, user, date(2026, 10, 17), "-100")
    await self.row(session, company, user, date(2026, 9, 18), "-100", is_ignored=True)
    await self.row(session, company, user, date(2026, 9, 18), "-100", is_business=True)
    await self.row(session, company, user, date(2026, 9, 18), "-100", is_business=False)
    async with statements(session) as seen:
      [group] = await fetch_open_pre_migration_rows(session, company, self.END)
    assert [r["id"] for r in group.rows] == [*sorted(same_day), last]
    # No row names a cash account: no lookup.
    assert not any("FROM cash_accounts" in s for s in seen)

  async def test_groups_the_rows_per_cash_account_with_the_ledger_scope_each_one_is_searched_in(self, session: AsyncSession, company: UUID, user: User) -> None:
    bank = await insert_cash_account(session, company, ledger_account="1940")
    card = await insert_cash_account(session, company, ledger_account="2890", kind="card")
    bank_1 = await self.row(session, company, user, date(2026, 9, 18), "-27500", cash_account_id=bank)
    on_card = await self.row(session, company, user, date(2026, 9, 20), "-199", cash_account_id=card)
    bank_2 = await self.row(session, company, user, date(2026, 9, 30), "-7874", cash_account_id=bank)
    loose = await self.row(session, company, user, date(2026, 10, 1), "-292.95")

    groups = await fetch_open_pre_migration_rows(session, company, self.END)
    assert [(g.scan_account, [r["id"] for r in g.rows]) for g in groups] == [(None, [bank_1, bank_2]), ("2890", [on_card]), (None, [loose])]
    assert groups[0].rows[0] == {
      "id": bank_1,
      "date": "2026-09-18",
      "amount": -27500,
      "currency": "SEK",
      "amount_sek": None,
      "exchange_rate": None,
    }

  async def test_returns_no_groups_without_open_rows_and_reads_no_cash_accounts(self, session: AsyncSession, company: UUID) -> None:
    async with statements(session) as seen:
      assert await fetch_open_pre_migration_rows(session, company, self.END) == []
    assert not any("FROM cash_accounts" in s for s in seen)

  async def test_raises_when_the_cash_account_lookup_fails_a_row_scope_would_be_a_guess(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await insert_cash_account(session, company)
    await self.row(session, company, user, date(2026, 9, 18), "-27500", cash_account_id=account)
    async with failing_statement(session, "FROM cash_accounts"):
      with pytest.raises(RuntimeError, match="cash account lookup failed: boom"):
        await fetch_open_pre_migration_rows(session, company, self.END)
