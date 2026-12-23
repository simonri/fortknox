"""Port of src/lib/bookkeeping/accruals/__tests__/accrued-cost-guard.test.ts.

checkPeriodLock is public_api's (api.public_v1.service.check_period_lock) and mocked, as the TS mocks its module."""

from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from api.bookkeeping.accrued_cost_guard import assert_accrued_cost_lines_bookable, assert_accrued_income_lines_bookable
from api.bookkeeping.service import (
  INVOICE_ACCRUED_INCOME_PERIOD_LOCKED,
  SI_ACCRUED_COST_PERIOD_LOCKED,
  AccruedCostPeriodInvalidError,
  AccruedCostPeriodLockedError,
  AccruedIncomePeriodInvalidError,
  AccruedIncomePeriodLockedError,
  DeferralPeriodPastError,
  is_bookkeeping_error,
)
from api.common.error_messages import get_error_message
from api.common.errors import classify_error
from sqlalchemy.ext.asyncio import AsyncSession

SESSION = cast(AsyncSession, None)
COMPANY = "company-1"
OPEN = {"locked": False, "fiscal_period_id": "fp-1"}
UNDATED = {"accrual_period_start": None, "accrual_period_end": None, "accrual_balance_account": None}


def accrued_line(start: str, end: str, account: str | None = "2990", **extra: Any) -> dict[str, Any]:
  return {"accrual_period_start": start, "accrual_period_end": end, "accrual_balance_account": account, **extra}


@pytest.fixture
def lock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock(return_value=OPEN)
  monkeypatch.setattr("api.public_v1.service.check_period_lock", mock)
  return mock


def verdicts(lock: AsyncMock, by_date: dict[str, dict[str, Any]]) -> None:
  async def answer(_session: Any, _company: Any, date: str) -> dict[str, Any]:
    return by_date.get(date, OPEN)

  lock.side_effect = answer


def checked(lock: AsyncMock) -> list[str]:
  return [call.args[2] for call in lock.call_args_list]


def details(error: Exception) -> dict[str, Any]:
  classified = classify_error(error)
  return {"code": classified.code, **(classified.details or {})}


def message(code: str, text: str, **extra: Any) -> str:
  return get_error_message({"error": {"code": code, "message": text, **extra}})


