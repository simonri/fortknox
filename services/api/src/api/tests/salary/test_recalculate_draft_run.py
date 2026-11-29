"""Port of src/lib/salary/__tests__/recalculate-draft-run.test.ts (14 cases, the it.each over five statuses as a
parametrize): what the recalculate-draft-run support script refuses and what it shows before --apply."""

from typing import Any

import pytest
from api.salary.recalculate_draft_run import ACKNOWLEDGE_FLAG, apply_refusal, describe_row, inspect_stored_payslip, recalculation_refusal

COMPANY = "11111111-1111-4111-8111-111111111111"


def run(status: str, company_id: str = COMPANY) -> dict[str, Any]:
  return {"id": "run-1", "company_id": company_id, "status": status}


class TestRecalculationRefusal:
  def test_allows_a_draft_run_of_the_named_company(self) -> None:
    assert recalculation_refusal(run("draft"), COMPANY) is None

  @pytest.mark.parametrize("status", ["review", "approved", "paid", "booked", "corrected"])
  def test_refuses_a_run_past_draft(self, status: str) -> None:
    refusal = recalculation_refusal(run(status), COMPANY)
    assert refusal is not None
    assert f'status "{status}"' in refusal
    assert "Only a draft run" in refusal

  def test_refuses_a_run_that_does_not_exist(self) -> None:
    assert recalculation_refusal(None, COMPANY) == "No such salary run."

  def test_refuses_a_draft_run_of_another_company_company_is_a_check_not_a_hint(self) -> None:
    refusal = recalculation_refusal(run("draft", "other-company"), COMPANY)
    assert refusal is not None
    assert "does not belong" in refusal


class TestInspectStoredPayslip:
  # The shape measured on prod 2026-09-21 (amounts only).
  salary: dict[str, Any] = {"item_type": "monthly_salary", "description": "Grundlön", "amount": 48000}
  car: dict[str, Any] = {"item_type": "benefit_car", "description": "Bilförmån", "amount": 6664, "source_benefit_id": "b-1"}
  payment: dict[str, Any] = {
    "item_type": "net_deduction_benefit_payment",
    "description": "Nettolöneavdrag bil",
    "amount": -6664,
    "source_recurring_line_id": "r-1",
  }
  workaround: dict[str, Any] = {
    "item_type": "gross_deduction_other",
    "description": "Bilförmån justering vid nettolöneavdrag",
    "amount": -6664,
    "is_gross_deduction": True,
    "source_recurring_line_id": "r-2",
  }

  def test_flags_the_workaround_row_in_the_exact_prod_shape(self) -> None:
    inspection = inspect_stored_payslip([self.salary, self.car, self.payment, self.workaround])
    assert inspection.gross_deductions == [self.workaround]
    assert inspection.flagged == [self.workaround]
    assert inspection.flagged[0] is self.workaround
    assert inspection.resolution_error is None

  def test_lists_a_bruttoloneavdrag_of_another_amount_without_flagging_it(self) -> None:
    pension = {"item_type": "gross_deduction_pension", "description": "Löneväxling", "amount": -5000}
    inspection = inspect_stored_payslip([self.salary, self.car, self.payment, pension])
    assert inspection.gross_deductions == [pension]
    assert inspection.flagged == []

  def test_flags_nothing_without_a_benefit_payment(self) -> None:
    assert inspect_stored_payslip([self.salary, self.car, self.workaround]).flagged == []

  def test_flags_nothing_on_a_payslip_with_no_gross_deduction(self) -> None:
    inspection = inspect_stored_payslip([self.salary, self.car, self.payment])
    assert inspection.gross_deductions == []
    assert inspection.flagged == []

  def test_reports_a_payslip_the_calculation_will_refuse_payment_next_to_several_benefit_types(self) -> None:
    meals = {"item_type": "benefit_meals", "description": "Kost", "amount": 2480}
    inspection = inspect_stored_payslip([self.salary, self.car, meals, self.payment])
    assert inspection.resolution_error is not None
    assert "flera förmånstyper" in inspection.resolution_error
    assert inspection.flagged == []


class TestApplyRefusal:
  def test_passes_when_nothing_is_flagged(self) -> None:
    assert apply_refusal(0, False) is None

  def test_stops_on_a_flagged_row_and_names_the_way_out(self) -> None:
    refusal = apply_refusal(2, False)
    assert refusal is not None
    assert "2 payslip row(s)" in refusal
    assert "TWICE" in refusal
    assert ACKNOWLEDGE_FLAG in refusal

  def test_a_person_who_looked_can_lift_the_stop_the_row_may_be_a_real_bruttoloneavdrag(self) -> None:
    assert apply_refusal(2, True) is None


class TestDescribeRow:
  def test_shows_where_a_row_comes_from_which_is_where_the_customer_removes_it(self) -> None:
    assert "recurring line" in describe_row({"item_type": "gross_deduction_other", "description": "x", "amount": -1, "source_recurring_line_id": "r"})
    assert "benefit register" in describe_row({"item_type": "benefit_car", "description": "x", "amount": 1, "source_benefit_id": "b"})
    assert "hand-entered" in describe_row({"item_type": "bonus", "description": "x", "amount": 1})

  def test_keeps_the_sign_and_the_ore(self) -> None:
    assert "-670,17" in describe_row({"item_type": "gross_deduction_other", "description": "", "amount": -670.17})
