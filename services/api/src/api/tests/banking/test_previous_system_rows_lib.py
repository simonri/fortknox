"""Port of src/lib/transactions/__tests__/previous-system-rows.test.ts (10): find_previous_system_rows and
mark_previous_system_rows (api.transactions.previous_system_rows). The TS's filtering mock is the database here."""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.models.user import User
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.banking.previous_system_world import MigratedWorld
from api.tests.tenancy.conftest import make_company
from api.transactions import previous_system_rows
from api.transactions.previous_system_rows import (
  PreviousSystemRows,
  PreviousSystemRowsMarked,
  PreviousSystemRowsRefused,
  find_previous_system_rows,
  mark_previous_system_rows,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUTOFF = "2026-09-30"
CUTOFF_DAY = date(2026, 9, 30)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> MigratedWorld:
  return MigratedWorld(session, company, user)


async def migrated(world: MigratedWorld) -> None:
  await world.sie_import()
  await world.entry(date(2026, 5, 1))
  await world.entry(CUTOFF_DAY)


class TestFindPreviousSystemRows:
  async def test_has_no_cutoff_and_reads_no_bank_rows_for_a_company_without_a_completed_sie_import(
    self, session: AsyncSession, company: UUID, world: MigratedWorld
  ) -> None:
    await world.entry(CUTOFF_DAY)
    await world.tx(date(2026, 6, 1))
    async with statements(session) as seen:
      assert await find_previous_system_rows(session, company) == PreviousSystemRows(cutoff=None, ids=[], first_date=None, last_date=None)
    assert not any("open_bank_rows" in s for s in seen)

  async def test_takes_the_cutoff_from_the_newest_posted_imported_verifikat_not_from_later_manual_or_draft_ones(
    self, session: AsyncSession, company: UUID, world: MigratedWorld
  ) -> None:
    await world.sie_import()
    await world.entry(CUTOFF_DAY)
    await world.entry(date(2026, 10, 20), source_type="manual")
    await world.entry(date(2026, 10, 25), status="draft")
    a1 = await world.tx(CUTOFF_DAY)
    await world.tx(date(2026, 10, 10))
    found = await find_previous_system_rows(session, company)
    assert (found.cutoff, found.ids) == (CUTOFF, [a1])

  async def test_selects_the_open_rows_on_or_before_the_cutoff_that_nothing_links_and_nothing_else(
    self, session: AsyncSession, company: UUID, user: User, world: MigratedWorld
  ) -> None:
    await migrated(world)
    a3 = await world.tx(CUTOFF_DAY)
    a1 = await world.tx(date(2026, 5, 4))
    a2 = await world.tx(date(2026, 7, 31))
    await world.tx(date(2026, 10, 1))
    booked = await world.entry(date(2026, 6, 1), source_type="manual")
    await world.tx(date(2026, 6, 1), journal_entry_id=booked)
    await world.tx(date(2026, 6, 2), is_ignored=True)
    await world.tx(date(2026, 6, 3), is_business=False)
    await world.tx(date(2026, 6, 4), is_business=True)
    stale = await world.entry(date(2026, 6, 5), source_type="manual", status="reversed")
    await world.tx(date(2026, 6, 5), journal_entry_id=stale)
    for column in ("invoice_id", "supplier_invoice_id", "document_id", "receipt_id"):
      await world.tx(date(2026, 6, 6), **{column: uuid4()})
    await world.tx(date(2026, 6, 10), potential_journal_entry_id=uuid4(), potential_match_method="auto_exact", potential_match_confidence=0.9)
    # Links that book nothing (their verifikat is gone), so the view still holds the rows.
    voucher_link, customer_payment, supplier_payment = [await world.tx(date(2026, 6, 11)) for _ in range(3)]
    await world.link("transaction_voucher_links", voucher_link, journal_entry_id=stale, role="other", allocated_amount=1)
    await world.link("invoice_payments", customer_payment, invoice_id=uuid4(), payment_date=date(2026, 6, 11), amount=100, currency="SEK")
    await world.link("supplier_invoice_payments", supplier_payment, supplier_invoice_id=uuid4(), payment_date=date(2026, 6, 11), amount=100, currency="SEK")
    await world.tx(date(2026, 6, 13), company=await make_company(session, user, active=False))

    open_rows = {str(i) for i in (await session.execute(text("SELECT id FROM open_bank_rows WHERE company_id = :c"), {"c": company})).scalars()}
    assert {voucher_link, customer_payment, supplier_payment} <= open_rows
    assert await find_previous_system_rows(session, company) == PreviousSystemRows(cutoff=CUTOFF, ids=[a1, a2, a3], first_date="2026-05-04", last_date=CUTOFF)

  async def test_answers_an_empty_selection_when_every_row_before_the_cutoff_is_booked(
    self, session: AsyncSession, company: UUID, world: MigratedWorld
  ) -> None:
    await migrated(world)
    await world.tx(date(2026, 6, 1), journal_entry_id=await world.entry(date(2026, 6, 1), source_type="manual"))
    await world.tx(date(2026, 11, 2))
    assert await find_previous_system_rows(session, company) == PreviousSystemRows(cutoff=CUTOFF, ids=[], first_date=None, last_date=None)

  @pytest.mark.parametrize("table", previous_system_rows.LINK_TABLES)
  async def test_fails_when_a_link_table_cannot_be_read_the_selection_would_be_a_guess(
    self, session: AsyncSession, company: UUID, world: MigratedWorld, table: str
  ) -> None:
    await migrated(world)
    await world.tx(date(2026, 6, 1))
    async with failing_statement(session, f"FROM {table} "):
      with pytest.raises(DatabaseError, match="boom"):
        await find_previous_system_rows(session, company)


class TestMarkPreviousSystemRows:
  async def test_sets_the_ignore_flag_on_exactly_the_selected_rows_and_leaves_every_other_row_as_it_was(
    self, session: AsyncSession, company: UUID, world: MigratedWorld
  ) -> None:
    await migrated(world)
    a1, a2, after = [await world.tx(day) for day in (date(2026, 5, 4), CUTOFF_DAY, date(2026, 10, 1))]
    booked = await world.tx(date(2026, 6, 1), journal_entry_id=await world.entry(date(2026, 6, 1), source_type="manual"))
    invoice = await world.tx(date(2026, 6, 6), invoice_id=uuid4())
    async with statements(session) as seen:
      assert await mark_previous_system_rows(session, company, CUTOFF) == PreviousSystemRowsMarked(cutoff=CUTOFF, transaction_ids=[a1, a2])
    assert await world.ignored(a1, a2, after, booked, invoice) == [True, True, False, False, False]
    # The write is the ignore flag alone: no pointer, category or verifikat.
    [update] = [s for s in seen if s.lstrip().startswith("UPDATE")]
    assert update.split("WHERE")[0].split() == "UPDATE transactions SET is_ignored = true".split()

  async def test_skips_a_row_categorized_between_the_read_and_the_write(
    self, session: AsyncSession, company: UUID, world: MigratedWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await migrated(world)
    a1, a2 = await world.tx(date(2026, 5, 4)), await world.tx(date(2026, 6, 1))
    find = previous_system_rows.find_previous_system_rows

    async def then_categorized(*args: object) -> PreviousSystemRows:
      found = await find(*args)  # type: ignore[arg-type]
      assert found.ids == [a1, a2]
      await session.execute(text("UPDATE transactions SET is_business = true WHERE id = CAST(:id AS uuid)"), {"id": a2})
      return found

    monkeypatch.setattr(previous_system_rows, "find_previous_system_rows", then_categorized)
    assert await mark_previous_system_rows(session, company, CUTOFF) == PreviousSystemRowsMarked(cutoff=CUTOFF, transaction_ids=[a1])
    assert await world.ignored(a1, a2) == [True, False]

  async def test_writes_nothing_when_the_cutoff_is_not_the_one_the_person_saw(self, session: AsyncSession, company: UUID, world: MigratedWorld) -> None:
    await migrated(world)
    a1 = await world.tx(date(2026, 5, 4))
    assert await mark_previous_system_rows(session, company, "2026-08-31") == PreviousSystemRowsRefused(reason="cutoff_changed", cutoff=CUTOFF)
    assert await world.ignored(a1) == [False]

  async def test_writes_nothing_for_a_company_whose_sie_import_is_gone(self, session: AsyncSession, company: UUID, world: MigratedWorld) -> None:
    await world.entry(CUTOFF_DAY)
    a1 = await world.tx(date(2026, 5, 4))
    assert await mark_previous_system_rows(session, company, CUTOFF) == PreviousSystemRowsRefused(reason="no_import", cutoff=None)
    assert await world.ignored(a1) == [False]

  async def test_writes_in_chunks_of_100_ids(self, session: AsyncSession, company: UUID, world: MigratedWorld) -> None:
    await migrated(world)
    ids = [await world.tx(date(2026, 6, 1)) for _ in range(205)]
    async with statements(session) as seen:
      outcome = await mark_previous_system_rows(session, company, CUTOFF)
    assert outcome.ok and sorted(outcome.transaction_ids) == sorted(ids)
    assert len([s for s in seen if s.lstrip().startswith("UPDATE")]) == 3
