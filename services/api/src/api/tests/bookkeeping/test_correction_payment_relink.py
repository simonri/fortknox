"""Ports of src/lib/core/bookkeeping/__tests__/correction-payment-relink.test.ts (5 cases) and
correction-payment-relink.pg.test.ts (2 cases, PH 227), on real rows: the pointers the functions move are read back
instead of the mocked UPDATE calls, and a failure is a trigger refusing the table's UPDATE.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.correction_payment_relink import relink_booked_records_to_entry, relink_payment_rows_to_entry
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.bookkeeping.test_customer_invoice_underlag import insert_invoice, insert_payment
from api.tests.bookkeeping.test_pg_voucher_delete_registers import insert_claim, insert_supplier, insert_supplier_invoice, insert_supplier_payment
from api.tests.fixtures.pg import Line, Seeded, as_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

PAYMENT_POINTERS = {
  "invoice_payments": "journal_entry_id",
  "supplier_invoice_payments": "journal_entry_id",
  "supplier_invoices": "payment_journal_entry_id",
}
RECORD_POINTERS = {
  "invoices": "journal_entry_id",
  "supplier_invoices": "registration_journal_entry_id",
  "invoice_inbox_items": "created_journal_entry_id",
  "expense_claims": "journal_entry_id",
}
PAID = (Line("1930", 1000, 0), Line("1510", 0, 1000))


async def corrected(session: AsyncSession) -> tuple[Seeded, str, str]:
  """A company with a reversed verifikat and the posted correction of it."""
  s = await seed_company(session)
  original = await entry(session, s, number=1, source_type="invoice_paid", lines=PAID)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": original})
  correction = await entry(session, s, number=2, source_type="correction", lines=PAID, correction_of_id=original)
  return s, str(original), str(correction)


async def payment_rows(session: AsyncSession, s: Seeded, entry_id: str) -> None:
  """A customer payment row, a supplier payment row and a supplier invoice paid by the verifikat."""
  await insert_payment(session, s, await insert_invoice(session, s), UUID(entry_id))
  supplier_invoice = await insert_supplier_invoice(
    session, s, await insert_supplier(session, s), total=1000, paid_amount=1000, status="paid", payment_entry_id=UUID(entry_id)
  )
  await insert_supplier_payment(session, s, supplier_invoice, UUID(entry_id), 1000)


async def booked_records(session: AsyncSession, s: Seeded, entry_id: str) -> None:
  """An invoice, a supplier invoice, an inbox item and an utlägg booked by the verifikat."""
  await insert_invoice(session, s, UUID(entry_id))
  supplier_invoice = await insert_supplier_invoice(session, s, await insert_supplier(session, s), total=1000, paid_amount=0, status="registered")
  claim = await insert_claim(session, s, 1000)
  params: dict[str, Any] = {"je": UUID(entry_id)}
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :je WHERE id = :id"), {**params, "id": supplier_invoice})
  await session.execute(text("UPDATE expense_claims SET journal_entry_id = :je WHERE id = :id"), {**params, "id": claim})
  await session.execute(
    text("INSERT INTO invoice_inbox_items (user_id, company_id, created_journal_entry_id) VALUES (:u, :c, :je)"),
    {**params, "u": s.user_id, "c": s.company_id},
  )


async def pointed(session: AsyncSession, s: Seeded, pointers: dict[str, str]) -> dict[str, list[str | None]]:
  """Which verifikat each table's rows of the company name."""
  return {
    table: list((await session.execute(text(f"SELECT {column}::text FROM {table} WHERE company_id = :c"), {"c": s.company_id})).scalars())
    for table, column in pointers.items()
  }


@asynccontextmanager
async def refusing(session: AsyncSession, table: str, message: str) -> AsyncIterator[None]:
  """The database refuses every UPDATE of the table with `message`."""
  fn = f"refuse_{uuid4().hex[:12]}"
  await session.execute(text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'; END $$"))
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))
  yield
  await session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
  await session.execute(text(f"DROP FUNCTION {fn}()"))


