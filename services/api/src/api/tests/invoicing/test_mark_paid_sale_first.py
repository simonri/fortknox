"""Port of src/app/api/invoices/[id]/mark-paid/__tests__/sale-first.test.ts (4): POST /invoices/{id}/mark-paid, the door's
side of the sale-first rule (api.invoices.sale_first).

settle_invoice_payment is stubbed as in the TS, so the four cases pin what the route answers when the sale was booked
first, and when the Bokför step refused it. The last cases (no TS counterpart) run the door for real: the sale and its
payment on the ledger, and a refusal that writes nothing."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import payment_endpoints
from api.invoices.sale_first import SaleFirstRefusal
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.deferred_invoices import deferring_company, entry_count, ore_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTLED: dict[str, Any] = {
  "ok": True,
  "newStatus": "paid",
  "newPaidAmount": 12500,
  "newRemaining": 0,
  "journalEntryId": "je-payment",
  "paidAt": "2026-05-12T00:00:00.000Z",
  "saleJournalEntryId": None,
  "warnings": [],
}


async def pay_with(
  monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, result: dict[str, Any], **columns: Any
) -> httpx.Response:
  calls: list[dict[str, Any]] = []

  async def settle(_session: AsyncSession, _company: Any, _user: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append(kwargs)
    return result

  monkeypatch.setattr(payment_endpoints, "settle_invoice_payment", settle)
  await upsert_settings(session, company, user.id, accounting_method="accrual", entity_type="aktiebolag")
  customer = await insert_customer(session, company, user.id, "Test AB")
  values: dict[str, Any] = {"status": "sent", "invoice_number": "F-1", "remaining_amount": Decimal(12500), **columns}
  inv = await insert_invoice(session, company, user.id, customer_id=customer, **values)
  res = await client.post(f"/invoices/{inv}/mark-paid", json={"payment_date": "2026-05-12"})
  assert len(calls) == 1
  return res


async def test_answers_the_sale_verifikat_the_payment_booked_first_with_the_bokfor_step_warnings(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  warnings = [{"code": "PDF_LINK_FAILED", "message_sv": "PDF saknas", "message_en": "PDF missing"}]
  res = await pay_with(monkeypatch, client, session, company, user, {**SETTLED, "saleJournalEntryId": "je-sale", "warnings": warnings})
  assert res.status_code == 200, res.text
  body = res.json()
  assert (body["journal_entry_id"], body["sale_journal_entry_id"]) == ("je-payment", "je-sale")
  assert body["warnings"] == [{"code": "PDF_LINK_FAILED", "message": "PDF saknas"}]


async def test_leaves_the_response_unchanged_when_no_sale_was_booked_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  res = await pay_with(monkeypatch, client, session, company, user, SETTLED)
  assert res.status_code == 200, res.text
  assert sorted(res.json()) == ["journal_entry_id", "paid_amount", "paid_at", "remaining_amount", "status", "success"]


async def test_refuses_the_payment_with_the_bokfor_step_code_and_details_sale_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  details = {"reason": "period_locked_at_set", "invoice_date": "2026-01-15", "sale_first": True, "invoice_id": "inv-1"}
  refusal = SaleFirstRefusal(code="PERIOD_LOCKED", details=details)
  res = await pay_with(monkeypatch, client, session, company, user, {"ok": False, "code": "SALE_FIRST_REFUSED", "refusal": refusal})
  assert res.status_code == 400
  error = res.json()["error"]
  assert (error["code"], error["details"]) == ("PERIOD_LOCKED", details)


async def test_answers_invoice_book_invalid_status_for_a_partially_paid_invoice_the_bokfor_step_cannot_book(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  refusal = SaleFirstRefusal(code="INVOICE_BOOK_INVALID_STATUS", details={"currentStatus": "partially_paid", "sale_first": True, "invoice_id": "inv-1"})
  res = await pay_with(
    monkeypatch,
    client,
    session,
    company,
    user,
    {"ok": False, "code": "SALE_FIRST_REFUSED", "refusal": refusal},
    status="partially_paid",
    paid_amount=Decimal(2500),
    remaining_amount=Decimal(10000),
  )
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "INVOICE_BOOK_INVALID_STATUS"
  assert error["details"]["sale_first"] is True


async def test_books_the_sale_on_its_invoice_date_then_the_payment_that_clears_what_it_left_on_1510(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)
  res = await client.post(f"/invoices/{inv}/mark-paid", json={"payment_date": "2026-10-01"})
  assert res.status_code == 200, res.text
  body = res.json()
  stored = await invoice_row(session, inv)
  assert (stored["status"], str(stored["journal_entry_id"])) == ("paid", body["sale_journal_entry_id"])
  dates = await session.execute(text("SELECT id::text, entry_date FROM journal_entries WHERE company_id = :c AND status = 'posted'"), {"c": company})
  assert {tuple(row) for row in dates} == {
    (body["sale_journal_entry_id"], date(2026, 9, 10)),
    (body["journal_entry_id"], date(2026, 10, 1)),
  }
  balances = await session.execute(
    text("""
      SELECT l.account_number, sum(l.debit_amount - l.credit_amount) FROM journal_entry_lines l
        JOIN journal_entries je ON je.id = l.journal_entry_id WHERE je.company_id = :c GROUP BY 1
    """),
    {"c": company},
  )
  # 1510 is back at zero, and the revenue and the moms were booked once.
  assert dict(row for row in balances.tuples()) == {
    "1510": Decimal(0),
    "1930": Decimal("999.75"),
    "2611": Decimal("-199.95"),
    "3001": Decimal("-799.80"),
  }


async def test_a_payment_date_in_a_locked_period_books_neither_the_sale_nor_the_payment(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE company_id = :c"), {"c": company})
  res = await client.post(f"/invoices/{inv}/mark-paid", json={"payment_date": "2026-10-01"})
  assert res.status_code == 400
  error = res.json()["error"]
  assert (error["code"], error["details"]["sale_first"], error["details"]["invoice_id"]) == ("PERIOD_LOCKED", True, str(inv))
  assert await entry_count(session, company) == 0


def row(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


@pytest.mark.parametrize(
  ("lines", "sale_first"),
  [
    pytest.param([row("1930", 999.75, 0), row("1510", 0, 999.75)], True, id="rows_clearing_1510_book_the_sale_first"),
    pytest.param([row("1930", 999.75, 0), row("3001", 0, 799.8), row("2611", 0, 199.95)], False, id="rows_booking_the_revenue_carry_the_sale"),
  ],
)
async def test_hand_made_rows_book_the_sale_first_only_when_they_clear_the_receivable(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, lines: list[dict[str, Any]], sale_first: bool
) -> None:
  await deferring_company(session, monkeypatch, company, user)
  inv = await ore_invoice(session, company, user)
  res = await client.post(f"/invoices/{inv}/mark-paid", json={"payment_date": "2026-10-01", "lines": lines})
  assert res.status_code == 200, res.text
  assert ("sale_journal_entry_id" in res.json(), await entry_count(session, company)) == (sale_first, 2 if sale_first else 1)
  revenue = await session.scalar(
    text("""
      SELECT sum(l.credit_amount - l.debit_amount) FROM journal_entry_lines l
        JOIN journal_entries je ON je.id = l.journal_entry_id WHERE je.company_id = :c AND l.account_number = '3001'
    """),
    {"c": company},
  )
  assert revenue == Decimal("799.80")
