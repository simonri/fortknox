"""The library cases of what the bank match of a customer invoice reads, ported early with the preview (banking.delta.02,
docs/port/manifest/stubs/banking.csv): the owners' chunks add the rest of each suite.

- src/lib/bookkeeping/__tests__/fx-settlement.test.ts (whole);
- src/lib/bookkeeping/__tests__/ledger-carried-sek.test.ts: carriedSekOf;
- src/lib/invoices/__tests__/match-payment-plan.test.ts: planMatchPayment, fxPaidInInvoiceCurrency;
- src/lib/invoices/__tests__/sale-first.test.ts: settlementBooksSaleFirst, planSaleBeforeSettlement,
  bookSaleBeforeSettlement, clearsReceivable.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import ledger_carried_sek
from api.bookkeeping.fx_settlement import FX_FULL_SETTLEMENT_BAND, fx_deviation_too_large, fx_settlement_outcome
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.service import FiscalPeriodNotFoundError
from api.invoices import book_service
from api.invoices.book_service import Outcome
from api.invoices.match_payment_plan import fx_paid_in_invoice_currency, plan_match_payment
from api.invoices.sale_first import (
  SALE_FIRST_NOT_REQUIRED,
  SaleFirstPlan,
  SaleFirstRefusal,
  book_sale_before_settlement,
  clears_receivable,
  plan_sale_before_settlement,
  settlement_books_sale_first,
)
from api.models.user import User
from api.public_v1 import service as public_v1
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.match_fakes import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

LOG = get_logger("test")


def read(sek: float, side: Any, remaining: float = 1000) -> tuple[str, float]:
  """1000 EUR left at 11.40 on the payment day: 11 400 kr is the remainder at the mid rate."""
  outcome, paid = fx_settlement_outcome(sek, 11.4, remaining, side)
  return outcome, float(paid)


SIDES = pytest.mark.parametrize("side", ["customer", "supplier"])


class TestFxSettlementOutcome:
  @SIDES
  def test_inside_the_band_the_whole_remainder_settles(self, side: str) -> None:
    assert read(11400, side) == ("settles", 1000)
    assert read(11180, side) == ("settles", 1000)

  @SIDES
  def test_exactly_on_the_band_still_settles_just_past_it_does_not(self, side: str) -> None:
    assert read(11400 * (1 - float(FX_FULL_SETTLEMENT_BAND)), side)[0] == "settles"
    assert read(11171, side)[0] == "partial"

  @SIDES
  def test_short_of_the_band_is_a_part_payment_of_what_the_kronor_buy(self, side: str) -> None:
    assert read(5700, side) == ("partial", 500)
    assert read(10830, side) == ("partial", 950)

  def test_a_customer_who_paid_past_the_band_is_refused(self) -> None:
    assert read(12312, "customer") == ("refused", 1080)

  def test_a_supplier_payment_over_the_mid_rate_is_a_card_rate_and_settles_up_to_the_limit(self) -> None:
    assert read(12312, "supplier") == ("settles", 1000)
    assert read(12540, "supplier")[0] == "settles"
    assert read(12541, "supplier")[0] == "refused"

  @SIDES
  def test_nothing_left_to_settle_is_refused(self, side: str) -> None:
    assert read(100, side, 0)[0] == "refused"

  def test_reads_a_sek_invoice_paid_from_a_foreign_account_at_rate_1(self) -> None:
    assert tuple(fx_settlement_outcome(1000, 1, 1000, "supplier")) == ("settles", 1000)
    assert tuple(fx_settlement_outcome(500, 1, 1000, "supplier")) == ("partial", 500)

  def test_keeps_four_decimals_of_a_part_payment(self) -> None:
    assert float(fx_settlement_outcome(1000, 11.123, 500, "supplier")[1]) == 89.9038


class TestFxDeviationTooLarge:
  @pytest.mark.parametrize(
    ("sek", "booked", "too_large"),
    [
      (1100, 1000, False),
      (900, 1000, False),
      (1100.01, 1000, True),
      (899.99, 1000, True),
      # Whole öre: a limit with no binary form lands where numeric puts it.
      (2161.94, 1965.4, False),
      (2161.95, 1965.4, True),
      # A negative booked figure is read by its size.
      (-950, -1000, False),
      (-800, -1000, True),
    ],
  )
  def test_is_false_up_to_and_on_the_limit_true_past_it(self, sek: float, booked: float, too_large: bool) -> None:
    assert fx_deviation_too_large(sek, booked) is too_large


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """document_carried_sek's answer (ledger[0]) and its calls."""
  state: list[Any] = [{"ok": True, "sek": Decimal(1)}]

  async def carried(_session: Any, company_id: Any, side: str, document_id: Any) -> dict[str, Any]:
    state.append((company_id, side, document_id))
    return state[0]

  monkeypatch.setattr(ledger_carried_sek, "carried_sek", carried)
  return state