class TestRelinkPaymentRowsToEntry:
  async def test_re_points_the_customer_and_supplier_payment_rows_and_the_supplier_invoice_pointer_scoped_by_company(self, session: AsyncSession) -> None:
    """The verifikat is named by id alone: what booked the payment is not asked, so no source type is skipped."""
    s, original, correction = await corrected(session)
    await payment_rows(session, s, original)
    assert await pointed(session, s, PAYMENT_POINTERS) == {table: [original] for table in PAYMENT_POINTERS}

    other = await seed_company(session)
    assert await relink_payment_rows_to_entry(session, other.company_id, original, correction) is None
    assert await pointed(session, s, PAYMENT_POINTERS) == {table: [original] for table in PAYMENT_POINTERS}

    assert await relink_payment_rows_to_entry(session, s.company_id, original, correction) is None
    assert await pointed(session, s, PAYMENT_POINTERS) == {table: [correction] for table in PAYMENT_POINTERS}

  async def test_returns_the_first_failure_without_raising_and_still_moves_the_other_tables(self, session: AsyncSession) -> None:
    s, original, correction = await corrected(session)
    await payment_rows(session, s, original)
    async with refusing(session, "invoice_payments", "BANK_ANCHOR_SETTLEMENT_CHANGED"):
      error = await relink_payment_rows_to_entry(session, s.company_id, original, correction)
    assert error == "BANK_ANCHOR_SETTLEMENT_CHANGED"
    assert await pointed(session, s, PAYMENT_POINTERS) == {
      "invoice_payments": [original],
      "supplier_invoice_payments": [correction],
      "supplier_invoices": [correction],
    }


class TestRelinkBookedRecordsToEntry:
  async def test_re_points_the_invoice_the_supplier_invoice_the_inbox_item_and_the_utlagg_scoped_by_company(self, session: AsyncSession) -> None:
    s, original, correction = await corrected(session)
    await booked_records(session, s, original)
    assert await pointed(session, s, RECORD_POINTERS) == {table: [original] for table in RECORD_POINTERS}

    other = await seed_company(session)
    assert await relink_booked_records_to_entry(session, other.company_id, original, correction) is None
    assert await pointed(session, s, RECORD_POINTERS) == {table: [original] for table in RECORD_POINTERS}

    assert await relink_booked_records_to_entry(session, s.company_id, original, correction) is None
    assert await pointed(session, s, RECORD_POINTERS) == {table: [correction] for table in RECORD_POINTERS}

  @pytest.mark.parametrize(
    ("table", "message"),
    [
      ("invoices", "KONTANTMETOD_CARRY_LINK_LOCKED"),
      ("supplier_invoices", "permission denied for table supplier_invoices"),
      ("invoice_inbox_items", "permission denied for table invoice_inbox_items"),
      ("expense_claims", "permission denied for table expense_claims"),
    ],
  )
  async def test_returns_the_failure_of_one_pointer_without_raising_and_still_moves_the_others(self, session: AsyncSession, table: str, message: str) -> None:
    s, original, correction = await corrected(session)
    await booked_records(session, s, original)
    async with refusing(session, table, message):
      with capture_logs() as logs:
        error = await relink_booked_records_to_entry(session, s.company_id, original, correction)
    assert error == message
    assert [(entry["log_level"], entry["error"]) for entry in logs] == [("error", message)]
    assert await pointed(session, s, RECORD_POINTERS) == {t: [original if t == table else correction] for t in RECORD_POINTERS}

  async def test_returns_the_first_of_several_failures_and_logs_each(self, session: AsyncSession) -> None:
    s, original, correction = await corrected(session)
    await booked_records(session, s, original)
    async with refusing(session, "invoices", "FIRST"), refusing(session, "expense_claims", "SECOND"):
      with capture_logs() as logs:
        error = await relink_booked_records_to_entry(session, s.company_id, original, correction)
    assert error == "FIRST"
    assert [entry["error"] for entry in logs] == ["FIRST", "SECOND"]


class TestCorrectionPaymentRelinkPg:
  """Run as the correcting user, through the writer-role gate and the payment-row triggers. RLS hid another company's
  rows from the UPDATE; here the function's company_id does."""

  async def test_moves_the_payment_row_from_the_reversed_original_to_the_correction_amount_and_invoice_intact(self, session: AsyncSession) -> None:
    s, original, correction = await corrected(session)
    invoice = await insert_invoice(session, s)
    await insert_payment(session, s, invoice, UUID(original), "2026-05-05")
    async with as_user(session, s.user_id, s.company_id):
      assert await relink_payment_rows_to_entry(session, s.company_id, original, correction) is None
    rows = await session.execute(
      text("SELECT journal_entry_id::text, invoice_id::text, amount, payment_date FROM invoice_payments WHERE company_id = :c"), {"c": s.company_id}
    )
    assert [tuple(row) for row in rows] == [(correction, invoice, 1000, date(2026, 5, 5))]
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE journal_entry_id = :id", id=UUID(original)) == 0

  async def test_moves_nothing_in_another_company(self, session: AsyncSession) -> None:
    s, original, correction = await corrected(session)
    other = await seed_company(session)
    await insert_payment(session, s, await insert_invoice(session, s), UUID(original), "2026-05-05")
    async with as_user(session, other.user_id, other.company_id):
      assert await relink_payment_rows_to_entry(session, other.company_id, original, correction) is None
    assert (await pointed(session, s, PAYMENT_POINTERS))["invoice_payments"] == [original]
