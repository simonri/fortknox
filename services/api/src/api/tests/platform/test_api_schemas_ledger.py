"""Port of src/lib/api/__tests__/schemas.test.ts, part 6: fiscal periods, deadlines, accounts, reconciliation, report
queries, the update schemas and CorrectJournalEntrySchema."""

from api.common.api_schemas.journal import CorrectJournalEntrySchema
from api.common.api_schemas.parties import UpdateCustomerSchema, UpdateSupplierSchema
from api.common.api_schemas.periods import (
  BankLinkSchema,
  CreateAccountSchema,
  CreateDeadlineSchema,
  CreateFiscalPeriodSchema,
  PaginationQuerySchema,
  RunReconciliationSchema,
  UpdateAccountSchema,
  VatDeclarationQuerySchema,
)
from api.common.api_schemas.purchasing import UpdateSupplierInvoiceSchema
from api.tests.platform.api_schemas_helpers import VALID_UUID, customer, data, find, issues, journal_entry_line, ok

TWO_SIDED = [
  journal_entry_line(account_number="6200", debit_amount=500, credit_amount=0),
  journal_entry_line(account_number="1930", debit_amount=0, credit_amount=500),
]


def account(**overrides: object) -> dict[str, object]:
  return {"account_number": "6200", "account_name": "Test", "account_type": "expense", "normal_balance": "debit", **overrides}


class TestCreateFiscalPeriodSchema:
  def test_accepts_valid_period(self) -> None:
    assert ok(CreateFiscalPeriodSchema, {"name": "FY 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"})

  def test_rejects_end_before_start(self) -> None:
    got = issues(CreateFiscalPeriodSchema, {"name": "FY 2025", "period_start": "2025-12-31", "period_end": "2025-01-01"})
    assert "before" in got[0].message

  def test_rejects_same_start_and_end_date(self) -> None:
    assert not ok(CreateFiscalPeriodSchema, {"name": "FY 2025", "period_start": "2025-01-01", "period_end": "2025-01-01"})

  def test_rejects_empty_name(self) -> None:
    assert not ok(CreateFiscalPeriodSchema, {"name": "", "period_start": "2025-01-01", "period_end": "2025-12-31"})

  def test_rejects_invalid_date_format(self) -> None:
    assert not ok(CreateFiscalPeriodSchema, {"name": "FY 2025", "period_start": "Jan 1, 2025", "period_end": "2025-12-31"})


class TestCreateDeadlineSchema:
  def test_accepts_valid_deadline(self) -> None:
    assert ok(CreateDeadlineSchema, {"title": "Momsdeklaration Q1", "due_date": "2025-05-12", "deadline_type": "tax"})

  def test_accepts_deadline_with_all_optional_fields(self) -> None:
    raw = {
      "title": "Momsdeklaration Q1",
      "due_date": "2025-05-12",
      "due_time": "23:59",
      "deadline_type": "tax",
      "priority": "critical",
      "customer_id": VALID_UUID,
      "notes": "Submit via Skatteverket",
      "tax_deadline_type": "moms_quarterly",
      "tax_period": "2025-Q1",
      "source": "system",
    }
    assert ok(CreateDeadlineSchema, raw)

  def test_rejects_missing_title(self) -> None:
    assert not ok(CreateDeadlineSchema, {"due_date": "2025-05-12", "deadline_type": "tax"})

  def test_rejects_empty_title(self) -> None:
    assert not ok(CreateDeadlineSchema, {"title": "", "due_date": "2025-05-12", "deadline_type": "tax"})

  def test_rejects_invalid_due_time_format(self) -> None:
    # The regex accepts 25:00 (business logic validates actual time values); 'noon' is refused.
    assert not ok(CreateDeadlineSchema, {"title": "Test", "due_date": "2025-05-12", "deadline_type": "tax", "due_time": "noon"})

  def test_accepts_due_time_with_seconds(self) -> None:
    assert ok(CreateDeadlineSchema, {"title": "Test", "due_date": "2025-05-12", "deadline_type": "tax", "due_time": "23:59:59"})


