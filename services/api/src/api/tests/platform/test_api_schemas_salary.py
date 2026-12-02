"""Port of src/lib/api/__tests__/schemas.test.ts, part 7: cross-schema consistency, error messages, fixture shapes,
employees, recurring schedules, salary line items, HouseworkTypeSchema, the salary policy and the dimension aliases."""

from typing import Annotated, Any

import pytest
from api.common.api_schemas.banking import MatchInvoiceSchema
from api.common.api_schemas.invoices import CreateArticleSchema, CreateInvoiceSchema, CreateRecurringScheduleSchema, HouseworkTypeSchema
from api.common.api_schemas.journal import CreateJournalEntryLineSchema, CreateJournalEntrySchema
from api.common.api_schemas.parties import CreateCustomerSchema, CreateSupplierSchema
from api.common.api_schemas.periods import BankLinkSchema, CreateAccountSchema, CreateDeadlineSchema, CreateFiscalPeriodSchema
from api.common.api_schemas.purchasing import CreateSupplierInvoiceItemSchema, CreateSupplierInvoiceSchema
from api.common.api_schemas.salary import CreateEmployeeSchema, CreateSalaryLineItemSchema, UpdateEmployeeSchema, UpdateSalaryLineItemSchema
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.zod import parse, safe_parse
from api.tests.platform.api_schemas_helpers import (
  SCHEMAS_AT_PIN,
  VALID_UUID,
  data,
  invoice,
  invoice_item,
  issues,
  journal_entry_line,
  ok,
  supplier_invoice_item,
)

JAMKNING_STUB = "api.salary.service.validate_jamkning"
HOUSEWORK_STUB = "api.invoices.service.normalize_housework_type"


class TestCrossSchemaConsistency:
  def test_account_number_format_is_enforced_identically_across_schemas(self) -> None:
    for acct in ["12", "123", "12345", "ABCD", "1a3b", ""]:
      assert not ok(CreateJournalEntryLineSchema, journal_entry_line(account_number=acct))
      assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(account_number=acct))
      assert not ok(CreateAccountSchema, {"account_number": acct, "account_name": "Test", "account_type": "expense", "normal_balance": "debit"})

  def test_date_format_is_enforced_identically_across_schemas(self) -> None:
    for date in ["2025/03/15", "15-03-2025", "Mar 15 2025", "2025-3-15", ""]:
      assert not ok(CreateInvoiceSchema, invoice(invoice_date=date))
      assert not ok(CreateFiscalPeriodSchema, {"name": "Test", "period_start": date, "period_end": "2025-12-31"})
      assert not ok(CreateDeadlineSchema, {"title": "Test", "due_date": date, "deadline_type": "tax"})

  def test_uuid_format_is_enforced_identically_across_schemas(self) -> None:
    for id_ in ["not-a-uuid", "123", "", "550e8400-e29b-41d4-a716"]:
      assert not ok(CreateInvoiceSchema, invoice(customer_id=id_))
      assert not ok(MatchInvoiceSchema, {"invoice_id": id_})
      assert not ok(BankLinkSchema, {"transaction_id": id_, "journal_entry_id": VALID_UUID})


class TestErrorMessages:
  def test_provides_field_path_in_validation_errors(self) -> None:
    assert "items" in issues(CreateInvoiceSchema, invoice(items=[invoice_item(description="")]))[0].path

  def test_reports_all_errors_not_just_the_first(self) -> None:
    # customer_id, invoice_date, due_date, currency, items
    assert len(issues(CreateInvoiceSchema, {})) >= 4

  def test_custom_messages_are_human_readable(self) -> None:
    assert "item" in issues(CreateInvoiceSchema, invoice(items=[]))[0].message.lower()


