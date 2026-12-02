"""Port of src/lib/api/__tests__/schemas.test.ts, part 4: the single-side line rule, journal entry and transaction
schemas."""

from typing import Any

from api.common.api_schemas.banking import BookTransactionSchema, BulkBookSchema, CategorizeTransactionSchema, MatchInvoiceSchema, MatchSupplierInvoiceSchema
from api.common.api_schemas.invoices import MarkInvoicePaidSchema, MarkInvoiceSentSchema
from api.common.api_schemas.journal import CreateJournalEntryLineSchema, CreateJournalEntrySchema, InlineRattelseLineSchema
from api.common.api_schemas.periods import OpeningBalanceExecuteSchema
from api.common.api_schemas.purchasing import MarkSupplierInvoicePaidSchema
from api.common.api_schemas.tail import CreateExpenseClaimSchema
from api.common.zod import ZodIssue, safe_parse
from api.invoices.service import parse_custom_issuance_lines
from api.tests.platform.api_schemas_helpers import SCHEMAS_AT_PIN, VALID_UUID, data, find, issues, journal_entry, journal_entry_line, ok, paths

BOTH_SIDES_MESSAGE = "En verifikationsrad kan inte ha både debet och kredit nollskilda."


def both_sides_issue(schema: Any, raw: Any) -> ZodIssue | None:
  return find(issues(schema, raw), message=BOTH_SIDES_MESSAGE)


class TestSingleSideLineRule:
  """Issue #2551: a journal line carries one side; every line schema whose rows reach the engine refuses both."""

  def test_create_journal_entry_line_schema_rejects_a_line_with_both_sides_above_zero(self) -> None:
    assert both_sides_issue(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 100, "credit_amount": 100}) is not None

  def test_create_journal_entry_line_schema_still_accepts_either_single_side_and_a_zero_line(self) -> None:
    assert ok(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 100, "credit_amount": 0})
    assert ok(CreateJournalEntryLineSchema, {"account_number": "3001", "debit_amount": 0, "credit_amount": 100})
    # A zero line is the balance check's business, not this rule's.
    assert ok(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 0, "credit_amount": 0})

  def test_create_journal_entry_schema_rejects_the_reported_nollverifikat_which_balances_on_totals(self) -> None:
    entry = journal_entry(
      lines=[
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 100},
        {"account_number": "1930", "debit_amount": 50, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 50},
      ]
    )
    assert both_sides_issue(CreateJournalEntrySchema, entry) is not None
    # The issue names the offending line, not the whole entry.
    assert "lines.0" in paths(CreateJournalEntrySchema, entry)

  def test_create_journal_entry_schema_rejects_both_sides_even_when_they_do_not_cancel(self) -> None:
    entry = journal_entry(
      lines=[{"account_number": "1930", "debit_amount": 100, "credit_amount": 40}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 60}]
    )
    assert both_sides_issue(CreateJournalEntrySchema, entry) is not None

  def test_create_journal_entry_schema_still_accepts_a_normal_two_sided_entry(self) -> None:
    assert ok(CreateJournalEntrySchema, journal_entry())

  def test_inline_rattelse_line_schema_rejects_a_both_sides_replacement_line(self) -> None:
    assert both_sides_issue(InlineRattelseLineSchema, {"account_number": "1930", "debit_amount": 100, "credit_amount": 100}) is not None

  def test_mark_invoice_paid_schema_rejects_a_both_sides_payment_line(self) -> None:
    raw = {"lines": [{"account_number": "1930", "debit_amount": 100, "credit_amount": 100}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 0}]}
    assert both_sides_issue(MarkInvoicePaidSchema, raw) is not None

  def test_mark_invoice_sent_schema_leaves_the_rule_to_parse_custom_issuance_lines(self) -> None:
    # The documented exception: parseCustomIssuanceLines returns the targeted INVOICE_MARK_SENT_LINES_INVALID.
    lines = [{"account_number": "1510", "debit_amount": 125, "credit_amount": 125}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 100}]
    assert ok(MarkInvoiceSentSchema, {"lines": lines})
    result = parse_custom_issuance_lines({"lines": lines})
    assert result["ok"] is False
    assert result["error"] == "invalid_lines"
    assert result["details"]["reason"] == "both_sides"
    assert result["details"]["index"] == 0

  def test_mark_supplier_invoice_paid_schema_rejects_a_both_sides_payment_line(self) -> None:
    raw = {"lines": [{"account_number": "2440", "debit_amount": 100, "credit_amount": 100}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 0}]}
    assert both_sides_issue(MarkSupplierInvoicePaidSchema, raw) is not None

  def test_match_invoice_schema_rejects_a_both_sides_override_line(self) -> None:
    raw = {
      "invoice_id": VALID_UUID,
      "lines": [{"account_number": "1930", "debit_amount": 100, "credit_amount": 100}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 0}],
    }
    assert both_sides_issue(MatchInvoiceSchema, raw) is not None

  def test_bulk_book_schema_rejects_a_both_sides_manual_line(self) -> None:
    raw = {
      "tx_ids": [VALID_UUID],
      "entry_description": "Samlingsverifikation",
      "manual_lines": [
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 100},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 100},
      ],
    }
    assert both_sides_issue(BulkBookSchema, raw) is not None

  def test_bulk_book_schema_still_accepts_one_sided_manual_lines(self) -> None:
    raw = {
      "tx_ids": [VALID_UUID],
      "entry_description": "Samlingsverifikation",
      "manual_lines": [
        {"account_number": "1930", "debit_amount": 100, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 100},
      ],
    }
    assert ok(BulkBookSchema, raw)

  def test_opening_balance_execute_schema_rejects_a_both_sides_ib_line(self) -> None:
    raw = {
      "fiscal_period_id": VALID_UUID,
      "lines": [{"account_number": "1930", "debit_amount": 100, "credit_amount": 100}, {"account_number": "2081", "debit_amount": 0, "credit_amount": 0}],
    }
    assert both_sides_issue(OpeningBalanceExecuteSchema, raw) is not None

  def test_create_expense_claim_schema_rejects_a_both_sides_advanced_line(self) -> None:
    raw = {
      "description": "Taxi",
      "expense_date": "2026-03-15",
      "amount": 100,
      "expense_account": "5800",
      "lines": [{"account_number": "5800", "debit_amount": 100, "credit_amount": 100}, {"account_number": "2893", "debit_amount": 0, "credit_amount": 0}],
    }
    assert both_sides_issue(CreateExpenseClaimSchema, raw) is not None