@pytest.mark.asyncio
class TestCarriedSekOf:
  INVOICE = {
    "id": "inv-1",
    "currency": "SEK",
    "total": Decimal("17176.25"),
    "remaining_amount": Decimal("17176.25"),
    "paid_amount": Decimal(0),
    "journal_entry_id": "je-1",
  }

  async def of(self, document: dict[str, Any], side: Any = "customer") -> Decimal | None:
    return await carried_sek_of(None, "c-1", side, document)  # type: ignore[arg-type]

  async def test_a_kronor_document_without_the_ore_to_round_costs_no_read(self, ledger: list[Any]) -> None:
    assert await self.of({"id": "inv-1", "currency": "SEK"}) is None
    assert await self.of({"id": "inv-1", "currency": None}) is None
    assert ledger[1:] == []

  async def test_answers_the_figure_or_none_for_a_door_that_falls_back_to_the_rate(self, ledger: list[Any]) -> None:
    ledger[0] = {"ok": True, "sek": Decimal(10)}
    assert await self.of({"id": "s", "currency": "EUR"}, "supplier") == 10
    ledger[0] = {"ok": False, "reason": "no_registration_voucher"}
    assert await self.of({"id": "s", "currency": "EUR"}, "supplier") is None

  async def test_answers_what_1510_carries_when_it_is_the_remainder_rounded(self, ledger: list[Any]) -> None:
    ledger[0] = {"ok": True, "sek": Decimal(17176)}
    assert await self.of(self.INVOICE) == 17176
    assert ledger[1:] == [("c-1", "customer", "inv-1")]

  @pytest.mark.parametrize(
    "answer", [{"ok": True, "sek": Decimal("17176.25")}, {"ok": True, "sek": Decimal(17000)}, {"ok": False, "reason": "registration_voucher_shared"}]
  )
  async def test_none_when_1510_carries_the_remainder_a_krona_or_more_off_it_or_the_ledger_cannot_say(self, ledger: list[Any], answer: Any) -> None:
    ledger[0] = answer
    assert await self.of(self.INVOICE) is None

  async def test_reads_nothing_for_a_whole_krona_remainder_no_issue_verifikat_or_a_supplier_invoice(self, ledger: list[Any]) -> None:
    assert await self.of({**self.INVOICE, "total": 17176, "remaining_amount": 17176}) is None
    assert await self.of({**self.INVOICE, "journal_entry_id": None}) is None
    assert await self.of(self.INVOICE, "supplier") is None
    assert ledger[1:] == []

  @pytest.mark.parametrize(
    ("overrides", "carried"),
    [
      ({"remaining_amount": "12176.25", "paid_amount": 5000}, "12176"),
      # 17 176,25 issued at 17 176, a part payment of 5 000,25: 12 176 open while 1510 carries 12 175,75.
      ({"remaining_amount": 12176, "paid_amount": Decimal("5000.25")}, "12175.75"),
      # 1 000 with a payment typed as Cr 1510 333 / Cr 3740 0,33 of 333,33: 666,67 open, 1510 carries 667.
      ({"total": 1000, "remaining_amount": Decimal("666.67"), "paid_amount": Decimal("333.33")}, "667"),
    ],
  )
  async def test_reads_a_remainder_left_by_a_part_payment(self, ledger: list[Any], overrides: dict[str, Any], carried: str) -> None:
    ledger[0] = {"ok": True, "sek": Decimal(carried)}
    assert await self.of({**self.INVOICE, **overrides}) == Decimal(carried)

  async def test_without_the_total_on_the_row_gates_on_the_remainder_as_before(self, ledger: list[Any]) -> None:
    assert await self.of({"id": "inv-1", "currency": "SEK", "remaining_amount": 12176, "journal_entry_id": "je-1"}) is None
    assert ledger[1:] == []