class TestAssertAccruedCostLinesBookable:
  @pytest.mark.asyncio
  async def test_reads_nothing_when_no_line_is_an_upplupen_kostnad(self, lock: AsyncMock) -> None:
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", [accrued_line("2026-10-01", "2027-09-30", "1730"), UNDATED])
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_checks_every_month_end_of_a_multi_month_period(self, lock: AsyncMock) -> None:
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", [accrued_line("2026-07-01", "2026-09-30")])
    assert checked(lock) == ["2026-07-31", "2026-08-31", "2026-09-30"]

  @pytest.mark.asyncio
  async def test_checks_a_december_month_end_in_the_previous_fiscal_year(self, lock: AsyncMock) -> None:
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-01-20", [accrued_line("2025-11-01", "2025-12-31")])
    assert checked(lock) == ["2025-11-30", "2025-12-31"]

  @pytest.mark.asyncio
  async def test_refuses_a_period_that_reaches_the_invoice_month_before_any_lookup(self, lock: AsyncMock) -> None:
    with pytest.raises(AccruedCostPeriodInvalidError):
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", [accrued_line("2026-09-01", "2026-10-31")])
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_refuses_the_whole_registration_when_one_month_is_locked_naming_it(self, lock: AsyncMock) -> None:
    verdicts(lock, {"2026-08-31": {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-1"}})
    with pytest.raises(AccruedCostPeriodLockedError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", [accrued_line("2026-07-01", "2026-09-30")])
    assert details(refused.value) == {"code": SI_ACCRUED_COST_PERIOD_LOCKED, "blocked": [{"date": "2026-08-31", "reason": "period_locked_at_set"}]}

  @pytest.mark.asyncio
  async def test_refuses_a_month_behind_the_company_lock_date_a_closed_year_and_a_missing_year(self, lock: AsyncMock) -> None:
    verdicts(
      lock,
      {"2025-11-30": {"locked": True, "reason": "period_is_closed"}, "2025-12-31": {"locked": True, "reason": "company_lock_date_covers"}},
    )
    with pytest.raises(AccruedCostPeriodLockedError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-01-20", [accrued_line("2025-11-01", "2025-12-31")])
    assert details(refused.value)["blocked"] == [
      {"date": "2025-11-30", "reason": "period_is_closed"},
      {"date": "2025-12-31", "reason": "company_lock_date_covers"},
    ]

    # check_period_lock answers "open" without a fiscal year; the release service cannot post there, so it blocks too.
    verdicts(lock, {"2025-12-31": {"locked": False, "reason": "no_fiscal_period"}})
    with pytest.raises(AccruedCostPeriodLockedError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-01-20", [accrued_line("2025-12-01", "2025-12-31")])
    assert details(refused.value)["blocked"] == [{"date": "2025-12-31", "reason": "no_fiscal_period"}]

  @pytest.mark.asyncio
  async def test_fails_closed_when_the_lock_lookup_fails(self, lock: AsyncMock) -> None:
    lock.return_value = {"locked": True, "reason": "lookup_failed"}
    with pytest.raises(AccruedCostPeriodLockedError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", [accrued_line("2026-09-01", "2026-09-30")])
    assert details(refused.value)["blocked"] == [{"date": "2026-09-30", "reason": "lookup_failed"}]

  @pytest.mark.asyncio
  async def test_checks_a_month_end_shared_by_two_lines_once(self, lock: AsyncMock) -> None:
    lines = [accrued_line("2026-08-01", "2026-09-30"), accrued_line("2026-09-01", "2026-09-30", "2960")]
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-05", lines)
    assert checked(lock) == ["2026-08-31", "2026-09-30"]


class TestTheRefusalAsAStructuredError:
  def test_is_a_typed_bookkeeping_error_with_the_blocked_dates_as_details(self) -> None:
    error = AccruedCostPeriodLockedError([{"date": "2026-09-30", "reason": "period_locked_at_set"}])
    assert is_bookkeeping_error(error)
    assert details(error) == {"code": "SI_ACCRUED_COST_PERIOD_LOCKED", "blocked": [{"date": "2026-09-30", "reason": "period_locked_at_set"}]}

  def test_reads_as_swedish_naming_each_month_end_and_why(self) -> None:
    text = message(
      "SI_ACCRUED_COST_PERIOD_LOCKED",
      "An accrued cost (29xx) would post on 2026-09-30 (period_locked_at_set)",
      details={"blocked": [{"date": "2026-08-31", "reason": "company_lock_date_covers"}, {"date": "2026-09-30", "reason": "period_locked_at_set"}]},
    )
    assert "2026-08-31 (inom företagets låsdatum)" in text
    assert "2026-09-30 (perioden är låst)" in text
    assert "flyttas inte till en annan månad" in text

  def test_names_the_invalid_period_code_too(self) -> None:
    error = AccruedCostPeriodInvalidError("2026-09-01", "2026-10-31", "2026-10-05")
    assert details(error) == {
      "code": "SI_ACCRUED_COST_PERIOD_INVALID",
      "periodStart": "2026-09-01",
      "periodEnd": "2026-10-31",
      "invoiceDate": "2026-10-05",
    }
    assert "dela raden" in message("SI_ACCRUED_COST_PERIOD_INVALID", str(error)).lower()


class TestAssertAccruedIncomeLinesBookable:
  """Upplupen intäkt (17xx, #62): September consulting on an October invoice."""

  @pytest.mark.asyncio
  async def test_reads_nothing_when_no_line_is_an_upplupen_intakt(self, lock: AsyncMock) -> None:
    await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-15", [accrued_line("2026-11-01", "2027-04-30", "2970"), UNDATED])
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_checks_every_month_end_of_the_period_before_the_invoice_month(self, lock: AsyncMock) -> None:
    await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-15", [accrued_line("2026-08-01", "2026-09-30", "1790")])
    assert checked(lock) == ["2026-08-31", "2026-09-30"]

  @pytest.mark.asyncio
  async def test_refuses_a_period_that_reaches_the_invoice_month_before_any_lookup(self, lock: AsyncMock) -> None:
    with pytest.raises(AccruedIncomePeriodInvalidError):
      await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-15", [accrued_line("2026-09-01", "2026-10-31", "1790")])
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_refuses_the_whole_booking_when_a_month_is_locked_or_behind_the_lock_date_naming_each(self, lock: AsyncMock) -> None:
    verdicts(lock, {"2026-08-31": {"locked": True, "reason": "company_lock_date_covers"}})
    with pytest.raises(AccruedIncomePeriodLockedError) as refused:
      await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-15", [accrued_line("2026-08-01", "2026-09-30", "1780")])
    assert details(refused.value) == {
      "code": INVOICE_ACCRUED_INCOME_PERIOD_LOCKED,
      "blocked": [{"date": "2026-08-31", "reason": "company_lock_date_covers"}],
    }

  @pytest.mark.asyncio
  async def test_blocks_a_month_end_no_fiscal_year_covers(self, lock: AsyncMock) -> None:
    lock.return_value = {"locked": False, "reason": "no_fiscal_period"}
    with pytest.raises(AccruedIncomePeriodLockedError):
      await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-01-20", [accrued_line("2025-12-01", "2025-12-31", "1790")])

  @pytest.mark.asyncio
  async def test_leaves_a_29xx_upplupen_kostnad_to_the_supplier_guard(self, lock: AsyncMock) -> None:
    await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-15", [accrued_line("2026-09-01", "2026-10-31", "2990")])
    lock.assert_not_called()


class TestTheAccruedIncomeRefusalAsAStructuredError:
  def test_is_a_typed_bookkeeping_error_with_the_blocked_dates_read_as_swedish(self) -> None:
    blocked: Any = [{"date": "2026-09-30", "reason": "period_locked_at_set"}]
    error = AccruedIncomePeriodLockedError(blocked)
    assert is_bookkeeping_error(error)
    assert details(error) == {"code": "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED", "blocked": blocked}
    text = message("INVOICE_ACCRUED_INCOME_PERIOD_LOCKED", str(error), details={"blocked": blocked})
    assert "En upplupen intäkt" in text
    assert "2026-09-30 (perioden är låst)" in text
    assert "Intäkten flyttas inte till en annan månad" in text

  def test_names_the_invalid_period_code_too(self) -> None:
    error = AccruedIncomePeriodInvalidError("2026-09-01", "2026-10-31", "2026-10-15")
    assert is_bookkeeping_error(error)
    assert details(error) == {
      "code": "INVOICE_ACCRUED_INCOME_PERIOD_INVALID",
      "periodStart": "2026-09-01",
      "periodEnd": "2026-10-31",
      "invoiceDate": "2026-10-15",
    }
    assert "dela raden" in message("INVOICE_ACCRUED_INCOME_PERIOD_INVALID", str(error)).lower()


class TestADeferralOfMonthsBeforeTheInvoiceMonth:
  """accounted#113: the opposite mistake, a deferral of months that are over."""

  @pytest.mark.asyncio
  async def test_refuses_a_17xx_cost_period_that_ended_before_the_invoice_month_naming_2990_before_any_lookup(self, lock: AsyncMock) -> None:
    with pytest.raises(DeferralPeriodPastError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-08", [accrued_line("2026-08-01", "2026-09-30", "1790", account_number="6540")])
    found = details(refused.value)
    assert (found["code"], found["balanceAccount"], found["suggestedAccount"]) == ("SI_PREPAID_COST_PERIOD_PAST", "1790", "2990")
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_names_2960_for_a_rantekostnad_84xx(self, lock: AsyncMock) -> None:
    with pytest.raises(DeferralPeriodPastError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-08", [accrued_line("2026-07-01", "2026-09-30", "1740", account_number="8410")])
    assert details(refused.value)["suggestedAccount"] == "2960"

  @pytest.mark.asyncio
  async def test_refuses_a_line_without_an_account_too_the_booking_would_fall_back_to_a_17xx_deferral(self, lock: AsyncMock) -> None:
    with pytest.raises(DeferralPeriodPastError) as refused:
      await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-08", [accrued_line("2026-08-01", "2026-09-30", None, account_number="5020")])
    found = details(refused.value)
    assert (found["code"], found["balanceAccount"], found["suggestedAccount"]) == ("SI_PREPAID_COST_PERIOD_PAST", None, "2990")

  @pytest.mark.asyncio
  async def test_refuses_a_29xx_revenue_period_that_ended_before_the_invoice_month_naming_1790(self, lock: AsyncMock) -> None:
    with pytest.raises(DeferralPeriodPastError) as refused:
      await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-26", [accrued_line("2026-09-01", "2026-09-30", "2970")])
    found = details(refused.value)
    assert found["code"] == "INVOICE_DEFERRED_INCOME_PERIOD_PAST"
    assert (found["periodStart"], found["periodEnd"], found["invoiceDate"]) == ("2026-09-01", "2026-09-30", "2026-10-26")
    assert found["suggestedAccount"] == "1790"
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_keeps_a_deferral_that_overlaps_the_invoice_month(self, lock: AsyncMock) -> None:
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-08", [accrued_line("2026-09-01", "2026-11-30", "1790")])
    await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-26", [accrued_line("2026-09-01", "2026-11-30", "2970")])
    lock.assert_not_called()

  @pytest.mark.asyncio
  async def test_keeps_a_deferral_after_the_invoice_month(self, lock: AsyncMock) -> None:
    await assert_accrued_cost_lines_bookable(SESSION, COMPANY, "2026-10-08", [accrued_line("2026-11-01", "2027-10-31", "1730")])
    await assert_accrued_income_lines_bookable(SESSION, COMPANY, "2026-10-26", [accrued_line("2026-11-01", "2027-04-30", "2970")])
    lock.assert_not_called()

  def test_is_a_typed_bookkeeping_error_whose_swedish_message_names_the_right_account(self) -> None:
    cost = DeferralPeriodPastError("expense", "2026-08-01", "2026-09-30", "2026-10-08", "1790", "2990")
    assert is_bookkeeping_error(cost)
    found = details(cost)
    assert found["code"] == "SI_PREPAID_COST_PERIOD_PAST"
    assert (found["periodEnd"], found["invoiceDate"], found["balanceAccount"], found["suggestedAccount"]) == ("2026-09-30", "2026-10-08", "1790", "2990")
    text = message("SI_PREPAID_COST_PERIOD_PAST", str(cost))
    assert "2990" in text[text.index("upplupen kostnad") :]

    income = DeferralPeriodPastError("revenue", "2026-09-01", "2026-09-30", "2026-10-26", "2970", "1790")
    assert details(income)["code"] == "INVOICE_DEFERRED_INCOME_PERIOD_PAST"
    text = message("INVOICE_DEFERRED_INCOME_PERIOD_PAST", str(income))
    assert "1790" in text[text.index("upplupen intäkt") :]