class TestCreateAccountSchema:
  def test_accepts_valid_bas_account(self) -> None:
    assert ok(CreateAccountSchema, account(account_name="Telefon & internet"))

  def test_accepts_with_optional_plan_type_and_description(self) -> None:
    raw = account(account_number="1510", account_name="Kundfordringar", account_type="asset", plan_type="k1", description="Accounts receivable from customers")
    assert ok(CreateAccountSchema, raw)

  def test_rejects_non_4_digit_account_number(self) -> None:
    assert not ok(CreateAccountSchema, account(account_number="62"))
    assert not ok(CreateAccountSchema, account(account_number="62000"))

  def test_rejects_account_number_with_letters(self) -> None:
    assert not ok(CreateAccountSchema, account(account_number="620A"))

  def test_rejects_empty_account_name(self) -> None:
    assert not ok(CreateAccountSchema, account(account_name=""))

  def test_rejects_invalid_account_type(self) -> None:
    assert not ok(CreateAccountSchema, account(account_type="cost"))


class TestBankLinkSchema:
  def test_accepts_valid_link(self) -> None:
    assert ok(BankLinkSchema, {"transaction_id": VALID_UUID, "journal_entry_id": VALID_UUID})

  def test_rejects_missing_transaction_id(self) -> None:
    assert not ok(BankLinkSchema, {"journal_entry_id": VALID_UUID})

  def test_rejects_missing_journal_entry_id(self) -> None:
    assert not ok(BankLinkSchema, {"transaction_id": VALID_UUID})

  def test_rejects_non_uuid_values(self) -> None:
    assert not ok(BankLinkSchema, {"transaction_id": "txn-123", "journal_entry_id": "je-456"})


class TestVatDeclarationQuerySchema:
  def test_accepts_valid_monthly_query(self) -> None:
    parsed = data(VatDeclarationQuerySchema, {"periodType": "monthly", "year": "2025", "period": "3"})
    assert parsed["year"] == 2025
    assert parsed["period"] == 3

  def test_accepts_valid_quarterly_query(self) -> None:
    assert ok(VatDeclarationQuerySchema, {"periodType": "quarterly", "year": "2025", "period": "2"})

  def test_coerces_string_numbers_to_numbers(self) -> None:
    parsed = data(VatDeclarationQuerySchema, {"periodType": "yearly", "year": "2025", "period": "1"})
    assert isinstance(parsed["year"], int | float)
    assert isinstance(parsed["period"], int | float)

  def test_rejects_year_below_2000(self) -> None:
    assert not ok(VatDeclarationQuerySchema, {"periodType": "monthly", "year": "1999", "period": "1"})

  def test_rejects_year_above_2100(self) -> None:
    assert not ok(VatDeclarationQuerySchema, {"periodType": "monthly", "year": "2101", "period": "1"})

  def test_rejects_period_below_1(self) -> None:
    assert not ok(VatDeclarationQuerySchema, {"periodType": "monthly", "year": "2025", "period": "0"})

  def test_rejects_period_above_12(self) -> None:
    assert not ok(VatDeclarationQuerySchema, {"periodType": "monthly", "year": "2025", "period": "13"})

  def test_rejects_invalid_period_type(self) -> None:
    assert not ok(VatDeclarationQuerySchema, {"periodType": "biweekly", "year": "2025", "period": "1"})


class TestPaginationQuerySchema:
  def test_accepts_valid_pagination(self) -> None:
    parsed = data(PaginationQuerySchema, {"limit": "25", "offset": "50"})
    assert parsed["limit"] == 25
    assert parsed["offset"] == 50

  def test_applies_defaults_when_empty(self) -> None:
    parsed = data(PaginationQuerySchema, {})
    assert parsed["limit"] == 50
    assert parsed["offset"] == 0

  def test_rejects_limit_above_100(self) -> None:
    assert not ok(PaginationQuerySchema, {"limit": "101"})

  def test_rejects_limit_below_1(self) -> None:
    assert not ok(PaginationQuerySchema, {"limit": "0"})

  def test_rejects_negative_offset(self) -> None:
    assert not ok(PaginationQuerySchema, {"offset": "-1"})


