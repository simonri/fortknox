"""Port of tests/pg/supplier-invoice-fortnox-number.pg.test.ts, which ran tests/pg/sql/supplier-invoice-fortnox-number.sql
(crm#1157, migration 20261012161644): Fortnox's löpnummer (GivenNumber, the chunk's source id) has a unique column of its
own. The import stores it, recognises a stored invoice by it before anything else, takes an invoice imported before the
column by the löpnummer in its supplier number on the same supplier and header, and refuses rather than guesses when the
header or the löpnummer differs.

The import's steps wait for import_export's provider-migration RPCs (needs_stub); the script's two last steps, the
column's own constraints, are a case of their own that runs.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from api.tests.purchasing.provider_import import start_provider_import
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The shape entity-mapper.ts mapSupplierInvoice hands the worker.
BASE: dict[str, Any] = {
  "supplier_invoice_number": "INV-9001",
  "invoice_date": "2026-09-25",
  "due_date": "2026-10-25",
  "currency": "SEK",
  "subtotal": 486.4,
  "subtotal_sek": 486.4,
  "vat_amount": 121.6,
  "vat_amount_sek": 121.6,
  "total": 608,
  "total_sek": 608,
  "vat_treatment": "standard_25",
  "status": "registered",
  "remaining_amount": 608,
  "is_credit_note": False,
  "payment_reference": None,
}


def record(number: str, day: str, total: str = "608", subtotal: str = "486.4", vat: str = "121.6") -> dict[str, Any]:
  """A Fortnox invoice on its own number, date and amounts."""
  amounts = {"total": total, "total_sek": total, "subtotal": subtotal, "subtotal_sek": subtotal, "vat_amount": vat, "vat_amount_sek": vat}
  return {**BASE, "supplier_invoice_number": number, "invoice_date": day, **{k: float(v) for k, v in amounts.items()}, "remaining_amount": float(total)}


async def store(session: AsyncSession, company_id: UUID, user_id: UUID, supplier_id: UUID | str, row: dict[str, Any]) -> UUID:
  """An invoice already in the books, as insert_provider_migration_row stored it."""
  values = {k: Decimal(str(v)) if isinstance(v, int | float) and not isinstance(v, bool) else v for k, v in row.items()}
  dates = {key: date.fromisoformat(row[key]) for key in ("invoice_date", "due_date")}
  return UUID(await insert_si(session, company_id, user_id, supplier_id=str(supplier_id), **{**values, **dates}))


async def numbers(session: AsyncSession, invoice_id: UUID) -> tuple[str | None, str | None]:
  """(supplier_invoice_number, fortnox_number)"""
  [row] = await rows(session, "SELECT supplier_invoice_number, fortnox_number FROM supplier_invoices WHERE id = :id", id=invoice_id)
  return row["supplier_invoice_number"], row["fortnox_number"]


@pytest.mark.needs_stub("api.migration_providers.service.commit_provider_migration_records")
async def test_keeps_the_lopnummer_beside_the_supplier_number_and_never_stores_a_fortnox_invoice_twice(session: AsyncSession) -> None:
  job = await start_provider_import(session, "fortnox", {"name": "Frakt AB", "org_number": "5566778822"}, ["367", "55", "56", "57", "78"])
  supplier_id = await job.supplier_id()

  async def stored(row: dict[str, Any]) -> UUID:
    return await store(session, job.company_id, job.user_id, supplier_id, row)

  # 1. A new Fortnox invoice keeps the supplier's number and its löpnummer.
  first = await job.commit("367", BASE)
  assert await numbers(session, first.target_id) == ("INV-9001", "367")

  # 2. The same record again, with its source map gone and another supplier number: recognised by the löpnummer alone,
  # never stored twice.
  await job.forget("367")
  again = await job.commit("367", {**BASE, "supplier_invoice_number": "INV-9001-B"})
  assert (again.state, again.target_id, again.receipt["imported"]) == ("imported", first.target_id, False)
  assert await job.mapped_to("367") == first.target_id, "the recognised invoice did not get its source map back"
  assert await job.invoices() == 1

  # 3. An invoice imported before the column: the löpnummer is its supplier number. The same supplier and header is that
  # invoice; it gets the löpnummer and is not stored again.
  august = ("2026-08-31", "212", "169.6", "42.4")
  legacy_id = await stored(record("55", *august))
  legacy = await job.commit("55", record("21879901", *august))
  assert (legacy.state, legacy.target_id, legacy.receipt["imported"]) == ("imported", legacy_id, False)
  assert await numbers(session, legacy_id) == ("55", "55"), "no löpnummer, or its supplier number changed during the import"

  # 4. The same supplier and löpnummer on another header: refused, never guessed and never stored twice.
  drifted_id = await stored(record("56", "2026-09-04", "295", "236", "59"))
  drifted = await job.commit("56", record("21879902", "2026-09-04", "296", "236.8", "59.2"))
  assert (drifted.state, drifted.error_code) == ("needs_attention", "MIGRATION_INVOICE_AMBIGUOUS")
  assert await numbers(session, drifted_id) == ("56", None), "a refused record stamped its löpnummer"

  # 5. An invoice entered by hand with the supplier's number and the same header is the Fortnox record: taken, and it
  # gets the löpnummer.
  manual_id = await stored(record("INV-9057", "2026-09-18"))
  manual = await job.commit("57", record("INV-9057", "2026-09-18"))
  assert (manual.state, manual.target_id) == ("imported", manual_id)
  assert await numbers(session, manual_id) == ("INV-9057", "57")

  # 6. A stored invoice that carries another löpnummer is another Fortnox record, even on the same supplier number and
  # header: refused.
  claimed_id = await stored({**record("INV-9077", "2026-09-20"), "fortnox_number": "77"})
  claimed = await job.commit("78", record("INV-9077", "2026-09-20"))
  assert (claimed.state, claimed.error_code) == ("needs_attention", "MIGRATION_INVOICE_AMBIGUOUS")
  assert await numbers(session, claimed_id) == ("INV-9077", "77"), "another record's löpnummer was replaced"

  assert await job.invoices() == 5, "supplier invoices were duplicated or dropped"


async def test_the_database_refuses_a_second_row_with_the_same_lopnummer_and_a_blank_one(session: AsyncSession) -> None:
  s = await seed_company(session)
  supplier_id = await insert_supplier(session, s.company_id, s.user_id, supplier_id=str(uuid4()))
  await store(session, s.company_id, s.user_id, supplier_id, {**BASE, "fortnox_number": "367"})
  other_id = await store(session, s.company_id, s.user_id, supplier_id, {**BASE, "supplier_invoice_number": "INV-9002"})

  async with refused(session) as second:
    await store(session, s.company_id, s.user_id, supplier_id, {**BASE, "supplier_invoice_number": "OTHER-1", "fortnox_number": "367"})
  assert (second.sqlstate, second.constraint) == ("23505", "idx_supplier_invoices_company_fortnox_number")
  async with refused(session) as blank:
    await session.execute(text("UPDATE supplier_invoices SET fortnox_number = '  ' WHERE id = :id"), {"id": other_id})
  assert (blank.sqlstate, blank.constraint) == ("23514", "supplier_invoices_fortnox_number_not_blank")

  # Another company's Fortnox counts its own.
  other = await seed_company(session)
  others_supplier = await insert_supplier(session, other.company_id, other.user_id, supplier_id=str(uuid4()))
  await store(session, other.company_id, other.user_id, others_supplier, {**BASE, "fortnox_number": "367"})
