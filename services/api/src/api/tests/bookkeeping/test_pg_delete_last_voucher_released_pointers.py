"""Port of tests/pg/delete-last-voucher-released-pointers.pg.test.ts (20261127180000): deleting a storno or a correction
as the last voucher in its series puts back the register pointer its posting released or moved.

1. A correction a tax account row moved to hands the row back to the original.
2. A storno of a tax account booking (source_type 'tax_account' or 'system', source_id = the row) whose row
   reverse_entry released: the original is posted again and the row names it again, its proposal cleared.
3. A storno of a supplier invoice registration whose pointer the reversal hook cleared: the invoice names it again.

Each is named in the audit snapshot's register_effects. Left as they are: a tax row linked elsewhere or ignored since, an
invoice booked on another verifikat since, a retired ('reversed') invoice, another company's rows, the rows a storno of
another source type names, and a system verifikat with no tax row behind it.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.voucher_chain import correction_of, delete_last, register_effects, status_of, storno_of
from api.tests.fixtures.kontantmetod_carry import CashCompany, insert_supplier_invoice, seed_cash_company, supplier_invoice_link
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TAX_LINES = (Line("2510", debit_amount=1000), Line("1630", credit_amount=1000))
REGISTRATION_LINES = (Line("4010", debit_amount=400), Line("2641", debit_amount=100), Line("2440", credit_amount=500))

OPEN_ROW = {"journal_entry_id": None, "is_ignored": False, "suggested_journal_entry_id": None, "suggested_at": None}
BASE_EFFECTS = {"removed_expense_claim_ids", "removed_supplier_payments", "reverted_supplier_invoice_ids"}


async def insert_tax_row(session: AsyncSession, company_id: UUID) -> UUID:
  """A settled Skatteverket event as the sync writes it: unlinked, not ignored, no proposal."""
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status)
      VALUES (:id, :c, :key, '2026-06-01', 'Debiterad preliminärskatt', -1000, 'booked')
    """),
    {"id": row_id, "c": company_id, "key": f"pg-real-{row_id}"},
  )
  return row_id


async def set_tax_row_pointer(session: AsyncSession, row_id: UUID, entry_id: UUID | None) -> None:
  await session.execute(text("UPDATE skattekonto_transactions SET journal_entry_id = :entry WHERE id = :id"), {"id": row_id, "entry": entry_id})


async def tax_row_state(session: AsyncSession, row_id: UUID) -> dict[str, Any]:
  [row] = await rows(
    session,
    "SELECT journal_entry_id, is_ignored, suggested_journal_entry_id, suggested_at FROM skattekonto_transactions WHERE id = :id",
    id=row_id,
  )
  return row


async def tax_row_pointer(session: AsyncSession, row_id: UUID) -> UUID | None:
  return (await tax_row_state(session, row_id))["journal_entry_id"]


async def set_registration_pointer(session: AsyncSession, invoice_id: UUID, entry_id: UUID | None) -> None:
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :entry WHERE id = :id"), {"id": invoice_id, "entry": entry_id})


async def other_verifikat(
  session: AsyncSession, company: CashCompany, lines: tuple[Line, ...], *, source_type: str = "manual", source_id: UUID | None = None
) -> UUID:
  """A verifikat in series B, so the storno stays the last A voucher."""
  return await insert_posted_journal_entry(
    session, company.seeded, voucher_series="B", voucher_number=1, source_type=source_type, source_id=source_id, lines=lines
  )


@dataclass(frozen=True, slots=True)
class Reversed:
  company: CashCompany
  source_id: UUID | None
  original_id: UUID
  storno_id: UUID


async def reversed_original(
  session: AsyncSession,
  company: CashCompany,
  source_type: str,
  source_id: UUID | None,
  lines: tuple[Line, ...],
  set_pointer: Callable[[AsyncSession, UUID, UUID | None], Awaitable[None]] | None = None,
) -> Reversed:
  """A1 posted with this source, reversed by the storno A2 (the last A voucher). `set_pointer` links the source record
  to A1 before the storno and releases it after, as the engine orders them."""
  original_id = await insert_posted_journal_entry(session, company.seeded, voucher_number=1, source_type=source_type, source_id=source_id, lines=lines)
  if set_pointer is not None and source_id is not None:
    await set_pointer(session, source_id, original_id)
  storno_id = await storno_of(session, company.seeded, original_id, 2)
  if set_pointer is not None and source_id is not None:
    await set_pointer(session, source_id, None)
  return Reversed(company, source_id, original_id, storno_id)


async def reversed_tax_booking(session: AsyncSession, source_type: str) -> tuple[Reversed, UUID]:
  """A tax account booking of its row, reversed by reverse_entry: the row's pointer cleared."""
  company = await seed_cash_company(session, "accrual")
  row_id = await insert_tax_row(session, company.company_id)
  return await reversed_original(session, company, source_type, row_id, TAX_LINES, set_tax_row_pointer), row_id