class TestPlanMatchPayment:
  INVOICE = {"currency": "SEK", "total": 837.5, "paid_amount": 0, "remaining_amount": 418.75}

  def test_refuses_a_krona_or_more_over_without_an_account_naming_the_excess(self) -> None:
    assert plan_match_payment(self.INVOICE, 420, pure_sek=True) == {
      "ok": False,
      "code": "MATCH_AMOUNT_EXCEEDS_REMAINING",
      "currency": "SEK",
      "absorbsOre": True,
      "details": {"transaction_amount": 420, "remaining_amount": 418.75, "excess": 1.25},
    }

  def test_settles_the_remaining_amount_and_hands_the_excess_to_the_named_account(self) -> None:
    r = plan_match_payment(self.INVOICE, 420, pure_sek=True, overpayment_account="3740")
    assert r["ok"] is True
    assert float(r["paidAmount"]) == 418.75
    plan = r["plan"]
    assert (float(plan["newPaidAmount"]), float(plan["newRemaining"]), plan["isFullyPaid"], plan["newStatus"]) == (418.75, 0, True, "paid")
    assert (r["overpayment"]["account"], float(r["overpayment"]["amount"])) == ("3740", 1.25)

  def test_a_named_fee_settles_the_invoice_in_full(self) -> None:
    # crm#1364: 10 000 paid out as 9 809,50.
    invoice = {"currency": "SEK", "total": 10000, "paid_amount": 0, "remaining_amount": 10000}
    r = plan_match_payment(invoice, 9809.5, pure_sek=True, fee_account="6570")
    assert (r["ok"], r["fee"]["account"], float(r["fee"]["amount"])) == (True, "6570", 190.5)
    assert (float(r["plan"]["newPaidAmount"]), r["plan"]["newStatus"]) == (10000, "paid")


class TestFxPaidInInvoiceCurrency:
  INVOICE = {"total": 8800, "paid_amount": 0, "remaining_amount": 8800}

  @pytest.mark.parametrize(
    ("sek", "rate", "invoice", "paid"),
    [
      # Snaps to the remaining amount inside the band, either side.
      (97419.96, 11.1385, INVOICE, 8800),
      (8800 * 11.1385 * 1.019, 11.1385, INVOICE, 8800),
      # Converts at the rate to four decimals outside it.
      (8800 * 11 * 0.97, 11, INVOICE, 8536),
      (1000, 11, INVOICE, 90.9091),
      # Falls back to total minus paid when remaining_amount is not on the row.
      (545, 11, {"total": 100, "paid_amount": 50}, 50),
      # Never snaps an invoice with nothing left.
      (11, 11, {"total": 100, "paid_amount": 100, "remaining_amount": 0}, 1),
    ],
  )
  def test_fx_paid_in_invoice_currency(self, sek: float, rate: float, invoice: dict[str, Any], paid: float) -> None:
    assert float(fx_paid_in_invoice_currency(sek, rate, invoice)) == paid


