"""parse_swedish_amount against the parsers it replaced (port of src/lib/import/__tests__/swedish-amount-parity.test.ts):
what each bank's, the skattekonto's and the opening-balance sheet's own copy read, as values, since the copies themselves
were never part of Fortknox."""

from decimal import Decimal

import pytest
from api.money import parse_swedish_amount


def _read(value: str | float | Decimal) -> str | None:
  amount = parse_swedish_amount(value)
  return None if amount is None else str(amount.normalize().quantize(Decimal(1)) if amount == amount.to_integral() else amount.normalize())


class TestBankParsers:
  @pytest.mark.parametrize(
    ("value", "amount"),
    [
      ("1 234,56", "1234.56"),
      ("-1 234,56", "-1234.56"),
      ("1234,56", "1234.56"),
      ("-139,00", "-139"),
      ("400000,00", "400000"),
      ("0,00", "0"),
      ("12 345,67", "12345.67"),
      ("-12 345,67", "-12345.67"),
      ("15", "15"),
      ("-0,50", "-0.5"),
    ],
  )
  def test_reads_what_every_comma_decimal_copy_read(self, value: str, amount: str) -> None:
    assert _read(value) == amount

  @pytest.mark.parametrize(("value", "amount"), [("12 345,00", "12345"), ("1.234,56", "1234.56"), ("-1.234,56", "-1234.56"), ("99,9", "99.9")])
  def test_reads_lunars_amounts_as_before(self, value: str, amount: str) -> None:
    assert _read(value) == amount

  @pytest.mark.parametrize(("value", "amount"), [("12.34", "12.34"), ("-12.34", "-12.34"), ("1234", "1234"), ("0.5", "0.5"), ("-1000.00", "-1000")])
  def test_reads_wises_amounts_as_before(self, value: str, amount: str) -> None:
    assert _read(value) == amount

  @pytest.mark.parametrize("value", ["", "abc", "-"])
  def test_refuses_what_the_copies_read_as_no_number(self, value: str) -> None:
    assert _read(value) is None


@pytest.mark.parametrize(
  ("value", "amount"),
  [
    ("-1 234 kr", "-1234"),
    ("+2 500", "2500"),
    ("\u22121 000,50", "-1000.5"),
    ("\u20135 000", "-5000"),
    ("12 345,67 kr", "12345.67"),
    ("0", "0"),
    ("-", None),
    ("", None),
    ("Saldo", None),
  ],
)
def test_reads_the_skattekontos_amounts_as_before(value: str, amount: str | None) -> None:
  assert _read(value) == amount


@pytest.mark.parametrize(
  ("value", "amount"),
  [
    (Decimal("1234.567"), "1234.57"),
    ("1 234,56", "1234.56"),
    ("1.234", "1234"),
    ("1.234,56", "1234.56"),
    ("-15 000", "-15000"),
    ("0", "0"),
    (250, "250"),
    ("12,5", "12.5"),
  ],
)
def test_reads_the_opening_balance_sheets_amounts_as_before(value: str | Decimal, amount: str) -> None:
  assert _read(value) == amount


class TestWhereTheCopiesDisagreed:
  def test_reads_a_unicode_minus_on_every_bank(self) -> None:
    assert _read("\u2212139,00") == "-139"

  def test_reads_dot_grouped_thousands_with_a_decimal_comma(self) -> None:
    assert _read("1.234,56") == "1234.56"

  @pytest.mark.parametrize("value", ["100,00 SEK", "12,3,4"])
  def test_refuses_trailing_text_or_a_second_decimal_mark(self, value: str) -> None:
    assert _read(value) is None

  def test_rounds_every_amount_to_the_ore(self) -> None:
    assert (_read("10,075"), _read(0.1 + 0.2)) == ("10.08", "0.3")