class TestIntegrationWithTestHelpers:
  """The schemas align with the fixture factories of tests/helpers.ts."""

  @pytest.mark.needs_stub("api.vat.service.normalize_country_code")
  def test_create_customer_schema_matches_make_customer_shape(self) -> None:
    raw = {
      "name": "Test Customer 1",
      "customer_type": "swedish_business",
      "email": "customer-1@test.com",
      "phone": "+46701234567",
      "address_line1": "Testgatan 1",
      "postal_code": "111 22",
      "city": "Stockholm",
      "country": "SE",
      "default_payment_terms": 30,
    }
    assert ok(CreateCustomerSchema, raw)

  def test_create_supplier_schema_matches_make_supplier_shape(self) -> None:
    raw = {
      "name": "Test Supplier 1",
      "supplier_type": "swedish_business",
      "email": "supplier-1@test.com",
      "default_expense_account": "4010",
      "default_payment_terms": 30,
      "default_currency": "SEK",
    }
    assert ok(CreateSupplierSchema, raw)

  def test_create_journal_entry_schema_validates_balanced_entries_from_fixture(self) -> None:
    raw = {
      "fiscal_period_id": VALID_UUID,
      "entry_date": "2025-01-15",
      "description": "Test entry",
      "source_type": "manual",
      "lines": [
        {"account_number": "1930", "debit_amount": 10000, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 8000},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 2000},
      ],
    }
    assert ok(CreateJournalEntrySchema, raw)

  def test_create_invoice_schema_matches_make_invoice_shape(self) -> None:
    raw = {
      "customer_id": VALID_UUID,
      "invoice_date": "2025-01-15",
      "due_date": "2025-02-14",
      "currency": "SEK",
      "items": [{"description": "Consulting", "quantity": 10, "unit": "tim", "unit_price": 1000}],
    }
    assert ok(CreateInvoiceSchema, raw)

  @pytest.mark.needs_stub("api.vat.service.treatment_deducts_input_vat")
  def test_create_supplier_invoice_schema_matches_make_supplier_invoice_shape(self) -> None:
    raw = {
      "supplier_id": VALID_UUID,
      "supplier_invoice_number": "F-2025-001",
      "invoice_date": "2025-01-15",
      "due_date": "2025-02-14",
      "items": [{"description": "Materials", "amount": 5000, "account_number": "4010"}],
    }
    assert ok(CreateSupplierInvoiceSchema, raw)


BASE_EMPLOYEE: dict[str, Any] = {
  "first_name": "Anna",
  "last_name": "Andersson",
  "personnummer": "199001011234",
  "employment_type": "employee",
  "employment_start": "2026-01-01",
  "salary_type": "monthly",
  "monthly_salary": 30000,
  "f_skatt_status": "a_skatt",
  "is_sidoinkomst": False,
  "tax_table_number": 33,
  "tax_municipality": "Stockholm",
}


@pytest.mark.needs_stub(JAMKNING_STUB)
class TestCreateEmployeeSchemaBankDetails:
  def test_accepts_an_employee_with_no_bank_details(self) -> None:
    assert ok(CreateEmployeeSchema, BASE_EMPLOYEE)

  def test_accepts_a_valid_clearing_and_account_pair(self) -> None:
    assert ok(CreateEmployeeSchema, {**BASE_EMPLOYEE, "clearing_number": "6000", "bank_account_number": "1234567"})

  def test_accepts_a_5_digit_swedbank_clearing(self) -> None:
    assert ok(CreateEmployeeSchema, {**BASE_EMPLOYEE, "clearing_number": "83279", "bank_account_number": "1234567"})

  def test_rejects_a_malformed_clearing_number(self) -> None:
    got = issues(CreateEmployeeSchema, {**BASE_EMPLOYEE, "clearing_number": "12", "bank_account_number": "1234567"})
    assert any("clearing_number" in i.path for i in got)

  def test_rejects_a_clearing_without_an_account(self) -> None:
    got = issues(CreateEmployeeSchema, {**BASE_EMPLOYEE, "clearing_number": "6000"})
    assert any("bank_account_number" in i.path for i in got)


# Every column that is nullable in the database (and in types Employee).
CLEARABLE = [
  "employment_end",
  "monthly_salary",
  "hourly_rate",
  "tax_table_number",
  "tax_municipality",
  "clearing_number",
  "bank_account_number",
  "vacation_pay_rate",
  "email",
  "phone",
  "address_line1",
  "postal_code",
  "city",
  pytest.param("fora_fok_id", marks=SCHEMAS_AT_PIN),
  pytest.param("fora_fok_start_date", marks=SCHEMAS_AT_PIN),
  "vaxa_stod_start",
  "vaxa_stod_end",
  "jamkning_percentage",
  "jamkning_valid_from",
  "jamkning_valid_to",
  pytest.param("extra_tax_amount", marks=SCHEMAS_AT_PIN),
  pytest.param("extra_tax_percentage", marks=SCHEMAS_AT_PIN),
]
CLEARABLE_NAMES = [f.values[0] if hasattr(f, "values") else f for f in CLEARABLE]


