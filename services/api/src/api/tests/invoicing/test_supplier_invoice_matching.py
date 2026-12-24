"""Port of src/lib/invoices/__tests__/supplier-invoice-matching.test.ts (31): find_supplier_invoice_match over the
tests/helpers row builders (api.tests.fixtures.accounted_rows)."""

from typing import Any

import pytest
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.tests.fixtures.accounted_rows import make_supplier, make_supplier_invoice, make_transaction

SUPPLIER = make_supplier(name="Kontorsbolaget AB", bankgiro="123-4567", plusgiro="987654-3")
# crm#1204: 999-0003 is a valid bankgiro; a digit substring never found it written with its hyphen, or only in the bank's
# counterparty account.
GIRO_SUPPLIER = make_supplier(name="Leverantör AB", bankgiro="999-0003", plusgiro=None)


class TestFindSupplierInvoiceMatch:
  def test_returns_null_for_empty_invoice_list(self) -> None:
    assert find_supplier_invoice_match(make_transaction(amount=-1000), []) is None

  def test_returns_null_for_zero_amount_transactions(self) -> None:
    tx = make_transaction(amount=0)
    inv = make_supplier_invoice(status="registered", remaining_amount=1000)
    assert find_supplier_invoice_match(tx, [inv]) is None

  def test_skips_paid_invoices_remaining_amount_0(self) -> None:
    tx = make_transaction(amount=-1000, reference="12345")
    inv = make_supplier_invoice(status="registered", remaining_amount=0, payment_reference="12345")
    assert find_supplier_invoice_match(tx, [inv]) is None

  def test_skips_invoices_with_non_matching_status(self) -> None:
    tx = make_transaction(amount=-1000, reference="12345")
    inv = make_supplier_invoice(status="paid", remaining_amount=1000, payment_reference="12345")
    assert find_supplier_invoice_match(tx, [inv]) is None

  @pytest.mark.parametrize("status", ["overdue", "partially_paid"])
  def test_suggests_an_overdue_or_part_paid_invoice_like_a_registered_one(self, status: str) -> None:
    tx = make_transaction(amount=-1000, reference="12345")
    inv = make_supplier_invoice(status=status, remaining_amount=1000, payment_reference="12345")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert result["matchMethod"] == "payment_reference"

  def test_matches_by_payment_reference_with_confidence_0_98(self) -> None:
    tx = make_transaction(amount=-5000, reference="73100 12345 67890")
    inv = make_supplier_invoice(status="registered", remaining_amount=5000, payment_reference="731001234567890")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.98, "payment_reference")

  def test_matches_by_exact_amount_plus_bankgiro_in_description_with_confidence_0_92(self) -> None:
    tx = make_transaction(amount=-10000, description="Betalning BG 1234567 Kontorsbolaget")
    inv = make_supplier_invoice(status="approved", remaining_amount=10000, supplier={**SUPPLIER, "bankgiro": "123-4567"})
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.92, "amount_bankgiro")

  @pytest.mark.parametrize(
    "fields",
    [
      pytest.param({"description": "BG 999-0003", "original_description": "BG 999-0003"}, id="a formatted bankgiro in the text"),
      pytest.param({"counterparty_account": "999-0003"}, id="the bank counterparty account"),
    ],
  )
  def test_matches_the_giro_of_the_shared_reading(self, fields: dict[str, Any]) -> None:
    tx = make_transaction(amount=-10000, **fields)
    inv = make_supplier_invoice(status="approved", remaining_amount=10000, supplier=GIRO_SUPPLIER)
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.92, "amount_bankgiro")

  def test_matches_the_giro_the_invoice_states_when_the_card_has_none(self) -> None:
    tx = make_transaction(amount=-10000, counterparty_account="999-0003")
    inv = make_supplier_invoice(status="approved", remaining_amount=10000, payee_bankgiro="9990003", supplier={**GIRO_SUPPLIER, "bankgiro": None})
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert result["matchMethod"] == "amount_bankgiro"

  def test_never_matches_on_bankgirot_settlement_through_the_company_own_giro(self) -> None:
    """SEB prints the company's own bankgiro on a leverantörsbetalning; a supplier card that wrongly carries it must not
    turn that into 0.92."""
    tx = make_transaction(amount=-10000, description="LBE 999-0003", original_description="LBE 999-0003")
    inv = make_supplier_invoice(status="approved", remaining_amount=10000, supplier=GIRO_SUPPLIER)
    result = find_supplier_invoice_match(tx, [inv])
    assert result is None or result["matchMethod"] != "amount_bankgiro"

  def test_matches_by_exact_amount_plus_due_date_within_5_days_with_confidence_0_85(self) -> None:
    tx = make_transaction(amount=-10000, date="2024-07-03")  # 2 days after due date
    inv = make_supplier_invoice(status="registered", remaining_amount=10000, due_date="2024-07-01")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.85, "amount_date")

  def test_does_not_match_when_date_difference_exceeds_5_days(self) -> None:
    tx = make_transaction(amount=-10000, date="2024-07-10", description="random payment")  # 9 days after due date
    inv = make_supplier_invoice(status="registered", remaining_amount=10000, due_date="2024-07-01")
    assert find_supplier_invoice_match(tx, [inv]) is None

  def test_matches_by_fuzzy_amount_plus_supplier_name_in_description_with_confidence_0_70(self) -> None:
    tx = make_transaction(amount=-10000, description="Betalning Kontorsbolaget")
    inv = make_supplier_invoice(
      status="registered",
      remaining_amount=10000,
      due_date="2024-01-01",  # far away date: won't match pass 3
      supplier={**SUPPLIER, "name": "Kontorsbolaget AB"},
    )
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.70, "fuzzy_name")

  def test_prefers_higher_confidence_matches(self) -> None:
    tx = make_transaction(amount=-5000, date="2024-07-02", reference="999888777")
    invoice_ref = make_supplier_invoice(status="registered", remaining_amount=5000, payment_reference="999888777", due_date="2024-07-01")
    invoice_date = make_supplier_invoice(status="registered", remaining_amount=5000, due_date="2024-07-01")
    # Payment reference match should win (0.98 > 0.85).
    result = find_supplier_invoice_match(tx, [invoice_date, invoice_ref])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.98, "payment_reference")

  def test_handles_oresavrundning_fuzzy(self) -> None:
    tx = make_transaction(amount=-999.99, description="Betalning Kontorsbolaget faktura")
    inv = make_supplier_invoice(status="registered", remaining_amount=1000, due_date="2024-01-01", supplier={**SUPPLIER, "name": "Kontorsbolaget AB"})
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert result["confidence"] == 0.70

  def test_ignores_short_words_when_matching_supplier_name(self) -> None:
    tx = make_transaction(amount=-5000, description="AB payment")  # "AB" is only 2 chars, should be ignored
    inv = make_supplier_invoice(status="registered", remaining_amount=5000, due_date="2024-01-01", supplier={**SUPPLIER, "name": "AB"})
    assert find_supplier_invoice_match(tx, [inv]) is None

  # Pass 3, widened window: early payments (the reported RosholmDell case).
  def test_auto_matches_an_early_exact_payment_near_the_invoice_date_weeks_before_due(self) -> None:
    tx = make_transaction(amount=-29890, date="2026-06-08", description="Nordljus Advo BG 0000001234567")
    inv = make_supplier_invoice(status="registered", remaining_amount=29890, invoice_date="2026-06-05", due_date="2026-07-05")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.85, "amount_date")
    assert not result.get("ambiguous")

  def test_still_matches_a_few_days_after_the_due_date(self) -> None:
    tx = make_transaction(amount=-29890, date="2026-07-09")  # due + 4d
    inv = make_supplier_invoice(status="registered", remaining_amount=29890, invoice_date="2026-06-05", due_date="2026-07-05")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None and result["matchMethod"] == "amount_date"

  def test_flags_amount_date_as_ambiguous_when_two_invoices_share_the_amount_in_window(self) -> None:
    tx = make_transaction(amount=-29890, date="2026-06-08", description="bankgiro-betalning")
    a = make_supplier_invoice(id="inv-a", status="registered", remaining_amount=29890, invoice_date="2026-06-05", due_date="2026-07-05")
    b = make_supplier_invoice(id="inv-b", status="registered", remaining_amount=29890, invoice_date="2026-06-04", due_date="2026-07-04")
    result = find_supplier_invoice_match(tx, [a, b])
    assert result is not None
    assert result["confidence"] == 0.85
    assert result.get("ambiguous") is True  # caller must demote to a suggestion

  def test_uses_an_invoice_date_only_window_when_there_is_no_due_date(self) -> None:
    tx = make_transaction(amount=-29890, date="2026-06-20")  # 15 days after issue
    inv = make_supplier_invoice(status="registered", remaining_amount=29890, invoice_date="2026-06-05", due_date=None)
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None and result["matchMethod"] == "amount_date"


