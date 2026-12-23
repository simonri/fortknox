"""Port of tests/pg/delete-last-voucher-correction-pointers.pg.test.ts (20261126233000): deleting a correction hands the
pointer of the record it books back to the corrected original.

correct_entry leaves the original A1 reversed by the storno A2, the correction A3 posted with correction_of_id = A1, and
the pointer of each record the verifikat books moved to A3: the invoice, the supplier invoice, the inbox item it was
booked from and the utlägg. The undo deletes A3 as the last voucher and then A2, which posts A1 again. Before the
migration the pointers went NULL with A3 (ON DELETE SET NULL) and the utlägg was removed with it.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from api.tests.bookkeeping.voucher_chain import correction_of, delete_last, status_of, storno_of
from api.tests.fixtures.kontantmetod_carry import CashCompany, insert_customer_invoice, insert_supplier_invoice, seed_cash_company
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class CorrectedChain:
  company: CashCompany
  original_id: UUID
  storno_id: UUID
  correction_id: UUID

  async def statuses(self, session: AsyncSession) -> tuple[str | None, str | None, str | None]:
    """(original, storno, correction)"""
    return (await status_of(session, self.original_id), await status_of(session, self.storno_id), await status_of(session, self.correction_id))


async def corrected_verifikat(session: AsyncSession) -> CorrectedChain:
  """A1 reversed by storno A2, correction A3 of A1 posted: A3 is the last voucher in the series."""
  company = await seed_cash_company(session, "accrual")
  s = company.seeded
  original_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  storno_id = await storno_of(session, s, original_id, 2)
  correction_id = await correction_of(session, s, original_id, 3, (Line("1930", debit_amount=900), Line("3001", credit_amount=900)))
  return CorrectedChain(company, original_id, storno_id, correction_id)


@dataclass(frozen=True, slots=True)
class BookedRecord:
  """A record that names the verifikat that books it, and where it keeps that pointer."""

  name: str
  table: str
  column: str
  insert: Callable[[AsyncSession, CashCompany], Awaitable[UUID]]

  async def seed(self, session: AsyncSession, company: CashCompany, entry_id: UUID) -> UUID:
    record_id = await self.insert(session, company)
    await session.execute(text(f"UPDATE {self.table} SET {self.column} = :entry WHERE id = :id"), {"entry": entry_id, "id": record_id})
    return record_id

  async def pointer(self, session: AsyncSession, record_id: UUID) -> UUID | None:
    """The record's verifikat pointer; fails when the row is gone."""
    return (await session.execute(text(f"SELECT {self.column} FROM {self.table} WHERE id = :id"), {"id": record_id})).scalar_one()


async def insert_inbox_item(session: AsyncSession, company: CashCompany) -> UUID:
  return await scalar(
    session,
    "INSERT INTO invoice_inbox_items (company_id, user_id, source, status) VALUES (:c, :u, 'upload', 'received') RETURNING id",
    c=company.company_id,
    u=company.user_id,
  )


async def insert_claim(session: AsyncSession, company: CashCompany) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account)
      VALUES (:id, :c, :u, 'Owner', 'Receipt', CURRENT_DATE - 10, 40, 0, '5410')
    """),
    {"id": claim_id, "c": company.company_id, "u": company.user_id},
  )
  return claim_id


BOOKED_RECORDS = (
  BookedRecord("customer_invoice", "invoices", "journal_entry_id", insert_customer_invoice),
  BookedRecord("supplier_invoice", "supplier_invoices", "registration_journal_entry_id", insert_supplier_invoice),
  BookedRecord("inbox_item", "invoice_inbox_items", "created_journal_entry_id", insert_inbox_item),
  BookedRecord("utlagg", "expense_claims", "journal_entry_id", insert_claim),
)


@pytest.mark.parametrize("record", BOOKED_RECORDS, ids=lambda r: r.name)
class TestDeletingACorrectionOfTheVerifikatThatBooksARecord:
  async def test_returns_the_pointer_to_the_original_and_keeps_the_record(self, session: AsyncSession, record: BookedRecord) -> None:
    chain = await corrected_verifikat(session)
    record_id = await record.seed(session, chain.company, chain.correction_id)

    await delete_last(session, chain.company.seeded, chain.correction_id)

    assert await record.pointer(session, record_id) == chain.original_id
    assert await chain.statuses(session) == ("reversed", "posted", None)

  async def test_still_names_the_original_once_the_storno_is_deleted_too_and_the_original_is_posted_again(
    self, session: AsyncSession, record: BookedRecord
  ) -> None:
    chain = await corrected_verifikat(session)
    record_id = await record.seed(session, chain.company, chain.correction_id)

    await delete_last(session, chain.company.seeded, chain.correction_id)
    await delete_last(session, chain.company.seeded, chain.storno_id)

    assert await record.pointer(session, record_id) == chain.original_id
    assert await chain.statuses(session) == ("posted", None, None)


async def test_a_correction_with_no_record_behind_it_deletes_as_before_and_leaves_pointers_on_the_original_alone(session: AsyncSession) -> None:
  chain = await corrected_verifikat(session)
  # Nothing names the correction: every pointer is still on the original.
  seeded = [(record, await record.seed(session, chain.company, chain.original_id)) for record in BOOKED_RECORDS]

  deleted = await delete_last(session, chain.company.seeded, chain.correction_id)

  assert deleted["deleted"] is True
  assert [await record.pointer(session, record_id) for record, record_id in seeded] == [chain.original_id] * 4
  assert await chain.statuses(session) == ("reversed", "posted", None)
