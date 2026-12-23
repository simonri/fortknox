"""Port of src/lib/bookkeeping/__tests__/fx-settlement.test.ts (15 cases)."""

from decimal import Decimal

import pytest
from api.bookkeeping.fx_settlement import FX_FULL_SETTLEMENT_BAND, FxSettlement, FxSettlementSide, fx_deviation_too_large, fx_settlement_outcome

BOTH = pytest.mark.parametrize("side", ["customer", "supplier"])


def read(sek: float, side: FxSettlementSide, remaining: int = 1000) -> FxSettlement:
  """1000 EUR left at 11.40 on the payment day: 11 400 kr is the remainder at the mid rate."""
  return fx_settlement_outcome(sek, 11.4, remaining, side)


class TestFxSettlementOutcome:
  @BOTH
  def test_inside_the_band_the_whole_remainder_settles(self, side: FxSettlementSide) -> None:
    assert read(11400, side) == FxSettlement("settles", Decimal(1000))
    assert read(11180, side) == FxSettlement("settles", Decimal(1000))

  @BOTH
  def test_exactly_on_the_band_still_settles_just_past_it_does_not(self, side: FxSettlementSide) -> None:
    assert read(11400 * (1 - FX_FULL_SETTLEMENT_BAND), side).outcome == "settles"
    assert read(11171, side).outcome == "partial"

  @BOTH
  def test_short_of_the_band_is_a_part_payment_of_what_the_kronor_buy(self, side: FxSettlementSide) -> None:
    assert read(5700, side) == FxSettlement("partial", Decimal(500))
    assert read(10830, side) == FxSettlement("partial", Decimal(950))

  def test_a_customer_who_paid_past_the_band_is_refused(self) -> None:
    assert read(12312, "customer") == FxSettlement("refused", Decimal(1080))

  def test_a_supplier_payment_over_the_mid_rate_is_a_card_rate_and_settles_up_to_the_limit(self) -> None:
    assert read(12312, "supplier") == FxSettlement("settles", Decimal(1000))
    assert read(12540, "supplier").outcome == "settles"
    assert read(12541, "supplier").outcome == "refused"

  @BOTH
  def test_nothing_left_to_settle_is_refused(self, side: FxSettlementSide) -> None:
    assert read(100, side, 0).outcome == "refused"

  def test_reads_a_sek_invoice_paid_from_a_foreign_account_at_rate_1(self) -> None:
    assert fx_settlement_outcome(1000, 1, 1000, "supplier") == FxSettlement("settles", Decimal(1000))
    assert fx_settlement_outcome(500, 1, 1000, "supplier") == FxSettlement("partial", Decimal(500))

  def test_keeps_four_decimals_of_a_part_payment(self) -> None:
    assert fx_settlement_outcome(1000, Decimal("11.123"), 500, "supplier").paid_in_invoice_currency == Decimal("89.9038")


class TestFxDeviationTooLarge:
  def test_is_false_up_to_and_on_the_limit_true_past_it(self) -> None:
    assert fx_deviation_too_large(1100, 1000) is False
    assert fx_deviation_too_large(900, 1000) is False
    assert fx_deviation_too_large(Decimal("1100.01"), 1000) is True
    assert fx_deviation_too_large(Decimal("899.99"), 1000) is True

  def test_counts_in_whole_ore_so_a_limit_with_no_binary_form_lands_where_numeric_puts_it(self) -> None:
    assert fx_deviation_too_large(Decimal("2161.94"), Decimal("1965.4")) is False
    assert fx_deviation_too_large(Decimal("2161.95"), Decimal("1965.4")) is True

  def test_reads_a_negative_booked_figure_by_its_size(self) -> None:
    assert fx_deviation_too_large(-950, -1000) is False
    assert fx_deviation_too_large(-800, -1000) is True