async def reversed_registration(session: AsyncSession) -> tuple[Reversed, UUID]:
  """A supplier invoice's registration, reversed: the reversal hook cleared the invoice's pointer."""
  company = await seed_cash_company(session, "accrual")
  invoice_id = await insert_supplier_invoice(session, company)
  return await reversed_original(session, company, "supplier_invoice_registered", invoice_id, REGISTRATION_LINES, set_registration_pointer), invoice_id


async def delete_storno(session: AsyncSession, r: Reversed) -> dict[str, Any]:
  """Delete the storno, which always posts the original again; answers the audit snapshot's register_effects."""
  await delete_last(session, r.company.seeded, r.storno_id)
  assert (await status_of(session, r.original_id), await status_of(session, r.storno_id)) == ("posted", None)
  return await register_effects(session, r.storno_id)


@dataclass(frozen=True, slots=True)
class CorrectedTaxBooking:
  company: CashCompany
  row_id: UUID
  original_id: UUID
  storno_id: UUID
  correction_id: UUID


async def corrected_tax_booking(session: AsyncSession) -> CorrectedTaxBooking:
  """A1 the tax booking of the row, storno A2 and correction A3 posted by correct_entry, the row moved to A3."""
  company = await seed_cash_company(session, "accrual")
  s = company.seeded
  row_id = await insert_tax_row(session, company.company_id)
  original_id = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="tax_account", source_id=row_id, lines=TAX_LINES)
  await set_tax_row_pointer(session, row_id, original_id)
  storno_id = await storno_of(session, s, original_id, 2)
  correction_id = await correction_of(session, s, original_id, 3, (Line("2510", debit_amount=900), Line("1630", credit_amount=900)))
  await set_tax_row_pointer(session, row_id, correction_id)
  return CorrectedTaxBooking(company, row_id, original_id, storno_id, correction_id)


class TestDeletingACorrectionATaxAccountRowMovedTo:
  async def test_returns_the_row_to_the_original_and_names_it_in_the_audit_snapshot(self, session: AsyncSession) -> None:
    t = await corrected_tax_booking(session)

    await delete_last(session, t.company.seeded, t.correction_id)

    assert await tax_row_pointer(session, t.row_id) == t.original_id
    assert [await status_of(session, e) for e in (t.original_id, t.storno_id, t.correction_id)] == ["reversed", "posted", None]
    assert (await register_effects(session, t.correction_id))["returned_tax_account_row_ids"] == [str(t.row_id)]

  async def test_still_names_the_original_once_the_storno_is_deleted_too_and_the_storno_delete_moves_nothing_more(self, session: AsyncSession) -> None:
    t = await corrected_tax_booking(session)

    await delete_last(session, t.company.seeded, t.correction_id)
    await delete_last(session, t.company.seeded, t.storno_id)

    assert await tax_row_pointer(session, t.row_id) == t.original_id
    assert (await status_of(session, t.original_id), await status_of(session, t.storno_id)) == ("posted", None)
    assert "reanchored_tax_account_row_id" not in await register_effects(session, t.storno_id)

  async def test_leaves_another_company_s_row_that_names_the_correction_to_the_foreign_key(self, session: AsyncSession) -> None:
    t = await corrected_tax_booking(session)
    other = await seed_cash_company(session, "accrual")
    other_row_id = await insert_tax_row(session, other.company_id)
    await set_tax_row_pointer(session, other_row_id, t.correction_id)

    await delete_last(session, t.company.seeded, t.correction_id)

    assert await tax_row_pointer(session, t.row_id) == t.original_id
    assert await tax_row_pointer(session, other_row_id) is None
    assert (await register_effects(session, t.correction_id))["returned_tax_account_row_ids"] == [str(t.row_id)]


class TestDeletingAStornoOfATaxAccountBooking:
  @pytest.mark.parametrize("source_type", ["tax_account", "system"])
  async def test_names_the_original_on_its_row_again_clears_the_proposal_and_names_the_row_in_the_audit_snapshot(
    self, session: AsyncSession, source_type: str
  ) -> None:
    r, row_id = await reversed_tax_booking(session, source_type)
    # The sync proposed a verifikat for the row while it was open.
    proposed_id = await other_verifikat(session, r.company, TAX_LINES)
    await session.execute(
      text("UPDATE skattekonto_transactions SET suggested_journal_entry_id = :entry, suggested_at = now() WHERE id = :id"),
      {"id": row_id, "entry": proposed_id},
    )

    effects = await delete_storno(session, r)

    assert await tax_row_state(session, row_id) == {**OPEN_ROW, "journal_entry_id": r.original_id}
    assert effects["reanchored_tax_account_row_id"] == str(row_id)

  async def test_leaves_a_row_linked_to_another_verifikat_since(self, session: AsyncSession) -> None:
    r, row_id = await reversed_tax_booking(session, "tax_account")
    linked_id = await other_verifikat(session, r.company, TAX_LINES)
    await set_tax_row_pointer(session, row_id, linked_id)

    effects = await delete_storno(session, r)

    assert await tax_row_pointer(session, row_id) == linked_id
    assert "reanchored_tax_account_row_id" not in effects

  async def test_leaves_a_row_ignored_since_and_the_delete_goes_through(self, session: AsyncSession) -> None:
    r, row_id = await reversed_tax_booking(session, "tax_account")
    await session.execute(text("UPDATE skattekonto_transactions SET is_ignored = true WHERE id = :id"), {"id": row_id})

    await delete_storno(session, r)

    row = await tax_row_state(session, row_id)
    assert (row["journal_entry_id"], row["is_ignored"]) == (None, True)

  async def test_leaves_another_company_s_row_that_the_original_s_source_id_names(self, session: AsyncSession) -> None:
    other = await seed_cash_company(session, "accrual")
    other_row_id = await insert_tax_row(session, other.company_id)
    r = await reversed_original(session, await seed_cash_company(session, "accrual"), "tax_account", other_row_id, TAX_LINES)

    effects = await delete_storno(session, r)

    assert await tax_row_pointer(session, other_row_id) is None
    assert "reanchored_tax_account_row_id" not in effects


