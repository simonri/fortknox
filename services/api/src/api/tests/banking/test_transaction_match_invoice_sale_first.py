"""Port of src/app/api/transactions/[id]/match-invoice/__tests__/sale-first.test.ts (15): the dashboard bank match of an
invoice a deferring company has not booked yet (defer_invoice_booking).

The sale is booked first through the Bokför step (api.invoices.sale_first), then the payment verifikat; a refusal there
refuses the match with the Bokför code and nothing is written. As in the TS the rule itself is a controllable mock (`Sale`)
and the cases pin the routes' wiring: what they ask the plan, when they book, what they answer. The other seams are the
route test's (`MI`, `recorder`).
"""

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import sale_first
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_document
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.banking.test_transaction_match_invoice_route import AT_PIN, MI, accrual, amounts, issued, match, mi, payments, tx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["mi", "recorder"]

SALE_ENTRY = {
  "entry_date": "2024-06-01",
  "description": "Kundfaktura F-2024001",
  "lines": [
    {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0, "line_description": "F-2024001"},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000, "line_description": "F-2024001"},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500, "line_description": "F-2024001"},
  ],
  "total_debit": 12500,
  "total_credit": 12500,
  "balanced": True,
  "note": "preview",
}
REQUIRED_PLAN = sale_first.SaleFirstPlan(required=True, invoice_id="inv-1", entry=SALE_ENTRY, receivable_sek=Decimal(12500))
# 141.36 + 35.34 EUR at 11.123: the sale will leave 1965.44, the header at the rate says 1965.43.
FOREIGN_INVOICE = {
  "currency": "EUR",
  "exchange_rate": 11.123,
  "total": 176.7,
  "total_sek": 1965.43,
  "remaining_amount": 176.7,
  "subtotal": 141.36,
  "vat_amount": 35.34,
}
FOREIGN_PLAN = replace(REQUIRED_PLAN, receivable_sek=Decimal("1965.44"))
FOREIGN_ROWS = {("1930", 1965.43, 0), ("1510", 0, 1965.44), ("7960", 0.01, 0)}
INVOICE_DATE_LOCKED = sale_first.SaleFirstRefusal(
  code="PERIOD_LOCKED", details={"reason": "period_locked_at_set", "invoice_date": "2024-06-01", "sale_first": True, "invoice_id": "inv-1"}
)


@dataclass
class Sale:
  """planSaleBeforeSettlement and bookSaleBeforeSettlement: their answers and calls."""

  mi: MI
  plan: Any = sale_first.SALE_FIRST_NOT_REQUIRED
  # None: the plan's sale is booked (a real verifikat, `mi.ids["je-sale"]`).
  refusal: Any = None
  planned: list[tuple[str, str, dict[str, Any], Any]] = field(default_factory=list)
  booked: list[Any] = field(default_factory=list)


@pytest.fixture
def sale(monkeypatch: pytest.MonkeyPatch, mi: MI) -> Sale:
  s = Sale(mi)

  async def plan(_session: Any, company_id: Any, user_id: Any, _log: Any, invoice: Any, settlement_date: str | None = None) -> Any:
    s.planned.append((str(company_id), str(user_id), dict(invoice), settlement_date))
    return s.plan

  async def book(_session: Any, _company_id: Any, _user_id: Any, _log: Any, plan: Any) -> Any:
    s.booked.append(plan)
    if not plan.required:
      return sale_first.SaleFirstBooking()
    if s.refusal is not None:
      return s.refusal
    mi.order.append("sale")
    if "je-sale" not in mi.ids:
      await mi.real_entry("je-sale")
    return sale_first.SaleFirstBooking(journal_entry_id=mi.ids["je-sale"], booked_here=True)

  monkeypatch.setattr(sale_first, "plan_sale_before_settlement", plan)
  monkeypatch.setattr(sale_first, "book_sale_before_settlement", book)
  return s


async def sent(session: AsyncSession, company: UUID, user: User, amount: Any = 12500, *, method: str = "accrual", **invoice: Any) -> tuple[UUID, UUID]:
  """A bank row and an unbooked faktura of a deferring company, sent and open."""
  t = await tx(session, company, user, amount)
  values: dict[str, Any] = {"total": 12500, "remaining_amount": 12500, "paid_amount": 0, "subtotal": 10000, "vat_amount": 2500, **invoice}
  inv = await insert_invoice(session, company, user.id, status="sent", invoice_date=date(2024, 6, 1), invoice_number="F-2024001", **values)
  await accrual(session, company, method)
  return t, inv


