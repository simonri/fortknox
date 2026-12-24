"""Port of src/lib/salary/__tests__/employee-update-rules.test.ts (38 cases): the merged-state rules every employee
update door runs (dashboard PATCH, v1 PATCH, MCP staging and executor). #3008 made null a legal "clear this" value
on update, so the invariants that span a cleared field and a stored one are pinned here on the merged row."""

from decimal import Decimal
from typing import Any, ClassVar

from api.common.structured_errors import get_error_entry
from api.salary.employee_update_rules import _ABSENT as UNDEFINED  # pyright: ignore[reportPrivateUsage]
from api.salary.employee_update_rules import (
  EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED,
  HOURLY_RATE_REQUIRED,
  MONTHLY_SALARY_REQUIRED,
  SAMMALONEREGELN_DEGREE_CHANGED,
  TAX_TABLE_REQUIRED,
  VACATION_DAYS_MINIMUM,
  VAXA_START_REQUIRED,
  EmployeeUpdateIssue,
  sammaloneregeln_degree_change,
  validate_employee_update,
)
from api.salary.extra_tax import EXTRA_TAX_ONE_FORM
from api.salary.fora_markup import FORA_FOK_EMPLOYEE_ONLY, FORA_FOK_START_REQUIRED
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


class TestVacationDays:
  """Agent feedback seq 828138."""

  ROW: ClassVar[dict[str, Any]] = {**VALID_ROW, "vacation_rule": "procentregeln", "vacation_days_per_year": 25}

  def test_lets_an_employee_on_vacation_rule_none_drop_to_0_days(self) -> None:
    assert validate_employee_update({**self.ROW, "vacation_rule": "none"}, {"vacation_days_per_year": 0}) == []

  def test_lets_the_same_patch_switch_to_none_and_set_0_days(self) -> None:
    assert validate_employee_update(self.ROW, {"vacation_rule": "none", "vacation_days_per_year": 0}) == []

  def test_refuses_fewer_than_25_days_for_an_employee_under_another_rule(self) -> None:
    assert validate_employee_update(self.ROW, {"vacation_days_per_year": 20}) == [EmployeeUpdateIssue("vacation_days_per_year", VACATION_DAYS_MINIMUM)]

  def test_refuses_leaving_none_while_0_days_are_stored(self) -> None:
    assert validate_employee_update({**self.ROW, "vacation_rule": "none", "vacation_days_per_year": 0}, {"vacation_rule": "procentregeln"}) == [
      EmployeeUpdateIssue("vacation_days_per_year", VACATION_DAYS_MINIMUM)
    ]

  def test_does_not_block_an_unrelated_edit(self) -> None:
    assert validate_employee_update({**self.ROW, "vacation_days_per_year": 20}, {"email": "x@example.test"}) == []


class TestForhojtSkatteavdrag:
  ROW: ClassVar[dict[str, Any]] = {**VALID_ROW, "extra_tax_amount": 500}

  def test_refuses_a_percentage_sent_while_kronor_are_stored(self) -> None:
    assert validate_employee_update(self.ROW, {"extra_tax_percentage": 45}) == [EmployeeUpdateIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM)]

  def test_accepts_switching_the_form_in_one_patch(self) -> None:
    assert validate_employee_update(self.ROW, {"extra_tax_amount": None, "extra_tax_percentage": 45}) == []

  def test_does_not_look_at_the_extra_tax_on_an_unrelated_edit(self) -> None:
    assert validate_employee_update({**self.ROW, "extra_tax_percentage": 45}, {"email": "a@b.se"}) == []


class TestForaCode:
  CODED: ClassVar[dict[str, Any]] = {**VALID_ROW, "employment_type": "employee", "fora_fok_id": "FOK306834", "fora_fok_start_date": "2024-01-01"}

  def test_sets_and_clears_a_code_with_its_start_date(self) -> None:
    assert validate_employee_update(VALID_ROW, {"fora_fok_id": "FOK306834", "fora_fok_start_date": "2024-01-01"}) == []
    assert validate_employee_update(self.CODED, {"fora_fok_id": None, "fora_fok_start_date": None}) == []
    assert validate_employee_update(self.CODED, {"fora_fok_id": "FOK301123"}) == []

  def test_refuses_clearing_the_start_date_of_a_stored_code(self) -> None:
    assert validate_employee_update(self.CODED, {"fora_fok_start_date": None}) == [EmployeeUpdateIssue("fora_fok_start_date", FORA_FOK_START_REQUIRED)]

  def test_refuses_turning_a_coded_employee_into_an_owner_unless_the_code_goes_too(self) -> None:
    assert validate_employee_update(self.CODED, {"employment_type": "company_owner"}) == [EmployeeUpdateIssue("fora_fok_id", FORA_FOK_EMPLOYEE_ONLY)]
    assert validate_employee_update(self.CODED, {"employment_type": "company_owner", "fora_fok_id": None, "fora_fok_start_date": None}) == []

  def test_leaves_a_stored_row_alone_on_unrelated_edits(self) -> None:
    assert validate_employee_update({**VALID_ROW, "fora_fok_id": "FOK306834", "fora_fok_start_date": None}, {"phone": "070"}) == []


