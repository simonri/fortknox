"""bookkeeping.api.02's accrual and bank-booking ports, against the real database where they write:

- lib/bookkeeping/accruals/__tests__/service.test.ts: the createAccrualSchedule (4) and cancelSchedulesForSource (4)
  cases (its postDueInstallments / dissolveScheduleNow cases are in test_accruals_service.py, bookkeeping.api.01).
- lib/bookkeeping/accruals/__tests__/account-suggestions.test.ts (18 of 26: the 8 accrualValueAfterEdit cases are the
  form's, run against the web copy in apps/web/src/lib/bookkeeping/accruals/account-suggestions.test.ts).
- lib/bookkeeping/__tests__/bank-booking-context.test.ts (15: the 11 the f55bc8614 pin added are behind it).
"""

import importlib
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import accruals_service, engine
from api.bookkeeping.accruals_accounts import (
  is_accrued_balance_account,
  is_accrued_cost_account,
  is_accrued_income_account,
  is_valid_balance_account,
  past_period_deferral_suggestion,
  period_ends_before_invoice_month,
  resolve_booking_account,
  suggest_balance_account,
  suggest_expense_balance_account,
  suggest_revenue_balance_account,
)
from api.bookkeeping.accruals_service import AccrualScheduleSpec, cancel_schedules_for_source, create_accrual_schedule
from api.bookkeeping.invoice_entries import books_bank_line_in_bank_direction
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1790", "5010", "1930")
  # An expense schedule names its supplier invoice (CHECK); the invoice itself is not what these cases read.
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  return s


def spec(**overrides: Any) -> AccrualScheduleSpec:
  base: dict[str, Any] = {
    "direction": "expense",
    "supplier_invoice_id": str(uuid4()),
    "balance_account": "1790",
    "target_account": "5010",
    "total_amount_sek": 12000,
    "period_start": "2026-01-01",
    "period_end": "2026-12-31",
    "description": "Hyra 2026",
  }
  return AccrualScheduleSpec(**{**base, **overrides})


async def installments(session: AsyncSession, schedule_id: str) -> list[tuple[str, str]]:
  rows = await session.execute(
    text("SELECT period_month::text, status FROM accrual_schedule_installments WHERE schedule_id = CAST(:s AS uuid) ORDER BY period_month"), {"s": schedule_id}
  )
  return [(r[0], r[1]) for r in rows]


