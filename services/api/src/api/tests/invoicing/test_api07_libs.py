"""Ports of four src/lib/invoices/__tests__ files of invoicing.api.07: late-payment-interest.test.ts (25 cases; its
it.each of 9 dates counts as one),
matchable-statuses.test.ts (18, at head in src/lib/bookkeeping), match-payment-plan.test.ts (29) and payment-history-gap.test.ts (10).

The TS mocked fetchExchangeRate (here riksbanken.fetch_exchange_rate, monkeypatched the same way) and the Supabase
read of fetchInvoicePaymentVouchers (here real journal_entries rows; the failed lookup is a refused statement).
Amounts the TS compared as numbers are compared as the Decimal of that number.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.currency import riksbanken
from api.invoices.late_payment_interest import (
  LatePaymentInterestPeriod,
  calculate_late_payment_interest,
  get_annual_interest_rate,
  get_referensranta_at,
  has_referensranta_for,
)
from api.invoices.match_payment_plan import fx_paid_in_invoice_currency, plan_match_payment, plan_transaction_invoice_match
from api.invoices.matchable_statuses import (
  MATCHABLE_INVOICE_STATUSES,
  MATCHABLE_SUPPLIER_INVOICE_STATUSES,
  OWED_INVOICE_STATUSES,
  get_invoice_match_target_state,
  get_supplier_invoice_match_target_state,
)
from api.invoices.payment_history_gap import PaymentVoucherRef, classify_payment_history_gap, fetch_invoice_payment_vouchers
from api.invoices.payment_row_invariant import PAYMENT_VOUCHER_SOURCE_TYPES
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

# ── late-payment-interest.test.ts ─────────────────────────────────────────────────────────────────────────────────


class TestGetReferensrantaAt:
  def test_returns_0_for_early_2022(self) -> None:
    assert get_referensranta_at("2022-01-15") == 0

  def test_returns_0_005_for_late_2022(self) -> None:
    assert get_referensranta_at("2022-12-31") == Decimal("0.005")

  # Riksbanken's published table (riksbank.se, read 2026-10-26).
  @pytest.mark.parametrize(
    ("day", "rate"),
    [
      ("2023-03-01", "0.025"),
      ("2023-09-01", "0.035"),
      ("2024-03-01", "0.04"),
      ("2024-07-01", "0.04"),
      ("2025-01-01", "0.03"),
      ("2025-06-30", "0.03"),
      ("2025-07-01", "0.02"),
      ("2026-05-15", "0.02"),
      ("2026-10-26", "0.02"),
    ],
  )
  def test_returns_the_published_rate_on(self, day: str, rate: str) -> None:
    assert get_referensranta_at(day) == Decimal(rate)

  def test_falls_back_to_earliest_entry_for_pre_2022_dates(self) -> None:
    assert get_referensranta_at("2021-01-01") == 0


class TestHasReferensrantaFor:
  def test_finds_the_row_of_the_half_year_a_date_falls_in(self) -> None:
    for day in ("2026-01-01", "2026-06-30", "2026-07-01", "2026-12-31"):
      assert has_referensranta_for(day) is True

  def test_is_false_for_a_half_year_the_table_does_not_hold_even_though_the_lookup_still_answers(self) -> None:
    assert has_referensranta_for("2099-01-01") is False
    assert has_referensranta_for("2099-07-01") is False
    assert get_referensranta_at("2099-07-01").is_finite()
    assert has_referensranta_for("2021-06-01") is False


class TestGetAnnualInterestRate:
  def test_adds_8_percentage_points_to_referensranta_by_default(self) -> None:
    assert get_annual_interest_rate("2026-05-01") == Decimal("0.1")

  def test_uses_the_override_rate_when_supplied(self) -> None:
    assert get_annual_interest_rate("2026-05-01", Decimal("0.115")) == Decimal("0.115")

  def test_respects_override_of_0_interest_free(self) -> None:
    assert get_annual_interest_rate("2026-05-01", 0) == 0

  def test_ignores_undefined_and_null_overrides(self) -> None:
    # JS undefined and null are both None here.
    assert get_annual_interest_rate("2026-05-01", None) == Decimal("0.1")


def interest_period(from_date: str, to_date: str, days: int, rate: str) -> LatePaymentInterestPeriod:
  return LatePaymentInterestPeriod(from_date, to_date, days, Decimal(rate))


class TestCalculateLatePaymentInterest:
  def test_returns_0_when_invoice_is_not_yet_overdue(self) -> None:
    result = calculate_late_payment_interest(10_000, "2026-06-01", "2026-05-15")
    assert (result.amount, result.days, result.periods, result.from_date) == (0, 0, [], "2026-06-01")

  def test_returns_0_when_paid_on_the_due_date(self) -> None:
    result = calculate_late_payment_interest(10_000, "2026-05-15", "2026-05-15")
    assert (result.amount, result.days) == (0, 0)

  def test_counts_one_day_when_paid_the_day_after_the_due_date(self) -> None:
    # 36 500 × 0.10 × 1 / 365 = 10.00
    result = calculate_late_payment_interest(36_500, "2026-05-15", "2026-05-16")
    assert (result.days, result.amount) == (1, 10)

  def test_computes_the_statutory_rate_for_30_days_on_10_000_kr(self) -> None:
    # 2026: 2% + 8 pp. 10 000 × 0.10 × 30 / 365 = 82.1917...
    result = calculate_late_payment_interest(10_000, "2026-04-15", "2026-05-15")
    assert (result.days, result.rate, result.amount) == (30, Decimal("0.1"), Decimal("82.19"))
    assert result.periods == [interest_period("2026-04-16", "2026-05-15", 30, "0.1")]

  def test_charges_each_half_year_at_its_own_referensranta(self) -> None:
    # Räntelagen 6 §, "vid varje tid": 16 days at 4% + 8 = 12%, then 46 days at 3% + 8 = 11%.
    # 10 000 × (0.12 × 16 + 0.11 × 46) / 365 = 52.6027 + 138.6301 = 191.2329
    result = calculate_late_payment_interest(10_000, "2024-12-15", "2025-02-15")
    assert result.days == 62
    assert result.periods == [interest_period("2024-12-16", "2024-12-31", 16, "0.12"), interest_period("2025-01-01", "2025-02-15", 46, "0.11")]
    assert (result.rate, result.amount) == (Decimal("0.11"), Decimal("191.23"))

  def test_starts_a_period_on_the_change_date_when_the_first_interest_day_is_1_july(self) -> None:
    result = calculate_late_payment_interest(10_000, "2025-06-30", "2025-07-10")
    assert result.periods == [interest_period("2025-07-01", "2025-07-10", 10, "0.1")]

  def test_applies_an_override_flat_across_half_year_changes(self) -> None:
    # 10 000 × 0.115 × 62 / 365 = 195.3424...
    result = calculate_late_payment_interest(10_000, "2024-12-15", "2025-02-15", Decimal("0.115"))
    assert (len(result.periods), result.rate, result.amount) == (1, Decimal("0.115"), Decimal("195.34"))

  def test_computes_with_explicit_override_5_percent(self) -> None:
    # 10 000 × 0.05 × 30 / 365 = 41.0958...
    result = calculate_late_payment_interest(10_000, "2026-04-15", "2026-05-15", Decimal("0.05"))
    assert (result.amount, result.rate) == (Decimal("41.1"), Decimal("0.05"))

  def test_holds_an_override_at_referensranta_plus_20_points_for_a_consumer(self) -> None:
    # Konsumentkreditlagen 4 kap. 4 §. 2026 referensränta 2%: ceiling 22%. 10 000 × 0.22 × 30 / 365 = 180.82
    capped = calculate_late_payment_interest(10_000, "2026-09-01", "2026-10-01", Decimal("0.25"), consumer=True)
    assert (capped.amount, capped.rate) == (Decimal("180.82"), Decimal("0.22"))
    # A company debtor pays the agreed rate: 10 000 × 0.25 × 30 / 365 = 205.48
    assert calculate_late_payment_interest(10_000, "2026-09-01", "2026-10-01", Decimal("0.25")).amount == Decimal("205.48")

  def test_leaves_a_consumer_rate_under_the_ceiling_alone(self) -> None:
    # 10 000 × 0.12 × 30 / 365 = 98.63
    result = calculate_late_payment_interest(10_000, "2026-09-01", "2026-10-01", Decimal("0.12"), consumer=True)
    assert (result.amount, len(result.periods)) == (Decimal("98.63"), 1)

  def test_moves_the_consumer_ceiling_with_the_referensranta_across_a_half_year(self) -> None:
    # 15 days at 3% + 20 = 23%, 15 days at 2% + 20 = 22%: 10 000 × (0.23 × 15 + 0.22 × 15) / 365 = 184.93
    result = calculate_late_payment_interest(10_000, "2025-06-15", "2025-07-15", Decimal("0.25"), consumer=True)
    assert [(p.days, p.rate) for p in result.periods] == [(15, Decimal("0.23")), (15, Decimal("0.22"))]
    assert result.amount == Decimal("184.93")

  def test_throws_on_a_negative_overdue_amount(self) -> None:
    with pytest.raises(ValueError, match="overdueAmount must be non-negative"):
      calculate_late_payment_interest(-500, "2026-04-15", "2026-05-15")

  def test_returns_0_amount_when_overdue_amount_is_0_even_if_days_gt_0(self) -> None:
    result = calculate_late_payment_interest(0, "2026-04-15", "2026-05-15")
    assert (result.amount, result.days) == (0, 0)

  def test_rounds_to_ore(self) -> None:
    # 12 345 × 0.115 × 17 / 365 = 66.1218... → 66.12
    assert calculate_late_payment_interest(12_345, "2026-04-15", "2026-05-02", Decimal("0.115")).amount == Decimal("66.12")

  def test_rounds_an_exact_half_ore_up(self) -> None:
    # 2.01 × 0.5 × 365 / 365 = 1.005, stored as 1.00499999... in binary: Math.round(x * 100) / 100 gives 1.00.
    result = calculate_late_payment_interest(Decimal("2.01"), "2025-01-01", "2026-01-01", Decimal("0.5"))
    assert (result.days, result.amount) == (365, Decimal("1.01"))


# ── matchable-statuses.test.ts ────────────────────────────────────────────────────────────────────────────────────


class TestMatchableStatusLists:
  def test_mirrors_the_customer_invoice_route_guard(self) -> None:
    assert list(MATCHABLE_INVOICE_STATUSES) == ["sent", "overdue", "partially_paid"]

  def test_is_what_is_owed_one_list_not_two_that_agree(self) -> None:
    assert MATCHABLE_INVOICE_STATUSES is OWED_INVOICE_STATUSES

  def test_mirrors_the_supplier_invoice_route_guard(self) -> None:
    assert list(MATCHABLE_SUPPLIER_INVOICE_STATUSES) == ["registered", "approved", "overdue", "partially_paid"]

  def test_never_treats_a_settled_state_as_matchable(self) -> None:
    for settled in ("paid", "credited", "cancelled", "draft"):
      assert settled not in MATCHABLE_INVOICE_STATUSES
      assert settled not in MATCHABLE_SUPPLIER_INVOICE_STATUSES


class TestInvoiceMatchTargetStates:
  def test_keeps_customer_partial_payments_matchable(self) -> None:
    assert get_invoice_match_target_state({"status": "partially_paid", "remaining_amount": 20}) == "matchable"

  def test_distinguishes_a_settled_customer_invoice_from_another_non_open_state(self) -> None:
    assert get_invoice_match_target_state({"status": "paid", "remaining_amount": 0}) == "settled"
    assert get_invoice_match_target_state({"status": "sent", "remaining_amount": 0}) == "settled"
    assert get_invoice_match_target_state({"status": "cancelled", "remaining_amount": 500}) == "not_open"
    assert get_invoice_match_target_state({"status": "credited", "remaining_amount": 0}) == "not_open"

  def test_keeps_supplier_partial_payments_matchable(self) -> None:
    assert get_supplier_invoice_match_target_state({"status": "partially_paid", "remaining_amount": 49}) == "matchable"

  def test_distinguishes_a_settled_supplier_invoice_from_another_non_open_state(self) -> None:
    assert get_supplier_invoice_match_target_state({"status": "paid", "remaining_amount": 0}) == "settled"
    assert get_supplier_invoice_match_target_state({"status": "registered", "remaining_amount": 0}) == "settled"
    for status in ("credited", "disputed", "reversed"):
      assert get_supplier_invoice_match_target_state({"status": status, "remaining_amount": 500}) == "not_open"

  def test_fails_closed_when_a_candidate_is_missing_or_malformed(self) -> None:
    assert get_invoice_match_target_state(None) == "not_open"
    assert get_invoice_match_target_state({}) == "not_open"
    assert get_supplier_invoice_match_target_state({"status": "approved", "remaining_amount": None}) == "settled"


class TestGetInvoiceMatchTargetStateMatchable:
  def test_accepts_an_open_invoice_with_an_outstanding_balance(self) -> None:
    assert get_invoice_match_target_state({"status": "sent", "remaining_amount": 1250}) == "matchable"
    assert get_invoice_match_target_state({"status": "partially_paid", "remaining_amount": 20}) == "matchable"
    assert get_invoice_match_target_state({"status": "overdue", "remaining_amount": 1}) == "matchable"

  def test_rejects_a_fully_paid_invoice(self) -> None:
    # An invoice settled by another transaction keeps 'paid' / remaining 0.
    assert get_invoice_match_target_state({"status": "paid", "remaining_amount": 0}) != "matchable"

  def test_rejects_an_open_status_whose_balance_is_already_zero(self) -> None:
    assert get_invoice_match_target_state({"status": "sent", "remaining_amount": 0}) != "matchable"

  def test_rejects_non_payable_statuses(self) -> None:
    assert get_invoice_match_target_state({"status": "draft", "remaining_amount": 500}) != "matchable"
    assert get_invoice_match_target_state({"status": "cancelled", "remaining_amount": 500}) != "matchable"

  def test_rejects_a_missing_or_malformed_candidate_rather_than_assuming_matchable(self) -> None:
    assert get_invoice_match_target_state(None) != "matchable"
    assert get_invoice_match_target_state({}) != "matchable"
    assert get_invoice_match_target_state({"status": "sent"}) != "matchable"
    assert get_invoice_match_target_state({"status": "sent", "remaining_amount": None}) != "matchable"


class TestGetSupplierInvoiceMatchTargetStateMatchable:
  def test_accepts_the_open_supplier_states(self) -> None:
    for status, remaining in (("registered", 549), ("approved", 549), ("overdue", 549), ("partially_paid", 49)):
      assert get_supplier_invoice_match_target_state({"status": status, "remaining_amount": remaining}) == "matchable"

  def test_rejects_paid_and_credited_targets_matching_match_si_already_paid(self) -> None:
    assert get_supplier_invoice_match_target_state({"status": "paid", "remaining_amount": 0}) != "matchable"
    assert get_supplier_invoice_match_target_state({"status": "credited", "remaining_amount": 0}) != "matchable"

  def test_rejects_a_zero_balance_even_on_an_open_status(self) -> None:
    assert get_supplier_invoice_match_target_state({"status": "registered", "remaining_amount": 0}) != "matchable"

  def test_rejects_a_missing_candidate(self) -> None:
    assert get_supplier_invoice_match_target_state(None) != "matchable"
    assert get_supplier_invoice_match_target_state({}) != "matchable"


# ── match-payment-plan.test.ts ───────────────────────────────────────────────────────────────────────────────────


class RateMock:
  """vi.fn() for fetchExchangeRate: records (currency, day, session) and answers `result`."""

  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result = result

  async def __call__(self, currency: str, day: str | None = None, session: Any = None) -> Any:
    self.calls.append((currency, day, session))
    return self.result


SESSION: Any = object()
EUR_100: dict[str, Any] = {"currency": "EUR", "total": 100, "paid_amount": 0, "remaining_amount": 100}


def sek_tx(amount: Any) -> dict[str, Any]:
  return {"amount": amount, "amount_sek": None, "currency": "SEK", "exchange_rate": None, "date": "2026-09-30"}


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> RateMock:
  mock = RateMock()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", mock)
  return mock


@pytest.mark.asyncio
class TestPlanTransactionInvoiceMatchPureSek:
  async def test_settles_an_exact_payment_in_full(self, rates: RateMock) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(1000), {"currency": "SEK", "total": 1000, "paid_amount": 0, "remaining_amount": 1000})
    assert r["ok"] is True
    assert r["fx"] == {"required": False}
    assert r["paidAmount"] == 1000
    assert r["plan"]["newStatus"] == "paid"
    assert r["plan"]["newRemaining"] == 0
    assert r["plan"]["oreSettled"] is False
    assert rates.calls == []

  async def test_records_a_partial_payment_as_partially_paid(self, rates: RateMock) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(400), {"currency": "SEK", "total": 1000, "paid_amount": 0, "remaining_amount": 1000})
    assert r["ok"] is True
    assert (r["plan"]["newStatus"], r["plan"]["newPaidAmount"], r["plan"]["newRemaining"]) == ("partially_paid", 400, 600)

  async def test_absorbs_a_sub_krona_overshoot_as_oresavrundning_and_settles_in_full(self, rates: RateMock) -> None:
    invoice = {"currency": "SEK", "total": Decimal("812.40"), "paid_amount": 0, "remaining_amount": Decimal("812.40")}
    r = await plan_transaction_invoice_match(SESSION, sek_tx(813), invoice)
    assert r["ok"] is True
    assert (r["plan"]["newStatus"], r["plan"]["newPaidAmount"], r["plan"]["oreSettled"]) == ("paid", Decimal("812.40"), True)

  async def test_rejects_an_overshoot_of_1_kr_or_more_with_the_amounts(self, rates: RateMock) -> None:
    invoice = {"currency": "SEK", "total": Decimal("812.40"), "paid_amount": 0, "remaining_amount": Decimal("812.40")}
    r = await plan_transaction_invoice_match(SESSION, sek_tx(814), invoice)
    assert r == {
      "ok": False,
      "code": "MATCH_AMOUNT_EXCEEDS_REMAINING",
      "currency": "SEK",
      "absorbsOre": True,
      "details": {"transaction_amount": 814, "remaining_amount": Decimal("812.40"), "excess": Decimal("1.60")},
    }

  async def test_rejects_an_exact_1_00_overshoot_the_band_is_strictly_under_1_kr(self, rates: RateMock) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(1001), {"currency": "SEK", "total": 1000, "paid_amount": 0, "remaining_amount": 1000})
    assert r["ok"] is False

  async def test_measures_the_overshoot_against_the_remaining_amount_after_earlier_partial_payments(self, rates: RateMock) -> None:
    invoice = {"currency": "SEK", "total": 1000, "paid_amount": 600, "remaining_amount": 400}
    over = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("401.5")), invoice)
    assert over["ok"] is False
    assert (over["details"]["remaining_amount"], over["details"]["excess"]) == (400, Decimal("1.5"))

    settles = await plan_transaction_invoice_match(SESSION, sek_tx(400), invoice)
    assert settles["ok"] is True
    assert (settles["plan"]["newStatus"], settles["plan"]["newPaidAmount"]) == ("paid", 1000)


@pytest.mark.asyncio
class TestPlanTransactionInvoiceMatchCrossCurrency:
  async def test_converts_the_sek_payment_at_the_payment_day_rate_and_keeps_the_strict_guard(self, rates: RateMock) -> None:
    rates.result = {"currency": "EUR", "rate": Decimal(11), "date": "2026-09-30"}
    ok = await plan_transaction_invoice_match(SESSION, sek_tx(1100), {"currency": "EUR", "total": 100, "paid_amount": 0, "remaining_amount": 100})
    assert ok["ok"] is True
    assert ok["fx"] == {"required": True, "rate": 11, "paidInInvoiceCurrency": 100, "source": "riksbanken"}
    assert ok["paidAmount"] == 100
    assert rates.calls[0] == ("EUR", "2026-09-30", SESSION)

    # 1150 SEK = 104.5455 EUR: an overshoot outside the full-settlement band, still refused cross-currency.
    over = await plan_transaction_invoice_match(SESSION, sek_tx(1150), {"currency": "EUR", "total": 100, "paid_amount": 0, "remaining_amount": 100})
    assert over["ok"] is False
    assert (over["code"], over["currency"], over["absorbsOre"]) == ("MATCH_AMOUNT_EXCEEDS_REMAINING", "EUR", False)
    assert over["details"]["transaction_amount"] == Decimal("104.5455")

  async def test_takes_the_callers_manual_rate_over_riksbankens_and_says_where_the_rate_came_from(self, rates: RateMock) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(1100), EUR_100, {"manualExchangeRate": 11})
    assert r["ok"] is True
    assert r["fx"] == {"required": True, "rate": 11, "paidInInvoiceCurrency": 100, "source": "manual"}
    assert rates.calls == []

  async def test_settles_in_full_when_the_converted_payment_lies_within_the_band_of_the_remaining_amount(self, rates: RateMock) -> None:
    # PH 227: an 8 800 EUR invoice booked at 11.1145 paid in full reached the bank as 97 419.96 kr. At Riksbanken's
    # 11.1385 that read as 8 746.24 EUR, a partial payment with a phantom kursvinst.
    rates.result = {"currency": "EUR", "rate": Decimal("11.1385"), "date": "2026-10-26"}
    invoice = {"currency": "EUR", "total": 8800, "paid_amount": 0, "remaining_amount": 8800}
    r = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("97419.96")), invoice)
    assert r["ok"] is True
    assert r["fx"] == {"required": True, "rate": Decimal("11.1385"), "paidInInvoiceCurrency": 8800, "source": "riksbanken"}
    assert r["paidAmount"] == 8800
    assert (r["plan"]["newStatus"], r["plan"]["newRemaining"]) == ("paid", 0)

    # A little over the remaining (the bank's rate beat the mid rate) settles too.
    over = await plan_transaction_invoice_match(SESSION, sek_tx(1115), EUR_100)
    assert (over["ok"], over["paidAmount"], over["plan"]["newStatus"]) == (True, 100, "paid")

  async def test_keeps_a_payment_outside_the_band_a_partial_payment_measured_against_the_remaining_amount(self, rates: RateMock) -> None:
    rates.result = {"currency": "EUR", "rate": Decimal(11), "date": "2026-09-30"}
    # 1000 SEK = 90.9091 EUR of 100: 9 % short, a real partial payment.
    partial = await plan_transaction_invoice_match(SESSION, sek_tx(1000), EUR_100)
    assert (partial["ok"], partial["paidAmount"], partial["plan"]["newStatus"]) == (True, Decimal("90.9091"), "partially_paid")
    # The second half of an invoice already half paid: 545 SEK = 49.5455 EUR of the 50 still owed settles it.
    rest = await plan_transaction_invoice_match(SESSION, sek_tx(545), {**EUR_100, "paid_amount": 50, "remaining_amount": 50})
    assert (rest["ok"], rest["paidAmount"], rest["plan"]["newStatus"], rest["plan"]["newRemaining"]) == (True, 50, "paid", 0)

  async def test_reports_an_unavailable_rate_instead_of_guessing_one(self, rates: RateMock) -> None:
    rates.result = None
    r = await plan_transaction_invoice_match(SESSION, sek_tx(1100), {"currency": "EUR", "total": 100, "remaining_amount": 100})
    assert r == {"ok": False, "code": "MATCH_INVOICE_FX_RATE_UNAVAILABLE"}

  async def test_refuses_a_foreign_currency_transaction_with_neither_amount_sek_nor_a_rate(self, rates: RateMock) -> None:
    r = await plan_transaction_invoice_match(
      SESSION,
      {"amount": 100, "amount_sek": None, "currency": "EUR", "exchange_rate": None, "date": "2026-09-30"},
      {"currency": "EUR", "total": 100, "remaining_amount": 100},
    )
    assert r == {"ok": False, "code": "MATCH_INVOICE_TX_FX_RATE_MISSING"}
    assert rates.calls == []

  async def test_plans_a_sek_invoice_at_rate_one_even_when_the_transaction_date_is_unreadable(self) -> None:
    # fetchExchangeRate('SEK') answers {rate: 1} before it looks at the day, so an Invalid Date never matters.
    r = await plan_transaction_invoice_match(
      None,  # type: ignore[arg-type]
      {"amount": 100, "amount_sek": 1100, "currency": "EUR", "date": "not-a-date"},
      {"currency": "SEK", "total": 1100, "paid_amount": 0, "remaining_amount": 1100},
    )
    assert r["ok"] is True
    assert r["fx"] == {"required": True, "rate": 1, "paidInInvoiceCurrency": 1100, "source": "riksbanken"}
    assert r["paidAmount"] == 1100


INVOICE_337: dict[str, Any] = {"currency": "SEK", "total": Decimal("337.5"), "paid_amount": 0, "remaining_amount": Decimal("337.5")}


@pytest.mark.asyncio
class TestPlanTransactionInvoiceMatchOverpaymentAccount:
  async def test_settles_exactly_the_remaining_and_hands_the_excess_to_3740_under_the_cap(self) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(340), INVOICE_337, {"overpaymentAccount": "3740"})
    assert r["ok"] is True
    assert r["overpayment"] == {"account": "3740", "amount": Decimal("2.5")}
    assert r["paidAmount"] == Decimal("337.5")
    assert (r["plan"]["newStatus"], r["plan"]["newPaidAmount"], r["plan"]["newRemaining"], r["plan"]["oreSettled"]) == ("paid", Decimal("337.5"), 0, False)

  async def test_refuses_3740_at_the_cap_and_takes_any_excess_on_2420(self) -> None:
    capped = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("347.5")), INVOICE_337, {"overpaymentAccount": "3740"})
    assert (capped["ok"], capped["code"], capped["details"]["excess"]) == (False, "MATCH_OVERPAYMENT_ROUNDING_CAP", 10)
    advance = await plan_transaction_invoice_match(SESSION, sek_tx(5000), INVOICE_337, {"overpaymentAccount": "2420"})
    assert (advance["ok"], advance["overpayment"]) == (True, {"account": "2420", "amount": Decimal("4662.5")})

  async def test_books_no_overpayment_without_an_account_for_a_sub_krona_overshoot_or_for_an_unknown_account(self) -> None:
    bare = await plan_transaction_invoice_match(SESSION, sek_tx(340), INVOICE_337)
    assert (bare["ok"], bare["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    ore = await plan_transaction_invoice_match(SESSION, sek_tx(338), INVOICE_337, {"overpaymentAccount": "2420"})
    assert (ore["ok"], ore["overpayment"], ore["plan"]["oreSettled"]) == (True, None, True)
    unknown = await plan_transaction_invoice_match(SESSION, sek_tx(340), INVOICE_337, {"overpaymentAccount": "3990"})
    assert (unknown["ok"], unknown["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_keeps_refusing_a_foreign_overshoot_with_an_account_named(self) -> None:
    tx = {"amount": 105, "amount_sek": Decimal("1207.5"), "currency": "EUR", "exchange_rate": Decimal("11.5"), "date": "2026-09-30"}
    r = await plan_transaction_invoice_match(SESSION, tx, EUR_100, {"overpaymentAccount": "2420"})
    assert (r["ok"], r["code"], r["absorbsOre"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING", False)


class TestPlanMatchPayment:
  """The step after FX, run as-is by the dashboard match route and its preview (crm#1045): the same outcome as the
  agent's plan for the same amounts."""

  INVOICE = {"currency": "SEK", "total": Decimal("837.5"), "paid_amount": 0, "remaining_amount": Decimal("418.75")}

  def test_refuses_a_krona_or_more_over_without_an_account_naming_the_excess(self) -> None:
    assert plan_match_payment(self.INVOICE, 420, pure_sek=True) == {
      "ok": False,
      "code": "MATCH_AMOUNT_EXCEEDS_REMAINING",
      "currency": "SEK",
      "absorbsOre": True,
      "details": {"transaction_amount": 420, "remaining_amount": Decimal("418.75"), "excess": Decimal("1.25")},
    }

  def test_settles_the_remaining_amount_and_hands_the_excess_to_the_named_account(self) -> None:
    r = plan_match_payment(self.INVOICE, 420, pure_sek=True, overpayment_account="3740")
    assert (r["ok"], r["paidAmount"], r["overpayment"]) == (True, Decimal("418.75"), {"account": "3740", "amount": Decimal("1.25")})
    plan = r["plan"]
    assert (plan["newPaidAmount"], plan["newRemaining"], plan["isFullyPaid"], plan["newStatus"]) == (Decimal("418.75"), 0, True, "paid")

  @pytest.mark.asyncio
  async def test_agrees_with_plan_transaction_invoice_match_on_the_same_sek_amounts(self) -> None:
    step = plan_match_payment(self.INVOICE, 420, pure_sek=True, overpayment_account="2420")
    plan = await plan_transaction_invoice_match(SESSION, sek_tx(420), self.INVOICE, {"overpaymentAccount": "2420"})
    assert plan == {**step, "fx": {"required": False}}


@pytest.mark.asyncio
class TestPlanTransactionInvoiceMatchFeeAccount:
  """crm#1364: a card payment the customer made in full, paid out to the bank net of the payment provider's fee. Named,
  the fee settles the invoice."""

  INVOICE = {"currency": "SEK", "total": 10000, "paid_amount": 0, "remaining_amount": 10000}
  FEE = {"feeAccount": "6570"}

  async def test_settles_the_invoice_in_full_and_hands_the_shortfall_to_6570_as_the_fee(self) -> None:
    r = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9809.5")), self.INVOICE, self.FEE)
    assert (r["ok"], r["paidAmount"], r["overpayment"], r["fee"]) == (True, 10000, None, {"account": "6570", "amount": Decimal("190.5")})
    plan = r["plan"]
    assert (plan["newStatus"], plan["newPaidAmount"], plan["newRemaining"], plan["isFullyPaid"], plan["oreSettled"]) == ("paid", 10000, 0, True, False)

  async def test_stays_a_partial_payment_without_the_account_and_books_no_fee_when_the_payment_settles_anyway(self) -> None:
    bare = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9809.5")), self.INVOICE)
    assert (bare["ok"], bare["fee"]) == (True, None)
    assert (bare["plan"]["newStatus"], bare["plan"]["newPaidAmount"], bare["plan"]["newRemaining"]) == ("partially_paid", Decimal("9809.5"), Decimal("190.5"))
    # Exact, and a sub-krona gap (öresavrundning on 3740): nothing for 6570.
    exact = await plan_transaction_invoice_match(SESSION, sek_tx(10000), self.INVOICE, self.FEE)
    assert (exact["ok"], exact["fee"], exact["plan"]["newStatus"]) == (True, None, "paid")
    ore = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9999.5")), self.INVOICE, self.FEE)
    assert (ore["ok"], ore["fee"], ore["plan"]["newStatus"], ore["plan"]["oreSettled"]) == (True, None, "paid", True)

  async def test_refuses_a_shortfall_of_a_tenth_or_more_of_the_remaining_amount_that_is_a_partial_payment_not_a_fee(self) -> None:
    assert await plan_transaction_invoice_match(SESSION, sek_tx(9000), self.INVOICE, self.FEE) == {
      "ok": False,
      "code": "MATCH_PAYMENT_FEE_NOT_ALLOWED",
      "currency": "SEK",
      "details": {"transaction_amount": 9000, "remaining_amount": 10000, "shortfall": 1000, "reason": "cap"},
    }
    # Just under the cap is a fee.
    under = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9000.01")), self.INVOICE, self.FEE)
    assert (under["ok"], under["fee"]) == (True, {"account": "6570", "amount": Decimal("999.99")})

  async def test_measures_the_fee_against_what_is_still_owed_after_earlier_partial_payments(self) -> None:
    partly = {"currency": "SEK", "total": 10000, "paid_amount": 6000, "remaining_amount": 4000}
    r = await plan_transaction_invoice_match(SESSION, sek_tx(3900), partly, self.FEE)
    assert (r["ok"], r["paidAmount"], r["fee"]) == (True, 4000, {"account": "6570", "amount": 100})
    assert (r["plan"]["newPaidAmount"], r["plan"]["newRemaining"], r["plan"]["newStatus"]) == (10000, 0, "paid")

  async def test_refuses_a_fee_on_a_cross_currency_match_and_ignores_an_unknown_account(self, rates: RateMock) -> None:
    rates.result = {"rate": Decimal("11.5"), "date": "2026-09-30"}
    # 1100 SEK = 95.65 EUR: outside the full-settlement band, so a shortfall.
    fx = await plan_transaction_invoice_match(SESSION, sek_tx(1100), EUR_100, self.FEE)
    assert (fx["ok"], fx["code"], fx["details"]["reason"]) == (False, "MATCH_PAYMENT_FEE_NOT_ALLOWED", "currency")
    unknown = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9809.5")), self.INVOICE, {"feeAccount": "6064"})
    assert (unknown["ok"], unknown["fee"], unknown["plan"]["newStatus"]) == (True, None, "partially_paid")

  async def test_agrees_with_plan_match_payment_on_the_same_sek_amounts(self) -> None:
    step = plan_match_payment(self.INVOICE, Decimal("9809.5"), pure_sek=True, fee_account="6570")
    plan = await plan_transaction_invoice_match(SESSION, sek_tx(Decimal("9809.5")), self.INVOICE, self.FEE)
    assert plan == {**step, "fx": {"required": False}}


class TestFxPaidInInvoiceCurrency:
  INVOICE = {"total": 8800, "paid_amount": 0, "remaining_amount": 8800}

  def test_snaps_to_the_remaining_amount_inside_the_band_either_side(self) -> None:
    assert fx_paid_in_invoice_currency(Decimal("97419.96"), Decimal("11.1385"), self.INVOICE) == 8800
    assert fx_paid_in_invoice_currency(8800 * Decimal("11.1385") * Decimal("1.019"), Decimal("11.1385"), self.INVOICE) == 8800

  def test_converts_at_the_rate_to_four_decimals_outside_the_band(self) -> None:
    assert fx_paid_in_invoice_currency(8800 * 11 * Decimal("0.97"), 11, self.INVOICE) == 8536
    assert fx_paid_in_invoice_currency(1000, 11, self.INVOICE) == Decimal("90.9091")

  def test_falls_back_to_total_minus_paid_when_remaining_amount_is_not_on_the_row(self) -> None:
    assert fx_paid_in_invoice_currency(545, 11, {"total": 100, "paid_amount": 50}) == 50

  def test_never_snaps_an_invoice_with_nothing_left(self) -> None:
    assert fx_paid_in_invoice_currency(11, 11, {"total": 100, "paid_amount": 100, "remaining_amount": 0}) == 1


# ── payment-history-gap.test.ts ──────────────────────────────────────────────────────────────────────────────────

VOUCHER: PaymentVoucherRef = {"id": "je-1", "entry_date": "2025-03-12", "voucher_series": "A", "voucher_number": 217}


class TestClassifyPaymentHistoryGap:
  def test_is_none_for_an_unsettled_invoice_whatever_the_rows_say(self) -> None:
    for status in ("draft", "sent", "overdue", "cancelled", "credited"):
      assert classify_payment_history_gap(status=status, payment_rows=0, payment_vouchers=[]) == {"kind": "none"}
      assert classify_payment_history_gap(status=status, payment_rows=None, payment_vouchers=None) == {"kind": "none"}

  def test_is_none_when_payment_rows_exist_the_list_is_the_truth(self) -> None:
    assert classify_payment_history_gap(status="paid", paid_at="2025-03-12T12:00:00Z", payment_rows=1, payment_vouchers=[VOUCHER]) == {"kind": "none"}
    # Rows exist, so the voucher lookup's outcome is irrelevant.
    assert classify_payment_history_gap(status="partially_paid", payment_rows=2, payment_vouchers=None) == {"kind": "none"}

  def test_reports_a_migrated_invoice_paid_before_accounted_had_it(self) -> None:
    assert classify_payment_history_gap(status="paid", paid_at="2025-03-12T12:00:00Z", payment_rows=0, payment_vouchers=[]) == {
      "kind": "settled_before_accounted",
      "paid_at": "2025-03-12T12:00:00Z",
      "full": True,
    }

  def test_keeps_the_partial_flag_for_a_migrated_partly_paid_invoice_and_tolerates_a_missing_date(self) -> None:
    assert classify_payment_history_gap(status="partially_paid", payment_rows=0, payment_vouchers=[]) == {
      "kind": "settled_before_accounted",
      "paid_at": None,
      "full": False,
    }
    assert classify_payment_history_gap(status="paid", paid_at=None, payment_rows=0, payment_vouchers=[]) == {
      "kind": "settled_before_accounted",
      "paid_at": None,
      "full": True,
    }

  def test_shows_the_vouchers_when_settled_here_but_the_row_is_missing(self) -> None:
    second: PaymentVoucherRef = {**VOUCHER, "id": "je-2", "entry_date": "2025-04-01", "voucher_number": 260}
    assert classify_payment_history_gap(status="paid", paid_at="2025-04-01T12:00:00Z", payment_rows=0, payment_vouchers=[VOUCHER, second]) == {
      "kind": "vouchers_without_rows",
      "vouchers": [VOUCHER, second],
    }

  def test_never_asserts_a_provenance_when_a_lookup_failed(self) -> None:
    assert classify_payment_history_gap(status="paid", payment_rows=None, payment_vouchers=[]) == {"kind": "unreadable"}
    assert classify_payment_history_gap(status="paid", payment_rows=0, payment_vouchers=None) == {"kind": "unreadable"}


class TimeoutError_(Exception):
  sqlstate = "57014"


@pytest.mark.asyncio
class TestFetchInvoicePaymentVouchers:
  async def _voucher(
    self, session: AsyncSession, seeded: Any, number: int, entry_date: date, source_id: UUID, source_type: str = "invoice_paid", series: str = "A"
  ) -> UUID:
    return await insert_posted_journal_entry(
      session,
      seeded,
      voucher_number=number,
      voucher_series=series,
      entry_date=entry_date,
      source_type=source_type,
      source_id=source_id,
      lines=(Line("1930", debit_amount=1250), Line("1510", credit_amount=1250)),
    )

  async def test_looks_up_posted_payment_vouchers_keyed_on_the_invoice_oldest_first(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    invoice_id = uuid4()
    later = await self._voucher(session, seeded, 2, date(2026, 6, 20), invoice_id, "invoice_cash_payment")
    earlier = await self._voucher(session, seeded, 1, date(2026, 6, 10), invoice_id)
    # Not keyed on the invoice, not a payment voucher, or another company's: none of them is read.
    await self._voucher(session, seeded, 3, date(2026, 6, 1), uuid4())
    await self._voucher(session, seeded, 4, date(2026, 6, 1), invoice_id, "invoice_created")
    other = await seed_company(session)
    await self._voucher(session, other, 1, date(2026, 6, 1), invoice_id)

    assert set(PAYMENT_VOUCHER_SOURCE_TYPES) == {"invoice_paid", "invoice_cash_payment"}
    assert await fetch_invoice_payment_vouchers(session, invoice_id, company_id=seeded.company_id) == [
      {"id": str(earlier), "entry_date": "2026-06-10", "voucher_series": "A", "voucher_number": 1},
      {"id": str(later), "entry_date": "2026-06-20", "voucher_series": "A", "voucher_number": 2},
    ]

  async def test_returns_an_empty_list_when_nothing_is_keyed_on_the_invoice(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await fetch_invoice_payment_vouchers(session, uuid4(), company_id=seeded.company_id) == []

  async def test_returns_null_not_an_empty_list_when_the_lookup_fails_and_logs_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await seed_company(session)
    real_execute = session.execute

    async def failing(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM journal_entries" in str(statement):
        raise DBAPIError("SELECT ...", None, TimeoutError_("canceling statement due to statement timeout"))
      return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", failing)
    with capture_logs() as logs:
      assert await fetch_invoice_payment_vouchers(session, "inv-1", company_id=seeded.company_id) is None
    # The failure must not be invisible: id and code, no invoice content.
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warnings == [
      {
        "event": "payment voucher lookup failed",
        "log_level": "warning",
        "invoiceId": "inv-1",
        "code": "57014",
        "message": "canceling statement due to statement timeout",
      }
    ]

  async def test_does_not_log_when_the_lookup_merely_finds_nothing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    with capture_logs() as logs:
      await fetch_invoice_payment_vouchers(session, uuid4(), company_id=seeded.company_id)
    assert [entry for entry in logs if entry["log_level"] == "warning"] == []
