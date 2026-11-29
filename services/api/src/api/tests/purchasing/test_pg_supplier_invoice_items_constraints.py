"""Ports of the supplier_invoice_items CHECK suites:

- tests/pg/supplier-invoice-counter-items.pg.test.ts (migration 20260928150100): supplier_invoice_items_not_payable_account
  refuses a 244x row from any writer. Its seven repair_supplier_invoice_counter_items cases are not ported: that
  one-off repair is dropped (db_objects disposition drop; a Fortknox database never stored such rows to repair).
- tests/pg/supplier-invoice-vat-rate-fraction.pg.test.ts: supplier_invoice_items_vat_rate_fraction keeps the VAT rate a
  decimal fraction.

Both constraints are NOT VALID in the baseline, as Accounted shipped them.
"""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOT_PAYABLE = "supplier_invoice_items_not_payable_account"
VAT_FRACTION = "supplier_invoice_items_vat_rate_fraction"

_arrival = 0


async def seed_supplier_invoice(session: AsyncSession, s: Seeded, *, subtotal: int, vat_amount: int, total: int) -> UUID:
  global _arrival
  _arrival += 1
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"), {"id": supplier_id, "u": s.user_id, "c": s.company_id}
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, subtotal, vat_amount, total,
         remaining_amount)
      VALUES (:id, :u, :c, :s, :n, :number, DATE '2026-06-01', DATE '2026-06-30', :subtotal, :vat, :total, :total)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier_id,
      "n": _arrival,
      "number": f"F-{str(invoice_id)[:8]}",
      "subtotal": subtotal,
      "vat": vat_amount,
      "total": total,
    },
  )
  return invoice_id


async def constraint_row(session: AsyncSession, name: str) -> list[dict[str, object]]:
  rows = await session.execute(
    text("""
      SELECT pg_get_constraintdef(oid) AS def, convalidated, obj_description(oid, 'pg_constraint') AS comment
        FROM pg_constraint WHERE conname = :name AND conrelid = 'public.supplier_invoice_items'::regclass
    """),
    {"name": name},
  )
  return [dict(r) for r in rows.mappings()]


class TestNotPayableAccount:
  async def test_is_a_check_on_supplier_invoice_items_added_not_valid_commented(self, session: AsyncSession) -> None:
    rows = await constraint_row(session, NOT_PAYABLE)
    assert len(rows) == 1
    assert "^244" in str(rows[0]["def"])
    assert rows[0]["convalidated"] is False
    assert "leverantörsskulder" in str(rows[0]["comment"])

  async def test_refuses_a_payable_row_from_any_writer_on_insert_and_on_update_and_keeps_vat_rows_legal(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_supplier_invoice(session, s, subtotal=1250, vat_amount=0, total=1250)

    async def insert(account: str, amount: int) -> UUID:
      return (
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_items (supplier_invoice_id, description, account_number, line_total, vat_rate)
            VALUES (:si, 'Rad', :a, :amount, 0) RETURNING id
          """),
          {"si": invoice_id, "a": account, "amount": amount},
        )
      ).scalar_one()

    for account in ("2440", "2441", "2448"):
      async with refused(session) as refusal:
        await insert(account, 1250)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", NOT_PAYABLE), account
    # The kontering and a VAT row of its own stay writable.
    cost = await insert("6530", 1000)
    await insert("2641", 250)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE supplier_invoice_items SET account_number = '2440' WHERE id = :id"), {"id": cost})
    assert refusal.sqlstate == "23514"


class TestVatRateFraction:
  async def insert_item(self, session: AsyncSession, invoice_id: UUID, vat_rate: Decimal) -> None:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, description, account_number, line_total, vat_rate, vat_amount)
        VALUES (:si, 'Kontorsmaterial', '5410', 1000, :rate, 250)
      """),
      {"si": invoice_id, "rate": vat_rate},
    )

  async def test_exists_as_not_valid_so_legacy_rows_do_not_block_deployment(self, session: AsyncSession) -> None:
    assert [row["convalidated"] for row in await constraint_row(session, VAT_FRACTION)] == [False]

  async def test_accepts_a_decimal_fraction_vat_rate(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_supplier_invoice(session, s, subtotal=1000, vat_amount=250, total=1250)
    await self.insert_item(session, invoice_id, Decimal("0.25"))

  async def test_rejects_a_percent_shaped_vat_rate_on_a_new_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_supplier_invoice(session, s, subtotal=1000, vat_amount=250, total=1250)
    async with refused(session) as refusal:
      await self.insert_item(session, invoice_id, Decimal(25))
    assert refusal.sqlstate == "23514"