class TestCreateAccrualSchedule:
  async def test_creates_the_schedule_and_12_installments_without_posting_when_post_catch_up_is_false(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    posts = replace(monkeypatch, engine, "create_journal_entry", returns={})
    schedule = await create_accrual_schedule(session, s.company_id, s.user_id, spec(), posting_floor_date="2026-01-01", post_catch_up=False)
    assert schedule["status"] == "active"
    assert (schedule["months"], schedule["total_amount"], schedule["balance_account"], schedule["target_account"]) == (12, 12000, "1790", "5010")
    months = await installments(session, schedule["id"])
    assert len(months) == 12
    assert {status for _, status in months} == {"pending"}
    assert posts.args == []

  async def test_persists_the_spec_dimensions_bag_on_the_schedule_row(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule = await create_accrual_schedule(
      session, s.company_id, s.user_id, spec(dimensions={"6": "P001"}), posting_floor_date="2026-01-01", post_catch_up=False
    )
    assert schedule["dimensions"] == {"6": "P001"}

  async def test_defaults_the_schedule_dimensions_to_an_empty_bag(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule = await create_accrual_schedule(session, s.company_id, s.user_id, spec(), posting_floor_date="2026-01-01", post_catch_up=False)
    assert schedule["dimensions"] == {}

  async def test_cleans_up_the_schedule_when_installment_insert_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    from api.bookkeeping.accruals_compute import InstallmentPlan

    # An installment the table refuses (a non-positive amount violates its CHECK).
    monkeypatch.setattr(accruals_service, "compute_installments", lambda *a: [InstallmentPlan("2026-01-01", -1)])  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="Failed to create accrual installments"):
      await create_accrual_schedule(session, s.company_id, s.user_id, spec(), posting_floor_date="2026-01-01", post_catch_up=False)
    assert (await session.execute(text("SELECT count(*) FROM accrual_schedules WHERE company_id = :c"), {"c": s.company_id})).scalar_one() == 0


async def posted_schedule(session: AsyncSession, s: Seeded, source: str) -> str:
  """A Jan–Mar schedule of the source with January posted (today = mid-January)."""
  schedule = await create_accrual_schedule(
    session,
    s.company_id,
    s.user_id,
    spec(supplier_invoice_id=source, total_amount_sek=3000, period_end="2026-03-31"),
    posting_floor_date="2026-01-01",
    today="2026-01-15",
  )
  return schedule["id"]


async def with_source(session: AsyncSession) -> tuple[Seeded, str]:
  return await seeded(session), str(uuid4())


class TestCancelSchedulesForSource:
  async def test_cancels_pending_months_reverses_posted_ones_and_cancels_the_schedule(self, session: AsyncSession) -> None:
    s, source = await with_source(session)
    schedule_id = await posted_schedule(session, s, source)
    assert [st for _, st in await installments(session, schedule_id)] == ["posted", "pending", "pending"]
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source)
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 1, 0)
    assert [st for _, st in await installments(session, schedule_id)] == ["posted", "cancelled", "cancelled"]
    status = (await session.execute(text("SELECT status FROM accrual_schedules WHERE id = CAST(:s AS uuid)"), {"s": schedule_id})).scalar_one()
    assert status == "cancelled"
    reversed_dissolution = (
      await session.execute(
        text("""
          SELECT je.status FROM accrual_schedule_installments i JOIN journal_entries je ON je.id = i.journal_entry_id
           WHERE i.schedule_id = CAST(:s AS uuid) AND i.status = 'posted'
        """),
        {"s": schedule_id},
      )
    ).scalar_one()
    assert reversed_dissolution == "reversed"

  async def test_leaves_the_schedule_active_and_reports_the_failure_when_a_storno_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, source = await with_source(session)
    schedule_id = await posted_schedule(session, s, source)
    replace(monkeypatch, engine, "reverse_entry", raises=RuntimeError("period locked"))
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source)
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (0, 0, 1)
    row = (await session.execute(text("SELECT status FROM accrual_schedules WHERE id = CAST(:s AS uuid)"), {"s": schedule_id})).scalar_one()
    assert row == "active"
    error = (
      await session.execute(
        text("SELECT last_error FROM accrual_schedule_installments WHERE schedule_id = CAST(:s AS uuid) AND status = 'posted'"), {"s": schedule_id}
      )
    ).scalar_one()
    assert error == "Storno vid kreditering misslyckades: period locked"

  @pytest.mark.parametrize("error", [EntryAlreadyReversedError(), CannotReverseNonPostedError("reversed")], ids=["already reversed", "status reversed"])
  async def test_treats_already_reversed_dissolutions_as_success_and_still_cancels_the_schedule(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception
  ) -> None:
    s, source = await with_source(session)
    schedule_id = await posted_schedule(session, s, source)
    replace(monkeypatch, engine, "reverse_entry", raises=error)
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source)
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 0, 0)
    row = (await session.execute(text("SELECT status FROM accrual_schedules WHERE id = CAST(:s AS uuid)"), {"s": schedule_id})).scalar_one()
    assert row == "cancelled"

  async def test_requires_a_source_id(self, session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="requires a source invoice id"):
      await cancel_schedules_for_source(session, uuid4(), uuid4())


class TestSuggestBalanceAccount:
  async def test_maps_cost_accounts_to_the_bas_conventional_interim_account(self) -> None:
    for target, expected in (("5010", "1710"), ("5220", "1720"), ("5615", "1720"), ("6310", "1730"), ("8410", "1740"), ("6540", "1790")):
      assert suggest_balance_account("expense", target) == expected

  async def test_always_suggests_2970_for_revenue(self) -> None:
    assert suggest_balance_account("revenue", "3001") == "2970"
    assert suggest_balance_account("revenue", "3041") == "2970"

  async def test_resolve_booking_account_keeps_an_explicit_account_even_when_empty(self) -> None:
    """Extra: `item.accrual_balance_account ?? suggestBalanceAccount(...)`: only null/undefined fall back."""
    period = {"accrual_period_start": "2026-01-01", "accrual_period_end": "2026-12-31"}
    assert resolve_booking_account("expense", {**period, "accrual_balance_account": "1790"}, "5010") == "1790"
    assert resolve_booking_account("expense", {**period, "accrual_balance_account": ""}, "5010") == ""
    assert resolve_booking_account("expense", {**period, "accrual_balance_account": None}, "5010") == suggest_balance_account("expense", "5010")
    assert resolve_booking_account("revenue", period, "3001") == "2970"
    assert resolve_booking_account("expense", {"accrual_balance_account": "1790"}, "5010") == "5010"

  @behind_pin("files", "src/lib/bookkeeping/accruals/account-suggestions.ts", "isValidBalanceAccount takes 17xx and 29xx in both directions")
  async def test_is_valid_balance_account_mirrors_the_db_check_ranges(self) -> None:
    cases = [("expense", "1730", True), ("expense", "1790", True)]
    # Upplupen kostnad (20261016004700): any 29xx on an expense schedule.
    cases += [("expense", "2990", True), ("expense", "2960", True), ("expense", "1510", False), ("expense", "5010", False)]
    cases += [("revenue", "2970", True), ("revenue", "2990", True)]
    # Upplupen intäkt (20261021002400): any 17xx on a revenue schedule.
    cases += [("revenue", "1790", True), ("revenue", "1750", True), ("revenue", "1510", False), ("revenue", "3001", False), ("revenue", "179", False)]
    assert [(d, a, is_valid_balance_account(d, a)) for d, a, _ in cases] == cases  # type: ignore[arg-type]


