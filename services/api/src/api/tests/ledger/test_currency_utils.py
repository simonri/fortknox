"""src/lib/bookkeeping/__tests__/currency-utils.test.ts (a bookkeeping.api.02 row; its subject is ledger's, so ported
early by ledger.api.08). The full input grid is tests/parity/ledger/test_parity_dimensions.py."""

from decimal import Decimal

import math

from api.currency.currency_utils import (
  build_currency_metadata,
  is_kronor_currency,
  is_ledger_currency,
  resolve_sek_amount,
  resolve_sek_amount_or_null,
  sek_of_foreign,
)

D = Decimal


class TestResolveSekAmountOrNull:
  """The strict ladder: booking code answers "no SEK value can be established" with None."""

  def test_returns_amount_as_is_for_sek_currency(self) -> None:
    assert resolve_sek_amount_or_null(1000, None, "SEK", None) == 1000

  def test_returns_amount_as_is_when_currency_is_null(self) -> None:
    assert resolve_sek_amount_or_null(1000, None, None, None) == 1000

  def test_returns_amount_as_is_when_currency_is_undefined(self) -> None:
    assert resolve_sek_amount_or_null(1000, None, None, None) == 1000

  def test_returns_amount_sek_when_populated_for_foreign_currency(self) -> None:
    assert resolve_sek_amount_or_null(100, 1150, "EUR", D("11.5")) == 1150

  def test_rounds_amount_sek_to_ore(self) -> None:
    assert resolve_sek_amount_or_null(100, D("1150.456"), "EUR", D("11.5")) == D("1150.46")

  def test_computes_via_exchange_rate_when_amount_sek_is_null(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "EUR", D("11.5")) == 1150

  def test_rounds_the_computed_amount_to_ore(self) -> None:
    # 100.33 * 11.5 = 1153.795 -> 1153.8
    assert resolve_sek_amount_or_null(D("100.33"), None, "EUR", D("11.5")) == D("1153.8")

  def test_prefers_amount_sek_over_exchange_rate_computation(self) -> None:
    assert resolve_sek_amount_or_null(100, 1200, "EUR", D("11.5")) == 1200

  def test_handles_negative_amounts(self) -> None:
    assert resolve_sek_amount_or_null(-100, None, "EUR", D("11.5")) == -1150

  def test_handles_zero_amount(self) -> None:
    assert resolve_sek_amount_or_null(0, None, "EUR", D("11.5")) == 0

  def test_returns_null_when_a_foreign_amount_has_neither_amount_sek_nor_exchange_rate(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "EUR", None) is None

  def test_returns_null_when_exchange_rate_is_0(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "EUR", 0) is None

  def test_returns_null_when_exchange_rate_is_negative(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "EUR", D("-11.5")) is None

  def test_returns_null_when_exchange_rate_is_undefined(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "EUR", None) is None

  def test_never_returns_null_for_sek_whatever_the_rate_looks_like(self) -> None:
    assert resolve_sek_amount_or_null(100, None, "SEK", None) == 100
    assert resolve_sek_amount_or_null(100, None, "SEK", 0) == 100


class TestResolveSekAmount:
  """The lenient wrapper, kept for read-only callers over legacy pre-FX rows."""

  def test_returns_amount_as_is_for_sek_currency(self) -> None:
    assert resolve_sek_amount(1000, None, "SEK", None) == 1000

  def test_returns_amount_as_is_when_currency_is_null(self) -> None:
    assert resolve_sek_amount(1000, None, None, None) == 1000

  def test_returns_amount_as_is_when_currency_is_undefined(self) -> None:
    assert resolve_sek_amount(1000, None, None, None) == 1000

  def test_returns_amount_sek_when_populated_for_foreign_currency(self) -> None:
    assert resolve_sek_amount(100, 1150, "EUR", D("11.5")) == 1150

  def test_rounds_amount_sek_to_2_decimals(self) -> None:
    assert resolve_sek_amount(100, D("1150.456"), "EUR", D("11.5")) == D("1150.46")

  def test_computes_via_exchange_rate_when_amount_sek_is_null(self) -> None:
    assert resolve_sek_amount(100, None, "EUR", D("11.5")) == 1150

  def test_rounds_computed_amount_to_2_decimals(self) -> None:
    assert resolve_sek_amount(D("100.33"), None, "EUR", D("11.5")) == D("1153.8")

  def test_falls_back_to_original_amount_when_both_are_null_legacy_readers_only(self) -> None:
    assert resolve_sek_amount(100, None, "EUR", None) == 100
    assert resolve_sek_amount_or_null(100, None, "EUR", None) is None

  def test_falls_back_when_exchange_rate_is_0_legacy_readers_only(self) -> None:
    assert resolve_sek_amount(100, None, "EUR", 0) == 100
    assert resolve_sek_amount_or_null(100, None, "EUR", 0) is None

  def test_delegates_every_resolvable_case_to_resolve_sek_amount_or_null(self) -> None:
    cases = [
      (1000, None, "SEK", None),
      (1000, None, None, None),
      (100, 1150, "EUR", D("11.5")),
      (100, D("1150.456"), "EUR", D("11.5")),
      (D("100.33"), None, "EUR", D("11.5")),
      (-100, None, "EUR", D("11.5")),
      (0, None, "EUR", D("11.5")),
      (100, 1200, "EUR", D("11.5")),
    ]
    for amount, amount_sek, currency, rate in cases:
      assert resolve_sek_amount(amount, amount_sek, currency, rate) == resolve_sek_amount_or_null(amount, amount_sek, currency, rate)

  def test_handles_negative_amounts_correctly(self) -> None:
    assert resolve_sek_amount(-100, None, "EUR", D("11.5")) == -1150

  def test_prefers_amount_sek_over_exchange_rate_computation(self) -> None:
    assert resolve_sek_amount(100, 1200, "EUR", D("11.5")) == 1200

  def test_handles_zero_amount(self) -> None:
    assert resolve_sek_amount(0, None, "EUR", D("11.5")) == 0


