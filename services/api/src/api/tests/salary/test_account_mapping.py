"""Port of src/lib/salary/__tests__/account-mapping.test.ts (17 cases): the account every payslip line type books on
per employment type and personnel category, the 7090/7290 split, and the cached defaults. The two value lists at the
end are copied from Accounted's backfill 20261015010000_salary_line_default_accounts_resolved_at_booking.sql, which
the TS read from disk."""

from decimal import Decimal

import pytest
from api.accounts.bas_reference import is_standard_bas_account
from api.salary.account_mapping import (
  SALARY_LINE_ITEM_TYPES,
  SalaryAccountContext,
  VacationLiabilityChangeAccount,
  VacationLiabilityWeight,
  base_line_item_account,
  is_cached_default_account,
  line_item_account,
  net_deduction_account,
  split_vacation_liability_change,
  vacation_liability_change_account,
)

EMPLOYMENT_TYPES = ("employee", "company_owner", "board_member")
CATEGORIES = ("arbetare", "tjansteman", None)

BASE_DEFAULTS = [
  ("monthly_salary", "7210"),
  ("hourly_salary", "7210"),
  ("overtime", "7210"),
  ("overtime_50", "7210"),
  ("overtime_100", "7210"),
  ("ob_weekday_evening", "7210"),
  ("ob_weekend", "7210"),
  ("ob_night", "7210"),
  ("ob_holiday", "7210"),
  ("bonus", "7210"),
  ("commission", "7210"),
  ("gross_deduction_pension", "7218"),
  ("gross_deduction_other", "7210"),
  ("benefit_car", "7385"),
  ("benefit_housing", "7381"),
  ("benefit_meals", "7382"),
  ("benefit_wellness", "7699"),
  ("benefit_bike", "7388"),
  ("benefit_other", "7389"),
  ("sick_karens", "7281"),
  ("sick_day2_14", "7281"),
  ("sick_day15_plus", "7281"),
  ("vab", "7210"),
  ("parental_leave", "7210"),
  ("unpaid_leave", "7210"),
  ("vacation", "7285"),
  ("semesterersattning", "7285"),
  ("traktamente_taxfree", "7321"),
  ("traktamente_taxable", "7322"),
  ("mileage_taxfree", "7331"),
  ("mileage_taxable", "7332"),
  ("net_deduction_advance", "1613"),
  ("net_deduction_union", "2794"),
  ("net_deduction_benefit_payment", "7385"),
  ("net_deduction_other", "2799"),
  ("oresavrundning", "3740"),
  ("correction", "7210"),
  ("other", "7210"),
]
TYPED_DEFAULTS = {
  ("company_owner", "7210", "7220"),
  ("company_owner", "7281", "7282"),
  ("company_owner", "7285", "7286"),
  ("board_member", "7210", "7240"),
}


def weights(*pairs: tuple[VacationLiabilityChangeAccount, int]) -> list[VacationLiabilityWeight]:
  return [{"account": account, "liability": Decimal(liability)} for account, liability in pairs]


class TestLineItemAccount:
  @pytest.mark.parametrize("category", CATEGORIES)
  @pytest.mark.parametrize("employment_type", EMPLOYMENT_TYPES)
  def test_resolves_every_item_type_to_a_standard_bas_account(self, employment_type: str, category: str | None) -> None:
    accounts = {t: line_item_account(t, SalaryAccountContext(employment_type, category)) for t in SALARY_LINE_ITEM_TYPES}
    assert {t: a for t, a in accounts.items() if not is_standard_bas_account(a)} == {}

  def test_books_tjansteman_on_the_72xx_series(self) -> None:
    ctx = SalaryAccountContext("employee", "tjansteman")
    assert line_item_account("monthly_salary", ctx) == "7210"
    assert line_item_account("hourly_salary", ctx) == "7210"
    assert line_item_account("gross_deduction_pension", ctx) == "7218"
    assert line_item_account("sick_day2_14", ctx) == "7281"
    assert line_item_account("vacation", ctx) == "7285"
    assert line_item_account("semesterersattning", ctx) == "7285"

  def test_books_arbetare_on_the_70xx_series_ob_and_overtid_with_the_base_wage(self) -> None:
    ctx = SalaryAccountContext("employee", "arbetare")
    for item_type in ("monthly_salary", "hourly_salary", "overtime_50", "ob_night", "bonus", "unpaid_leave"):
      assert line_item_account(item_type, ctx) == "7010", item_type
    assert line_item_account("gross_deduction_pension", ctx) == "7018"
    assert line_item_account("sick_karens", ctx) == "7081"
    assert line_item_account("vacation", ctx) == "7082"
    assert line_item_account("semesterersattning", ctx) == "7082"

  @pytest.mark.parametrize("category", CATEGORIES)
  def test_books_owners_on_the_foretagsledare_accounts_whatever_their_category(self, category: str | None) -> None:
    ctx = SalaryAccountContext("company_owner", category)
    assert line_item_account("hourly_salary", ctx) == "7220"
    assert line_item_account("unpaid_leave", ctx) == "7220"
    assert line_item_account("sick_day2_14", ctx) == "7282"
    assert line_item_account("semesterersattning", ctx) == "7286"

  @pytest.mark.parametrize("category", CATEGORIES)
  def test_books_board_members_on_7240_whatever_their_category(self, category: str | None) -> None:
    assert line_item_account("monthly_salary", SalaryAccountContext("board_member", category)) == "7240"

  @pytest.mark.parametrize("category", CATEGORIES)
  @pytest.mark.parametrize("employment_type", EMPLOYMENT_TYPES)
  def test_leaves_the_fixed_accounts_alone_for_every_employee(self, employment_type: str, category: str | None) -> None:
    ctx = SalaryAccountContext(employment_type, category)
    assert line_item_account("net_deduction_union", ctx) == "2794"
    assert line_item_account("mileage_taxfree", ctx) == "7331"
    assert line_item_account("oresavrundning", ctx) == "3740"
    assert line_item_account("expense_reimbursement", ctx) == "2820"
    assert line_item_account("benefit_car", ctx) == "7385"

  def test_reads_a_missing_category_as_tjansteman(self) -> None:
    assert line_item_account("monthly_salary", SalaryAccountContext("employee")) == "7210"
    assert base_line_item_account("monthly_salary") == "7210"