class TestSammaloneregelnAndAChangedEmploymentDegree:
  """Semesterlagen 16 § andra stycket 3-4: procentregeln applies to an employee whose sysselsättningsgrad varied in the
  intjänandeår or changed before the semestertillfälle. A changed employment_degree on a sammalöneregeln row needs the
  switch to procentregeln (16 § första stycket) or the kollektivavtal confirmation (2 a § andra stycket) in the same
  update (#31)."""

  SAMMALONE: ClassVar[dict[str, Any]] = {
    **VALID_ROW,
    "vacation_rule": "sammaloneregeln",
    "employment_degree": 100,
    "workdays_per_week": 5,
    "hours_per_week": 40,
  }
  REFUSAL = EmployeeUpdateIssue("vacation_rule", SAMMALONEREGELN_DEGREE_CHANGED, EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED)

  def test_refuses_a_changed_degree_that_keeps_sammaloneregeln(self) -> None:
    assert validate_employee_update(self.SAMMALONE, {"employment_degree": 80}) == [self.REFUSAL]

  def test_lets_the_same_update_switch_to_procentregeln(self) -> None:
    assert validate_employee_update(self.SAMMALONE, {"employment_degree": 80, "vacation_rule": "procentregeln"}) == []

  def test_lets_the_change_through_on_a_kollektivavtal_confirmation(self) -> None:
    assert validate_employee_update(self.SAMMALONE, {"employment_degree": 80}, sammaloneregeln_kollektivavtal=True) == []

  def test_does_not_fire_on_a_degree_sent_unchanged(self) -> None:
    # The dashboard form always sends it.
    assert validate_employee_update(self.SAMMALONE, {"employment_degree": 100, "phone": "0700000000"}) == []

  def test_compares_the_stored_numeric_as_a_number(self) -> None:
    # The TS row carried the string '100'; the numeric column reads as Decimal('100.00') here.
    assert validate_employee_update({**self.SAMMALONE, "employment_degree": Decimal("100.00")}, {"employment_degree": 100}) == []

  def test_does_not_fire_on_a_schedule_change_alone(self) -> None:
    # Workdays and hours are not the sysselsättningsgrad.
    assert validate_employee_update(self.SAMMALONE, {"workdays_per_week": 4, "hours_per_week": 32}) == []

  def test_does_not_fire_for_an_employee_on_procentregeln(self) -> None:
    assert validate_employee_update({**self.SAMMALONE, "vacation_rule": "procentregeln"}, {"employment_degree": 50}) == []

  def test_refuses_moving_to_sammaloneregeln_in_the_same_update_that_changes_the_degree(self) -> None:
    row = {**self.SAMMALONE, "vacation_rule": "procentregeln"}
    assert validate_employee_update(row, {"employment_degree": 50, "vacation_rule": "sammaloneregeln"}) == [self.REFUSAL]

  def test_is_reported_beside_other_issues_as_one_more_validation_issue(self) -> None:
    assert validate_employee_update(self.SAMMALONE, {"employment_degree": 80, "monthly_salary": None}) == [
      EmployeeUpdateIssue("monthly_salary", MONTHLY_SALARY_REQUIRED),
      self.REFUSAL,
    ]

  def test_names_the_change_it_would_keep(self) -> None:
    assert sammaloneregeln_degree_change(self.SAMMALONE, {"employment_degree": 75}) == (100, 75)
    assert sammaloneregeln_degree_change(self.SAMMALONE, {"employment_degree": 75, "vacation_rule": "none"}) is None
    assert sammaloneregeln_degree_change(self.SAMMALONE, {}) is None

  def test_says_the_same_as_the_registered_error_code(self) -> None:
    entry = get_error_entry(EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED)
    assert entry is not None
    assert entry.http_status == 400
    assert entry.message_sv == f"{SAMMALONEREGELN_DEGREE_CHANGED}."
    assert "sammaloneregeln_kollektivavtal_confirmed" in entry.message_en
