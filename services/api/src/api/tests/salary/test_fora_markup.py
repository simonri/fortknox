"""Port of src/lib/salary/fora/__tests__/markup.test.ts (6 cases) and employee-schema.test.ts (5 cases): the Fora code on
an employee row, and on the create and update schemas every door (dashboard, v1, MCP) parses."""

from typing import Any

import pytest
from api.common.api_schemas.salary import CreateEmployeeSchema, UpdateEmployeeSchema
from api.common.zod import safe_parse
from api.salary.fora_markup import (
  FORA_FOK_EMPLOYEE_ONLY,
  FORA_FOK_ID_FORMAT,
  FORA_FOK_ID_REQUIRED,
  FORA_FOK_START_REQUIRED,
  ForaMarkupIssue,
  normalize_fora_fok_id,
  touches_fora_markup,
  validate_fora_markup,
)

CODE = {"fora_fok_id": "FOK306834", "fora_fok_start_date": "2024-01-01"}


class TestValidateForaMarkup:
  def test_accepts_no_code_and_a_code_with_its_start_date_on_an_employee(self) -> None:
    assert validate_fora_markup({"employment_type": "employee"}) == []
    assert validate_fora_markup({"fora_fok_id": None, "fora_fok_start_date": None}) == []
    assert validate_fora_markup({"employment_type": "employee", **CODE}) == []
    # employment_type defaults to 'employee' on create.
    assert validate_fora_markup(CODE) == []

  @pytest.mark.parametrize("code", ["FOK12345", "FOK1234567", "fok306834", "306834"])
  def test_refuses_the_code(self, code: str) -> None:
    assert validate_fora_markup({**CODE, "fora_fok_id": code}) == [ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_FORMAT)]

  def test_wants_the_code_and_the_date_together(self) -> None:
    assert validate_fora_markup({**CODE, "fora_fok_start_date": None}) == [ForaMarkupIssue("fora_fok_start_date", FORA_FOK_START_REQUIRED)]
    assert validate_fora_markup({**CODE, "fora_fok_id": None}) == [ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_REQUIRED)]

  @pytest.mark.parametrize("employment_type", ["company_owner", "board_member"])
  def test_refuses_a_code_on_an_owner_or_board_member(self, employment_type: str) -> None:
    assert validate_fora_markup({"employment_type": employment_type, **CODE}) == [ForaMarkupIssue("fora_fok_id", FORA_FOK_EMPLOYEE_ONLY)]


class TestNormalizeForaFokId:
  def test_trims_and_upper_cases_and_treats_empty_as_no_code(self) -> None:
    assert normalize_fora_fok_id(" fok306834 ") == "FOK306834"
    assert normalize_fora_fok_id("") is None
    assert normalize_fora_fok_id(None) is None


class TestTouchesForaMarkup:
  def test_is_true_for_the_two_columns_and_for_employment_type(self) -> None:
    assert touches_fora_markup({"fora_fok_id": None})
    assert touches_fora_markup({"fora_fok_start_date": "2024-01-01"})
    assert touches_fora_markup({"employment_type": "company_owner"})
    assert not touches_fora_markup({"phone": "070"})


BASE = {
  "first_name": "Kalle",
  "last_name": "Hall",
  "personnummer": "195408012230",
  "employment_start": "2024-01-01",
  "monthly_salary": 31250,
  "tax_table_number": 33,
  "tax_municipality": "Stockholm",
}


def messages(**fields: Any) -> list[str]:
  result = safe_parse(CreateEmployeeSchema, {**BASE, **fields})
  return [] if result.success else [issue.message for issue in result.error.issues]


class TestCreateEmployeeSchemaForaCode:
  def test_accepts_a_typed_code_in_any_case_and_stores_it_upper_cased(self) -> None:
    result = safe_parse(CreateEmployeeSchema, {**BASE, **CODE, "fora_fok_id": " fok306834 "})
    assert result.success
    assert result.data.fora_fok_id == "FOK306834"

  def test_refuses_a_malformed_code_a_code_without_a_date_and_a_code_on_an_owner(self) -> None:
    assert FORA_FOK_ID_FORMAT in messages(**{**CODE, "fora_fok_id": "FOK12"})
    assert FORA_FOK_START_REQUIRED in messages(fora_fok_id="FOK306834")
    assert FORA_FOK_EMPLOYEE_ONLY in messages(employment_type="company_owner", **CODE)

  def test_needs_neither_field(self) -> None:
    assert messages() == []


class TestUpdateEmployeeSchemaForaCode:
  def test_accepts_null_to_clear_both(self) -> None:
    assert safe_parse(UpdateEmployeeSchema, {"fora_fok_id": None, "fora_fok_start_date": None}).success

  def test_normalizes_a_typed_code(self) -> None:
    result = safe_parse(UpdateEmployeeSchema, {"fora_fok_id": "fok301123"})
    assert result.success
    assert result.data.fora_fok_id == "FOK301123"
