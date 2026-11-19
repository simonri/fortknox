"""Port of src/extensions/general/enable-banking/lib/__tests__/transaction-label.test.ts (7 cases): deriveTransactionLabel
(api.open_banking.transaction_label, ported early by banking.api.04 for convertTransaction)."""

from api.open_banking.transaction_label import derive_transaction_label as label


class TestDeriveTransactionLabel:
  def test_prefers_mcc_over_the_iso_code(self) -> None:
    assert label({"mcc": "6011"}) == "Uttag"
    assert label({"mcc": 5411}) == "Inköp dagligvaror"
    # MCC wins even when a (different-meaning) bank code is also present.
    assert label({"mcc": "6011", "bankTransactionCode": "PMNT/CCRD"}) == "Uttag"

  def test_maps_iso_20022_domain_family_codes(self) -> None:
    assert label({"bankTransactionCode": "PMNT/RCDT"}) == "Inbetalning"
    assert label({"bankTransactionCode": "PMNT/ICDT"}) == "Betalning"
    assert label({"bankTransactionCode": "PMNT/CCRD"}) == "Kortköp"
    assert label({"bankTransactionCode": "PMNT/RDDT"}) == "Autogiro"

  def test_parses_dash_and_dot_separated_three_part_codes(self) -> None:
    assert label({"bankTransactionCode": "PMNT-CCRD-POSD"}) == "Kortköp"
    assert label({"bankTransactionCode": "pmnt.rcdt.esct"}) == "Inbetalning"

  def test_falls_back_to_a_keyword_scan_for_proprietary_code_strings(self) -> None:
    assert label({"proprietaryBankTransactionCode": "INTEREST PAYMENT"}) == "Ränta"
    assert label({"proprietaryBankTransactionCode": "ACCOUNT FEE"}) == "Avgift"
    assert label({"proprietaryBankTransactionCode": "ATM WITHDRAWAL"}) == "Uttag"

  def test_reads_the_combined_swedish_channel_wording_kortkop_uttag_as_a_card_purchase(self) -> None:
    # The card rule must win over the UTTAG keyword.
    assert label({"bankTransactionCode": "Kortköp/uttag"}) == "Kortköp"
    assert label({"bankTransactionCode": "Card purchase"}) == "Kortköp"
    assert label({"bankTransactionCode": "ATM WITHDRAWAL"}) == "Uttag"
    assert label({"bankTransactionCode": "Uttag"}) == "Uttag"

  def test_uses_the_bare_pmnt_domain_and_direction_as_a_last_generic_resort(self) -> None:
    assert label({"bankTransactionCode": "PMNT", "isCredit": True}) == "Inbetalning"
    assert label({"bankTransactionCode": "PMNT", "isCredit": False}) == "Betalning"

  def test_returns_null_when_nothing_is_recognized(self) -> None:
    assert label({}) is None
    assert label({"bankTransactionCode": "ZZZZ/QQQQ"}) is None
    assert label({"mcc": "0000"}) is None
    # Bare unknown domain without isCredit cannot be classified.
    assert label({"bankTransactionCode": "PMNT"}) is None
