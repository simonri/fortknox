"""Port of src/lib/invoices/__tests__/sale-first.test.ts (38): settling a customer invoice that a deferring company
(faktureringsmetoden with defer_invoice_booking) has not booked yet books its sale first, through the Bokför step, and a
refusal there refuses the payment.

The company, its räkenskapsår and its invoices are real rows, the period-lock verdict is the real one read over them, and
only the Bokför step (book_invoice) is scripted, as in the TS; the doors' own tests (test_mark_paid_sale_first and the
like) run the real one. The TS read which tables the mock was asked for; here it is the statements sent to Postgres. A read
that fails is one Postgres refuses: an id that is no uuid."""

import re
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.service import FiscalPeriodNotFoundError
from api.invoices import sale_first
from api.invoices.book_service import Outcome
from api.invoices.sale_first import (
  SALE_FIRST_NOT_REQUIRED,
  SaleFirstBatchPlan,
  SaleFirstBooking,
  SaleFirstContext,
  SaleFirstPlan,
  SaleFirstRefusal,
  book_sale_before_settlement,
  book_sales_before_batch_settlement,
  clears_receivable,
  plan_sale_before_settlement,
  plan_sale_before_settlement_by_id,
  plan_sales_before_batch_settlement,
  sale_first_preview,
  sale_first_refusal_code,
  settlement_books_sale_first,
)
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.ledger.conftest import insert_entry
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

DEFERRING = {"accounting_method": "accrual", "defer_invoice_booking": True}
BOOKS_AT_ISSUE = {"accounting_method": "accrual", "defer_invoice_booking": False}
KONTANT = {"accounting_method": "cash", "defer_invoice_booking": True}
UNBOOKED = {"id": "inv-1", "journal_entry_id": None, "document_type": "invoice", "credited_invoice_id": None}
PAID_ON = "2026-10-10"
NOT_AN_ID = "not-a-uuid"

SALE_ENTRY: dict[str, Any] = {
  "fiscal_period_id": "fp-1",
  "entry_date": "2026-09-10",
  "description": "Kundfaktura F-1042",
  "lines": [
    {"account_number": "1510", "debit_amount": 1250, "credit_amount": 0, "line_description": None},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000, "line_description": None},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 250, "line_description": None},
  ],
  "total_debit": 1250,
  "total_credit": 1250,
  "balanced": True,
  "note": "preview",
}


def dry_run_ok() -> Outcome:
  return Outcome(ok=True, dry_run=True, preview={"journal_entry": SALE_ENTRY})


def booked_as(journal_entry_id: str, *warnings: dict[str, str]) -> Outcome:
  return Outcome(ok=True, data={"journal_entry_id": journal_entry_id}, warnings=list(warnings))


def required_plan(invoice_id: UUID | str) -> SaleFirstPlan:
  return SaleFirstPlan(required=True, invoice_id=str(invoice_id), entry=SALE_ENTRY, receivable_sek=Decimal(1250))


class Bokfor:
  """The scripted Bokför step: `answers` in order, then `default`; `calls` are (invoice id, dry run)."""

  def __init__(self) -> None:
    self.default: Outcome | Exception = dry_run_ok()
    self.answers: list[Outcome] = []
    self.calls: list[tuple[str, bool]] = []

  async def __call__(self, _session: Any, *, invoice_id: str, dry_run: bool = False, **_kwargs: Any) -> Outcome:
    self.calls.append((invoice_id, dry_run))
    answer = self.answers.pop(0) if self.answers else self.default
    if isinstance(answer, Exception):
      raise answer
    return answer


