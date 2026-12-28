"""Port of src/lib/invoices/__tests__/bank-payment-qr.test.ts (42 cases): the bank-app payment QR payload (UsingQR
revision 2, crm#249), the exact JSON a Swedish bank app scans to fill in a bankgiro or plusgiro payment, and the QR
symbol the invoice PDF draws from it. No code for a plain bank account (crm#1191).

The TS compared the drawn grid with node-qrcode's own modules. Here the grid is compared with the ported encoder's
modules (api.invoices.qr_code), and tests/parity/invoicing/test_parity_invoice_pdf.py::test_bank_payment_qr_symbol pins
the drawn symbol to node-qrcode's output recorded from Node.
"""

import json
import math
import re
from typing import Any

import pytest
from api.invoices.bank_payment_qr import (
  BANK_PAYMENT_QR_QUIET_ZONE,
  BankPaymentQrPayee,
  bank_payment_qr_payee,
  bank_payment_qr_symbol,
  build_bank_payment_qr_payload,
)
from api.invoices.qr_code import create_byte_qr


def company(**overrides: Any) -> dict[str, Any]:
  return {
    "company_name": "Testbolaget AB",
    "org_number": "5566778899",
    "bankgiro": "5050-1055",
    "plusgiro": None,
    "invoice_show_bankgiro": True,
    "invoice_show_plusgiro": True,
    "invoice_show_ocr": True,
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "invoice_number": "10234",
    "invoice_date": "2026-10-01",
    "due_date": "2026-10-31",
    "currency": "SEK",
    "status": "sent",
    "document_type": "invoice",
    "credited_invoice_id": None,
    **overrides,
  }


def build(*, company_: dict[str, Any] | None = None, invoice_: dict[str, Any] | None = None, amount_due: Any = 12500, lang: str = "sv") -> str | None:
  return build_bank_payment_qr_payload(company=company(**(company_ or {})), invoice=invoice(**(invoice_ or {})), amount_due=amount_due, lang=lang)


def parsed(payload: str | None) -> dict[str, Any]:
  assert payload is not None
  return json.loads(payload)


class TestFormat:
  def test_writes_the_spec_payload_for_a_bankgiro_invoice_version_and_type_first(self) -> None:
    # OCR 102343 = invoice number 10234 + Luhn check digit 3, as printed.
    assert build() == (
      '{"uqr":1,"tp":1,"nme":"Testbolaget AB","cid":"556677-8899","iref":"102343","idt":"20261001","ddt":"20261031","due":12500,"pt":"BG","acc":"5050-1055"}'
    )

  def test_carries_every_field_the_spec_makes_mandatory_for_a_payment(self) -> None:
    payload = parsed(build())
    for key in ("uqr", "tp", "nme", "cid", "iref", "ddt", "due", "pt", "acc"):
      assert key in payload, key
    assert list(payload)[:2] == ["uqr", "tp"]
    assert payload["uqr"] == 1
    assert payload["tp"] == 1

  def test_leaves_out_the_currency_on_a_domestic_sek_invoice_and_carries_no_whitespace(self) -> None:
    payload = build()
    assert payload is not None
    assert "cur" not in parsed(payload)
    assert re.search(r'[\n\r\t]|": |, "', payload) is None

  def test_writes_a_ring_umlauts_as_json_escapes_so_the_qr_bytes_are_plain_ascii(self) -> None:
    payload = build(company_={"company_name": "Åkesson & Öberg Fönsterputs AB"})
    assert payload is not None
    assert re.fullmatch(r"[\x20-\x7e]+", payload)
    assert '"nme":"\\u00c5kesson & \\u00d6berg F\\u00f6nsterputs AB"' in payload
    assert parsed(payload)["nme"] == "Åkesson & Öberg Fönsterputs AB"

  def test_escapes_quotes_and_backslashes_in_the_name_as_json_does(self) -> None:
    assert parsed(build(company_={"company_name": 'Bolaget "Bästa" AB'}))["nme"] == 'Bolaget "Bästa" AB'