class TestEmployeeSemestertillaggRateBound:
  """crm#1529: the employee forms send the percentage field as a fraction; a kollektivavtal tillägg such as 0,8 %
  (0.008) must fit the 0..0.05 bound."""

  @SCHEMAS_AT_PIN
  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_accepts_0_8_percent_on_create_and_update_and_defaults_to_the_statutory_0_43_percent(self) -> None:
    create = {**BASE_EMPLOYEE, "vacation_rule": "sammaloneregeln"}
    del create["employment_type"], create["is_sidoinkomst"]
    assert data(CreateEmployeeSchema, {**create, "semestertillagg_rate": 0.008})["semestertillagg_rate"] == 0.008
    assert data(CreateEmployeeSchema, create)["semestertillagg_rate"] == 0.0043
    assert ok(UpdateEmployeeSchema, {"semestertillagg_rate": 0.008})

  def test_refuses_a_percentage_typed_as_a_fraction_above_5_percent(self) -> None:
    assert not ok(UpdateEmployeeSchema, {"semestertillagg_rate": 0.8})
    assert not ok(UpdateEmployeeSchema, {"semestertillagg_rate": -0.001})


class TestUpdateEmployeeSchemaClearingOptionalFields:
  """The employee update contract (#3008): null clears, an absent key is unchanged."""

  @pytest.mark.needs_stub(JAMKNING_STUB)
  @pytest.mark.parametrize("field", CLEARABLE)
  def test_accepts_null_and_keeps_it_in_the_parsed_patch(self, field: str) -> None:
    assert data(UpdateEmployeeSchema, {field: None}) == {field: None}

  @SCHEMAS_AT_PIN
  def test_accepts_null_on_exactly_the_nullable_columns_nothing_else(self) -> None:
    accepts_null = sorted(
      name
      for name, info in UpdateEmployeeSchema.model_fields.items()
      if safe_parse(Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation, None).success
    )
    assert accepts_null == sorted(CLEARABLE_NAMES)

  @pytest.mark.parametrize(
    "field",
    [
      "first_name",
      "last_name",
      "employment_type",
      "employment_start",
      "employment_degree",
      "salary_type",
      "tax_column",
      "is_sidoinkomst",
      "f_skatt_status",
      "vacation_rule",
      "vaxa_stod_eligible",
    ],
  )
  def test_rejects_null_for_the_not_null_column(self, field: str) -> None:
    assert not ok(UpdateEmployeeSchema, {field: None})

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_leaves_an_absent_key_absent(self) -> None:
    # No default leaks into a sparse patch.
    assert data(UpdateEmployeeSchema, {"first_name": "Anna"}) == {"first_name": "Anna"}

  @pytest.mark.parametrize("value", ["not-a-date", "2026/06/30", "30-06-2026", ""])
  def test_still_rejects_a_malformed_employment_end(self, value: str) -> None:
    assert not ok(UpdateEmployeeSchema, {"employment_end": value})

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_still_accepts_a_well_formed_employment_end(self) -> None:
    assert ok(UpdateEmployeeSchema, {"employment_end": "2026-06-30"})

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_treats_a_null_salary_as_missing_when_the_patch_switches_salary_type(self) -> None:
    assert issues(UpdateEmployeeSchema, {"salary_type": "monthly", "monthly_salary": None})[0].path == ["monthly_salary"]

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_refuses_enabling_vaxa_stod_while_clearing_its_start_date_in_the_same_body(self) -> None:
    assert issues(UpdateEmployeeSchema, {"vaxa_stod_eligible": True, "vaxa_stod_start": None})[0].path == ["vaxa_stod_start"]

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_keeps_the_end_before_start_refinements_working_next_to_a_null_date(self) -> None:
    assert ok(UpdateEmployeeSchema, {"vaxa_stod_start": "2026-06-01", "vaxa_stod_end": None})
    assert not ok(UpdateEmployeeSchema, {"vaxa_stod_start": "2026-06-01", "vaxa_stod_end": "2026-01-01"})
    assert ok(UpdateEmployeeSchema, {"jamkning_valid_from": "2026-06-01", "jamkning_valid_to": None})
    assert not ok(UpdateEmployeeSchema, {"jamkning_valid_from": "2026-06-01", "jamkning_valid_to": "2026-01-01"})

  def test_leaves_the_create_schema_optional_only_null_is_not_a_create_value(self) -> None:
    raw = {
      "first_name": "Anna",
      "last_name": "Andersson",
      "personnummer": "199001011234",
      "employment_start": "2026-01-01",
      "employment_end": None,
      "monthly_salary": 30000,
      "tax_table_number": 33,
      "tax_municipality": "Stockholm",
    }
    assert any(i.path[0] == "employment_end" for i in issues(CreateEmployeeSchema, raw))


