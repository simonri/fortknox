"""Port of src/lib/salary/__tests__/employee-update-rules.test.ts (15 cases): the merged-state rules every employee
update door runs (dashboard PATCH, v1 PATCH, MCP staging and executor). #3008 made null a legal "clear this" value
on update, so the invariants that span a cleared field and a stored one are pinned here on the merged row."""

from typing import Any

from api.salary.employee_update_rules import (
  _ABSENT as UNDEFINED,  # pyright: ignore[reportPrivateUsage]
)
from api.salary.employee_update_rules import (
  HOURLY_RATE_REQUIRED,
  MONTHLY_SALARY_REQUIRED,
  TAX_TABLE_REQUIRED,
  VAXA_START_REQUIRED,
  EmployeeUpdateIssue,
  validate_employee_update,
)
from api.salary.jamkning_rules import JAMKNING_END_REQUIRED
from api.salary.payment.bank_account import BANK_ISSUE_MESSAGES_SV

VALID_ROW: dict[str, Any] = {
  "salary_type": "monthly",
  "monthly_salary": 35000,
  "hourly_rate": None,
  "f_skatt_status": "a_skatt",
  "is_sidoinkomst": False,
  "tax_table_number": 33,
  "employment_start": "2024-01-15",
  "employment_end": "2026-06-30",
  "vaxa_stod_eligible": False,
  "vaxa_stod_start": None,
  "vaxa_stod_end": None,
  "jamkning_percentage": None,
  "jamkning_valid_from": None,
  "jamkning_valid_to": None,
  "clearing_number": "6000",
  "bank_account_number": "12345678",
  "email": "anna@example.test",
}


class TestValidateEmployeeUpdate:
  def test_lets_a_stored_slutdatum_be_cleared(self) -> None:
    # The #3008 case.
    assert validate_employee_update(VALID_ROW, {"employment_end": None}) == []

  def test_lets_optional_contact_fields_be_cleared(self) -> None:
    assert validate_employee_update(VALID_ROW, {"email": None, "phone": None, "city": None}) == []

  def test_treats_an_undefined_value_as_an_absent_key_never_as_a_clear(self) -> None:
    assert validate_employee_update(VALID_ROW, {"monthly_salary": UNDEFINED}) == []

  def test_refuses_clearing_the_monthly_salary_of_a_monthly_employee(self) -> None:
    assert validate_employee_update(VALID_ROW, {"monthly_salary": None}) == [EmployeeUpdateIssue("monthly_salary", MONTHLY_SALARY_REQUIRED)]

  def test_allows_clearing_the_monthly_salary_when_the_same_patch_switches_to_hourly_with_a_rate(self) -> None:
    assert validate_employee_update(VALID_ROW, {"salary_type": "hourly", "hourly_rate": 250, "monthly_salary": None}) == []

  def test_refuses_switching_to_hourly_without_a_rate_on_the_row(self) -> None:
    assert validate_employee_update(VALID_ROW, {"salary_type": "hourly"}) == [EmployeeUpdateIssue("hourly_rate", HOURLY_RATE_REQUIRED)]

  def test_refuses_clearing_the_tax_table_of_an_a_skatt_employee_without_sidoinkomst(self) -> None:
    assert validate_employee_update(VALID_ROW, {"tax_table_number": None}) == [EmployeeUpdateIssue("tax_table_number", TAX_TABLE_REQUIRED)]

  def test_allows_clearing_the_tax_table_together_with_a_switch_to_f_skatt(self) -> None:
    assert validate_employee_update(VALID_ROW, {"f_skatt_status": "f_skatt", "tax_table_number": None}) == []

  def test_refuses_clearing_the_vaxa_stod_start_while_the_stored_flag_is_on(self) -> None:
    row = {**VALID_ROW, "vaxa_stod_eligible": True, "vaxa_stod_start": "2026-01-01"}
    assert validate_employee_update(row, {"vaxa_stod_start": None}) == [EmployeeUpdateIssue("vaxa_stod_start", VAXA_START_REQUIRED)]

  def test_allows_clearing_the_vaxa_stod_dates_together_with_turning_the_flag_off(self) -> None:
    row = {**VALID_ROW, "vaxa_stod_eligible": True, "vaxa_stod_start": "2026-01-01", "vaxa_stod_end": "2026-12-31"}
    assert validate_employee_update(row, {"vaxa_stod_eligible": False, "vaxa_stod_start": None, "vaxa_stod_end": None}) == []

  def test_checks_jamkning_only_when_the_patch_names_a_jamkning_key(self) -> None:
    # #2058 touched gate.
    legacy = {**VALID_ROW, "jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": None}
    assert validate_employee_update(legacy, {"employment_end": None}) == []
    assert validate_employee_update(legacy, {"jamkning_percentage": 20}) == [EmployeeUpdateIssue("jamkning_valid_to", JAMKNING_END_REQUIRED)]

  def test_allows_clearing_both_bank_fields(self) -> None:
    assert validate_employee_update(VALID_ROW, {"clearing_number": None, "bank_account_number": None}) == []

  def test_refuses_clearing_only_one_of_the_bank_fields(self) -> None:
    # Both-or-neither.
    assert validate_employee_update(VALID_ROW, {"clearing_number": None}) == [
      EmployeeUpdateIssue("clearing_number", BANK_ISSUE_MESSAGES_SV["clearing_required"])
    ]

  def test_leaves_legacy_free_text_bank_data_alone_when_the_patch_does_not_change_it(self) -> None:
    legacy = {**VALID_ROW, "clearing_number": "Swedbank", "bank_account_number": None}
    assert validate_employee_update(legacy, {"employment_end": None}) == []

  def test_returns_every_issue_in_a_stable_order(self) -> None:
    row = {**VALID_ROW, "vaxa_stod_eligible": True, "vaxa_stod_start": "2026-01-01"}
    issues = validate_employee_update(row, {"monthly_salary": None, "tax_table_number": None, "vaxa_stod_start": None, "bank_account_number": None})
    assert [i.field for i in issues] == ["monthly_salary", "tax_table_number", "vaxa_stod_start", "bank_account_number"]
