"""Port of src/lib/invoices/__tests__/settle-invoice-payment-sale-first.test.ts (16): settle_invoice_payment books the sale
first for a deferring company's unbooked invoice (faktureringsmetoden with defer_invoice_booking).

The TS mocked bookInvoice, checkPeriodLock and the entry generators. Here the Bokför step (spied), the period lock and the
engine run for real, and the cases read the verifikat back. Bokför itself does not book an öresavrundning from these rows,
so the öre cases give its two answers from such a sale: the dry run's lines, and the verifikat it posts."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.propose_payment_lines import propose_payment_lines
from api.bookkeeping.rows import pg_row
from api.events.bus import event_bus
from api.invoices import sale_first
from api.invoices.book_service import Outcome, book_invoice
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.models.user import User
from api.tests.invoicing.conftest import insert_items, invoice_row, upsert_settings
from api.tests.invoicing.deferred_invoices import book_rounded_sale, deferring_company, entry_count, ore_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = tuple[str, float, float]

SALE: list[Line] = [("1510", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)]
ORE_SALE_LINES: list[dict[str, Any]] = [
  {"account_number": "1510", "debit_amount": 1000, "credit_amount": 0, "line_description": None},
  {"account_number": "3001", "debit_amount": 0, "credit_amount": 799.8, "line_description": None},
  {"account_number": "2611", "debit_amount": 0, "credit_amount": 199.95, "line_description": None},
  {"account_number": "3740", "debit_amount": 0, "credit_amount": 0.25, "line_description": "Öresavrundning"},
]


def rows(*lines: Line) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  # The dry_run flag of every Bokför call.
  bokfor: list[bool] = field(default_factory=list)
  entries_after_bokfor: int | None = None
  events: list[Any] = field(default_factory=list)
  # What Bokför answers in place of the real step.
  answer: Callable[..., Awaitable[Outcome]] | None = None

  async def read(self, invoice_id: UUID) -> dict[str, Any]:
    return {**pg_row(await invoice_row(self.session, invoice_id)), "customer": {"name": "Kund AB"}}

  async def invoice(self, **columns: Any) -> dict[str, Any]:
    """unbookedInvoice: 1 000 kr + 25 % moms, sent without a verifikat."""
    values: dict[str, Any] = {
      "invoice_number": "F-1042",
      "subtotal": Decimal(1000),
      "vat_amount": Decimal(250),
      "total": Decimal(1250),
      "remaining_amount": Decimal(1250),
      **columns,
    }
    invoice_id = await ore_invoice(self.session, self.company, self.user, **values)
    await self.session.execute(text("DELETE FROM invoice_items WHERE invoice_id = :i"), {"i": invoice_id})
    item = {"description": "Konsult", "quantity": 1, "unit": "st", "unit_price": 1000, "line_total": 1000, "vat_rate": 25, "vat_amount": 250}
    await insert_items(self.session, invoice_id, [item])
    invoice = await self.read(invoice_id)
    items = await self.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i"), {"i": invoice_id})
    return {**invoice, "items": [pg_row(i) for i in items.mappings()]}

  async def ore_invoice(self) -> dict[str, Any]:
    return await self.read(await ore_invoice(self.session, self.company, self.user))

  async def settle(self, invoice: dict[str, Any], **params: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
      "settlement_account_number": "1930",
      "payment_amount_in_invoice_currency": 1250,
      "payment_date": "2026-10-12",
      "accounting_method": "accrual",
      "entity_type": "aktiebolag",
    }
    return await settle_invoice_payment(self.session, self.company, self.user.id, invoice=invoice, **{**base, **params})

  async def entry(self, entry_id: str | None) -> tuple[Any, list[Line]]:
    assert entry_id is not None
    header = (await self.session.execute(text("SELECT * FROM journal_entries WHERE id = CAST(:e AS uuid)"), {"e": entry_id})).mappings().one()
    assert header["status"] == "posted"
    lines = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY 1"), {"e": entry_id}
    )
    return header, [(row.account_number, float(row.debit_amount), float(row.credit_amount)) for row in lines]

  async def assert_sale_then_payment(self, result: dict[str, Any]) -> None:
    sale, _ = await self.entry(result["saleJournalEntryId"])
    payment, _ = await self.entry(result["journalEntryId"])
    assert (sale["entry_date"], payment["entry_date"]) == (date(2026, 9, 10), date(2026, 10, 12))
    # The sale was the only verifikat when Bokför returned.
    assert (self.entries_after_bokfor, await entry_count(self.session, self.company)) == (1, 2)

  async def payment_rows(self, invoice: dict[str, Any]) -> int:
    count = text("SELECT count(*) FROM invoice_payments WHERE invoice_id = CAST(:i AS uuid)")
    return (await self.session.execute(count, {"i": invoice["id"]})).scalar_one()

  async def assert_nothing_written(self, invoice: dict[str, Any]) -> None:
    assert await entry_count(self.session, self.company) == 0
    assert await self.payment_rows(invoice) == 0
    stored = await invoice_row(self.session, UUID(invoice["id"]))
    assert (stored["status"], stored["paid_amount"], stored["journal_entry_id"]) == ("sent", 0, None)


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await deferring_company(session, monkeypatch, company, user)
  world = World(session, company, user)

  async def spy(s: AsyncSession, **kwargs: Any) -> Outcome:
    world.bokfor.append(kwargs["dry_run"])
    outcome = await (world.answer or book_invoice)(s, **kwargs)
    if not kwargs["dry_run"]:
      world.entries_after_bokfor = await entry_count(s, company)
    return outcome

  async def emit(event: Any, *_args: Any, **_kwargs: Any) -> None:
    world.events.append(event)

  monkeypatch.setattr(sale_first, "book_invoice", spy)
  monkeypatch.setattr(event_bus, "emit", emit)
  return world


class TestTheSaleFirstForADeferringCompany:
  async def test_books_the_sale_through_the_bokfor_step_then_clears_1510_with_the_payment(self, w: World) -> None:
    invoice = await w.invoice()
    result = await w.settle(invoice)
    assert (result["ok"], result["newStatus"], result["warnings"]) == (True, "paid", []), result
    # The dry run plans, the real step books; the sale is booked before the payment.
    assert w.bokfor == [True, False]
    await w.assert_sale_then_payment(result)
    assert (await w.entry(result["saleJournalEntryId"]))[1] == SALE
    # The payment is the 1510 clearing, never the kontantmetoden cash entry.
    header, lines = await w.entry(result["journalEntryId"])
    assert (header["source_type"], lines) == ("invoice_paid", [("1510", 0, 1250), ("1930", 1250, 0)])
    assert await w.payment_rows(invoice) == 1
    # invoice.paid carries the verifikat the invoice now has.
    [paid] = [e for e in w.events if e.type == "invoice.paid"]
    assert (paid.payload.invoice["journal_entry_id"], paid.payload.invoice["status"]) == (result["saleJournalEntryId"], "paid")

  async def test_refuses_the_payment_with_the_bokfor_code_and_writes_nothing_when_bokfor_refuses(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, bookkeeping_locked_through=date(2026, 1, 31))
    invoice = await w.invoice(invoice_date=date(2026, 1, 15))
    result = await w.settle(invoice)
    assert (result["ok"], result["code"]) == (False, "SALE_FIRST_REFUSED")
    refusal = result["refusal"]
    period = await w.session.scalar(
      text("SELECT id FROM fiscal_periods WHERE company_id = :c AND '2026-01-15' BETWEEN period_start AND period_end"), {"c": w.company}
    )
    assert (refusal.ok, refusal.code, refusal.error) == (False, "PERIOD_LOCKED", None)
    assert refusal.details == {
      "reason": "company_lock_date_covers",
      "fiscal_period_id": str(period),
      "invoice_date": "2026-01-15",
      "sale_first": True,
      "invoice_id": invoice["id"],
    }
    assert w.bokfor == [True]
    await w.assert_nothing_written(invoice)

  async def test_refuses_a_locked_payment_date_before_the_bokfor_step_runs_at_all(self, w: World) -> None:
    await w.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE company_id = :c"), {"c": w.company})
    invoice = await w.invoice()
    result = await w.settle(invoice)
    assert (result["ok"], result["code"], result["refusal"].code) == (False, "SALE_FIRST_REFUSED", "PERIOD_LOCKED")
    details = result["refusal"].details
    assert (details["payment_date"], details["sale_first"]) == ("2026-10-12", True)
    assert w.bokfor == []
    await w.assert_nothing_written(invoice)

  async def test_books_the_sale_then_a_partial_payment_from_custom_clearing_lines(self, w: World) -> None:
    lines = rows(("1930", 500, 0), ("1510", 0, 500))
    result = await w.settle(await w.invoice(), payment_amount_in_invoice_currency=500, custom_lines=lines)
    assert (result["ok"], result["newStatus"], result["newPaidAmount"], result["newRemaining"]) == (True, "partially_paid", 500, 750), result
    assert w.bokfor == [True, False]
    await w.assert_sale_then_payment(result)
    header, booked = await w.entry(result["journalEntryId"])
    assert (header["source_type"], booked) == ("invoice_paid", [("1510", 0, 500), ("1930", 500, 0)])

  async def test_books_no_sale_for_custom_lines_that_book_the_revenue_themselves(self, w: World) -> None:
    lines = rows(("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    result = await w.settle(await w.invoice(), custom_lines=lines)
    assert (result["ok"], result["newStatus"], result["saleJournalEntryId"]) == (True, "paid", None), result
    assert (await w.entry(result["journalEntryId"]))[1] == [("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)]
    assert (w.bokfor, await entry_count(w.session, w.company)) == ([], 1)

  async def test_never_calls_bokfor_for_an_invoice_booked_at_issue(self, w: World) -> None:
    invoice = await w.invoice()

    issued = await book_invoice(w.session, company_id=w.company, user_id=w.user.id, log=structlog.get_logger(), invoice_id=invoice["id"])
    assert issued.ok
    result = await w.settle({**invoice, **await w.read(UUID(invoice["id"]))})
    assert (result["ok"], result["saleJournalEntryId"]) == (True, None), result
    assert (await w.entry(result["journalEntryId"]))[1] == [("1510", 0, 1250), ("1930", 1250, 0)]
    assert w.bokfor == []

  async def test_never_calls_bokfor_under_kontantmetoden_the_cash_entry_books_the_sale_at_payment(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, accounting_method="cash", defer_invoice_booking=False)
    result = await w.settle(await w.invoice(), accounting_method="cash")
    assert (result["ok"], result["saleJournalEntryId"]) == (True, None), result
    header, lines = await w.entry(result["journalEntryId"])
    assert (header["source_type"], lines) == ("invoice_cash_payment", [("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)])
    assert (w.bokfor, await entry_count(w.session, w.company)) == ([], 1)

  async def test_books_no_sale_first_for_a_kontantfaktura_paid_at_issue_its_cash_entry_books_the_sale(self, w: World) -> None:
    # A deferring company issues the invoice already paid (crm#1281): one cash verifikat, no 1510 leg.
    result = await w.settle(await w.invoice(), payment_date="2026-09-10", recognize_sale_at_payment=True)
    assert (result["ok"], result["newStatus"], result["saleJournalEntryId"]) == (True, "paid", None), result
    header, lines = await w.entry(result["journalEntryId"])
    assert (header["source_type"], lines) == ("invoice_cash_payment", [("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000)])
    assert (w.bokfor, await entry_count(w.session, w.company)) == ([], 1)

  async def test_books_no_sale_for_a_proforma_which_carries_no_verifikat_at_all(self, w: World) -> None:
    result = await w.settle(await w.invoice(document_type="proforma"))
    assert (result["ok"], result["journalEntryId"], result["saleJournalEntryId"]) == (True, None, None), result
    assert (w.bokfor, await entry_count(w.session, w.company)) == ([], 0)


def dialog_rows(invoice: dict[str, Any], carried_sek: Any) -> list[dict[str, Any]]:
  """The rows PaymentBookingDialog proposes and submits, from the figure it gives the proposal as what the payment clears on
  1510: for an invoice with no verifikat, GET mark-paid answers what the sale will leave there."""
  proposed = propose_payment_lines(
    {
      "invoice": {**invoice, "carried_sek": carried_sek},
      "accountingMethod": "accrual",
      "entityType": "aktiebolag",
      "paymentAccount": "1930",
      "companyOreRounding": True,
    }
  )
  return rows(*((line["account_number"], float(line["debit_amount"] or 0), float(line["credit_amount"] or 0)) for line in proposed))


class TestThePaymentClearsWhatTheSaleBookedFirstLeavesOn1510:
  """A sale that books the öresavrundning (1510 at the rounded "Att betala" 1 000, the 0,25 on 3740) leaves 1 000 on 1510
  while the reskontra owes 999,75: the payment clears the 1 000, or 0,25 stays on 1510 or 3740 takes the öre twice."""

  @pytest.fixture(autouse=True)
  def ore_sale(self, w: World) -> None:
    async def bokfor(session: AsyncSession, **kwargs: Any) -> Outcome:
      if kwargs["dry_run"]:
        outcome = await book_invoice(session, **kwargs)
        if outcome.ok:
          outcome.preview["journal_entry"] = {**outcome.preview["journal_entry"], "lines": ORE_SALE_LINES}
        return outcome
      invoice_id = UUID(kwargs["invoice_id"])
      await book_rounded_sale(session, w.company, w.user, invoice_id)
      stored = await w.read(invoice_id)
      return Outcome(ok=True, data={"invoice": stored, "journal_entry_id": stored["journal_entry_id"]})

    w.answer = bokfor

  async def balance(self, w: World, account: str) -> Decimal:
    total = await w.session.scalar(
      text("""
        SELECT sum(l.debit_amount - l.credit_amount) FROM journal_entry_lines l
          JOIN journal_entries je ON je.id = l.journal_entry_id WHERE je.company_id = :c AND l.account_number = :a
      """),
      {"c": w.company, "a": account},
    )
    return total or Decimal(0)

  async def test_the_generated_payment_clears_the_1000_the_sale_debited_not_the_999_75_the_reskontra_owes(self, w: World) -> None:
    result = await w.settle(await w.ore_invoice(), payment_amount_in_invoice_currency=999.75)
    assert (result["ok"], result["newStatus"]) == (True, "paid"), result
    assert result["saleJournalEntryId"] is not None
    # The ledger is read after the sale is booked, though the row named no verifikat.
    assert w.bokfor == [True, False]
    assert (await w.entry(result["journalEntryId"]))[1] == [("1510", 0, 1000), ("1930", 1000, 0)]
    assert await self.balance(w, "1510") == 0

  async def test_plans_lines_against_the_ledger_when_a_concurrent_bokfor_booked_the_sale_since_the_row_was_read(self, w: World) -> None:
    async def booked_in_between(session: AsyncSession, **kwargs: Any) -> Outcome:
      await book_rounded_sale(session, w.company, w.user, UUID(kwargs["invoice_id"]))
      outcome = await book_invoice(session, **kwargs)
      assert outcome.code == "INVOICE_BOOK_ALREADY_BOOKED"
      return outcome

    w.answer = booked_in_between
    lines = rows(("1930", 1000, 0), ("1510", 0, 1000))
    result = await w.settle(await w.ore_invoice(), payment_amount_in_invoice_currency=1000, custom_lines=lines)
    assert (result["ok"], result["newStatus"], result["newRemaining"], result["saleJournalEntryId"]) == (True, "paid", 0, None), result
    assert w.bokfor == [True]
    assert await self.balance(w, "1510") == 0

  async def test_accepts_lines_that_clear_the_1000_with_no_3740_of_their_own(self, w: World) -> None:
    lines = rows(("1930", 1000, 0), ("1510", 0, 1000))
    result = await w.settle(await w.ore_invoice(), payment_amount_in_invoice_currency=1000, custom_lines=lines)
    assert (result["ok"], result["newStatus"], result["newRemaining"]) == (True, "paid", 0), result
    assert result["saleJournalEntryId"] is not None
    assert w.bokfor == [True, False]

  async def test_settles_the_rows_the_payment_dialog_proposes_from_what_the_sale_will_leave_on_1510(self, w: World) -> None:
    invoice = await w.ore_invoice()
    lines = dialog_rows(invoice, sale_first.sale_receivable_sek({"lines": ORE_SALE_LINES}))
    assert lines == rows(("1930", 1000, 0), ("1510", 0, 1000))
    result = await w.settle(invoice, payment_amount_in_invoice_currency=1000, custom_lines=lines)
    assert (result["ok"], result["newStatus"], result["newRemaining"]) == (True, "paid", 0), result
    assert result["saleJournalEntryId"] is not None
    assert (await self.balance(w, "1510"), await self.balance(w, "3740")) == (0, Decimal("-0.25"))

  async def test_refuses_the_rows_the_dialog_proposed_from_the_ledger_which_has_no_sale_yet(self, w: World) -> None:
    invoice = await w.ore_invoice()
    lines = dialog_rows(invoice, None)
    assert lines == rows(("1930", 1000, 0), ("1510", 0, 999.75), ("3740", 0, 0.25))
    result = await w.settle(invoice, payment_amount_in_invoice_currency=1000, custom_lines=lines)
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_proposes_the_same_rows_as_before_for_a_sale_that_leaves_the_reskontra_on_1510(self, w: World) -> None:
    invoice = await w.ore_invoice()
    assert dialog_rows(invoice, 999.75) == dialog_rows(invoice, None)

  async def test_refuses_lines_that_book_the_ore_on_3740_again_before_the_sale_is_written(self, w: World) -> None:
    invoice = await w.ore_invoice()
    lines = rows(("1930", 1000, 0), ("1510", 0, 999.75), ("3740", 0, 0.25))
    result = await w.settle(invoice, payment_amount_in_invoice_currency=1000, custom_lines=lines)
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    assert w.bokfor == [True]
    await w.assert_nothing_written(invoice)