class TestDeletingAStornoOfASupplierInvoiceRegistration:
  async def test_names_the_original_on_the_invoice_again_and_names_the_invoice_in_the_audit_snapshot(self, session: AsyncSession) -> None:
    r, invoice_id = await reversed_registration(session)

    effects = await delete_storno(session, r)

    assert await supplier_invoice_link(session, invoice_id) == r.original_id
    assert effects["reanchored_supplier_invoice_id"] == str(invoice_id)

  async def test_leaves_an_invoice_booked_on_another_registration_since(self, session: AsyncSession) -> None:
    r, invoice_id = await reversed_registration(session)
    rebooked_id = await other_verifikat(session, r.company, REGISTRATION_LINES, source_type="supplier_invoice_registered", source_id=invoice_id)
    await set_registration_pointer(session, invoice_id, rebooked_id)

    effects = await delete_storno(session, r)

    assert await supplier_invoice_link(session, invoice_id) == rebooked_id
    assert "reanchored_supplier_invoice_id" not in effects

  async def test_leaves_a_retired_invoice_status_reversed_without_a_pointer(self, session: AsyncSession) -> None:
    r, invoice_id = await reversed_registration(session)
    # The create flow's undo of a failed registration: storno, then the invoice retired.
    await session.execute(text("UPDATE supplier_invoices SET status = 'reversed', reversed_at = now() WHERE id = :id"), {"id": invoice_id})

    effects = await delete_storno(session, r)

    assert await supplier_invoice_link(session, invoice_id) is None
    assert "reanchored_supplier_invoice_id" not in effects

  async def test_leaves_another_company_s_invoice_that_the_original_s_source_id_names(self, session: AsyncSession) -> None:
    other_invoice_id = await insert_supplier_invoice(session, await seed_cash_company(session, "accrual"))
    company = await seed_cash_company(session, "accrual")
    r = await reversed_original(session, company, "supplier_invoice_registered", other_invoice_id, REGISTRATION_LINES)

    effects = await delete_storno(session, r)

    assert await supplier_invoice_link(session, other_invoice_id) is None
    assert "reanchored_supplier_invoice_id" not in effects


class TestDeletingAStornoTheAdditionsDoNotApplyTo:
  async def test_changes_no_tax_row_a_storno_of_a_manual_verifikat_names_in_source_id(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    row_id = await insert_tax_row(session, company.company_id)
    r = await reversed_original(session, company, "manual", row_id, TAX_LINES)

    effects = await delete_storno(session, r)

    assert await tax_row_pointer(session, row_id) is None
    assert set(effects) == BASE_EFFECTS

  async def test_changes_no_supplier_invoice_a_storno_of_a_manual_verifikat_names_in_source_id(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await insert_supplier_invoice(session, company)
    r = await reversed_original(session, company, "manual", invoice_id, REGISTRATION_LINES)

    effects = await delete_storno(session, r)

    assert await supplier_invoice_link(session, invoice_id) is None
    assert set(effects) == BASE_EFFECTS

  # No source_id: a disposal, a component replacement.
  @pytest.mark.parametrize("source_id", [None, uuid4()], ids=["no_source_id", "a_source_id_that_names_no_tax_row"])
  async def test_changes_nothing_for_a_system_verifikat_without_a_tax_row(self, session: AsyncSession, source_id: UUID | None) -> None:
    company = await seed_cash_company(session, "accrual")
    # An open row of the same company the delete must not touch.
    open_row_id = await insert_tax_row(session, company.company_id)
    r = await reversed_original(session, company, "system", source_id, TAX_LINES)

    effects = await delete_storno(session, r)

    assert await tax_row_state(session, open_row_id) == OPEN_ROW
    assert set(effects) == BASE_EFFECTS