def eur_invoice(**overrides: Any) -> dict[str, Any]:
  return make_supplier_invoice(
    **{
      "status": "registered",
      "currency": "EUR",
      "subtotal": 800,
      "vat_amount": 200,
      "total": 1000,
      "total_sek": None,
      "exchange_rate": None,
      "remaining_amount": 1000,
      "invoice_date": "2026-06-05",
      "due_date": "2026-07-05",
      "supplier": {**SUPPLIER, "name": "Kontorsbolaget AB"},
      **overrides,
    }
  )


class TestCurrency:
  """Amounts are only ever compared inside one unit: a raw cross-currency compare let a 1000 EUR invoice "exact
  match" a -1000 SEK debit at 0.85 on every bank import."""

  def test_does_not_match_a_1000_eur_invoice_to_a_minus_1000_sek_debit_no_stored_rate(self) -> None:
    tx = make_transaction(amount=-1000, currency="SEK", date="2026-06-08", description="Betalning Kontorsbolaget BG 1234567")
    assert find_supplier_invoice_match(tx, [eur_invoice()]) is None

  def test_does_not_match_a_1000_eur_invoice_to_a_minus_1000_sek_debit_even_with_a_stored_rate(self) -> None:
    # 1000 EUR is 11 500 kr; a 1000 kr debit is a different payment entirely.
    tx = make_transaction(amount=-1000, currency="SEK", date="2026-06-08", description="Betalning Kontorsbolaget BG 1234567")
    assert find_supplier_invoice_match(tx, [eur_invoice(total_sek=11500, exchange_rate=11.5)]) is None

  def test_matches_a_1000_eur_invoice_to_an_11_500_sek_debit_using_the_stored_sek_total(self) -> None:
    tx = make_transaction(amount=-11500, currency="SEK", date="2026-06-08")
    result = find_supplier_invoice_match(tx, [eur_invoice(total_sek=11500)])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.85, "amount_date")

  def test_matches_a_1000_eur_invoice_to_an_11_500_sek_debit_using_the_stored_exchange_rate(self) -> None:
    # total_sek can be NULL on invoices registered before the SEK columns were populated.
    tx = make_transaction(amount=-11500, currency="SEK", date="2026-06-08")
    result = find_supplier_invoice_match(tx, [eur_invoice(exchange_rate=11.5)])
    assert result is not None and result["matchMethod"] == "amount_date"

  def test_pro_rates_the_stored_sek_total_down_to_the_unpaid_remainder(self) -> None:
    # 1000 EUR invoice at 11.5, 400 EUR already paid -> 600 EUR left = 6900 kr.
    tx = make_transaction(amount=-6900, currency="SEK", date="2026-06-08")
    result = find_supplier_invoice_match(tx, [eur_invoice(total_sek=11500, paid_amount=400, remaining_amount=600)])
    assert result is not None and result["matchMethod"] == "amount_date"
    # The full-invoice SEK total must not match the remainder payment.
    full = make_transaction(amount=-11500, currency="SEK", date="2026-06-08")
    assert find_supplier_invoice_match(full, [eur_invoice(total_sek=11500, paid_amount=400, remaining_amount=600)]) is None

  def test_never_offers_a_rate_less_foreign_invoice_as_a_confident_match(self) -> None:
    # Name, bankgiro and an in-window date would fire every amount pass if raw numbers were compared.
    tx = make_transaction(amount=-1000, currency="SEK", date="2026-06-08", description="Kontorsbolaget BG 1234567 faktura")
    assert find_supplier_invoice_match(tx, [eur_invoice()]) is None

  def test_matches_eur_against_eur_on_raw_amounts_no_rate_needed(self) -> None:
    tx = make_transaction(amount=-1000, currency="EUR", date="2026-06-08")
    result = find_supplier_invoice_match(tx, [eur_invoice()])
    assert result is not None
    assert (result["confidence"], result["matchMethod"]) == (0.85, "amount_date")

  def test_converts_the_transaction_side_too_when_the_bank_account_is_foreign(self) -> None:
    # 11 500 kr SEK invoice paid from a EUR account: 1000 EUR = 11 500 kr.
    tx = make_transaction(amount=-1000, currency="EUR", amount_sek=-11500, exchange_rate=11.5, date="2026-06-08")
    inv = make_supplier_invoice(status="registered", currency="SEK", total=11500, remaining_amount=11500, invoice_date="2026-06-05", due_date="2026-07-05")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None and result["matchMethod"] == "amount_date"

  def test_still_matches_a_payment_reference_across_currencies_pass_1_is_exempt(self) -> None:
    tx = make_transaction(amount=-11500, currency="SEK", reference="731001234567890")
    result = find_supplier_invoice_match(tx, [eur_invoice(payment_reference="731001234567890")])
    assert result is not None and result["matchMethod"] == "payment_reference"

  def test_treats_a_legacy_null_transaction_currency_as_sek(self) -> None:
    tx = make_transaction(amount=-10000, currency=None, date="2024-07-03")
    inv = make_supplier_invoice(status="registered", remaining_amount=10000, due_date="2024-07-01")
    result = find_supplier_invoice_match(tx, [inv])
    assert result is not None and result["matchMethod"] == "amount_date"

  def test_is_case_insensitive_on_currency_codes(self) -> None:
    tx = make_transaction(amount=-1000, currency="eur", date="2026-06-08")
    result = find_supplier_invoice_match(tx, [eur_invoice()])
    assert result is not None and result["matchMethod"] == "amount_date"