class TestUpdateCustomerSchema:
  def test_accepts_empty_update(self) -> None:
    assert ok(UpdateCustomerSchema, {})

  def test_accepts_partial_update(self) -> None:
    assert ok(UpdateCustomerSchema, {"name": "New Name"})

  def test_accepts_full_update(self) -> None:
    assert ok(UpdateCustomerSchema, customer(email="new@acme.se", phone="+46701111111"))

  def test_rejects_invalid_email_in_partial_update(self) -> None:
    assert not ok(UpdateCustomerSchema, {"email": "not-email"})

  def test_rejects_invalid_customer_type_in_partial_update(self) -> None:
    assert not ok(UpdateCustomerSchema, {"customer_type": "government"})

  def test_rejects_an_invalid_customer_invoice_copy_address(self) -> None:
    assert not ok(UpdateCustomerSchema, {"invoice_email_cc_addresses": ["not-an-email"]})


class TestUpdateSupplierSchema:
  def test_accepts_empty_update(self) -> None:
    assert ok(UpdateSupplierSchema, {})

  def test_accepts_partial_update(self) -> None:
    assert ok(UpdateSupplierSchema, {"name": "New Supplier", "bankgiro": "999-8888"})

  def test_maps_empty_string_expense_account_to_null_so_clearing_persists(self) -> None:
    # Update routes write null as NULL and drop absent keys, so a cleared field must become null.
    assert data(UpdateSupplierSchema, {"default_expense_account": ""})["default_expense_account"] is None

  def test_maps_empty_string_email_to_null_so_clearing_persists(self) -> None:
    assert data(UpdateSupplierSchema, {"email": ""})["email"] is None

  def test_leaves_omitted_fields_absent(self) -> None:
    parsed = data(UpdateSupplierSchema, {"name": "New Supplier"})
    assert "default_expense_account" not in parsed
    assert "email" not in parsed

  def test_still_rejects_a_malformed_expense_account_on_update(self) -> None:
    assert not ok(UpdateSupplierSchema, {"default_expense_account": "54"})

  def test_rejects_invalid_expense_account_format(self) -> None:
    assert not ok(UpdateSupplierSchema, {"default_expense_account": "40"})

  def test_rejects_invalid_supplier_type(self) -> None:
    assert not ok(UpdateSupplierSchema, {"supplier_type": "individual"})


class TestUpdateSupplierInvoiceSchema:
  def test_accepts_empty_update(self) -> None:
    assert ok(UpdateSupplierInvoiceSchema, {})

  def test_accepts_partial_update_with_dates(self) -> None:
    assert ok(UpdateSupplierInvoiceSchema, {"due_date": "2025-04-30", "payment_reference": "OCR-999"})

  def test_accepts_all_fields(self) -> None:
    raw = {
      "supplier_invoice_number": "F-2025-002",
      "invoice_date": "2025-03-01",
      "due_date": "2025-04-01",
      "delivery_date": "2025-03-15",
      "payment_reference": "REF-123",
      "notes": "Updated notes",
    }
    assert ok(UpdateSupplierInvoiceSchema, raw)

  def test_rejects_invalid_date_format(self) -> None:
    assert not ok(UpdateSupplierInvoiceSchema, {"due_date": "2025/04/30"})

  def test_rejects_empty_supplier_invoice_number(self) -> None:
    assert not ok(UpdateSupplierInvoiceSchema, {"supplier_invoice_number": ""})


