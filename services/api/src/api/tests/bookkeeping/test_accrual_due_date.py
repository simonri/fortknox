"""The helpers bookkeeping.delta.02 ported early for the accrual list's due count and the "Ny periodisering" body:
compute.ts lastOfMonth and deferralReleaseDate, service.ts installmentDueDate, account-suggestions.ts
isInterimBalanceAccount and result-account-ranges.ts. Their own TS suites are later chunks' (bookkeeping.delta.16,
bookkeeping.api.15); these cases pin the behavior the routes rely on."""

import pytest
from api.bookkeeping.accruals_accounts import is_interim_balance_account
from api.bookkeeping.accruals_compute import deferral_release_date, last_of_month
from api.bookkeeping.accruals_service import installment_due_date
from api.bookkeeping.result_account_ranges import bas_deferral_direction, is_bas_interest_income_account, is_bas_result_account


class TestLastOfMonth:
  @pytest.mark.parametrize(
    ("value", "expected"), [("2026-09-01", "2026-09-30"), ("2028-02-10", "2028-02-29"), ("2026-02-15", "2026-02-28"), ("2026-12-31", "2026-12-31")]
  )
  def test_the_last_day_of_the_month(self, value: str, expected: str) -> None:
    assert last_of_month(value) == expected


class TestDeferralReleaseDate:
  def test_the_first_of_the_month_without_a_release_day(self) -> None:
    assert deferral_release_date("2026-03-01", None) == "2026-03-01"

  def test_the_release_day_clamped_to_the_month(self) -> None:
    assert deferral_release_date("2026-03-01", 25) == "2026-03-25"
    assert deferral_release_date("2026-02-01", 31) == "2026-02-28"

  @pytest.mark.parametrize("day", [0, 32])
  def test_refuses_a_day_outside_1_to_31(self, day: int) -> None:
    with pytest.raises(ValueError, match="Invalid release day"):
      deferral_release_date("2026-03-01", day)


class TestInstallmentDueDate:
  def test_a_deferral_falls_due_on_its_release_day(self) -> None:
    assert installment_due_date({"direction": "expense", "balance_account": "1790", "release_day": 25}, "2026-03-01") == "2026-03-25"
    assert installment_due_date({"direction": "revenue", "balance_account": "2970", "release_day": None}, "2026-03-01") == "2026-03-01"

  def test_an_upplupen_post_falls_due_on_its_month_s_first_day_whatever_the_release_day(self) -> None:
    assert installment_due_date({"direction": "expense", "balance_account": "2990", "release_day": 25}, "2026-03-01") == "2026-03-01"
    assert installment_due_date({"direction": "revenue", "balance_account": "1790", "release_day": 25}, "2026-03-01") == "2026-03-01"


class TestAccountRanges:
  def test_interim_balance_accounts_are_17xx_and_29xx(self) -> None:
    assert [is_interim_balance_account(a) for a in ["1700", "1799", "2900", "2999", "1930", "3000", None]] == [True, True, True, True, False, False, False]

  def test_result_accounts_are_classes_3_to_8(self) -> None:
    assert [is_bas_result_account(a) for a in ["3000", "8999", "2999", "9000", "300", "30000", "3000\n"]] == [True, True, False, False, False, False, False]

  def test_interest_income_groups(self) -> None:
    assert [is_bas_interest_income_account(a) for a in ["8251", "8261", "8311", "8361", "8320", "8400"]] == [True, True, True, True, False, False]

  def test_deferral_direction_by_bas_name(self) -> None:
    assert [bas_deferral_direction(a) for a in ["1710", "1740", "1790", "2970", "1750", "1770", "2990"]] == [
      "expense",
      "expense",
      "expense",
      "revenue",
      None,
      None,
      None,
    ]