class TestAmount:
  def test_writes_the_amount_as_a_json_number_without_insignificant_digits(self) -> None:
    assert '"due":500,' in (build(amount_due=500) or "")
    assert '"due":500.1,' in (build(amount_due=500.1) or "")
    assert '"due":1234.56,' in (build(amount_due=1234.56) or "")

  def test_rounds_the_amount_to_whole_ore(self) -> None:
    assert parsed(build(amount_due=0.1 + 0.2))["due"] == 0.3
    assert parsed(build(amount_due=99.999))["due"] == 100
    assert parsed(build(amount_due=1250.004))["due"] == 1250

  def test_returns_none_when_nothing_is_left_to_pay_never_a_zero_or_negative_amount(self) -> None:
    assert build(amount_due=0) is None
    assert build(amount_due=-250) is None
    assert build(amount_due=0.004) is None
    assert build(amount_due=math.nan) is None


class TestDates:
  def test_writes_the_invoice_and_due_dates_as_yyyymmdd(self) -> None:
    payload = parsed(build(invoice_={"invoice_date": "2026-01-05", "due_date": "2026-02-04"}))
    assert payload["idt"] == "20260105"
    assert payload["ddt"] == "20260204"

  def test_accepts_a_timestamp_and_keeps_its_date_part(self) -> None:
    assert parsed(build(invoice_={"due_date": "2026-10-31T00:00:00+00:00"}))["ddt"] == "20261031"

  def test_leaves_out_the_optional_invoice_date_when_it_is_missing(self) -> None:
    assert "idt" not in parsed(build(invoice_={"invoice_date": None}))

  def test_returns_none_without_a_valid_due_date(self) -> None:
    assert build(invoice_={"due_date": None}) is None
    assert build(invoice_={"due_date": "31/10/2026"}) is None


class TestAccount:
  def test_pays_to_the_plusgiro_when_the_company_has_no_bankgiro(self) -> None:
    payload = parsed(build(company_={"bankgiro": None, "plusgiro": "1760990"}))
    assert payload["pt"] == "PG"
    assert payload["acc"] == "176099-0"

  def test_prefers_the_bankgiro_when_both_are_on_the_invoice(self) -> None:
    payload = parsed(build(company_={"bankgiro": "9912346", "plusgiro": "176099-0"}))
    assert payload["pt"] == "BG"
    assert payload["acc"] == "991-2346"

  def test_uses_the_plusgiro_when_the_bankgiro_is_hidden_on_the_invoice(self) -> None:
    payload = parsed(build(company_={"plusgiro": "4567-4", "invoice_show_bankgiro": False}))
    assert payload["pt"] == "PG"
    assert payload["acc"] == "4567-4"

  def test_never_encodes_a_giro_whose_check_digit_is_wrong(self) -> None:
    assert build(company_={"bankgiro": "5050-1056"}) is None
    assert parsed(build(company_={"bankgiro": "5050-1056", "plusgiro": "4567-4"}))["pt"] == "PG"

  def test_returns_none_without_a_printed_bankgiro_or_plusgiro(self) -> None:
    assert build(company_={"bankgiro": None, "plusgiro": None}) is None
    assert build(company_={"bankgiro": "5050-1055", "invoice_show_bankgiro": False}) is None


class TestTheSpecsOwnExamples:
  """Chapter 8.1, domestic Swedish payments."""

  COMPANY = {"company_name": "Test company AB", "org_number": "5555555555"}

  def test_example_1_pt_bg_byte_for_byte(self) -> None:
    payload = build(
      company_={**self.COMPANY, "bankgiro": "4338778", "invoice_show_ocr": False},
      invoice_={"invoice_number": "52456", "invoice_date": None, "due_date": "2013-04-08"},
      amount_due=5,
    )
    assert payload == '{"uqr":1,"tp":1,"nme":"Test company AB","cid":"555555-5555","iref":"52456","ddt":"20130408","due":5,"pt":"BG","acc":"433-8778"}'

  def test_example_2_pt_bban_a_handelsbanken_account_gives_no_code(self) -> None:
    payload = build(
      company_={**self.COMPANY, "bankgiro": None, "clearing_number": "6000", "account_number": "658159712"},
      invoice_={"invoice_number": "52456", "invoice_date": "2013-04-08", "due_date": "2013-05-08"},
      amount_due=5,
    )
    assert payload is None


def bank_only(**overrides: Any) -> dict[str, Any]:
  """Only a bank account prints: no bankgiro, no plusgiro."""
  return {"bankgiro": None, "plusgiro": None, "clearing_number": "6000", "account_number": "658159712", **overrides}


