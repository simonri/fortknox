"""Port of tests/pg/supplier-invoice-delete-rows.pg.test.ts: what delete_supplier_invoice (api.supplier_invoices.manage)
relies on.

The delete removes the invoice with one statement and lets its rows go with it (supplier_invoice_items.supplier_invoice_id
is ON DELETE CASCADE). The rows used to be deleted first, in a statement of their own: when the invoice delete was then
refused, the invoice stayed with no rows while its total still stood.

payment_match_log refuses that delete: its supplier_invoice_id is ON DELETE SET NULL and the log's immutability trigger
refuses the UPDATE the cascade makes. The app refuses such an invoice before it writes anything
(SI_DELETE_HAS_MATCH_HISTORY); this suite pins that a refused delete keeps every row, and that an allowed one takes them
along.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, as_user, insert_transaction, refused, scalar, seed_company
from api.tests.purchasing.si_fakes import insert_si, put
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DELETE = text("DELETE FROM supplier_invoices WHERE id = :id AND company_id = :c RETURNING id")


async def supplier_invoice_with_rows(session: AsyncSession, s: Seeded) -> str:
  amounts = {"subtotal": 1000, "vat_amount": 250, "total": 1250, "remaining_amount": 1250}
  invoice_id = await insert_si(session, s.company_id, s.user_id, invoice_date=date(2026, 6, 1), due_date=date(2026, 6, 30), **amounts)
  for sort_order, (account, line_total) in enumerate((("4000", 800), ("5410", 200)), start=1):
    await put(
      session,
      "supplier_invoice_items",
      {
        "id": str(uuid4()),
        "supplier_invoice_id": invoice_id,
        "sort_order": sort_order,
        "description": "Rad",
        "quantity": 1,
        "unit": "st",
        "unit_price": line_total,
        "line_total": line_total,
        "account_number": account,
        "vat_rate": Decimal("0.25"),
        "vat_amount": line_total * Decimal("0.25"),
      },
    )
  return invoice_id


async def counts(session: AsyncSession, invoice_id: str) -> tuple[int, int]:
  """The invoice and its rows."""
  return (
    await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE id = :id", id=invoice_id),
    await scalar(session, "SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :id", id=invoice_id),
  )


async def log_match(session: AsyncSession, s: Seeded, transaction_id: UUID, invoice_id: str) -> None:
  """The bank matcher's suggestion, as it is written at ingest."""
  await session.execute(
    text("""
      INSERT INTO payment_match_log (user_id, company_id, transaction_id, supplier_invoice_id, action, match_method)
      VALUES (:u, :c, :tx, :id, 'auto_suggested', 'amount_date')
    """),
    {"u": s.user_id, "c": s.company_id, "tx": transaction_id, "id": invoice_id},
  )


class TestDeletingASupplierInvoice:
  async def test_takes_its_rows_along_in_the_same_statement(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await supplier_invoice_with_rows(session, s)
    assert await counts(session, invoice_id) == (1, 2)
    async with as_user(session, s.user_id, s.company_id):
      deleted = await session.execute(DELETE, {"id": invoice_id, "c": s.company_id})
      assert len(deleted.all()) == 1
      assert await counts(session, invoice_id) == (0, 0)

  async def test_is_refused_whole_when_the_payment_match_log_names_the_invoice_and_keeps_every_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await supplier_invoice_with_rows(session, s)
    await log_match(session, s, await insert_transaction(session, s.company_id, s.user_id), invoice_id)

    async with as_user(session, s.user_id, s.company_id), refused(session, "Audit log entries cannot be modified or deleted"):
      await session.execute(DELETE, {"id": invoice_id, "c": s.company_id})

    assert await counts(session, invoice_id) == (1, 2)
    assert await scalar(session, "SELECT count(*) FROM payment_match_log WHERE supplier_invoice_id = :id", id=invoice_id) == 1