DEFERRING = {"accounting_method": "accrual", "defer_invoice_booking": True}
BOOKS_AT_ISSUE = {"accounting_method": "accrual", "defer_invoice_booking": False}
KONTANT = {"accounting_method": "cash", "defer_invoice_booking": True}
UNBOOKED = {"id": "inv-1", "journal_entry_id": None, "document_type": "invoice", "credited_invoice_id": None}
SALE_ENTRY = {
  "entry_date": "2026-09-10",
  "lines": [
    {"account_number": "1510", "debit_amount": 1250, "credit_amount": 0, "line_description": None},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000, "line_description": None},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 250, "line_description": None},
  ],
}
REQUIRED = SaleFirstPlan(required=True, invoice_id="inv-1", entry=SALE_ENTRY, receivable_sek=Decimal(1250))
MARKED = {"sale_first": True, "invoice_id": "inv-1"}


class TestSettlementBooksSaleFirst:
  def test_is_true_only_for_an_unbooked_faktura_of_a_company_that_books_in_a_separate_step(self) -> None:
    assert settlement_books_sale_first(DEFERRING, UNBOOKED)
    assert settlement_books_sale_first(DEFERRING, {"id": "inv-1"})

  @pytest.mark.parametrize(
    "overrides",
    [
      {"journal_entry_id": "je-1"},
      {"total": -500},
      {"credited_invoice_id": "inv-0"},
      {"document_type": "proforma"},
      {"document_type": "quote"},
      {"document_type": "delivery_note"},
    ],
  )
  def test_is_false_for_a_booked_invoice_a_credit_note_and_documents_that_are_not_fakturor(self, overrides: dict[str, Any]) -> None:
    assert not settlement_books_sale_first(DEFERRING, {**UNBOOKED, **overrides})
    assert not settlement_books_sale_first(DEFERRING, None)

  @pytest.mark.parametrize("settings", [KONTANT, BOOKS_AT_ISSUE, None])
  def test_is_false_under_kontantmetoden_for_a_company_that_books_at_issue_and_with_no_settings_row(self, settings: Any) -> None:
    assert not settlement_books_sale_first(settings, UNBOOKED)


class Bokfor:
  """checkPeriodLock's and bookInvoice's answers and calls."""

  def __init__(self) -> None:
    self.lock: dict[str, Any] = {"locked": False, "fiscal_period_id": "fp-pay"}
    self.outcome: Any = Outcome(ok=True, dry_run=True, preview={"journal_entry": SALE_ENTRY})
    self.dates: list[str] = []
    self.runs: list[tuple[str, bool]] = []


@pytest.fixture
def bokfor(monkeypatch: pytest.MonkeyPatch) -> Bokfor:
  b = Bokfor()

  async def lock(_session: Any, _company_id: Any, day: str) -> dict[str, Any]:
    b.dates.append(day)
    return b.lock

  async def book(_session: Any, *, company_id: Any, user_id: Any, log: Any, invoice_id: str, dry_run: bool = False) -> Any:
    b.runs.append((invoice_id, dry_run))
    if isinstance(b.outcome, Exception):
      raise b.outcome
    return b.outcome

  monkeypatch.setattr(public_v1, "check_period_lock", lock)
  monkeypatch.setattr(book_service, "book_invoice", book)
  return b