class TestCreateJournalEntrySchema:
  def test_accepts_valid_balanced_entry(self) -> None:
    assert ok(CreateJournalEntrySchema, journal_entry())

  def test_accepts_entry_with_optional_source_type(self) -> None:
    assert ok(CreateJournalEntrySchema, journal_entry(source_type="manual"))

  def test_accepts_entry_with_all_source_types(self) -> None:
    for source_type in ["manual", "bank_transaction", "invoice_created", "invoice_paid", "storno", "correction", "system"]:
      assert ok(CreateJournalEntrySchema, journal_entry(source_type=source_type))

  def test_rejects_entry_with_only_one_line(self) -> None:
    lines_error = find(issues(CreateJournalEntrySchema, journal_entry(lines=[journal_entry_line()])), path_has="lines")
    assert lines_error is not None
    assert "two lines" in lines_error.message

  def test_rejects_entry_with_empty_lines(self) -> None:
    assert not ok(CreateJournalEntrySchema, journal_entry(lines=[]))

  def test_rejects_missing_description(self) -> None:
    rest = journal_entry()
    del rest["description"]
    assert not ok(CreateJournalEntrySchema, rest)

  def test_rejects_empty_description(self) -> None:
    assert not ok(CreateJournalEntrySchema, journal_entry(description=""))

  def test_rejects_invalid_fiscal_period_id(self) -> None:
    assert not ok(CreateJournalEntrySchema, journal_entry(fiscal_period_id="not-uuid"))

  def test_rejects_invalid_entry_date_format(self) -> None:
    assert not ok(CreateJournalEntrySchema, journal_entry(entry_date="2025-3-15"))


class TestCreateJournalEntryLineSchema:
  def test_accepts_valid_debit_line(self) -> None:
    assert ok(CreateJournalEntryLineSchema, journal_entry_line(debit_amount=1000, credit_amount=0))

  def test_accepts_valid_credit_line(self) -> None:
    assert ok(CreateJournalEntryLineSchema, journal_entry_line(debit_amount=0, credit_amount=1000))

  def test_accepts_line_with_currency_info(self) -> None:
    raw = {"account_number": "1930", "debit_amount": 11350, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 1000, "exchange_rate": 11.35}
    assert ok(CreateJournalEntryLineSchema, raw)

  def test_accepts_line_with_cost_center_and_project(self) -> None:
    assert ok(CreateJournalEntryLineSchema, {**journal_entry_line(), "cost_center": "CC-100", "project": "PROJ-2025-01"})

  def test_rejects_invalid_account_number(self) -> None:
    assert not ok(CreateJournalEntryLineSchema, journal_entry_line(account_number="19"))

  def test_rejects_account_number_with_letters(self) -> None:
    assert not ok(CreateJournalEntryLineSchema, journal_entry_line(account_number="193a"))

  def test_rejects_negative_debit_amount(self) -> None:
    assert not ok(CreateJournalEntryLineSchema, journal_entry_line(debit_amount=-100))

  def test_rejects_negative_credit_amount(self) -> None:
    assert not ok(CreateJournalEntryLineSchema, journal_entry_line(credit_amount=-100))

  def test_defaults_debit_amount_and_credit_amount_to_0(self) -> None:
    parsed = data(CreateJournalEntryLineSchema, {"account_number": "1930"})
    assert parsed["debit_amount"] == 0
    assert parsed["credit_amount"] == 0