def no_payee(reason: Any) -> BankPaymentQrPayee:
  return BankPaymentQrPayee(ok=False, reason=reason)


class TestAPlainBankAccountGetsNoCode:
  def test_handelsbanken_no_code_whichever_language(self) -> None:
    assert build(company_=bank_only()) is None
    assert build(company_=bank_only(), lang="en") is None
    assert bank_payment_qr_payee(bank_only()) == no_payee("bank_account_only")

  def test_swedbank_with_a_5_digit_clearing_no_code_with_or_without_the_clearing_check_digit(self) -> None:
    assert build(company_=bank_only(clearing_number="8169-5", account_number="913 987 605-7")) is None
    assert build(company_=bank_only(clearing_number="8169", account_number="9139876057")) is None
    assert bank_payment_qr_payee(bank_only(clearing_number="81695", account_number="9139876057")) == no_payee("bank_account_only")

  def test_nordea_personkonto_no_code(self) -> None:
    personkonto = bank_only(clearing_number="3300", account_number="811218-9876")
    assert build(company_=personkonto) is None
    assert bank_payment_qr_payee(personkonto) == no_payee("bank_account_only")

  def test_no_code_when_the_giro_is_stored_but_hidden_and_only_the_account_prints(self) -> None:
    assert build(company_=bank_only(bankgiro="5050-1055", invoice_show_bankgiro=False)) is None

  def test_a_printed_giro_beside_the_account_still_gives_the_same_code_as_before(self) -> None:
    assert build(company_=bank_only(bankgiro="5050-1055")) == build()
    assert build(company_=bank_only(plusgiro="4567-4")) == (
      '{"uqr":1,"tp":1,"nme":"Testbolaget AB","cid":"556677-8899","iref":"102343","idt":"20261001","ddt":"20261031","due":12500,"pt":"PG","acc":"4567-4"}'
    )

  def test_never_routes_around_a_printed_giro_with_a_wrong_check_digit(self) -> None:
    assert build(company_=bank_only(bankgiro="5050-1056")) is None
    assert bank_payment_qr_payee(bank_only(bankgiro="5050-1056")) == no_payee("invalid_giro")


class TestBankPaymentQrPayee:
  def test_says_why_there_is_no_account_to_pay_to(self) -> None:
    assert bank_payment_qr_payee({"bankgiro": None}) == no_payee("no_printed_giro")
    assert bank_payment_qr_payee({"bankgiro": "5050-1056"}) == no_payee("invalid_giro")
    assert bank_payment_qr_payee({"plusgiro": "4567-5"}) == no_payee("invalid_giro")
    assert bank_payment_qr_payee({"clearing_number": "6000", "account_number": "658159712"}) == no_payee("bank_account_only")
    # Half an account does not print (payment_rows): nothing prints to pay to.
    assert bank_payment_qr_payee({"clearing_number": "6000", "account_number": None}) == no_payee("no_printed_giro")
    assert bank_payment_qr_payee({"clearing_number": " ", "account_number": "658159712"}) == no_payee("no_printed_giro")

  def test_returns_the_giro_the_payload_writes(self) -> None:
    both = {"bankgiro": "5050-1055", "clearing_number": "6000", "account_number": "658159712"}
    assert bank_payment_qr_payee(both) == BankPaymentQrPayee(ok=True, pt="BG", acc="5050-1055")
    assert bank_payment_qr_payee({"bankgiro": None, "plusgiro": "1760990"}) == BankPaymentQrPayee(ok=True, pt="PG", acc="176099-0")