class Company:
  """The company settling its invoices."""

  def __init__(self, session: AsyncSession, company_id: UUID, user: User) -> None:
    self.session, self.id, self.user = session, company_id, user
    self.ctx = SaleFirstContext(session=session, company_id=company_id, user_id=user.id, log=structlog.get_logger())
    self.unreadable = SaleFirstContext(session=session, company_id=NOT_AN_ID, user_id=user.id, log=structlog.get_logger())
    self.period: UUID | None = None
    self.numbers = count(1042)

  async def books(self, settings: dict[str, Any]) -> None:
    await upsert_settings(self.session, self.id, self.user.id, **settings)
    self.period = await insert_fiscal_period(self.session, self.user.id, self.id)

  async def invoice(self, **columns: Any) -> str:
    return str(await insert_invoice(self.session, self.id, self.user.id, status="sent", invoice_number=f"F-{next(self.numbers)}", **columns))

  async def verifikat(self) -> UUID:
    assert self.period is not None
    entry, _ = await insert_entry(self.session, self.id, self.user.id, self.period, [("1510", 1250, 0), ("3001", 0, 1250)], entry_date=date(2026, 9, 10))
    return entry

  async def booked_invoice(self) -> tuple[str, str]:
    entry = await self.verifikat()
    return await self.invoice(journal_entry_id=entry), str(entry)

  async def lock_year(self) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": self.period})

  async def close_year(self) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now(), locked_at = now() WHERE id = :p"), {"p": self.period})