class TestNetDeductionAccount:
  OWNER = SalaryAccountContext("company_owner")

  def test_follows_the_named_benefit(self) -> None:
    assert net_deduction_account("net_deduction_benefit_payment", "housing", self.OWNER) == "7381"
    assert net_deduction_account("net_deduction_benefit_payment", "meals", self.OWNER) == "7382"
    assert net_deduction_account("net_deduction_benefit_payment", "car", self.OWNER) == "7385"
    for benefit in ("bike", "wellness", "other"):
      assert net_deduction_account("net_deduction_benefit_payment", benefit, self.OWNER) == line_item_account(f"benefit_{benefit}", self.OWNER)

  def test_unnamed_or_on_another_net_deduction_keeps_the_item_type_default(self) -> None:
    assert net_deduction_account("net_deduction_benefit_payment", None, self.OWNER) == "7385"
    assert net_deduction_account("net_deduction_union", "car", self.OWNER) == "2794"
    assert net_deduction_account("net_deduction_other", None, self.OWNER) == "2799"


class TestVacationLiabilityChangeAccount:
  def test_is_7090_for_arbetare_and_7290_for_everyone_else(self) -> None:
    assert vacation_liability_change_account(SalaryAccountContext("employee", "arbetare")) == "7090"
    assert vacation_liability_change_account(SalaryAccountContext("employee", "tjansteman")) == "7290"
    assert vacation_liability_change_account(SalaryAccountContext("employee")) == "7290"
    assert vacation_liability_change_account(SalaryAccountContext("company_owner", "arbetare")) == "7290"
    assert vacation_liability_change_account(SalaryAccountContext("board_member", "arbetare")) == "7290"


class TestSplitVacationLiabilityChange:
  def test_splits_pro_rata_by_liability_and_sums_to_the_amount_exactly(self) -> None:
    assert split_vacation_liability_change(weights(("7090", 1000), ("7290", 2000), ("7090", 0)), Decimal(100)) == [
      {"account": "7090", "amount": Decimal("33.33")},
      {"account": "7290", "amount": Decimal("66.67")},
    ]

  def test_keeps_the_sign_of_a_decrease(self) -> None:
    parts = split_vacation_liability_change(weights(("7090", 1), ("7290", 1)), Decimal("-0.03"))
    assert sum(p["amount"] for p in parts) == Decimal("-0.03")
    assert all(p["amount"] < 0 for p in parts)

  def test_falls_back_to_headcount_and_to_7290_without_employees(self) -> None:
    assert split_vacation_liability_change(weights(("7090", 0), ("7090", 0), ("7290", 0), ("7290", 0)), Decimal(10)) == [
      {"account": "7090", "amount": Decimal(5)},
      {"account": "7290", "amount": Decimal(5)},
    ]
    assert split_vacation_liability_change([], Decimal(10)) == [{"account": "7290", "amount": Decimal(10)}]
    assert split_vacation_liability_change(weights(("7090", 5)), Decimal(0)) == []

  def test_puts_everything_on_one_account_when_only_one_category_owes(self) -> None:
    assert split_vacation_liability_change(weights(("7090", 500), ("7290", 0)), Decimal("123.45")) == [{"account": "7090", "amount": Decimal("123.45")}]


class TestIsCachedDefaultAccount:
  def test_recognises_the_defaults_the_old_write_sites_cached_and_nothing_else(self) -> None:
    assert is_cached_default_account("hourly_salary", "7210", "company_owner") is True
    assert is_cached_default_account("hourly_salary", "7220", "company_owner") is True
    assert is_cached_default_account("monthly_salary", "7240", "board_member") is True
    assert is_cached_default_account("net_deduction_union", "2794", "employee") is True
    assert is_cached_default_account("bonus", "7010", "employee") is False
    assert is_cached_default_account("monthly_salary", "7220", "employee") is False
    assert is_cached_default_account("net_deduction_benefit_payment", "7381", "employee") is False
    assert is_cached_default_account("expense_reimbursement", "2820", "employee") is False
    assert is_cached_default_account("bonus", None, "employee") is False
    assert is_cached_default_account("not_a_type", "7210", "employee") is False


class TestBackfillValueLists:
  def test_lists_the_base_default_of_every_item_type_except_utlagg(self) -> None:
    assert [(t, base_line_item_account(t)) for t in SALARY_LINE_ITEM_TYPES if t != "expense_reimbursement"] == BASE_DEFAULTS

  def test_lists_exactly_the_owner_and_board_accounts_that_differ_from_the_base(self) -> None:
    differing = set()
    for employment_type in ("company_owner", "board_member"):
      for item_type in SALARY_LINE_ITEM_TYPES:
        base = base_line_item_account(item_type)
        typed = line_item_account(item_type, SalaryAccountContext(employment_type, "tjansteman"))
        if typed != base:
          differing.add((employment_type, base, typed))
    assert differing == TYPED_DEFAULTS
