"""The cases of src/lib/supplier-invoices/__tests__/total-first.test.ts that read the two functions the server has:
rowNetFromInvoiceTotals and isWholeKronaRoundingOf. The whole suite (31) runs on the web copy.

The TS measured with the web editor's amounts; here the moms and the payable of a single-rate invoice come from the
shared definitions those amounts use (net_vat, supplier_invoice_display_figures).
"""

from decimal import Decimal

import pytest
from api.bookkeeping.gross_split import net_vat
from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.total_first import is_whole_krona_rounding_of, row_net_from_invoice_totals


def net(total: float, vat: float | None, rate: float, reverse_charge: bool = False) -> float:
  return row_net_from_invoice_totals(total=total, vat=vat, rate=rate, reverse_charge=reverse_charge)


class TestRowNetFromInvoiceTotals:
  def test_takes_the_net_from_the_invoice_moms_leaving_the_rounding_outside_it(self) -> None:
    assert net(19, 3.75, 0.25) == 15

  def test_splits_the_total_by_the_sats_when_no_moms_is_given(self) -> None:
    assert net(125, None, 0.25) == 100
    assert net(112, None, 0.12) == 100
    assert net(19, None, 0.25) == 15.2

  def test_books_the_whole_invoice_as_the_net_under_reverse_charge_at_0_percent_and_with_zero_moms(self) -> None:
    assert net(1000, None, 0.25, reverse_charge=True) == 1000
    assert net(1000, 250, 0.25, reverse_charge=True) == 1000
    assert net(1000, None, 0) == 1000
    assert net(1000, 0, 0.25) == 1000

  def test_keeps_the_sign_of_a_credit_keyed_in_as_an_invoice(self) -> None:
    assert net(-19, -3.75, 0.25) == -15

  def test_answers_a_net_in_whole_ore(self) -> None:
    assert net(1, 0.05, 0.12) == 0.42

  def test_reads_decimals_as_the_same_amounts(self) -> None:
    assert row_net_from_invoice_totals(total=Decimal("19.00"), vat=Decimal("3.75"), rate=Decimal("0.25"), reverse_charge=False) == 15

  @pytest.mark.parametrize("rate", [0.25, 0.12, 0.06])
  def test_reproduces_every_invoice_moms_to_the_ore(self, rate: float) -> None:
    off = [ore for ore in range(1, 200_001) if net_vat(net(0, ore / 100, rate), rate) != ore / 100]
    assert off == []


class TestIsWholeKronaRoundingOf:
  def test_recognises_a_total_rounded_up_or_down_to_whole_kronor(self) -> None:
    assert is_whole_krona_rounding_of(18.75, 19, "SEK") is True
    assert is_whole_krona_rounding_of(20056.25, 20056, "SEK") is True
    assert is_whole_krona_rounding_of(-18.75, -19, "SEK") is True

  def test_rounds_half_a_krona_away_from_zero_like_the_booked_rounding(self) -> None:
    assert is_whole_krona_rounding_of(18562.5, 18563, "SEK") is True
    assert is_whole_krona_rounding_of(18562.5, 18562, "SEK") is False

  def test_is_not_rounding_when_the_rows_already_make_a_whole_total(self) -> None:
    assert is_whole_krona_rounding_of(19, 19, "SEK") is False

  def test_is_not_rounding_when_the_difference_is_anything_else(self) -> None:
    assert is_whole_krona_rounding_of(18.75, 20, "SEK") is False
    assert is_whole_krona_rounding_of(18.75, 18.8, "SEK") is False
    assert is_whole_krona_rounding_of(18.75, None, "SEK") is False

  def test_only_applies_to_sek(self) -> None:
    assert is_whole_krona_rounding_of(18.75, 19, "EUR") is False

  @pytest.mark.parametrize(("exact", "billed"), [(18.75, 19), (5289.4, 5289), (4919.06, 4919), (526.88, 527), (2904.4, 2904)])
  def test_makes_the_payable_equal_the_invoice_total_once_switched_on(self, exact: float, billed: float) -> None:
    assert is_whole_krona_rounding_of(exact, billed, "SEK") is True
    assert supplier_invoice_display_figures({"total": exact, "currency": "SEK", "ore_rounding": True})["toPay"] == billed