@pytest.mark.asyncio
class TestPlanSaleBeforeSettlement:
  async def plan(
    self, session: AsyncSession, company: UUID, settings: dict[str, Any], invoice: dict[str, Any] = UNBOOKED, day: str | None = "2026-10-10"
  ) -> Any:
    await set_settings(session, company, **settings)
    return await plan_sale_before_settlement(session, company, uuid4(), LOG, invoice, day)

  async def test_reads_nothing_for_an_invoice_that_already_has_its_verifikat(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    assert await self.plan(session, company, DEFERRING, {**UNBOOKED, "journal_entry_id": "je-1"}) == SALE_FIRST_NOT_REQUIRED
    assert (bokfor.dates, bokfor.runs) == ([], [])

  async def test_fails_closed_when_the_company_settings_cannot_be_read(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    await session.execute(text("ALTER TABLE company_settings RENAME COLUMN defer_invoice_booking TO defer_gone"))
    refused = await plan_sale_before_settlement(session, company, uuid4(), LOG, UNBOOKED, "2026-10-10")
    assert refused == SaleFirstRefusal(code="INVOICE_BOOK_FAILED", details=MARKED)
    assert bokfor.runs == []

  @pytest.mark.parametrize("settings", [KONTANT, BOOKS_AT_ISSUE])
  async def test_needs_nothing_booked_first_under_the_other_methods(
    self, session: AsyncSession, company: UUID, bokfor: Bokfor, settings: dict[str, Any]
  ) -> None:
    assert await self.plan(session, company, settings) == SALE_FIRST_NOT_REQUIRED
    assert (bokfor.dates, bokfor.runs) == ([], [])

  async def test_plans_the_bokfor_dry_run_for_a_deferring_company_s_unbooked_invoice(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    assert await self.plan(session, company, DEFERRING) == REQUIRED
    assert (bokfor.dates, bokfor.runs) == (["2026-10-10"], [("inv-1", True)])

  async def test_checks_no_date_when_the_settlement_posts_no_verifikat_of_its_own(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    assert (await self.plan(session, company, DEFERRING, day=None)).required is True
    assert bokfor.dates == []

  async def test_refuses_a_locked_payment_date_with_period_locked_before_the_bokfor_step_runs(
    self, session: AsyncSession, company: UUID, bokfor: Bokfor
  ) -> None:
    bokfor.lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-9"}
    assert await self.plan(session, company, DEFERRING) == SaleFirstRefusal(
      code="PERIOD_LOCKED", details={"reason": "period_locked_at_set", "fiscal_period_id": "fp-9", "payment_date": "2026-10-10", **MARKED}
    )
    assert bokfor.runs == []

  async def test_refuses_a_payment_date_no_fiscal_year_covers(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    bokfor.lock = {"locked": False, "reason": "no_fiscal_period"}
    assert await self.plan(session, company, DEFERRING, day="2031-01-01") == SaleFirstRefusal(
      code="INVOICE_PAID_NO_FISCAL_PERIOD", details={"payment_date": "2031-01-01", **MARKED}
    )
    assert bokfor.runs == []

  @pytest.mark.parametrize(
    ("code", "details"),
    [
      ("PERIOD_LOCKED", {"reason": "company_lock_date_covers", "invoice_date": "2026-01-15"}),
      ("INVOICE_BOOK_INVALID_STATUS", {"currentStatus": "partially_paid"}),
    ],
  )
  async def test_passes_a_bokfor_refusal_through_with_its_code_and_details_marked_sale_first(
    self, session: AsyncSession, company: UUID, bokfor: Bokfor, code: str, details: dict[str, Any]
  ) -> None:
    bokfor.outcome = Outcome(ok=False, code=code, details=details)
    assert await self.plan(session, company, DEFERRING) == SaleFirstRefusal(code=code, details={**details, **MARKED})

  async def test_keeps_a_typed_bookkeeping_error_from_the_entry_builder(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    typed = FiscalPeriodNotFoundError()
    bokfor.outcome = Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=typed)
    refused = await self.plan(session, company, DEFERRING)
    assert (refused.code, refused.error, refused.details) == ("INVOICE_BOOK_FAILED", typed, MARKED)

  async def test_needs_nothing_when_a_concurrent_bokfor_booked_the_invoice_since_it_was_read_and_says_so(
    self, session: AsyncSession, company: UUID, bokfor: Bokfor
  ) -> None:
    bokfor.outcome = Outcome(ok=False, code="INVOICE_BOOK_ALREADY_BOOKED")
    assert await self.plan(session, company, DEFERRING) == SaleFirstPlan(booked_since=True)


@pytest.mark.asyncio
class TestBookSaleBeforeSettlement:
  async def book(self, session: AsyncSession, company: UUID, invoice_id: str = "inv-1") -> Any:
    plan = SaleFirstPlan(required=True, invoice_id=invoice_id, entry=SALE_ENTRY, receivable_sek=Decimal(1250))
    return await book_sale_before_settlement(session, company, uuid4(), LOG, plan)

  async def test_books_nothing_when_the_plan_requires_nothing(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    booked = await book_sale_before_settlement(session, company, uuid4(), LOG, SALE_FIRST_NOT_REQUIRED)
    assert (booked.ok, booked.journal_entry_id, booked.booked_here, booked.warnings) == (True, None, False, [])
    assert bokfor.runs == []

  async def test_books_the_sale_through_the_bokfor_step_and_keeps_its_warnings(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    warning = {"code": "PDF_LINK_FAILED", "message_sv": "sv", "message_en": "en"}
    bokfor.outcome = Outcome(ok=True, data={"invoice": {"id": "inv-1"}, "journal_entry_id": "je-sale"}, warnings=[warning])
    booked = await self.book(session, company)
    assert (booked.ok, booked.journal_entry_id, booked.booked_here, booked.warnings) == (True, "je-sale", True, [warning])
    assert bokfor.runs == [("inv-1", False)]

  @pytest.mark.parametrize("code", ["INVOICE_BOOK_CONFLICT", "INVOICE_BOOK_ALREADY_BOOKED"])
  async def test_settles_against_the_verifikat_a_concurrent_request_linked(
    self, session: AsyncSession, company: UUID, user: User, bokfor: Bokfor, code: str
  ) -> None:
    other = await posted_entry(session, company, user)
    inv = await insert_invoice(session, company, user.id, status="sent", journal_entry_id=other)
    bokfor.outcome = Outcome(ok=False, code=code)
    booked = await self.book(session, company, str(inv))
    assert (booked.ok, booked.journal_entry_id, booked.booked_here, booked.warnings) == (True, str(other), False, [])

  async def test_refuses_a_conflict_that_left_the_invoice_unbooked(self, session: AsyncSession, company: UUID, user: User, bokfor: Bokfor) -> None:
    inv = await insert_invoice(session, company, user.id, status="sent")
    bokfor.outcome = Outcome(ok=False, code="INVOICE_BOOK_CONFLICT")
    assert await self.book(session, company, str(inv)) == SaleFirstRefusal(code="INVOICE_BOOK_CONFLICT", details={"sale_first": True, "invoice_id": str(inv)})

  async def test_passes_any_other_refusal_through(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    bokfor.outcome = Outcome(ok=False, code="PERIOD_LOCKED", details={"invoice_date": "2026-01-15"})
    assert await self.book(session, company) == SaleFirstRefusal(code="PERIOD_LOCKED", details={"invoice_date": "2026-01-15", **MARKED})

  async def test_answers_invoice_book_failed_when_the_bokfor_step_throws(self, session: AsyncSession, company: UUID, bokfor: Bokfor) -> None:
    bokfor.outcome = Exception("network")
    assert await self.book(session, company) == SaleFirstRefusal(code="INVOICE_BOOK_FAILED", details=MARKED)


class TestClearsReceivable:
  def test_is_true_for_a_payment_that_credits_a_151x_account(self) -> None:
    assert clears_receivable([{"account_number": "1930", "credit_amount": 0}, {"account_number": "1510", "credit_amount": 1250}])

  def test_is_false_when_1510_is_only_debited_or_the_lines_book_the_revenue_themselves(self) -> None:
    assert not clears_receivable([{"account_number": "1510", "credit_amount": 0}])
    assert not clears_receivable(
      [
        {"account_number": "1930", "credit_amount": 0},
        {"account_number": "3001", "credit_amount": 1000},
        {"account_number": "2611", "credit_amount": 250},
      ]
    )