class TestReferenceAndIdentity:
  def test_uses_the_printed_ocr_reference_on_a_swedish_invoice(self) -> None:
    assert parsed(build(invoice_={"invoice_number": "F-2024001"}))["iref"] == "20240016"

  def test_encodes_the_ocr_with_bankgirots_length_digit_when_the_invoice_prints_it(self) -> None:
    # 10234: seven digits in all, so length digit 7, then the check digit.
    assert parsed(build(company_={"invoice_ocr_length_digit": True}))["iref"] == "1023472"

  def test_uses_the_invoice_number_when_the_ocr_row_is_switched_off(self) -> None:
    assert parsed(build(company_={"invoice_show_ocr": False}))["iref"] == "10234"

  def test_uses_the_invoice_number_on_an_english_invoice_which_prints_no_ocr_row(self) -> None:
    assert parsed(build(lang="en"))["iref"] == "10234"

  def test_keeps_the_ocr_reference_when_it_pays_to_a_printed_plusgiro_behind_a_hidden_bankgiro(self) -> None:
    payload = parsed(build(company_={"plusgiro": "4567-4", "invoice_show_bankgiro": False}))
    assert payload["pt"] == "PG"
    assert payload["iref"] == "102343"

  def test_writes_the_org_number_as_the_invoice_prints_it_whichever_form_it_is_stored_in(self) -> None:
    assert parsed(build())["cid"] == "556677-8899"
    assert parsed(build(company_={"org_number": "165566778899"}))["cid"] == "556677-8899"
    assert parsed(build(company_={"org_number": "198003740118"}))["cid"] == "800374-0118"

  def test_returns_none_without_a_mandatory_name_org_number_or_invoice_number(self) -> None:
    assert build(company_={"company_name": "  "}) is None
    assert build(company_={"org_number": None}) is None
    assert build(invoice_={"invoice_number": None}) is None
    assert build(invoice_={"invoice_number": " "}) is None


class TestWhichDocumentsGetAQr:
  def test_never_puts_a_payment_qr_on_a_credit_note(self) -> None:
    assert build(invoice_={"credited_invoice_id": "inv-orig"}) is None

  def test_only_on_a_real_invoice_no_proforma_quote_or_delivery_note(self) -> None:
    for document_type in ("proforma", "quote", "delivery_note"):
      assert build(invoice_={"document_type": document_type}) is None, document_type
    assert build(invoice_={"document_type": None}) is not None

  def test_not_on_a_paid_cancelled_or_credited_invoice(self) -> None:
    for status in ("paid", "cancelled", "credited"):
      assert build(invoice_={"status": status}) is None, status
    for status in ("draft", "sent", "overdue", "partially_paid"):
      assert build(invoice_={"status": status}) is not None, status

  def test_returns_none_for_a_foreign_currency_invoice(self) -> None:
    assert build(invoice_={"currency": "EUR"}) is None
    assert build(invoice_={"currency": "USD"}) is None
    assert build(invoice_={"currency": None}) is not None


def grid_from_path(path: str, size: int) -> list[list[bool]]:
  """Rebuild the dark-module grid from the path the PDF draws."""
  grid = [[False] * size for _ in range(size)]
  for match in re.finditer(r"M(\d+) (\d+)h(\d+)v1h-(\d+)z", path):
    x, y, run, back = (int(g) for g in match.groups())
    assert back == run
    for col in range(x, x + run):
      grid[y][col] = True
  return grid


class TestBankPaymentQrSymbol:
  @pytest.fixture
  def payload(self) -> str:
    built = build()
    assert built is not None
    return built

  def test_draws_exactly_the_modules_of_a_byte_mode_level_m_qr_code_of_the_payload(self, payload: str) -> None:
    symbol = bank_payment_qr_symbol(payload)
    assert symbol is not None
    reference = create_byte_qr(payload.encode("utf-8"), "M")
    size, data = reference.size, reference.data
    q = BANK_PAYMENT_QR_QUIET_ZONE
    assert symbol.size == size + 2 * q
    grid = grid_from_path(symbol.path, symbol.size)
    for row in range(symbol.size):
      for col in range(symbol.size):
        in_symbol = q <= row < q + size and q <= col < q + size
        expected = bool(data[(row - q) * size + (col - q)]) if in_symbol else False
        assert grid[row][col] == expected, f"module {row},{col}"

  def test_keeps_a_quiet_zone_of_four_modules(self) -> None:
    assert BANK_PAYMENT_QR_QUIET_ZONE >= 4

  def test_stays_a_small_symbol_for_an_ordinary_invoice_so_it_scans_from_print(self, payload: str) -> None:
    symbol = bank_payment_qr_symbol(payload)
    assert symbol is not None
    # Version 10 is 57 modules; plus the quiet zone.
    assert symbol.size <= 57 + 2 * BANK_PAYMENT_QR_QUIET_ZONE

  def test_returns_none_when_the_payload_cannot_fit_a_qr_code(self) -> None:
    assert bank_payment_qr_symbol("x" * 5000) is None