SCHEDULE: dict[str, Any] = {
  "customer_id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "Retainer",
  "day_of_month": 15,
  "items": [{"description": "Service", "quantity": 1, "unit_price": 1000}],
}


class TestCreateRecurringScheduleSchemaSendHour:
  def test_defaults_send_hour_to_8_when_omitted(self) -> None:
    assert data(CreateRecurringScheduleSchema, SCHEDULE)["send_hour"] == 8

  def test_accepts_a_valid_send_hour(self) -> None:
    assert data(CreateRecurringScheduleSchema, {**SCHEDULE, "send_hour": 14})["send_hour"] == 14

  def test_rejects_an_out_of_range_send_hour(self) -> None:
    assert not ok(CreateRecurringScheduleSchema, {**SCHEDULE, "send_hour": 24})
    assert not ok(CreateRecurringScheduleSchema, {**SCHEDULE, "send_hour": -1})


class TestCreateRecurringScheduleSchemaIntervalMonths:
  def test_defaults_interval_months_to_1_when_omitted(self) -> None:
    assert data(CreateRecurringScheduleSchema, SCHEDULE)["interval_months"] == 1

  def test_accepts_quarterly_half_yearly_and_yearly_intervals(self) -> None:
    for interval in [3, 6, 12]:
      assert data(CreateRecurringScheduleSchema, {**SCHEDULE, "interval_months": interval})["interval_months"] == interval

  def test_rejects_out_of_range_or_fractional_intervals(self) -> None:
    assert not ok(CreateRecurringScheduleSchema, {**SCHEDULE, "interval_months": 0})
    assert not ok(CreateRecurringScheduleSchema, {**SCHEDULE, "interval_months": 13})
    assert not ok(CreateRecurringScheduleSchema, {**SCHEDULE, "interval_months": 1.5})


class TestCreateSalaryLineItemSchemaDerivedOnlyItemTypes:
  def test_rejects_manual_oresavrundning_lines(self) -> None:
    # Only the calculator may write them.
    base = {"salary_run_employee_id": "3f0a2f60-0000-4000-8000-000000000001", "description": "Öresavrundning", "amount": 0.4}
    assert not ok(CreateSalaryLineItemSchema, {**base, "item_type": "oresavrundning"})
    assert ok(CreateSalaryLineItemSchema, {**base, "item_type": "bonus"})
    assert not ok(UpdateSalaryLineItemSchema, {"item_type": "oresavrundning"})
    assert ok(UpdateSalaryLineItemSchema, {"item_type": "bonus"})


class TestHouseworkTypeSchema:
  @pytest.mark.needs_stub(HOUSEWORK_STUB)
  def test_stores_a_skatteverket_work_type_code_upper_cased(self) -> None:
    assert parse(HouseworkTypeSchema, "stad") == "STAD"
    assert parse(HouseworkTypeSchema, "BYGG") == "BYGG"

  @pytest.mark.needs_stub(HOUSEWORK_STUB)
  def test_accepts_the_bare_kind_rot_rut(self) -> None:
    # deduction only, no arbetstyp pre-fill
    assert parse(HouseworkTypeSchema, "rut") == "RUT"
    assert parse(HouseworkTypeSchema, "ROT") == "ROT"

  def test_treats_empty_string_as_clear_and_passes_null_undefined_through(self) -> None:
    assert parse(HouseworkTypeSchema, "") is None
    assert parse(HouseworkTypeSchema, "   ") is None
    assert parse(HouseworkTypeSchema, None) is None
    # undefined: an absent key stays absent.
    assert "housework_type" not in data(CreateArticleSchema, {"name": "Städ", "price_excl_vat": 100})

  @pytest.mark.needs_stub(HOUSEWORK_STUB)
  def test_rejects_values_the_invoice_editor_could_never_interpret(self) -> None:
    for bad in ["1", "0", "Ja", "SNICKERI", "RUT-städning"]:
      assert not ok(HouseworkTypeSchema, bad)


