"""Port of src/lib/transactions/__tests__/link-journal-entry-sale-first.test.ts (12): link_transaction_to_journal_entry
with an invoice, and the sale-first rule (api.invoices.sale_first).

A deferring company's invoice sent without its verifikat gets its sale booked by the Bokför step before the bank link is
written, when the linked verifikat clears the receivable (credits 151x). The rule's plan and booking answer what a case
says (they have their own suite). The bank row, verifikat and invoice are database rows, so the bank link core and the
settlement side run for real where the TS mocked them; write_bank_link is wrapped to record when it runs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import book_service, sale_first
from api.invoices.sale_first import (
  SALE_FIRST_NOT_REQUIRED,
  SaleFirstBooking,
  SaleFirstPlan,
  SaleFirstRefusal,
  book_sale_before_settlement,
  plan_sale_before_settlement_by_id,
)
from api.models.user import User
from api.operations.transactions import TRANSACTIONS_LINK_JOURNAL_ENTRY
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.operations.door import Door
from api.transactions import link_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]

ON = date(2026, 5, 20)
CLEARING = (("1930", 1000, 0), ("1510", 0, 1000))
REVENUE = (("1930", 1000, 0), ("3001", 0, 800), ("2611", 0, 200))
SALE_ENTRY = {
  "entry_date": "2026-05-02",
  "description": "Faktura F-9",
  "lines": [
    {"account_number": "1510", "debit_amount": 1000, "credit_amount": 0, "line_description": None},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 800, "line_description": None},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 200, "line_description": None},
  ],
  "total_debit": 1000,
  "total_credit": 1000,
  "balanced": True,
  "note": "n",
}


@dataclass
class Sale:
  session: AsyncSession
  company: UUID
  user: User
  tx_id: UUID
  plan: Any = SALE_FIRST_NOT_REQUIRED
  booking: Any = field(default_factory=lambda: SaleFirstBooking(journal_entry_id="je-sale", booked_here=True))
  # (step, what it was handed), in call order.
  calls: list[tuple[str, Any]] = field(default_factory=list)
  invoice_id: UUID | None = None

  def steps(self) -> list[str]:
    return [step for step, _ in self.calls]

  async def pair(self, lines: Any = CLEARING, *, total: int = 1000, invoice: bool = True) -> dict[str, str]:
    """The verifikat to link the row to, and the invoice it pays."""
    period = await insert_period(self.session, self.company, self.user.id)
    entry_id, _ = await insert_entry(self.session, self.company, self.user.id, period, lines, entry_date=ON, voucher_number=7)
    params = {"transactionId": str(self.tx_id), "journalEntryId": str(entry_id)}
    if invoice:
      self.invoice_id = await insert_invoice(self.session, self.company, self.user.id, total=total, invoice_number="F-9")
      params["invoiceId"] = str(self.invoice_id)
    if self.plan == "required":
      self.plan = SaleFirstPlan(required=True, invoice_id=str(self.invoice_id), entry=SALE_ENTRY, receivable_sek=Decimal(1000))
    return params

  async def link(self, lines: Any = CLEARING, *, total: int = 1000, invoice: bool = True, dry_run: bool = False) -> Any:
    params = await self.pair(lines, total=total, invoice=invoice)
    return await link_journal_entry.link_transaction_to_journal_entry(self.session, self.user.id, self.company, params, dry_run=dry_run)

  async def assert_nothing_written(self) -> None:
    assert not {"book", "write"} & set(self.steps())
    row = (await self.session.execute(text("SELECT journal_entry_id, invoice_id FROM transactions WHERE id = :t"), {"t": self.tx_id})).one()
    assert tuple(row) == (None, None)
    invoice = (await self.session.execute(text("SELECT status, paid_amount FROM invoices WHERE id = :i"), {"i": self.invoice_id})).one()
    assert tuple(invoice) == ("sent", 0)
    assert (await self.session.execute(text("SELECT count(*) FROM invoice_payments WHERE invoice_id = :i"), {"i": self.invoice_id})).scalar_one() == 0


@pytest_asyncio.fixture
async def sale(session: AsyncSession, company: UUID, user: User, recorder: Recorder, monkeypatch: pytest.MonkeyPatch) -> Sale:
  async with replica(session):
    tx_id = await insert_transaction(session, company, user.id, amount=1000, tx_date=ON, description="Inbetalning", merchant_name="Kund AB")
  s = Sale(session, company, user, tx_id)
  write = link_journal_entry.write_bank_link

  async def plan(ctx: sale_first.SaleFirstContext, invoice_id: Any, *, settlement_date: Any = None) -> Any:
    s.calls.append(("plan", (ctx.company_id, invoice_id)))
    return s.plan

  async def book(_ctx: Any, planned: Any) -> Any:
    if not planned.required:
      return SaleFirstBooking()
    s.calls.append(("book", planned))
    return s.booking

  async def record_write(*args: Any, **kwargs: Any) -> Any:
    s.calls.append(("write", None))
    return await write(*args, **kwargs)

  monkeypatch.setattr(sale_first, "plan_sale_before_settlement_by_id", plan)
  monkeypatch.setattr(sale_first, "book_sale_before_settlement", book)
  monkeypatch.setattr(link_journal_entry, "write_bank_link", record_write)
  return s


@asynccontextmanager
async def line_reads(session: AsyncSession) -> AsyncIterator[list[str]]:
  """The reads of the verifikat's lines after the bank link core's own (which asks for the currency too)."""
  reads: list[str] = []
  async with statements(session) as seen:
    yield reads
  reads += [s for s in seen if "FROM journal_entry_lines" in s and "amount_in_currency" not in s and "INSERT" not in s and "account_number, " in s]


class TestSaleFirst:
  async def test_a_verifikat_that_clears_1510_books_the_sale_before_the_bank_link_is_written(self, session: AsyncSession, company: UUID, sale: Sale) -> None:
    sale.plan = "required"
    async with line_reads(session) as reads:
      outcome = await sale.link()
    assert outcome["ok"] is True, outcome
    assert outcome["result"]["saleJournalEntryId"] == "je-sale"
    assert sale.calls == [("plan", (company, str(sale.invoice_id))), ("book", sale.plan), ("write", None)]
    # The settlement side reads the lines, then the sale-first check does.
    assert len(reads) == 2

  async def test_a_partial_payment_linked_to_a_1510_clearing_verifikat_books_the_sale_too(self, sale: Sale) -> None:
    sale.plan = "required"
    outcome = await sale.link(total=2500)
    assert outcome["ok"] is True, outcome
    assert (outcome["result"]["invoiceStatus"], outcome["result"]["saleJournalEntryId"]) == ("partially_paid", "je-sale")

  async def test_a_verifikat_that_books_the_revenue_itself_is_refused_by_the_settlement_side_before_any_sale(self, sale: Sale) -> None:
    sale.plan = "required"
    outcome = await sale.link(REVENUE)
    assert (outcome["ok"], outcome["code"]) == (False, "LINK_TX_INVOICE_SETTLEMENT_SIDE")
    assert outcome["details"] == {"settlementSide": "ar_credit", "accountPrefix": "151", "entrySide": "credit"}
    assert sale.calls == []
    await sale.assert_nothing_written()

  async def test_a_bokfor_refusal_answers_its_code_with_details_sale_first_and_writes_nothing(self, sale: Sale) -> None:
    details = {"currentStatus": "partially_paid", "sale_first": True, "invoice_id": "inv-1"}
    sale.plan = SaleFirstRefusal(code="INVOICE_BOOK_INVALID_STATUS", details=details)
    assert await sale.link() == {"ok": False, "code": "INVOICE_BOOK_INVALID_STATUS", "details": details}
    await sale.assert_nothing_written()

  async def test_a_refusal_while_booking_writes_no_bank_link(self, sale: Sale) -> None:
    sale.plan = "required"
    sale.booking = SaleFirstRefusal(code="INVOICE_BOOK_CONFLICT", details={"sale_first": True})
    outcome = await sale.link()
    assert (outcome["ok"], outcome["code"], outcome["details"]["sale_first"]) == (False, "INVOICE_BOOK_CONFLICT", True)
    assert sale.steps() == ["plan", "book"]

  async def test_unreadable_verifikat_lines_fail_closed_before_anything_is_written(self, session: AsyncSession, sale: Sale) -> None:
    sale.plan = "required"
    async with failing_statement(session, "SELECT account_number, credit_amount FROM journal_entry_lines", "statement timeout"):
      outcome = await sale.link()
    assert (outcome["ok"], outcome["code"]) == (False, "LINK_TX_DB_ERROR")
    assert outcome["details"] == {"reason": "journal entry lines unreadable"}
    await sale.assert_nothing_written()

  async def test_an_invoice_that_needs_nothing_first_reads_the_verifikat_lines_once_and_links_as_before(self, session: AsyncSession, sale: Sale) -> None:
    async with line_reads(session) as reads:
      outcome = await sale.link()
    assert outcome["ok"] is True, outcome
    assert outcome["result"]["saleJournalEntryId"] is None
    assert len(reads) == 1

  async def test_a_link_without_invoice_id_plans_nothing(self, sale: Sale) -> None:
    outcome = await sale.link(invoice=False)
    assert outcome["ok"] is True, outcome
    assert sale.steps() == ["write"]

  async def test_the_dry_run_carries_the_sale_verifikat_and_writes_nothing(self, sale: Sale) -> None:
    sale.plan = "required"
    outcome = await sale.link(dry_run=True)
    assert (outcome["ok"], outcome["dryRun"]) == (True, True)
    assert outcome["subject"] == {
      "transactionDescription": "Kund AB",
      "transactionAmount": 1000,
      "transactionCurrency": "SEK",
      "transactionDate": "2026-05-20",
      "voucherDate": "2026-05-20",
      "invoiceNumber": "F-9",
      "saleEntry": SALE_ENTRY,
    }
    assert outcome["result"]["saleJournalEntryId"] is None
    await sale.assert_nothing_written()


class TestTheRealRule:
  """No TS case: the rule itself behind the link, with the Bokför step (book_invoice) as the only seam, so its refusals and
  failures run with the logger the link hands it."""

  @pytest_asyncio.fixture
  async def bokfor(self, session: AsyncSession, company: UUID, sale: Sale, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The dry_run of each Bokför call: the dry run is ok, the commit finds the invoice claimed."""
    await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
    dry_runs: list[bool] = []

    async def book_invoice(_session: Any, *, dry_run: bool = False, **_: Any) -> book_service.Outcome:
      dry_runs.append(dry_run)
      if dry_run:
        return book_service.Outcome(ok=True, dry_run=True, preview={"journal_entry": SALE_ENTRY})
      return book_service.Outcome(ok=False, code="INVOICE_BOOK_CONFLICT")

    monkeypatch.setattr(sale_first, "plan_sale_before_settlement_by_id", plan_sale_before_settlement_by_id)
    monkeypatch.setattr(sale_first, "book_sale_before_settlement", book_sale_before_settlement)
    monkeypatch.setattr(sale_first, "book_invoice", book_invoice)
    return dry_runs

  async def test_a_commit_the_bokfor_step_refuses_answers_its_code_and_writes_no_bank_link(self, sale: Sale, bokfor: list[bool]) -> None:
    outcome = await sale.link()
    assert (outcome["ok"], outcome["code"], outcome["details"]["sale_first"]) == (False, "INVOICE_BOOK_CONFLICT", True)
    assert bokfor == [True, False]
    await sale.assert_nothing_written()

  async def test_unreadable_company_settings_answer_invoice_book_failed_before_anything_is_booked(
    self, session: AsyncSession, sale: Sale, bokfor: list[bool]
  ) -> None:
    async with failing_statement(session, "SELECT accounting_method, defer_invoice_booking FROM company_settings", "statement timeout"):
      outcome = await sale.link()
    assert (outcome["ok"], outcome["code"], outcome["details"]["sale_first"]) == (False, "INVOICE_BOOK_FAILED", True)
    assert bokfor == []
    await sale.assert_nothing_written()


