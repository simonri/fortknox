"""Port of src/lib/bookkeeping/__tests__/ore-rounding.test.ts (6 cases)."""

from decimal import Decimal

from api.bookkeeping.ore_rounding import ore_rounding_line, ore_settlement_residual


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