class TestSalaryCalculationPolicyAndEngangsskattShapes:
  @SCHEMAS_AT_PIN
  def test_update_settings_schema_stores_the_full_policy_object_with_defaults_filled(self) -> None:
    assert data(UpdateSettingsSchema, {"salary_calculation_policy": {"sick_rate": "annual_hourly"}})["salary_calculation_policy"] == {
      "partial_month": "workdays",
      "sick_rate": "annual_hourly",
      "long_leave": "workdays",
      "leave_context": "all_registered",
      "net_rounding": "up",
      "one_off_tax_rounding": "truncate",
      "vacation_day_value": "daily_divisor",
    }
    assert not ok(UpdateSettingsSchema, {"salary_calculation_policy": {"sick_rate": "hourly"}})
    assert not ok(UpdateSettingsSchema, {"salary_calculation_policy": {"extra": "x"}})
    assert not ok(UpdateSettingsSchema, {"salary_calculation_policy": "workdays"})

  def test_create_salary_line_item_schema_takes_one_off_tax_percent_in_0_100_nullable_optional(self) -> None:
    base = {"salary_run_employee_id": "11111111-1111-4111-8111-111111111111", "item_type": "bonus", "description": "Bonus", "amount": 5000}
    assert ok(CreateSalaryLineItemSchema, base)
    assert ok(CreateSalaryLineItemSchema, {**base, "one_off_tax_percent": 30})
    assert ok(CreateSalaryLineItemSchema, {**base, "one_off_tax_percent": None})
    assert not ok(CreateSalaryLineItemSchema, {**base, "one_off_tax_percent": 100.5})
    assert not ok(CreateSalaryLineItemSchema, {**base, "one_off_tax_percent": -1})
    assert ok(UpdateSalaryLineItemSchema, {"one_off_tax_percent": None})


def _alias_line(**extra: Any) -> dict[str, Any]:
  return {"account_number": "5010", "debit_amount": 100, "credit_amount": 0, **extra}


class TestCreateJournalEntryLineSchemaAliasesFollowTheBagValueRule:
  def test_accepts_a_normal_alias_and_trims_it_like_the_bag_it_lands_in(self) -> None:
    parsed = data(CreateJournalEntryLineSchema, _alias_line(cost_center="  KS01 ", project="P100"))
    assert parsed["cost_center"] == "KS01"
    assert parsed["project"] == "P100"

  def test_still_accepts_a_blank_alias_which_means_untagged(self) -> None:
    assert ok(CreateJournalEntryLineSchema, _alias_line(cost_center="", project="   "))

  def test_refuses_an_alias_the_jel_dimensions_well_formed_check_would_refuse(self) -> None:
    for bad in [{"cost_center": "K" * 41}, {"project": 'P"1'}, {"project": "P{1}"}]:
      assert not ok(CreateJournalEntryLineSchema, _alias_line(**bad))


OWNER_EMPLOYEE: dict[str, Any] = {**BASE_EMPLOYEE, "first_name": "Test", "last_name": "Testsson", "employment_type": "company_owner"}


class TestVacationDaysPerYearMinimum:
  """vacation_days_per_year: 25-day minimum except with vacation_rule none (agent feedback seq 828138)."""

  @SCHEMAS_AT_PIN
  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_accepts_0_days_for_a_company_owner_with_vacation_rule_none(self) -> None:
    assert data(CreateEmployeeSchema, {**OWNER_EMPLOYEE, "vacation_rule": "none", "vacation_days_per_year": 0})["vacation_days_per_year"] == 0

  def test_refuses_20_days_under_any_other_rule(self) -> None:
    for rule in ["procentregeln", "sammaloneregeln", "semesterersattning"]:
      got = [".".join(map(str, i.path)) for i in issues(CreateEmployeeSchema, {**OWNER_EMPLOYEE, "vacation_rule": rule, "vacation_days_per_year": 20})]
      assert "vacation_days_per_year" in got, rule

  def test_refuses_fewer_than_25_days_with_the_default_rule_procentregeln(self) -> None:
    assert not ok(CreateEmployeeSchema, {**OWNER_EMPLOYEE, "vacation_days_per_year": 24})

  @pytest.mark.needs_stub(JAMKNING_STUB)
  def test_keeps_the_0_40_bounds_and_the_25_default(self) -> None:
    assert not ok(CreateEmployeeSchema, {**OWNER_EMPLOYEE, "vacation_rule": "none", "vacation_days_per_year": -1})
    assert not ok(CreateEmployeeSchema, {**OWNER_EMPLOYEE, "vacation_days_per_year": 41})
    assert data(CreateEmployeeSchema, OWNER_EMPLOYEE)["vacation_days_per_year"] == 25

  @SCHEMAS_AT_PIN
  def test_update_checks_the_pair_when_the_body_carries_both_keys(self) -> None:
    assert ok(UpdateEmployeeSchema, {"vacation_rule": "none", "vacation_days_per_year": 0})
    assert not ok(UpdateEmployeeSchema, {"vacation_rule": "procentregeln", "vacation_days_per_year": 20})
    # One key alone is left to the merged-row rule (employee-update-rules).
    assert ok(UpdateEmployeeSchema, {"vacation_days_per_year": 0})
