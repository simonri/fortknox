"""Parity of purchasing.api.03 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api03.py):
lib/bankgiro/luhn.ts, lib/bankgiro/account-number.ts, and the pure reading guards of
lib/documents/inbox-extraction/extract-invoice-fields.ts (promoteSingleProminentAmount, stripOwnCompanyAsSupplier,
dropMalformedVatNumber)."""

from typing import Any

import pytest
from api.payment_files import account_number, luhn
from api.supplier_invoices.extract_invoice_fields import drop_malformed_vat_number, promote_single_prominent_amount, strip_own_company_as_supplier

LUHN_EXPORTS = [
  ("luhn_check_digit", luhn.luhn_check_digit),
  ("luhn_validate", luhn.luhn_validate),
  ("validate_bankgiro_number", luhn.validate_bankgiro_number),
  ("format_bankgiro_number", luhn.format_bankgiro_number),
  ("validate_plusgiro_number", luhn.validate_plusgiro_number),
  ("format_plusgiro_number", luhn.format_plusgiro_number),
  ("generate_ocr_reference", luhn.generate_ocr_reference),
  ("generate_length_digit_ocr_reference", luhn.generate_length_digit_ocr_reference),
  ("validate_ocr_reference", luhn.validate_ocr_reference),
  ("validate_swedish_account_checksum", account_number.validate_swedish_account_checksum),
  ("has_swedish_account_checksum_rule", account_number.has_swedish_account_checksum_rule),
]


@pytest.mark.parametrize(("name", "fn"), LUHN_EXPORTS, ids=[n for n, _ in LUHN_EXPORTS])
def test_bankgiro_matches_ts(name: str, fn: Any, parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(fn, parity_fixture(f"purchasing/{name}.expected.json.gz"))


def test_promote_single_prominent_amount_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(promote_single_prominent_amount, parity_fixture("purchasing/promote_single_prominent_amount.expected.json.gz"))


def test_strip_own_company_as_supplier_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(strip_own_company_as_supplier, parity_fixture("purchasing/strip_own_company_as_supplier.expected.json.gz"))


def test_drop_malformed_vat_number_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(drop_malformed_vat_number, parity_fixture("purchasing/drop_malformed_vat_number.expected.json.gz"))
