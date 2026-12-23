"""Port of src/lib/core/bookkeeping/__tests__/journal-entry-references-batch-match.test.ts (3 cases):
get_journal_entry_underlag_references for a batch-match verifikat.

A batch match books one bank row against up to MAX_BANK_ROW_SPLIT (499) invoices on one verifikat, one payment row per
invoice. The TS read those invoices by id 100 at a time, because supabase-js puts the ids in a GET query string the
gateway caps; the port reads them in SQL, where no such limit applies, so its request counts have no counterpart. What
stays is the outcome: every invoice of a full batch is named.
"""

from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_entry_references import UnderlagReference, get_journal_entry_underlag_references
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.tests.bookkeeping.test_journal_entry_references import entry
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUSTOMER = "11111111-0000-4000-8000-"
SUPPLIER = "22222222-0000-4000-8000-"


def _uuid(prefix: str, n: int) -> str:
  return f"{prefix}{n:012d}"


async def _references(session: AsyncSession, customers: int, suppliers: int) -> list[UnderlagReference]:
  """The references of one verifikat that pays `customers` customer and `suppliers` supplier invoices."""
  s = await seed_company(session)
  je = await entry(session, s, source_type="bank_transaction")
  owner: dict[str, UUID] = {"u": s.user_id, "c": s.company_id}
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  if customers:
    await session.execute(
      text("""
        INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status)
        VALUES (:id, :u, :c, :n, DATE '2026-06-01', DATE '2026-07-01', 'paid')
      """),
      [{**owner, "id": _uuid(CUSTOMER, n), "n": str(20000 + n)} for n in range(1, customers + 1)],
    )
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
        VALUES (:u, :c, :i, DATE '2026-06-10', 100, :je)
      """),
      [{**owner, "i": _uuid(CUSTOMER, n), "je": je} for n in range(1, customers + 1)],
    )
  if suppliers:
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
        VALUES (:id, :u, :c, :sup, :a, :n, DATE '2026-06-01', DATE '2026-07-01')
      """),
      [{**owner, "id": _uuid(SUPPLIER, n), "sup": uuid4(), "a": n, "n": f"LF-{n}"} for n in range(1, suppliers + 1)],
    )
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
        VALUES (:u, :c, :i, DATE '2026-06-10', 100, :je)
      """),
      [{**owner, "i": _uuid(SUPPLIER, n), "je": je} for n in range(1, suppliers + 1)],
    )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return await get_journal_entry_underlag_references(session, s.company_id, je)


async def test_names_every_invoice_of_a_full_batch_of_customer_payments(session: AsyncSession) -> None:
  references = await _references(session, MAX_BANK_ROW_SPLIT, 0)
  assert len([r for r in references if r["type"] == "invoice"]) == MAX_BANK_ROW_SPLIT
  assert {"type": "invoice", "id": _uuid(CUSTOMER, MAX_BANK_ROW_SPLIT), "number": str(20000 + MAX_BANK_ROW_SPLIT)} in references


async def test_names_every_supplier_invoice_of_a_full_batch_of_supplier_payments(session: AsyncSession) -> None:
  references = await _references(session, 0, MAX_BANK_ROW_SPLIT)
  assert len([r for r in references if r["type"] == "supplier_invoice"]) == MAX_BANK_ROW_SPLIT
  assert {"type": "supplier_invoice", "id": _uuid(SUPPLIER, 1), "number": "LF-1"} in references


async def test_reads_a_verifikat_of_one_payment_on_each_side(session: AsyncSession) -> None:
  references = await _references(session, 1, 1)
  assert [r["type"] for r in references] == ["invoice", "supplier_invoice"]