class Reads:
  """The company_settings and invoices reads since the last `clear`, in order."""

  def __init__(self) -> None:
    self.tables: list[str] = []

  def record(self, _connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if found := re.search(r"^\s*SELECT\b.*?\bFROM (company_settings|invoices)\b", statement, re.DOTALL):
      self.tables.append(found[1])

  def clear(self) -> None:
    self.tables.clear()


@pytest.fixture
def bokfor(monkeypatch: pytest.MonkeyPatch) -> Bokfor:
  step = Bokfor()
  monkeypatch.setattr(sale_first, "book_invoice", step)
  return step


@pytest.fixture
def lock_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The dates the real period-lock check was asked for."""
  real = sale_first.public_v1.check_period_lock
  dates: list[str] = []

  async def spy(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
    dates.append(day)
    return await real(session, company_id, day)

  monkeypatch.setattr(sale_first.public_v1, "check_period_lock", spy)
  return dates


@pytest_asyncio.fixture
async def shop(session: AsyncSession, company: UUID, user: User) -> Company:
  return Company(session, company, user)


@pytest_asyncio.fixture
async def _connection(session: AsyncSession) -> Any:
  return (await session.connection()).sync_connection


@pytest.fixture
def reads(_connection: Any) -> Iterator[Reads]:
  recorded = Reads()
  event.listen(_connection, "before_cursor_execute", recorded.record)
  yield recorded
  event.remove(_connection, "before_cursor_execute", recorded.record)


def refusal(code: str, invoice_id: str, **details: Any) -> SaleFirstRefusal:
  return SaleFirstRefusal(code=code, details={**details, "sale_first": True, "invoice_id": invoice_id})


class TestSettlementBooksSaleFirst:
  def test_is_true_only_for_an_unbooked_faktura_of_a_company_that_books_in_a_separate_step(self) -> None:
    assert settlement_books_sale_first(DEFERRING, UNBOOKED) is True
    assert settlement_books_sale_first(DEFERRING, {"id": "inv-1"}) is True

  def test_is_false_for_a_booked_invoice_a_credit_note_and_documents_that_are_not_fakturor(self) -> None:
    for other in (
      {"journal_entry_id": "je-1"},
      {"total": -500},
      {"credited_invoice_id": "inv-0"},
      {"document_type": "proforma"},
      {"document_type": "quote"},
      {"document_type": "delivery_note"},
    ):
      assert settlement_books_sale_first(DEFERRING, {**UNBOOKED, **other}) is False
    assert settlement_books_sale_first(DEFERRING, None) is False

  def test_is_false_under_kontantmetoden_for_a_company_that_books_at_issue_and_with_no_settings_row(self) -> None:
    assert settlement_books_sale_first(KONTANT, UNBOOKED) is False
    assert settlement_books_sale_first(BOOKS_AT_ISSUE, UNBOOKED) is False
    # No settings row: the historical default, faktureringsmetoden booked at issue.
    assert settlement_books_sale_first(None, UNBOOKED) is False


@pytest.mark.asyncio
class TestPlanSaleBeforeSettlement:
  async def test_reads_nothing_for_an_invoice_that_already_has_its_verifikat(self, shop: Company, bokfor: Bokfor, lock_checks: list[str], reads: Reads) -> None:
    plan = await plan_sale_before_settlement(shop.ctx, {**UNBOOKED, "journal_entry_id": "je-1"}, settlement_date=PAID_ON)
    assert plan == SALE_FIRST_NOT_REQUIRED
    assert (reads.tables, bokfor.calls, lock_checks) == ([], [], [])

  async def test_fails_closed_when_the_company_settings_cannot_be_read(self, shop: Company, bokfor: Bokfor) -> None:
    assert await plan_sale_before_settlement(shop.unreadable, UNBOOKED, settlement_date=PAID_ON) == refusal("INVOICE_BOOK_FAILED", "inv-1")
    assert bokfor.calls == []

  @pytest.mark.parametrize("settings", [KONTANT, BOOKS_AT_ISSUE], ids=["kontantmetoden", "a company that books at issue"])
  async def test_needs_nothing_booked_first(self, shop: Company, bokfor: Bokfor, lock_checks: list[str], reads: Reads, settings: dict[str, Any]) -> None:
    await shop.books(settings)
    reads.clear()
    assert await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON) == SALE_FIRST_NOT_REQUIRED
    assert (reads.tables, bokfor.calls, lock_checks) == (["company_settings"], [], [])

  async def test_plans_the_bokfor_dry_run_for_a_deferring_companys_unbooked_invoice(self, shop: Company, bokfor: Bokfor, lock_checks: list[str]) -> None:
    await shop.books(DEFERRING)
    assert await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON) == required_plan("inv-1")
    assert (lock_checks, bokfor.calls) == ([PAID_ON], [("inv-1", True)])

  async def test_checks_no_date_when_the_settlement_posts_no_verifikat_of_its_own(self, shop: Company, bokfor: Bokfor, lock_checks: list[str]) -> None:
    await shop.books(DEFERRING)
    assert await plan_sale_before_settlement(shop.ctx, UNBOOKED) == required_plan("inv-1")
    assert (lock_checks, bokfor.calls) == ([], [("inv-1", True)])

  async def test_refuses_a_locked_payment_date_with_period_locked_before_the_bokfor_step_runs(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    await shop.lock_year()
    plan = await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON)
    assert plan == refusal("PERIOD_LOCKED", "inv-1", reason="period_locked_at_set", fiscal_period_id=str(shop.period), payment_date=PAID_ON)
    assert bokfor.calls == []

  async def test_refuses_a_payment_date_no_fiscal_year_covers(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    plan = await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date="2031-01-01")
    assert plan == refusal("INVOICE_PAID_NO_FISCAL_PERIOD", "inv-1", payment_date="2031-01-01")
    assert bokfor.calls == []

  async def test_passes_a_bokfor_refusal_through_with_its_code_and_details_marked_sale_first(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    details = {"reason": "company_lock_date_covers", "invoice_date": "2026-01-15"}
    bokfor.default = Outcome(ok=False, code="PERIOD_LOCKED", details=details)
    assert await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON) == refusal("PERIOD_LOCKED", "inv-1", **details)

  async def test_keeps_a_typed_bookkeeping_error_from_the_entry_builder(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    typed = FiscalPeriodNotFoundError()
    bokfor.default = Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=typed)
    plan = await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON)
    assert isinstance(plan, SaleFirstRefusal)
    assert (plan.code, plan.details) == ("INVOICE_BOOK_FAILED", {"sale_first": True, "invoice_id": "inv-1"})
    assert plan.error is typed

  async def test_needs_nothing_when_a_concurrent_bokfor_booked_the_invoice_since_it_was_read_and_says_so(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    bokfor.default = Outcome(ok=False, code="INVOICE_BOOK_ALREADY_BOOKED")
    # booked_since: the row's empty journal_entry_id is stale, the ledger has the sale.
    assert await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON) == SaleFirstPlan(required=False, booked_since=True)

  async def test_refuses_a_partially_paid_invoice_the_way_the_bokfor_step_does(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    bokfor.default = Outcome(ok=False, code="INVOICE_BOOK_INVALID_STATUS", details={"currentStatus": "partially_paid"})
    plan = await plan_sale_before_settlement(shop.ctx, UNBOOKED, settlement_date=PAID_ON)
    assert plan == refusal("INVOICE_BOOK_INVALID_STATUS", "inv-1", currentStatus="partially_paid")


@pytest.mark.asyncio
class TestPlanSaleBeforeSettlementById:
  async def test_reads_no_invoice_for_a_company_that_books_at_issue(self, shop: Company, bokfor: Bokfor, reads: Reads) -> None:
    await shop.books(BOOKS_AT_ISSUE)
    invoice_id = await shop.invoice()
    reads.clear()
    assert await plan_sale_before_settlement_by_id(shop.ctx, invoice_id) == SALE_FIRST_NOT_REQUIRED
    assert (reads.tables, bokfor.calls) == (["company_settings"], [])

  async def test_reads_the_invoice_for_a_deferring_company_and_plans_an_unbooked_one(self, shop: Company, bokfor: Bokfor, reads: Reads) -> None:
    await shop.books(DEFERRING)
    invoice_id = await shop.invoice()
    reads.clear()
    assert await plan_sale_before_settlement_by_id(shop.ctx, invoice_id) == required_plan(invoice_id)
    assert (reads.tables, bokfor.calls) == (["company_settings", "invoices"], [(invoice_id, True)])

  async def test_needs_nothing_for_a_deferring_companys_booked_invoice_or_a_missing_one(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    booked, _ = await shop.booked_invoice()
    assert await plan_sale_before_settlement_by_id(shop.ctx, booked) == SALE_FIRST_NOT_REQUIRED
    assert await plan_sale_before_settlement_by_id(shop.ctx, "00000000-0000-4000-8000-000000000000") == SALE_FIRST_NOT_REQUIRED
    assert bokfor.calls == []

  async def test_reads_the_total_the_identity_needs_on_one_invoice_and_on_a_batch(self, shop: Company, bokfor: Bokfor) -> None:
    """An imported credit note says what it is by its total alone: a read without it calls it a sale."""
    await shop.books(DEFERRING)
    credit_note = await shop.invoice(subtotal=Decimal(-400), vat_amount=Decimal(-100), total=Decimal(-500))
    assert await plan_sale_before_settlement_by_id(shop.ctx, credit_note) == SALE_FIRST_NOT_REQUIRED
    assert await plan_sales_before_batch_settlement(shop.ctx, [credit_note], SettlementDate()) == SaleFirstBatchPlan([])
    assert bokfor.calls == []

  async def test_fails_closed_when_the_invoice_cannot_be_read(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    assert await plan_sale_before_settlement_by_id(shop.ctx, NOT_AN_ID) == refusal("INVOICE_BOOK_FAILED", NOT_AN_ID)
    assert bokfor.calls == []


@pytest.mark.asyncio
class TestBookSaleBeforeSettlement:
  async def test_books_nothing_when_the_plan_requires_nothing(self, shop: Company, bokfor: Bokfor) -> None:
    booked = await book_sale_before_settlement(shop.ctx, SALE_FIRST_NOT_REQUIRED)
    assert booked == SaleFirstBooking(journal_entry_id=None, booked_here=False, warnings=[])
    assert bokfor.calls == []

  async def test_books_the_sale_through_the_bokfor_step_and_keeps_its_warnings(self, shop: Company, bokfor: Bokfor) -> None:
    warning = {"code": "PDF_LINK_FAILED", "message_sv": "sv", "message_en": "en"}
    bokfor.default = booked_as("je-sale", warning)
    booked = await book_sale_before_settlement(shop.ctx, required_plan("inv-1"))
    assert booked == SaleFirstBooking(journal_entry_id="je-sale", booked_here=True, warnings=[warning])
    # The real step, not a dry run.
    assert bokfor.calls == [("inv-1", False)]

  @pytest.mark.parametrize("code", ["INVOICE_BOOK_CONFLICT", "INVOICE_BOOK_ALREADY_BOOKED"])
  async def test_settles_against_the_verifikat_a_concurrent_request_linked(self, shop: Company, bokfor: Bokfor, code: str) -> None:
    await shop.books(DEFERRING)
    invoice_id, entry = await shop.booked_invoice()
    bokfor.default = Outcome(ok=False, code=code)
    booked = await book_sale_before_settlement(shop.ctx, required_plan(invoice_id))
    assert booked == SaleFirstBooking(journal_entry_id=entry, booked_here=False, warnings=[])

  async def test_refuses_a_conflict_that_left_the_invoice_unbooked(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    invoice_id = await shop.invoice()
    bokfor.default = Outcome(ok=False, code="INVOICE_BOOK_CONFLICT")
    assert await book_sale_before_settlement(shop.ctx, required_plan(invoice_id)) == refusal("INVOICE_BOOK_CONFLICT", invoice_id)

  async def test_passes_any_other_refusal_through(self, shop: Company, bokfor: Bokfor, reads: Reads) -> None:
    bokfor.default = Outcome(ok=False, code="PERIOD_LOCKED", details={"invoice_date": "2026-01-15"})
    booked = await book_sale_before_settlement(shop.ctx, required_plan("inv-1"))
    assert booked == refusal("PERIOD_LOCKED", "inv-1", invoice_date="2026-01-15")
    assert reads.tables == []

  async def test_answers_invoice_book_failed_when_the_bokfor_step_throws(self, shop: Company, bokfor: Bokfor) -> None:
    bokfor.default = RuntimeError("network")
    assert await book_sale_before_settlement(shop.ctx, required_plan("inv-1")) == refusal("INVOICE_BOOK_FAILED", "inv-1")


class SettlementDate:
  """The batch's settlement date, and how often it was asked for."""

  def __init__(self, day: str = PAID_ON) -> None:
    self.day, self.asked = day, 0

  async def __call__(self) -> str:
    self.asked += 1
    return self.day


@pytest.mark.asyncio
class TestPlanSalesBeforeBatchSettlement:
  async def test_reads_nothing_for_no_customer_invoices(self, shop: Company, reads: Reads) -> None:
    day = SettlementDate()
    assert await plan_sales_before_batch_settlement(shop.ctx, [], day) == SaleFirstBatchPlan([])
    assert (reads.tables, day.asked) == ([], 0)

  async def test_reads_no_invoice_and_asks_no_date_for_a_company_that_books_at_issue(self, shop: Company, bokfor: Bokfor, reads: Reads) -> None:
    await shop.books(BOOKS_AT_ISSUE)
    invoices = [await shop.invoice(), await shop.invoice()]
    day = SettlementDate()
    reads.clear()
    assert await plan_sales_before_batch_settlement(shop.ctx, invoices, day) == SaleFirstBatchPlan([])
    assert (reads.tables, day.asked, bokfor.calls) == (["company_settings"], 0, [])

  async def test_plans_only_the_unbooked_fakturor_in_the_callers_order_after_one_date_check(
    self, shop: Company, bokfor: Bokfor, lock_checks: list[str]
  ) -> None:
    await shop.books(DEFERRING)
    a = await shop.invoice()
    booked, _ = await shop.booked_invoice()
    proforma = await shop.invoice(document_type="proforma")
    b = await shop.invoice()
    day = SettlementDate()
    plan = await plan_sales_before_batch_settlement(shop.ctx, [b, booked, proforma, a, b], day)
    assert plan == SaleFirstBatchPlan([required_plan(b), required_plan(a)])
    assert (day.asked, lock_checks) == (1, [PAID_ON])
    assert bokfor.calls == [(b, True), (a, True)]

  async def test_refuses_a_locked_batch_date_with_the_batch_code_before_any_bokfor_dry_run(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    invoice_id = await shop.invoice()
    await shop.close_year()
    plan = await plan_sales_before_batch_settlement(shop.ctx, [invoice_id], SettlementDate())
    assert plan == refusal("BATCH_PERIOD_LOCKED", invoice_id, reason="period_is_closed", fiscal_period_id=str(shop.period), payment_date=PAID_ON)
    assert bokfor.calls == []

  async def test_refuses_a_batch_date_no_fiscal_year_covers_with_batch_no_fiscal_period(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    invoice_id = await shop.invoice()
    plan = await plan_sales_before_batch_settlement(shop.ctx, [invoice_id], SettlementDate("2031-01-01"))
    assert plan == refusal("BATCH_NO_FISCAL_PERIOD", invoice_id, payment_date="2031-01-01")
    assert bokfor.calls == []

  async def test_refuses_the_batch_at_the_first_invoice_the_bokfor_step_refuses(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    a, b, c = [await shop.invoice() for _ in range(3)]
    bokfor.answers = [dry_run_ok(), Outcome(ok=False, code="INVOICE_BOOK_NO_FISCAL_PERIOD", details={"invoiceDate": "2019-01-01"})]
    plan = await plan_sales_before_batch_settlement(shop.ctx, [a, b, c], SettlementDate())
    assert plan == refusal("INVOICE_BOOK_NO_FISCAL_PERIOD", b, invoiceDate="2019-01-01")
    assert bokfor.calls == [(a, True), (b, True)]

  async def test_fails_closed_when_the_invoices_cannot_be_read(self, shop: Company, bokfor: Bokfor) -> None:
    await shop.books(DEFERRING)
    plan = await plan_sales_before_batch_settlement(shop.ctx, [NOT_AN_ID], SettlementDate())
    assert plan == SaleFirstRefusal(code="INVOICE_BOOK_FAILED", details={"sale_first": True})
    assert bokfor.calls == []


@pytest.mark.asyncio
class TestBookSalesBeforeBatchSettlement:
  async def test_books_every_planned_sale_in_order_and_names_them(self, shop: Company, bokfor: Bokfor) -> None:
    bokfor.answers = [booked_as("je-a"), booked_as("je-b")]
    booked = await book_sales_before_batch_settlement(shop.ctx, [required_plan("inv-a"), required_plan("inv-b")])
    entries = {"inv-a": "je-a", "inv-b": "je-b"}
    assert (booked.ok, booked.journal_entry_ids, booked.posted_journal_entry_ids, booked.warnings) == (True, entries, entries, [])
    assert bokfor.calls == [("inv-a", False), ("inv-b", False)]

  async def test_stops_at_the_first_refusal_and_names_what_it_had_posted(self, shop: Company, bokfor: Bokfor) -> None:
    bokfor.answers = [booked_as("je-a"), Outcome(ok=False, code="PERIOD_LOCKED", details={"invoice_date": "2026-01-15"})]
    booked = await book_sales_before_batch_settlement(shop.ctx, [required_plan(i) for i in ("inv-a", "inv-b", "inv-c")])
    assert booked.ok is False
    assert booked.refusal == refusal("PERIOD_LOCKED", "inv-b", invoice_date="2026-01-15")
    assert booked.posted_journal_entry_ids == {"inv-a": "je-a"}
    assert len(bokfor.calls) == 2


class TestClearsReceivable:
  def test_is_true_for_a_payment_that_credits_a_151x_account(self) -> None:
    assert clears_receivable([{"account_number": "1930", "credit_amount": 0}, {"account_number": "1510", "credit_amount": 1250}]) is True

  def test_is_false_when_1510_is_only_debited_or_the_lines_book_the_revenue_themselves(self) -> None:
    assert clears_receivable([{"account_number": "1510", "credit_amount": 0}]) is False
    cash_sale = [("1930", 0), ("3001", 1000), ("2611", 250)]
    assert clears_receivable([{"account_number": account, "credit_amount": credit} for account, credit in cash_sale]) is False


class TestSaleFirstRefusalCodeAndPreview:
  def test_answers_the_typed_errors_code_over_the_refusal_code(self) -> None:
    assert sale_first_refusal_code(SaleFirstRefusal(code="INVOICE_BOOK_FAILED", error=FiscalPeriodNotFoundError())) == "FISCAL_PERIOD_NOT_FOUND"
    assert sale_first_refusal_code(SaleFirstRefusal(code="PERIOD_LOCKED")) == "PERIOD_LOCKED"

  def test_previews_the_sale_entry_only_when_one_is_required(self) -> None:
    assert sale_first_preview(SALE_FIRST_NOT_REQUIRED) == {}
    assert sale_first_preview(required_plan("inv-1")) == {"books_sale_first": True, "sale_entry": SALE_ENTRY}
