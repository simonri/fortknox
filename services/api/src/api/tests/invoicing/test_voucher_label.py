"""Port of src/lib/invoices/__tests__/voucher-label.test.ts (ported with its subject by purchasing.delta.03)."""

from typing import Any

import pytest
from api.invoices.voucher_label import VoucherNumber, parse_voucher_number, voucher_number_matches


class TestParseVoucherNumber:
  @pytest.mark.parametrize(
    ("text", "series", "number"),
    [
      ("A17", "A", 17),
      ("a17", "A", 17),
      ("A-17", "A", 17),
      ("A 17", "A", 17),
      (" A - 17 ", "A", 17),
      ("LÖ12", "LÖ", 12),
      ("A_IM-7", "A_IM", 7),
      # A series that ends in a digit is named with the picker's own hyphen form.
      ("SAVEQ4-12", "SAVEQ4", 12),
      ("17", None, 17),
    ],
  )
  def test_reads(self, text: str, series: str | None, number: int) -> None:
    assert parse_voucher_number(text) == VoucherNumber(series=series, number=number)

  @pytest.mark.parametrize("text", ["", "   ", "Konstaterade kundförluster", "A", "A-", "0", "A-0", "12.5", "A-17-1"])
  def test_names_no_voucher(self, text: str) -> None:
    assert parse_voucher_number(text) is None

  @pytest.mark.parametrize("text", ["²5", "½12", "A²7"])
  def test_a_series_without_separator_holds_letters_only(self, text: str) -> None:
    assert parse_voucher_number(text) is None

  def test_a_series_before_a_separator_may_hold_any_numeral(self) -> None:
    assert parse_voucher_number("A²-7") == VoucherNumber(series="A²", number=7)

  def test_reads_none_as_nothing(self) -> None:
    assert parse_voucher_number(None) is None


class TestVoucherNumberMatches:
  @pytest.mark.parametrize(
    ("wanted", "series", "number", "expected"),
    [
      ("A", "A", 17, True),
      ("A", "a", 17, True),
      ("A", "B", 17, False),
      ("A", "A", 170, False),
      # Without a series the number matches in every series.
      (None, "B", 17, True),
      (None, None, 17, True),
      (None, "B", None, False),
    ],
  )
  def test_matches_the_number_in_the_named_series_whatever_its_case(self, wanted: Any, series: str | None, number: int | None, expected: bool) -> None:
    assert voucher_number_matches(VoucherNumber(series=wanted, number=17), series, number) is expected