async def documents(session: AsyncSession, entry_id: str) -> list[str]:
  rows = await session.execute(text("SELECT file_name FROM document_attachments WHERE journal_entry_id = CAST(:e AS uuid)"), {"e": entry_id})
  return list(rows.scalars())


async def nothing_settled(session: AsyncSession, mi: MI, t: UUID, inv: UUID) -> None:
  assert mi.created == []
  assert mi.cash_created == []
  assert (await fetch_row(session, "invoices", inv))["status"] == "sent"
  assert await payments(session, inv) == []
  row = await fetch_row(session, "transactions", t)
  assert (row["invoice_id"], row["journal_entry_id"]) == (None, None)


class TestMatchBooksTheSaleFirst:
  @AT_PIN
  async def test_books_the_sale_first_then_clears_1510_with_the_payment_and_names_the_sale(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    t, inv = await sent(session, company, user)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["journal_entry_id"], body["sale_journal_entry_id"]) == ("paid", mi.ids["je-1"], mi.ids["je-sale"])
    # Planned on the payment date: the bank row's date.
    [(company_arg, user_arg, invoice_arg, settlement_date)] = sale.planned
    assert (company_arg, user_arg, settlement_date) == (str(company), str(user.id), "2024-06-15")
    assert (str(invoice_arg["id"]), invoice_arg["journal_entry_id"]) == (str(inv), None)
    assert sale.booked == [REQUIRED_PLAN]
    assert mi.order == ["sale", "create"]
    # The payment is the plain clearing against the receivable the sale booked.
    assert mi.created[0][2]["source_type"] == "invoice_paid"
    assert amounts(mi) == [("1930", 12500, 0), ("1510", 0, 12500)]

  @AT_PIN
  async def test_clears_what_the_sale_will_leave_on_1510_off_its_dry_run_no_voucher_holds_it_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = FOREIGN_PLAN
    mi.rate = {"currency": "EUR", "rate": 11.123, "date": "2024-06-15"}
    t, inv = await sent(session, company, user, 1965.43, **FOREIGN_INVOICE)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["invoice_status"] == "paid"
    assert set(amounts(mi)) >= FOREIGN_ROWS

  @AT_PIN
  async def test_re_attaches_the_invoice_pdf_from_the_sale_verifikat_booked_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    entry = await mi.real_entry("je-sale")
    await insert_document(session, company, user.id, journal_entry_id=UUID(entry["id"]), file_name="F-2024001.pdf")
    t, inv = await sent(session, company, user)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert await documents(session, mi.ids["je-1"]) == ["F-2024001.pdf"]

  @AT_PIN
  async def test_a_partial_payment_books_the_whole_sale_then_the_partial_clearing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    t, inv = await sent(session, company, user, 5000)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["invoice_status"], body["paid_amount"], body["remaining_amount"]) == ("partially_paid", 5000, 7500)
    assert len(sale.booked) == 1
    assert amounts(mi) == [("1930", 5000, 0), ("1510", 0, 5000)]
    assert mi.order == ["sale", "create"]

  @AT_PIN
  async def test_refuses_with_the_bokfor_code_and_writes_nothing_when_the_plan_refuses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = INVOICE_DATE_LOCKED
    t, inv = await sent(session, company, user)
    res = await match(client, t, inv)
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]["sale_first"], error["details"]["invoice_date"]) == ("PERIOD_LOCKED", True, "2024-06-01")
    assert sale.booked == []
    await nothing_settled(session, mi, t, inv)

  @AT_PIN
  async def test_refuses_with_the_bokfor_code_and_writes_nothing_when_booking_the_sale_is_refused(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    sale.refusal = sale_first.SaleFirstRefusal(
      code="INVOICE_BOOK_INVALID_STATUS", details={"currentStatus": "partially_paid", "sale_first": True, "invoice_id": "inv-1"}
    )
    t, inv = await sent(session, company, user)
    res = await match(client, t, inv)
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["sale_first"]) == ("INVOICE_BOOK_INVALID_STATUS", True)
    assert len(sale.booked) == 1
    await nothing_settled(session, mi, t, inv)

  @AT_PIN
  async def test_names_the_sale_in_posted_ids_when_the_payment_verifikat_then_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    mi.entry_answer = Exception("boom")
    t, inv = await sent(session, company, user)
    res = await match(client, t, inv)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_PAID_BOOK_FAILED"
    assert res.json()["error"]["details"]["posted_ids"] == {"sale_journal_entry_id": mi.ids["je-sale"]}
    assert (await fetch_row(session, "invoices", inv))["status"] == "sent"

  @AT_PIN
  async def test_an_already_booked_invoice_pays_as_before_with_no_sale_named(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    registration = await issued(session, company, user, 12500, [("3001", 10000), ("2611", 2500)])
    await insert_document(session, company, user.id, journal_entry_id=registration, file_name="F-2024001.pdf")
    t, inv = await sent(session, company, user, journal_entry_id=registration)
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == mi.ids["je-1"]
    assert "sale_journal_entry_id" not in res.json()
    assert len(sale.planned) == 1
    assert await documents(session, mi.ids["je-1"]) == ["F-2024001.pdf"]

  async def test_kontantmetoden_books_the_cash_entry_as_before(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    t, inv = await sent(session, company, user, method="cash")
    res = await match(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == mi.ids["je-cash"]
    assert "sale_journal_entry_id" not in res.json()
    assert len(mi.cash_created) == 1
    assert mi.created == []

  async def test_edited_rows_that_book_the_revenue_themselves_skip_the_plan(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    t, inv = await sent(session, company, user)
    res = await match(
      client,
      t,
      inv,
      lines=[
        {"account_number": "1930", "debit_amount": 12500, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
      ],
    )
    assert res.status_code == 200, res.text
    assert sale.planned == []
    assert "sale_journal_entry_id" not in res.json()

  @AT_PIN
  async def test_edited_rows_that_clear_1510_still_book_the_sale_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    t, inv = await sent(session, company, user)
    res = await match(
      client,
      t,
      inv,
      lines=[{"account_number": "1930", "debit_amount": 12500, "credit_amount": 0}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 12500}],
    )
    assert res.status_code == 200, res.text
    assert len(sale.planned) == 1
    assert res.json()["sale_journal_entry_id"] == mi.ids["je-sale"]
    assert mi.order == ["sale", "create"]


class TestPreviewShowsTheSaleFirst:
  async def preview(self, client: httpx.AsyncClient, t: UUID, inv: UUID) -> httpx.Response:
    return await client.get(f"/transactions/{t}/match-invoice/preview", params={"invoice_id": str(inv)})

  async def test_shows_the_sale_verifikat_above_the_payment_that_clears_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = REQUIRED_PLAN
    t, inv = await sent(session, company, user)
    res = await self.preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["books_sale_first"] is True
    assert res.json()["sale_entry"] == SALE_ENTRY
    [(company_arg, user_arg, invoice_arg, settlement_date)] = sale.planned
    assert (company_arg, user_arg, str(invoice_arg["id"]), settlement_date) == (str(company), str(user.id), str(inv), "2024-06-15")
    rows = {(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in res.json()["lines"]}
    assert rows == {("1930", 12500, 0), ("1510", 0, 12500)}
    # A preview writes nothing, the sale included.
    assert sale.booked == []

  async def test_shows_what_the_sale_will_leave_on_1510_as_the_post_clears_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = FOREIGN_PLAN
    mi.rate = {"currency": "EUR", "rate": 11.123, "date": "2024-06-15"}
    t, inv = await sent(session, company, user, 1965.43, **FOREIGN_INVOICE)
    res = await self.preview(client, t, inv)
    assert res.status_code == 200, res.text
    rows = {(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in res.json()["lines"]}
    assert rows >= FOREIGN_ROWS

  async def test_answers_the_refusal_the_post_would_answer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    sale.plan = INVOICE_DATE_LOCKED
    t, inv = await sent(session, company, user)
    res = await self.preview(client, t, inv)
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["sale_first"]) == ("PERIOD_LOCKED", True)

  async def test_says_no_sale_is_booked_first_when_none_is_required(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, sale: Sale
  ) -> None:
    registration = await issued(session, company, user, 12500, [("3001", 10000), ("2611", 2500)])
    t, inv = await sent(session, company, user, journal_entry_id=registration)
    res = await self.preview(client, t, inv)
    assert res.status_code == 200, res.text
    assert res.json()["books_sale_first"] is False
    assert res.json()["sale_entry"] is None
