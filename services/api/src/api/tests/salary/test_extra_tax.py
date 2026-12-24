"""Port of src/lib/salary/__tests__/extra-tax.test.ts (14 of 17 cases): the förhöjt skatteavdrag an employee asked for.
extraTaxPatch's three cases are the employee form's: apps/web/src/lib/salary/extra-tax.test.ts."""

from typing import Any

import pytest
from api.salary.extra_tax import (
  EXTRA_TAX_CHECK_CONSTRAINT,
  EXTRA_TAX_ONE_FORM,
  EXTRA_TAX_STEP_LABEL,
  ExtraTaxIssue,
  ExtraTaxResult,
  StatutoryTaxBranch,
  compute_extra_tax,
  extra_tax_issue_from_db_error,
  is_storable_extra_tax_percentage,
  touches_extra_tax,
  validate_extra_tax,
)

BOTH_FORMS = ExtraTaxIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM)


def compute(**overrides: Any) -> ExtraTaxResult:
  return compute_extra_tax(
    **{
      "amount": None,
      "percentage": None,
      "branch": "table",
      "taxable_income": 26161.27,
      "gross_salary": 26161.27,
      "net_deductions": 0,
      "statutory_tax": 5217,
      **overrides,
    }
  )


def step(result: ExtraTaxResult) -> dict[str, Any]:
  assert result.step is not None
  return result.step


class TestValidateExtraTax:
  def test_accepts_no_form_the_kronor_form_or_the_percentage_form(self) -> None:
    assert validate_extra_tax({}) == []
    assert validate_extra_tax({"extra_tax_amount": 500, "extra_tax_percentage": None}) == []
    assert validate_extra_tax({"extra_tax_amount": None, "extra_tax_percentage": 45}) == []

  def test_refuses_both_forms_at_once(self) -> None:
    assert validate_extra_tax({"extra_tax_amount": 500, "extra_tax_percentage": 45}) == [BOTH_FORMS]


class TestTouchesExtraTax:
  def test_is_true_when_the_patch_names_either_key_an_explicit_null_included(self) -> None:
    assert touches_extra_tax({"extra_tax_amount": None})
    assert touches_extra_tax({"extra_tax_percentage": 30})
    assert not touches_extra_tax({"email": "a@b.se"})


class TestIsStorableExtraTaxPercentage:
  def test_takes_above_0_up_to_100_with_at_most_two_decimals(self) -> None:
    assert [p for p in (45, 12.25, 100, 0, 101, 33.333) if is_storable_extra_tax_percentage(p)] == [45, 12.25, 100]


class TestExtraTaxIssueFromDbError:
  def test_maps_the_one_form_check_by_constraint_name_or_message(self) -> None:
    assert extra_tax_issue_from_db_error({"code": "23514", "constraint": EXTRA_TAX_CHECK_CONSTRAINT}) == BOTH_FORMS
    message = f'new row for relation "employees" violates check constraint "{EXTRA_TAX_CHECK_CONSTRAINT}"'
    assert extra_tax_issue_from_db_error({"code": "23514", "message": message}) == BOTH_FORMS

  def test_leaves_every_other_error_alone(self) -> None:
    assert extra_tax_issue_from_db_error({"code": "23514", "constraint": "employees_jamkning_dates_check"}) is None
    assert extra_tax_issue_from_db_error({"code": "23505", "constraint": EXTRA_TAX_CHECK_CONSTRAINT}) is None
    assert extra_tax_issue_from_db_error(None) is None


class TestComputeExtraTax:
  def test_adds_nothing_and_no_breakdown_row_when_nothing_is_requested(self) -> None:
    assert compute() == ExtraTaxResult(0, None)

  def test_withholds_45_percent_in_total_on_the_reported_payslips_figures(self) -> None:
    """11 772 kr, of which 6 555 kr extra."""
    result = compute(percentage=45)
    assert result.extra == 6555
    assert (step(result)["label"], step(result)["output"]) == (EXTRA_TAX_STEP_LABEL, 6555)
    assert step(result)["input"] == {"requested_percentage": 45, "target_tax": 11772, "statutory_tax": 5217, "cash_left": 20944}

  def test_adds_the_kronor_form_on_top_of_the_statutory_tax(self) -> None:
    result = compute(amount=500)
    assert result.extra == 500
    assert "500 kr per lön" in step(result)["formula"]

  def test_adds_nothing_when_the_percentage_gives_less_than_the_statutory_tax_and_says_so(self) -> None:
    result = compute(percentage=15)
    assert (result.extra, step(result)["output"]) == (0, 0)
    assert "är inte mer än skatteavdraget" in step(result)["formula"]

  def test_applies_in_the_jamkning_branch(self) -> None:
    assert compute(branch="jamkning", amount=300).extra == 300

  @pytest.mark.parametrize(
    ("branch", "reason"),
    [("f_skatt", "F-skatt"), ("sidoinkomst", "sidoinkomst"), ("not_verified", "inte verifierad"), ("fallback", "ingen skattetabell")],
  )
  def test_does_not_apply_in_the_other_branches_and_the_row_says_why(self, branch: StatutoryTaxBranch, reason: str) -> None:
    result = compute(branch=branch, amount=500)
    assert (result.extra, step(result)["label"], step(result)["output"]) == (0, EXTRA_TAX_STEP_LABEL, 0)
    assert "tillämpas inte" in step(result)["formula"]
    assert reason in step(result)["formula"]

  def test_caps_the_extra_at_the_cash_pay_left_after_tax_and_net_deductions_in_whole_kronor(self) -> None:
    # 10 000,90 kr gross, 2 000 kr net deductions, 1 500 kr table tax: 8 000 - 1 500 = 6 500 kr of cash left (the öre drop).
    result = compute(gross_salary=10000.9, taxable_income=10000.9, net_deductions=2000, statutory_tax=1500, amount=9000)
    assert result.extra == 6500
    assert "begränsat till kontant lön kvar" in step(result)["formula"]

  def test_withholds_nothing_extra_when_there_is_no_cash_pay_left(self) -> None:
    result = compute(gross_salary=0, taxable_income=3000, statutory_tax=0, percentage=45)
    assert result.extra == 0
    assert "ingen kontant lön kvar" in step(result)["formula"]