class TestAccruedIncome:
  """upplupen intäkt (17xx)"""

  async def test_recognises_a_17xx_account_and_nothing_else(self) -> None:
    assert [is_accrued_income_account(a) for a in ("1790", "1750", "2970", "179", None)] == [True, True, False, False, False]

  async def test_reads_upplupen_per_direction_29xx_on_a_cost_17xx_on_revenue(self) -> None:
    assert is_accrued_balance_account("expense", "2990") is True
    assert is_accrued_balance_account("expense", "1790") is False
    assert is_accrued_balance_account("revenue", "1790") is True
    assert is_accrued_balance_account("revenue", "2970") is False

  async def test_suggests_1790_for_a_period_wholly_before_the_invoice_month(self) -> None:
    assert suggest_revenue_balance_account("2026-09-30", "2026-10-15") == "1790"
    assert suggest_revenue_balance_account("2025-12-31", "2026-01-20") == "1790"

  async def test_keeps_2970_when_the_period_reaches_the_invoice_month_or_a_date_is_missing(self) -> None:
    assert suggest_revenue_balance_account("2026-10-31", "2026-10-15") == "2970"
    assert suggest_revenue_balance_account("2026-12-31", "2026-10-15") == "2970"
    assert suggest_revenue_balance_account("", "2026-10-15") == "2970"
    assert suggest_revenue_balance_account("2026-09-30", None) == "2970"


class TestAccruedCost:
  """upplupen kostnad (29xx)"""

  async def test_recognises_a_29xx_account_and_nothing_else(self) -> None:
    assert [is_accrued_cost_account(a) for a in ("2990", "2960", "1790", "299", None)] == [True, True, False, False, False]

  async def test_needs_the_period_to_end_before_the_invoice_month(self) -> None:
    assert period_ends_before_invoice_month("2026-09-30", "2026-10-05") is True
    assert period_ends_before_invoice_month("2025-12-31", "2026-01-20") is True
    assert period_ends_before_invoice_month("2026-10-01", "2026-10-05") is False
    assert period_ends_before_invoice_month("2026-10-31", "2026-10-05") is False
    assert period_ends_before_invoice_month("2026-11-30", "2026-10-05") is False

  async def test_suggests_2990_or_2960_for_interest_for_a_period_wholly_before_the_invoice_month(self) -> None:
    assert suggest_expense_balance_account("5020", "2026-09-30", "2026-10-05") == "2990"
    assert suggest_expense_balance_account("8410", "2026-09-30", "2026-10-05") == "2960"
    assert suggest_expense_balance_account("", "2026-09-30", "2026-10-05") == "2990"

  async def test_keeps_the_17xx_suggestion_when_the_period_reaches_the_invoice_month_or_a_date_is_missing(self) -> None:
    assert suggest_expense_balance_account("6310", "2026-12-31", "2026-10-05") == "1730"
    assert suggest_expense_balance_account("6540", "2026-10-31", "2026-10-05") == "1790"
    assert suggest_expense_balance_account("6540", "", "2026-10-05") == "1790"
    assert suggest_expense_balance_account("6540", "2026-09-30", None) == "1790"


