"""Port of src/lib/bookkeeping/__tests__/ore-rounding.test.ts (10 cases at f55bc8614). fxDifferenceLine and
bookedOreRounding are head names, reached through the module while ore-rounding.ts is behind the pin."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import ore_rounding
from api.bookkeeping.ore_rounding import ore_rounding_line, ore_settlement_residual
from api.money import js_round2
from api.tests.port_manifest import behind_pin

ORE_ROUNDING_HEAD = behind_pin("files", "src/lib/bookkeeping/ore-rounding.ts", "fxDifferenceLine and bookedOreRounding")


class TestOreSettlementResidual:
  def test_is_owed_minus_bank_inside_the_one_krona_band(self) -> None:
    assert ore_settlement_residual(Decimal("1234.56"), 1234) == Decimal("0.56")
    assert ore_settlement_residual(Decimal("1234.56"), 1235) == Decimal("-0.44")
    assert ore_settlement_residual(Decimal("1000.99"), 1000) == Decimal("0.99")

  def test_is_0_for_an_exact_settlement_and_for_a_krona_or_more(self) -> None:
    assert ore_settlement_residual(Decimal("1234.56"), Decimal("1234.56")) == 0
    assert ore_settlement_residual(1001, 1000) == 0
    assert ore_settlement_residual(1000, 1001) == 0
    assert ore_settlement_residual(Decimal("1234.56"), 1200) == 0

  def test_ignores_float_drift_below_half_an_ore(self) -> None:
    assert ore_settlement_residual(0.1 + 0.2, Decimal("0.3")) == 0


class TestOreRoundingLine:
  def test_customer_paid_short_forlust_debit_3740(self) -> None:
    assert ore_rounding_line(Decimal("0.56"), "customer") == {
      "account_number": "3740",
      "debit_amount": Decimal("0.56"),
      "credit_amount": 0,
      "line_description": "Öresavrundning",
    }

  def test_customer_paid_over_vinst_credit_3740(self) -> None:
    assert ore_rounding_line(Decimal("-0.44"), "customer") == {
      "account_number": "3740",
      "debit_amount": 0,
      "credit_amount": Decimal("0.44"),
      "line_description": "Öresavrundning",
    }

  def test_supplier_paid_short_vinst_credit_3740_paid_over_forlust_debit_3740(self) -> None:
    short = ore_rounding_line(Decimal("0.44"), "supplier")
    assert (short["debit_amount"], short["credit_amount"]) == (0, Decimal("0.44"))
    over = ore_rounding_line(Decimal("-0.44"), "supplier")
    assert (over["debit_amount"], over["credit_amount"]) == (Decimal("0.44"), 0)


# Parity: the kursdiff leg was hand-built in six generators (invoice and supplier-invoice payments, the payment plan,
# the payment dialog proposal, the currency revaluation and the batch preview). The old inline builder is the
# reference; fxDifferenceLine must give the same line for realistic differences (an amount converted at two rates) of
# both signs.
def old_leg(exchange_rate_difference: float) -> dict[str, Any]:
  if exchange_rate_difference > 0:
    return {
      "account_number": "3960",
      "debit_amount": Decimal(0),
      "credit_amount": js_round2(exchange_rate_difference),
      "line_description": "Valutakursvinst",
    }
  return {
    "account_number": "7960",
    "debit_amount": js_round2(abs(exchange_rate_difference)),
    "credit_amount": Decimal(0),
    "line_description": "Valutakursförlust",
  }


class TestFxDifferenceLine:
  @ORE_ROUNDING_HEAD
  def test_gives_the_same_leg_as_the_old_inline_builder(self) -> None:
    fx_difference_line = ore_rounding.fx_difference_line  # type: ignore[attr-defined]
    booked = 1.0
    while booked < 3000:
      for booked_rate, paid_rate in ((11.2345, 11.2346), (10.98765, 10.9), (0.9876, 0.99), (9.87654, 9.8)):
        difference = booked * paid_rate - booked * booked_rate
        assert fx_difference_line(difference) == old_leg(difference)
        assert fx_difference_line(-difference) == old_leg(-difference)
      booked += 13.37

  @ORE_ROUNDING_HEAD
  def test_takes_the_revaluation_texts(self) -> None:
    fx_difference_line = ore_rounding.fx_difference_line  # type: ignore[attr-defined]
    texts = {"gain": "Orealiserade valutakursvinster", "loss": "Orealiserade valutakursförluster"}
    gain = fx_difference_line(12.345, texts)
    assert (gain["account_number"], gain["credit_amount"], gain["line_description"]) == (ore_rounding.FX_GAIN_ACCOUNT, Decimal("12.35"), texts["gain"])  # type: ignore[attr-defined]
    loss = fx_difference_line(-0.5, texts)
    assert (loss["account_number"], loss["debit_amount"], loss["line_description"]) == (ore_rounding.FX_LOSS_ACCOUNT, Decimal("0.5"), texts["loss"])  # type: ignore[attr-defined]


class TestBookedOreRounding:
  @ORE_ROUNDING_HEAD
  def test_the_ore_the_issue_verifikat_booked_remaining_less_what_1510_carries(self) -> None:
    booked_ore_rounding = ore_rounding.booked_ore_rounding  # type: ignore[attr-defined]
    assert booked_ore_rounding(17176.25, 17176) == Decimal("0.25")
    assert booked_ore_rounding(3063.75, 3064) == Decimal("-0.25")

  @ORE_ROUNDING_HEAD
  @pytest.mark.parametrize("carried", [17176.25, None, 17175], ids=["carries-the-remainder", "ledger-cannot-say", "a-krona-or-more"])
  def test_none_when_1510_carries_the_remainder_the_ledger_cannot_say_or_the_gap_is_a_krona_or_more(self, carried: float | None) -> None:
    # The TS's null and undefined are one Python None.
    assert ore_rounding.booked_ore_rounding(17176.25, carried) == 0  # type: ignore[attr-defined]
