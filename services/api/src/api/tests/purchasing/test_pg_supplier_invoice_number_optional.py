"""Port of tests/pg/supplier-invoice-number-optional.pg.test.ts (crm#1039, migration 20261005225009):

- supplier_invoice_number takes NULL: a supplier invoice without the supplier's own number is stored;
- a missing number has one form only: '' and whitespace-only strings are refused by supplier_invoices_number_not_blank,
  while a real number keeps its exact characters;
- uniqueness of real numbers is unchanged (idx_supplier_invoices_company_supplier_number): a live duplicate from the
  same supplier still collides, number-less invoices never do;
- the provider import (tests/pg/sql/supplier-invoice-number-optional.sql) stores a number-less supplier invoice and
  keeps naming the same number on the same date MIGRATION_INVOICE_NUMBER_TAKEN: needs_stub, import_export's
  provider-migration RPCs.
"""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.purchasing.provider_import import start_provider_import
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, rows
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def new_supplier(session: AsyncSession, s: Seeded, name: str = "Leverantör AB") -> str:
  return await insert_supplier(session, s.company_id, s.user_id, supplier_id=str(uuid4()), name=name)


async def insert_invoice(session: AsyncSession, s: Seeded, supplier_id: str, number: str | None, status: str = "registered") -> str:
  columns = {"invoice_date": date(2026, 9, 1), "due_date": date(2026, 9, 30), "status": status, "total": 1250, "remaining_amount": 1250}
  return await insert_si(session, s.company_id, s.user_id, supplier_id=supplier_id, supplier_invoice_number=number, **columns)


async def number_of(session: AsyncSession, invoice_id: str) -> str | None:
  return await scalar(session, "SELECT supplier_invoice_number FROM supplier_invoices WHERE id = :id", id=invoice_id)


class TestTheSupplierInvoiceNumberIsOptional:
  async def test_stores_an_invoice_without_the_supplier_number_as_null(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await number_of(session, await insert_invoice(session, s, await new_supplier(session, s), None)) is None

  async def test_keeps_any_number_of_number_less_invoices_from_one_supplier_apart(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_id = await new_supplier(session, s)
    for _ in range(2):
      await insert_invoice(session, s, supplier_id, None)
    stored = "SELECT count(*) FROM supplier_invoices WHERE company_id = :c AND supplier_id = :s AND supplier_invoice_number IS NULL"
    assert await scalar(session, stored, c=s.company_id, s=supplier_id) == 2

  @pytest.mark.parametrize("value", ["", "   ", "\t", "\n "], ids=["an empty string", "spaces", "a tab", "a line break"])
  async def test_refuses_a_blank_number_a_missing_number_is_null(self, session: AsyncSession, value: str) -> None:
    s = await seed_company(session)
    supplier_id = await new_supplier(session, s)
    async with refused(session) as refusal:
      await insert_invoice(session, s, supplier_id, value)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "supplier_invoices_number_not_blank")

  async def test_stores_a_real_number_exactly_as_given_surrounding_whitespace_included(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await number_of(session, await insert_invoice(session, s, await new_supplier(session, s), " 4711 ")) == " 4711 "

  async def test_still_refuses_a_live_duplicate_number_from_the_same_supplier(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_id = await new_supplier(session, s)
    await insert_invoice(session, s, supplier_id, "4711")
    async with refused(session) as refusal:
      await insert_invoice(session, s, supplier_id, "4711")
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "idx_supplier_invoices_company_supplier_number")

  async def test_allows_the_number_from_another_supplier_and_again_once_the_first_invoice_is_credited(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first, second = await new_supplier(session, s), await new_supplier(session, s, "Annan leverantör AB")
    await insert_invoice(session, s, first, "4711", status="credited")
    await insert_invoice(session, s, first, "4711")
    await insert_invoice(session, s, second, "4711")
    assert await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE company_id = :c AND supplier_invoice_number = '4711'", c=s.company_id) == 3

  async def test_declares_the_column_nullable_and_the_constraint_validated(self, session: AsyncSession) -> None:
    found = await rows(
      session,
      """
      SELECT c.is_nullable, k.convalidated
        FROM information_schema.columns c
        JOIN pg_constraint k ON k.conrelid = 'public.supplier_invoices'::regclass AND k.conname = 'supplier_invoices_number_not_blank'
       WHERE c.table_schema = 'public' AND c.table_name = 'supplier_invoices' AND c.column_name = 'supplier_invoice_number'
      """,
    )
    assert found == [{"is_nullable": "YES", "convalidated": True}]


@pytest.mark.needs_stub("api.migration_providers.service.commit_provider_migration_records")
class TestProviderImportOfASupplierInvoiceWithoutANumber:
  async def test_stores_it_with_a_null_number_and_keeps_naming_the_same_number_on_the_same_date(self, session: AsyncSession) -> None:
    # The shape entity-mapper.ts mapSupplierInvoice hands the worker: the key is present and JSON null when the source
    # invoice carries no number.
    row: dict[str, Any] = {
      "supplier_invoice_number": None,
      "invoice_date": "2026-09-01",
      "due_date": "2026-09-30",
      "currency": "SEK",
      "subtotal": 1250,
      "subtotal_sek": 1250,
      "vat_amount": 0,
      "vat_amount_sek": 0,
      "total": 1250,
      "total_sek": 1250,
      "vat_treatment": "exempt",
      "status": "registered",
      "remaining_amount": 1250,
      "is_credit_note": False,
    }
    job = await start_provider_import(session, "bokio", {"name": "Försäkring AB", "org_number": "5566778899"}, ["si-a", "si-b", "si-c", "si-d"])

    # 1. A supplier invoice without a number is stored, with a NULL number and its own arrival number: the record that
    # failed with 23502.
    first = await job.commit("si-a", row)
    assert (first.state, first.error_code, first.receipt["imported"]) == ("imported", None, True)
    [stored] = await rows(session, "SELECT supplier_invoice_number, supplier_id, arrival_number FROM supplier_invoices WHERE id = :id", id=first.target_id)
    assert (stored["supplier_invoice_number"], stored["supplier_id"]) == (None, await job.supplier_id())
    assert stored["arrival_number"] is not None

    # 2. A second number-less invoice from the same supplier, same date and amount (a monthly premium), is its own row:
    # number-less records are identified by their source record, and NULLs never meet in the index.
    second = await job.commit("si-b", row)
    assert second.state == "imported"
    assert second.target_id != first.target_id, "two number-less source invoices were merged into one row"
    assert (await job.mapped_to("si-a"), await job.mapped_to("si-b")) == (first.target_id, second.target_id)

    # 3. Committing an imported record again changes nothing.
    await job.commit("si-b", row)
    assert await job.invoices() == 2

    # 4. A numbered invoice imports with its number, and another record with the same number and date but another amount
    # is named, not stored.
    numbered = {**row, "supplier_invoice_number": "AG-1234"}
    assert (await job.commit("si-c", numbered)).state == "imported"
    larger = {"total": 1300, "total_sek": 1300, "subtotal": 1300, "subtotal_sek": 1300, "remaining_amount": 1300}
    taken = await job.commit("si-d", {**numbered, **larger})
    assert (taken.state, taken.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN")
    assert await job.invoices() == 3