class TestCategorizeTransactionSchema:
  def test_accepts_minimal_categorization(self) -> None:
    assert ok(CategorizeTransactionSchema, {"is_business": False})

  def test_accepts_business_categorization_with_details(self) -> None:
    assert ok(CategorizeTransactionSchema, {"is_business": True, "category": "expense_office", "vat_treatment": "standard_25"})

  def test_accepts_account_override(self) -> None:
    assert ok(CategorizeTransactionSchema, {"is_business": True, "category": "expense_equipment", "account_override": "1250"})

  @SCHEMAS_AT_PIN
  def test_accepts_the_basis_box_of_a_reverse_charge_and_only_on_a_reverse_charge(self) -> None:
    base = {"is_business": True, "category": "expense_software"}
    for kind in ["eu_goods", "eu_services", "non_eu_services"]:
      assert ok(CategorizeTransactionSchema, {**base, "vat_treatment": "reverse_charge", "reverse_charge_kind": kind})
    assert not ok(CategorizeTransactionSchema, {**base, "vat_treatment": "standard_25", "reverse_charge_kind": "non_eu_services"})
    assert not ok(CategorizeTransactionSchema, {**base, "reverse_charge_kind": "non_eu_services"})
    assert not ok(CategorizeTransactionSchema, {**base, "vat_treatment": "reverse_charge", "reverse_charge_kind": "usa"})

  def test_rejects_missing_is_business(self) -> None:
    assert not ok(CategorizeTransactionSchema, {"category": "private"})

  def test_rejects_non_boolean_is_business(self) -> None:
    assert not ok(CategorizeTransactionSchema, {"is_business": "yes"})

  def test_rejects_invalid_category(self) -> None:
    assert not ok(CategorizeTransactionSchema, {"is_business": True, "category": "food"})

  def test_rejects_invalid_account_override_format(self) -> None:
    assert not ok(CategorizeTransactionSchema, {"is_business": True, "account_override": "12"})


class TestBookTransactionSchema:
  def test_accepts_valid_booking(self) -> None:
    raw = {
      "fiscal_period_id": VALID_UUID,
      "entry_date": "2025-03-15",
      "description": "Office supplies",
      "lines": [
        {"account_number": "6100", "debit_amount": 800, "credit_amount": 0},
        {"account_number": "2641", "debit_amount": 200, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
      ],
    }
    assert ok(BookTransactionSchema, raw)

  def test_rejects_empty_description(self) -> None:
    raw = {"fiscal_period_id": VALID_UUID, "entry_date": "2025-03-15", "description": "", "lines": [journal_entry_line()]}
    assert not ok(BookTransactionSchema, raw)

  def test_rejects_empty_lines(self) -> None:
    assert not ok(BookTransactionSchema, {"fiscal_period_id": VALID_UUID, "entry_date": "2025-03-15", "description": "Test", "lines": []})


class TestMatchInvoiceSchema:
  def test_accepts_valid_invoice_id(self) -> None:
    assert ok(MatchInvoiceSchema, {"invoice_id": VALID_UUID})

  def test_rejects_missing_invoice_id(self) -> None:
    assert not ok(MatchInvoiceSchema, {})

  def test_rejects_non_uuid_invoice_id(self) -> None:
    assert not ok(MatchInvoiceSchema, {"invoice_id": "INV-001"})

  def test_rejects_exactly_100000_for_manual_exchange_rate(self) -> None:
    # invoice_payments.payment_exchange_rate CHECK is `> 0 AND < 100000`: exclusive.
    assert not ok(MatchInvoiceSchema, {"invoice_id": VALID_UUID, "manual_exchange_rate": 100000})

  def test_accepts_99999_99_for_manual_exchange_rate(self) -> None:
    assert ok(MatchInvoiceSchema, {"invoice_id": VALID_UUID, "manual_exchange_rate": 99999.99})

  def test_rejects_a_zero_or_negative_manual_exchange_rate(self) -> None:
    assert not ok(MatchInvoiceSchema, {"invoice_id": VALID_UUID, "manual_exchange_rate": 0})
    assert not ok(MatchInvoiceSchema, {"invoice_id": VALID_UUID, "manual_exchange_rate": -11.5})


class TestMatchSupplierInvoiceSchema:
  def test_accepts_valid_supplier_invoice_id(self) -> None:
    assert ok(MatchSupplierInvoiceSchema, {"supplier_invoice_id": VALID_UUID})

  def test_rejects_missing_supplier_invoice_id(self) -> None:
    assert safe_parse(MatchSupplierInvoiceSchema, {}).success is False