class TestPastPeriodDeferralSuggestion:
  """accounted#113: a deferral (17xx cost, 29xx revenue) of months that ended before the invoice month books them all
  on the invoice date."""

  async def test_names_1790_for_a_29xx_revenue_period_wholly_before_the_invoice_month(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, "2970", "2026-09-30", "2026-10-26") == "1790"

  async def test_names_2990_or_2960_for_rantekostnader_for_a_17xx_cost_period_wholly_before_the_invoice_month(self) -> None:
    assert past_period_deferral_suggestion("expense", "6540", "1790", "2026-09-30", "2026-10-08") == "2990"
    assert past_period_deferral_suggestion("expense", "8410", "1740", "2026-09-30", "2026-10-08") == "2960"

  async def test_treats_a_missing_account_as_the_deferral_the_booking_falls_back_to(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, None, "2026-09-30", "2026-10-26") == "1790"
    assert past_period_deferral_suggestion("expense", "5020", None, "2026-09-30", "2026-10-26") == "2990"

  async def test_leaves_a_period_that_overlaps_the_invoice_month(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, "2970", "2026-11-30", "2026-10-26") is None
    assert past_period_deferral_suggestion("expense", "5020", "1790", "2026-11-30", "2026-10-26") is None

  async def test_leaves_a_period_after_the_invoice_month(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, "2970", "2027-03-31", "2026-10-26") is None
    assert past_period_deferral_suggestion("expense", "6310", "1730", "2027-09-30", "2026-10-26") is None

  async def test_leaves_an_upplupen_post_which_is_the_right_kind_for_past_months(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, "1790", "2026-09-30", "2026-10-26") is None
    assert past_period_deferral_suggestion("expense", "5020", "2990", "2026-09-30", "2026-10-26") is None

  async def test_answers_none_for_a_date_that_is_not_iso_shaped(self) -> None:
    assert past_period_deferral_suggestion("revenue", None, "2970", "2026-09-30", "") is None
    assert past_period_deferral_suggestion("revenue", None, "2970", None, "2026-10-26") is None


def line(account: str, debit: int, credit: int) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


class TestBooksBankLineInBankDirection:
  async def test_wants_a_credit_on_the_bank_ledger_for_a_withdrawal(self) -> None:
    assert books_bank_line_in_bank_direction([line("6200", 500, 0), line("1930", 0, 500)], "1930", -500) is True
    assert books_bank_line_in_bank_direction([line("1930", 25000, 0), line("1933", 0, 25000)], "1930", -25000) is False

  async def test_wants_a_debit_on_the_bank_ledger_for_a_deposit(self) -> None:
    assert books_bank_line_in_bank_direction([line("1930", 500, 0), line("3001", 0, 500)], "1930", 500) is True
    assert books_bank_line_in_bank_direction([line("6200", 500, 0), line("1930", 0, 500)], "1930", 500) is False

  async def test_refuses_lines_that_never_touch_the_bank_ledger(self) -> None:
    assert books_bank_line_in_bank_direction([line("6200", 500, 0), line("1933", 0, 500)], "1930", -500) is False

  async def test_leaves_a_zero_amount_to_the_database(self) -> None:
    assert books_bank_line_in_bank_direction([line("6200", 0, 0)], "1930", 0) is True


# bank-booking-context.ts at f55bc8614 (bookkeeping.delta.18) adds booksForeignAmountAsKronor and withBankLegCurrency;
# their cases are behind the pin until that chunk ports them next to books_bank_line_in_bank_direction.
BANK_CONTEXT_HEAD = behind_pin("files", "src/lib/bookkeeping/bank-booking-context.ts", "booksForeignAmountAsKronor and withBankLegCurrency")


def _bank_context(name: str) -> Any:
  return getattr(importlib.import_module("api.bookkeeping.invoice_entries"), name)


NO_RATE: dict[str, Any] = {"amount": -100, "currency": "EUR", "amount_sek": None, "exchange_rate": None}


@BANK_CONTEXT_HEAD
class TestBooksForeignAmountAsKronor:
  # accounted#58
  async def test_catches_the_prefill_that_books_a_rate_less_eur_row_1_to_1_on_the_bank_ledger(self) -> None:
    books = _bank_context("books_foreign_amount_as_kronor")
    assert books([line("6200", 100, 0), line("1930", 0, 100)], "1930", NO_RATE) is True
    assert books([line("1930", 250, 0), line("3001", 0, 250)], "1930", {**NO_RATE, "amount": 250}) is True

  async def test_lets_kronor_typed_from_the_bank_statement_through(self) -> None:
    books = _bank_context("books_foreign_amount_as_kronor")
    assert books([line("6200", 1150, 0), line("1930", 0, 1150)], "1930", NO_RATE) is False

  async def test_never_fires_for_a_row_that_carries_a_sek_value_or_is_in_sek(self) -> None:
    books = _bank_context("books_foreign_amount_as_kronor")
    lines = [line("6200", 100, 0), line("1930", 0, 100)]
    assert books(lines, "1930", {**NO_RATE, "amount_sek": -1150}) is False
    assert books(lines, "1930", {**NO_RATE, "exchange_rate": 11.5}) is False
    assert books(lines, "1930", {**NO_RATE, "currency": "SEK"}) is False
    assert books(lines, "1930", {**NO_RATE, "currency": None}) is False

  async def test_looks_only_at_the_bank_ledger_line(self) -> None:
    books = _bank_context("books_foreign_amount_as_kronor")
    assert books([line("6200", 100, 0), line("1930", 0, 1150), line("3740", 0, -1050)], "1930", NO_RATE) is False


