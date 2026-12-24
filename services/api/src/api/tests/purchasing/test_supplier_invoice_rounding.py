"""Port of src/lib/bookkeeping/__tests__/supplier-invoice-rounding-item.test.ts (5) and supplier-invoice-display-figures.test.ts (9): the zero-VAT
3740 adjustment item (crm#110) and the figures every supplier-invoice surface shows.

display-figures runs over invoicing's ported getDisplayTotal (api.invoices.rounding), whose figures are Decimal, so the
totals go in as Decimal as a database row carries them. The rounding outcome keeps that port's key spelling,
`rounding_delta`.
"""

from decimal import Decimal

from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.rounding_item import is_supplier_invoice_rounding_item, supplier_invoice_rounding_item


class TestSupplierInvoiceRoundingItem:
  def test_carries_a_positive_gap_as_a_debit_on_3740_with_no_vat(self) -> None:
    # The invoice from feedback seq 753539: billed 444 192.00, lines incl. VAT 444 191.91.
    assert supplier_invoice_rounding_item(444192 - 444191.91, "SEK") == {
      "description": "Öresavrundning",
      "account_number": "3740",
      "amount": Decimal("0.09"),
      "vat_rate": 0,
    }

  def test_carries_a_negative_gap_as_a_negative_amount(self) -> None:
    item = supplier_invoice_rounding_item(-0.25, "SEK")
    assert item is not None
    assert (item["account_number"], item["amount"]) == ("3740", Decimal("-0.25"))

  def test_stops_at_half_a_krona(self) -> None:
    assert supplier_invoice_rounding_item(0.5, "SEK")["amount"] == Decimal("0.5")  # type: ignore[index]
    assert supplier_invoice_rounding_item(-0.5, "SEK")["amount"] == Decimal("-0.5")  # type: ignore[index]
    assert supplier_invoice_rounding_item(0.51, "SEK") is None
    assert supplier_invoice_rounding_item(-0.51, "SEK") is None

  def test_has_nothing_to_carry_when_the_gap_rounds_to_zero(self) -> None:
    assert supplier_invoice_rounding_item(0, "SEK") is None
    assert supplier_invoice_rounding_item(0.004, "SEK") is None

  def test_never_applies_to_a_foreign_currency_invoice(self) -> None:
    assert supplier_invoice_rounding_item(0.09, "EUR") is None
    assert supplier_invoice_rounding_item(0.09, "USD") is None

  def test_the_predicate_reads_database_rows(self) -> None:
    """Not in the TS: the booking builders hand it supplier_invoice_items rows, whose numerics are Decimal. A row
    without a rate is never the adjustment; a null amount is Math.abs(null), 0."""
    row = {"account_number": "3740", "vat_rate": Decimal("0.0000")}
    assert is_supplier_invoice_rounding_item(row, Decimal("-0.25"), "SEK") is True
    assert is_supplier_invoice_rounding_item({"account_number": "3740"}, Decimal("-0.25"), "SEK") is False
    assert is_supplier_invoice_rounding_item(row, None, "SEK") is True


def figures(total: str, currency: str, **flag: bool | None) -> dict:
  return dict(supplier_invoice_display_figures({"total": Decimal(total), "currency": currency, **flag}))


class TestSupplierInvoiceDisplayFigures:
  def test_rounds_a_sek_total_to_whole_kronor_when_the_per_invoice_flag_is_on(self) -> None:
    f = figures("1234.37", "SEK", ore_rounding=True)
    assert f["exactTotal"] == Decimal("1234.37")
    assert f["toPay"] == 1234
    assert f["rounding"] == {"displayed": 1234, "rounding_delta": Decimal("-0.37"), "applies": True}

  def test_rounds_up_past_the_half_krona(self) -> None:
    f = figures("99.5", "SEK", ore_rounding=True)
    assert f["toPay"] == 100
    assert f["rounding"]["rounding_delta"] == Decimal("0.5")
    assert f["rounding"]["applies"] is True

  def test_keeps_the_exact_total_untouched_by_rounding(self) -> None:
    f = figures("1234.37", "SEK", ore_rounding=True)
    assert f["exactTotal"] == Decimal("1234.37")
    assert f["toPay"] - f["exactTotal"] == f["rounding"]["rounding_delta"]

  def test_does_not_apply_when_the_total_is_already_whole_kronor(self) -> None:
    f = figures("500", "SEK", ore_rounding=True)
    assert f["toPay"] == 500
    assert f["rounding"] == {"displayed": 500, "rounding_delta": 0, "applies": False}

  def test_resolves_a_null_flag_to_off(self) -> None:
    f = figures("1234.37", "SEK", ore_rounding=None)
    assert f["toPay"] == Decimal("1234.37")
    assert f["rounding"]["applies"] is False

  def test_resolves_an_absent_flag_to_off(self) -> None:
    f = figures("1234.37", "SEK")
    assert f["toPay"] == Decimal("1234.37")
    assert f["rounding"]["applies"] is False

  def test_is_off_when_the_flag_is_explicitly_false(self) -> None:
    f = figures("1234.37", "SEK", ore_rounding=False)
    assert f["toPay"] == Decimal("1234.37")
    assert f["rounding"]["applies"] is False

  def test_never_rounds_a_foreign_currency_total(self) -> None:
    f = figures("1234.37", "EUR", ore_rounding=True)
    assert f["toPay"] == Decimal("1234.37")
    assert f["rounding"] == {"displayed": Decimal("1234.37"), "rounding_delta": 0, "applies": False}

  def test_keeps_the_rounding_delta_strictly_under_one_krona(self) -> None:
    for ore in range(1, 100):
      total = (250 * 100 + ore) / 100
      f = figures(total, "SEK", ore_rounding=True)
      assert abs(f["rounding"]["rounding_delta"]) < 1
      assert float(f["toPay"]).is_integer()
