"""src/lib/bookkeeping/__tests__/currency-utils.test.ts (a bookkeeping.api.02 row; its subject is ledger's, so ported
early by ledger.api.08). The full input grid is tests/parity/ledger/test_parity_dimensions.py."""

from decimal import Decimal

from api.currency.currency_utils import build_currency_metadata, resolve_sek_amount, resolve_sek_amount_or_null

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