class TestBuildCurrencyMetadata:
  def test_returns_empty_object_for_sek(self) -> None:
    assert build_currency_metadata("SEK", 1000, None) == {}

  def test_returns_empty_object_for_null_currency(self) -> None:
    assert build_currency_metadata(None, 1000, None) == {}

  def test_returns_empty_object_for_undefined_currency(self) -> None:
    assert build_currency_metadata(None, 1000, None) == {}

  def test_returns_currency_metadata_for_foreign_currency(self) -> None:
    assert build_currency_metadata("EUR", 100, D("11.5")) == {"currency": "EUR", "amount_in_currency": 100, "exchange_rate": D("11.5")}

  def test_omits_amount_in_currency_when_null(self) -> None:
    assert build_currency_metadata("EUR", None, D("11.5")) == {"currency": "EUR", "exchange_rate": D("11.5")}

  def test_omits_exchange_rate_when_null(self) -> None:
    assert build_currency_metadata("EUR", 100, None) == {"currency": "EUR", "amount_in_currency": 100}

  def test_omits_exchange_rate_when_0(self) -> None:
    assert build_currency_metadata("EUR", 100, 0) == {"currency": "EUR", "amount_in_currency": 100}


class TestSekOfForeign:
  def test_converts_an_amount_and_handles_zero(self) -> None:
    assert sek_of_foreign(100, D("11.42")) == 1142
    assert sek_of_foreign(0, D("11.42")) == 0

  def test_rounds_the_product_to_whole_ore(self) -> None:
    # The *_sek twins are stored in unscaled numeric columns: a raw product stores (and books) a fraction of an öre.
    assert sek_of_foreign(D("1000.1"), D("11.2345")) == D("11235.62")
    assert sek_of_foreign(D("0.1"), 3) == D("0.3")

  def test_rounds_an_exact_half_ore_away_from_zero_on_the_decimals_and_not_the_binary(self) -> None:
    assert sek_of_foreign(D("1.005"), 1) == D("1.01")
    assert sek_of_foreign(D("10.075"), 1) == D("10.08")
    assert sek_of_foreign(30, D("10.9455")) == D("328.37")
    assert sek_of_foreign(D("33.33"), D("11.5")) == D("383.3")

  def test_keeps_the_sign_outside_the_magnitude(self) -> None:
    assert sek_of_foreign(-56650, D("11.1465")) == D("-631449.23")
    assert sek_of_foreign(D("-1.005"), 1) == D("-1.01")

  def test_a_negative_under_half_an_ore_is_a_plain_0_never_minus_0(self) -> None:
    result = sek_of_foreign(D("-0.001"), 1)
    assert result == 0
    assert not result.is_signed()

  def test_stays_nan_on_a_value_it_cannot_read(self) -> None:
    assert sek_of_foreign(math.nan, D("11.3")).is_nan()
    assert sek_of_foreign(10, math.inf).is_nan()


class TestIsKronorCurrency:
  def test_kronor_is_sek_in_any_case_or_no_code_at_all(self) -> None:
    assert is_kronor_currency("SEK")
    assert is_kronor_currency("sek")
    assert is_kronor_currency(None)
    assert is_kronor_currency("")
    assert not is_kronor_currency("EUR")

  def test_agrees_with_the_first_step_of_the_conversion_ladder(self) -> None:
    for code in ("SEK", None, "EUR", "USD"):
      assert is_kronor_currency(code) == (resolve_sek_amount_or_null(10, None, code, None) == 10)


class TestIsLedgerCurrency:
  def test_kronor_or_no_currency_is_the_ledger_currency_anything_else_is_foreign(self) -> None:
    assert is_ledger_currency("SEK")
    assert is_ledger_currency(None)
    assert not is_ledger_currency("EUR")
    assert not is_ledger_currency("USD")