class TestTheOperationsPreview:
  async def run(self, sale: Sale, *, dry_run: bool) -> Any:
    sale.plan = "required"
    pair = await sale.pair()
    body = {"transaction_id": pair["transactionId"], "journal_entry_id": pair["journalEntryId"], "invoice_id": pair["invoiceId"]}
    return await Door(sale.session, sale.company, sale.user.id).call(TRANSACTIONS_LINK_JOURNAL_ENTRY, body, dry_run=dry_run)

  async def test_the_dry_run_preview_names_the_sale_the_approval_books_first(self, sale: Sale) -> None:
    outcome = await self.run(sale, dry_run=True)
    assert (outcome.preview["books_sale_first"], outcome.preview["sale_entry"]) == (True, SALE_ENTRY)

  async def test_the_staged_approval_card_carries_the_sale_entry_and_the_next_step_names_it(self) -> None:
    mcp = TRANSACTIONS_LINK_JOURNAL_ENTRY.mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.preview is not None
    assert mcp.stage.extras is not None
    preview = {"invoice_status": "paid", "transaction_date": "2026-05-20", "voucher_date": "2026-05-20", "sale_entry": SALE_ENTRY}
    card = mcp.stage.preview({}, preview)
    assert (card["books_sale_first"], card["sale_entry"]) == (True, SALE_ENTRY)
    assert "sale verifikat is booked first" in mcp.stage.extras({"invoice_id": "inv-1"}, preview)["next"]["description"]
    assert "books_sale_first" not in mcp.stage.preview({}, {"invoice_status": "paid"})

  async def test_a_committed_link_answers_sale_journal_entry_id(self, sale: Sale) -> None:
    sale_entry_id = str(uuid4())
    sale.booking = SaleFirstBooking(journal_entry_id=sale_entry_id, booked_here=True)
    outcome = await self.run(sale, dry_run=False)
    assert (outcome.data["sale_journal_entry_id"], outcome.data["invoice_status"]) == (sale_entry_id, "paid")