def _ctx(**over: Any) -> dict[str, Any]:
  return {
    "transaction_id": "tx-1",
    "cash_account_id": "cash-1",
    "settlement_account": "1940",
    "date": "2026-10-20",
    "amount": 2200,
    "currency": "EUR",
    **over,
  }


def _sek_line(account_number: str, debit_amount: float, credit_amount: float) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": debit_amount, "credit_amount": credit_amount}


@BANK_CONTEXT_HEAD
class TestWithBankLegCurrency:
  # crm#1590
  async def test_stamps_a_eur_deposit_on_its_bank_debit_line_kronor_untouched(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [_sek_line("1940", 24470.6, 0), _sek_line("1510", 0, 24470.6)]
    out = stamp(lines, [_ctx()])
    assert out[0] == {**lines[0], "currency": "EUR", "amount_in_currency": 2200}
    assert out[1] is lines[1]
    # The caller's lines are not mutated.
    assert "currency" not in lines[0]

  async def test_stamps_a_withdrawal_on_its_bank_credit_line_as_a_magnitude(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [_sek_line("2440", 618.75, 0), _sek_line("1932", 0, 622.18), _sek_line("7960", 3.43, 0)]
    out = stamp(lines, [_ctx(settlement_account="1932", amount=-56.75)])
    assert {k: out[1][k] for k in ("credit_amount", "currency", "amount_in_currency")} == {
      "credit_amount": 622.18,
      "currency": "EUR",
      "amount_in_currency": 56.75,
    }
    assert ledger_line_amount_in(out[1], "EUR") == Decimal("-56.75")

  async def test_returns_the_same_lines_for_a_sek_row_no_context_or_a_zero_amount(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [_sek_line("1930", 100, 0), _sek_line("3001", 0, 100)]
    assert stamp(lines, [_ctx(currency="SEK", settlement_account="1930", amount=100)]) is lines
    assert stamp(lines, None) is lines
    assert stamp(lines, []) is lines
    assert stamp(lines, [_ctx(settlement_account="1930", amount=0)]) is lines

  async def test_keeps_a_figure_the_builder_stamped_itself_the_categorize_path(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [
      {"account_number": "1940", "debit_amount": 6800, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 611.67, "exchange_rate": 11.117},
      _sek_line("3001", 0, 6800),
    ]
    assert stamp(lines, [_ctx(amount=611.67)]) is lines

  async def test_stamps_nothing_when_the_bank_side_is_split_over_two_lines(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [_sek_line("1940", 12000, 0), _sek_line("1940", 12470.6, 0), _sek_line("1510", 0, 24470.6)]
    assert stamp(lines, [_ctx()]) is lines

  async def test_stamps_nothing_when_two_foreign_rows_share_the_account_and_side(self) -> None:
    stamp = _bank_context("with_bank_leg_currency")
    lines = [_sek_line("1940", 24470.6, 0), _sek_line("1510", 0, 24470.6)]
    assert stamp(lines, [_ctx(), _ctx(transaction_id="tx-2", amount=100)]) is lines

  async def test_the_matched_eur_payment_reads_2200_eur_on_the_eur_account_after_the_stamp(self) -> None:
    # The reported symptom.
    lines = build_invoice_match_clearing_lines(
      {"amount": 2200, "amount_sek": 24470.6, "currency": "EUR", "exchange_rate": 11.123},
      {
        "currency": "EUR",
        "exchange_rate": 11.1765,
        "remaining_amount": 2200,
        "total": 2200,
        "paid_amount": 0,
        "invoice_number": "1001",
        "customer": None,
      },
      None,
      "1940",
    )["lines"]
    bank_before = next(entry for entry in lines if entry["account_number"] == "1940")
    assert ledger_line_amount_in(bank_before, "EUR") is None
    stamp = _bank_context("with_bank_leg_currency")
    bank_after = next(entry for entry in stamp(lines, [_ctx()]) if entry["account_number"] == "1940")
    assert ledger_line_amount_in(bank_after, "EUR") == Decimal(2200)
    assert bank_after["debit_amount"] == 24470.6