class TestUpdateAccountSchema:
  def test_accepts_empty_update(self) -> None:
    assert ok(UpdateAccountSchema, {})

  def test_accepts_partial_update(self) -> None:
    assert ok(UpdateAccountSchema, {"account_name": "Nytt kontonamn", "is_active": False})

  def test_accepts_nullable_fields(self) -> None:
    assert ok(UpdateAccountSchema, {"description": None, "default_vat_code": None, "sru_code": None})

  def test_rejects_empty_account_name(self) -> None:
    assert not ok(UpdateAccountSchema, {"account_name": ""})

  def test_rejects_non_boolean_is_active(self) -> None:
    assert not ok(UpdateAccountSchema, {"is_active": "yes"})

  def test_accepts_a_valid_default_vat_rate(self) -> None:
    for rate in [0, 0.06, 0.12, 0.25, None]:
      assert ok(UpdateAccountSchema, {"default_vat_rate": rate})

  def test_rejects_a_default_vat_rate_outside_the_allowed_set(self) -> None:
    assert not ok(UpdateAccountSchema, {"default_vat_rate": 0.2})
    raw = account(account_number="3740", account_name="Öres- och kronutjämning", account_type="revenue", default_vat_rate=0.5)
    assert not ok(CreateAccountSchema, raw)

  def test_accepts_supported_account_vat_treatments_and_rejects_unknown_values(self) -> None:
    assert ok(UpdateAccountSchema, {"default_vat_treatment": "reverse_charge_eu_goods"})
    assert ok(UpdateAccountSchema, {"default_vat_treatment": "reverse_charge_non_eu_services"})
    assert ok(UpdateAccountSchema, {"default_vat_treatment": None})
    assert not ok(UpdateAccountSchema, {"default_vat_treatment": "eu_purchase"})


class TestRunReconciliationSchema:
  def test_accepts_empty_object(self) -> None:
    assert ok(RunReconciliationSchema, {})

  def test_accepts_full_options(self) -> None:
    assert ok(RunReconciliationSchema, {"date_from": "2025-01-01", "date_to": "2025-03-31", "dry_run": True})

  def test_accepts_dry_run_false(self) -> None:
    assert ok(RunReconciliationSchema, {"dry_run": False})

  def test_rejects_invalid_date_from_format(self) -> None:
    assert not ok(RunReconciliationSchema, {"date_from": "2025/01/01"})

  def test_rejects_non_boolean_dry_run(self) -> None:
    assert not ok(RunReconciliationSchema, {"dry_run": "yes"})


class TestCorrectJournalEntrySchema:
  def test_accepts_valid_correction_with_balanced_lines(self) -> None:
    assert ok(CorrectJournalEntrySchema, {"lines": TWO_SIDED})

  def test_rejects_single_line(self) -> None:
    lines_error = find(issues(CorrectJournalEntrySchema, {"lines": [journal_entry_line()]}), path_has="lines")
    assert lines_error is not None
    assert "two lines" in lines_error.message

  def test_rejects_empty_lines_array(self) -> None:
    assert not ok(CorrectJournalEntrySchema, {"lines": []})

  def test_rejects_missing_lines(self) -> None:
    assert not ok(CorrectJournalEntrySchema, {})

  def test_rejects_invalid_account_number_in_lines(self) -> None:
    assert not ok(CorrectJournalEntrySchema, {"lines": [journal_entry_line(account_number="62"), journal_entry_line(account_number="1930")]})

  def test_accepts_an_optional_description_and_trims_it(self) -> None:
    parsed = data(CorrectJournalEntrySchema, {"description": "  Rättelse: Skulder till närstående personer, kortfristig del  ", "lines": TWO_SIDED})
    assert parsed["description"] == "Rättelse: Skulder till närstående personer, kortfristig del"

  def test_rejects_a_blank_description(self) -> None:
    # Omit it to use the server fallback.
    assert not ok(CorrectJournalEntrySchema, {"description": "   ", "lines": TWO_SIDED})
