"""Port of src/lib/payments/__tests__/supplier-payee.test.ts (16 cases): resolveSupplierPayee, formatPayeeLabel and
resolvePaymentReference (api.transactions.payments.supplier_payee). The luhn validators (purchasing) and the domestic
account rule (salary) are their owners' stubs, faked with the TS functions while they are (payments_fakes)."""

from api.tests.banking.payments_fakes import luhn_check_digit
from api.transactions.payments.supplier_payee import format_payee_label, resolve_payment_reference, resolve_supplier_payee

# Luhn-valid fixtures built from the same check-digit routine the validators use.
VALID_BG = "5050-1055"  # Skatteverket's bankgiro; known Luhn-valid
VALID_PG = f"123456{luhn_check_digit('123456')}"
VALID_OCR = f"1234567{luhn_check_digit('1234567')}"

EMPTY = {"bankgiro": None, "plusgiro": None, "bank_account": None, "clearing_number": None, "account_number": None}


def source(**overrides: str | None) -> dict[str, str | None]:
  return {**EMPTY, **overrides}


class TestResolveSupplierPayee:
  def test_resolves_a_valid_bankgiro_first(self) -> None:
    result = resolve_supplier_payee(source(bankgiro=VALID_BG, plusgiro=VALID_PG, clearing_number="3300", account_number="1234567"))
    assert result == {"ok": True, "payee": {"type": "bankgiro", "bankgiro": "50501055"}}

  def test_fails_on_an_invalid_bankgiro_instead_of_falling_through_to_plusgiro(self) -> None:
    assert resolve_supplier_payee(source(bankgiro="1234-5678", plusgiro=VALID_PG)) == {"ok": False, "reason": "payee_invalid"}

  def test_resolves_plusgiro_when_no_bankgiro_is_set(self) -> None:
    assert resolve_supplier_payee(source(plusgiro=VALID_PG)) == {"ok": True, "payee": {"type": "plusgiro", "plusgiro": VALID_PG}}

  def test_resolves_structured_clearing_and_account_columns(self) -> None:
    result = resolve_supplier_payee(source(clearing_number="3300", account_number="000123456"))
    assert result == {"ok": True, "payee": {"type": "bank_account", "clearing": "3300", "account": "000123456"}}

  def test_rejects_an_invalid_clearing_in_the_structured_columns(self) -> None:
    assert resolve_supplier_payee(source(clearing_number="12", account_number="1234567")) == {"ok": False, "reason": "payee_invalid"}

  def test_judges_the_account_with_its_clearing_by_the_definition_the_payment_file_resolves_with(self) -> None:
    # Invented numbers. 11 digits are a payee only when they repeat the 4-digit clearing (stripped by the generator);
    # otherwise no file can carry them, so the batch preview must say payee_invalid up front.
    assert resolve_supplier_payee(source(clearing_number="1708", account_number="17082042825")) == {
      "ok": True,
      "payee": {"type": "bank_account", "clearing": "1708", "account": "17082042825"},
    }
    assert resolve_supplier_payee(source(clearing_number="5037", account_number="96123456789")) == {"ok": False, "reason": "payee_invalid"}
    assert resolve_supplier_payee(source(bank_account="5037-96123456789")) == {"ok": False, "reason": "payee_invalid"}
    # A 5-digit clearing with a 10-digit account is a payee: supplier files are pain.001 only, which has no
    # fixed-width account field.
    assert resolve_supplier_payee(source(clearing_number="83279", account_number="9612345678")) == {
      "ok": True,
      "payee": {"type": "bank_account", "clearing": "83279", "account": "9612345678"},
    }

  def test_parses_free_text_bank_account_with_an_explicit_separator(self) -> None:
    result = resolve_supplier_payee(source(bank_account="3300-123 456 789"))
    assert result == {"ok": True, "payee": {"type": "bank_account", "clearing": "3300", "account": "123456789"}}

  def test_accepts_a_5_digit_swedbank_clearing_in_free_text(self) -> None:
    result = resolve_supplier_payee(source(bank_account="83279 123456789"))
    assert result == {"ok": True, "payee": {"type": "bank_account", "clearing": "83279", "account": "123456789"}}

  def test_refuses_an_ambiguous_free_text_digit_blob(self) -> None:
    assert resolve_supplier_payee(source(bank_account="83279123456789")) == {"ok": False, "reason": "payee_invalid"}

  def test_reports_payee_missing_when_nothing_is_set(self) -> None:
    assert resolve_supplier_payee(EMPTY) == {"ok": False, "reason": "payee_missing"}

  def test_treats_whitespace_only_fields_as_missing(self) -> None:
    assert resolve_supplier_payee(source(bankgiro="  ")) == {"ok": False, "reason": "payee_missing"}


class TestFormatPayeeLabel:
  def test_formats_each_payee_type(self) -> None:
    assert format_payee_label({"type": "bankgiro", "bankgiro": "50501055"}) == "BG 5050-1055"
    assert format_payee_label({"type": "plusgiro", "plusgiro": "1234567"}) == "PG 123456-7"
    assert format_payee_label({"type": "bank_account", "clearing": "3300", "account": "123456789"}) == "3300 123456789"


class TestResolvePaymentReference:
  def test_uses_a_luhn_valid_ocr_as_a_structured_reference(self) -> None:
    out = resolve_payment_reference({"payment_reference": VALID_OCR, "supplier_invoice_number": "F-1001"})
    assert out["reference"] == {"type": "ocr", "value": VALID_OCR}
    assert out["ocr_invalid"] is False

  def test_strips_formatting_from_the_ocr_before_validating(self) -> None:
    out = resolve_payment_reference({"payment_reference": f" {VALID_OCR[:4]} {VALID_OCR[4:]} ", "supplier_invoice_number": "F-1001"})
    assert out["reference"] == {"type": "ocr", "value": VALID_OCR}

  def test_falls_back_to_the_invoice_number_with_a_warning_on_an_invalid_ocr(self) -> None:
    out = resolve_payment_reference({"payment_reference": "1234568", "supplier_invoice_number": "F-1001"})
    assert out["reference"] == {"type": "invoice_number", "value": "F-1001"}
    assert out["ocr_invalid"] is True

  def test_falls_back_to_the_invoice_number_without_a_warning_when_no_ocr_is_set(self) -> None:
    out = resolve_payment_reference({"payment_reference": None, "supplier_invoice_number": "F-1001"})
    assert out["reference"] == {"type": "invoice_number", "value": "F-1001"}
    assert out["ocr_invalid"] is False
