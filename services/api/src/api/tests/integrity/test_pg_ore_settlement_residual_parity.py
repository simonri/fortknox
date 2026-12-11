"""Port of tests/pg/ore-settlement-residual-parity.pg.test.ts: the bands the SQL doors read beside their TypeScript
definitions, on one table of amounts.

In Accounted a band had one definition per language, because match_batch_allocate needed it inside its transaction.
In Fortknox public.ore_settlement_residual and public.fx_deviation_too_large are python_service helpers with no SQL
function (db_objects, replaced): the Python ports of the doors call api.bookkeeping.ore_rounding.ore_settlement_residual,
so that one definition is pinned here to the TS answers over the same table, recorded at the pin
(platform/tests09_values, platform_tests09_oracle.ts). The doors hand it numeric column values, so the amounts go in
as Decimal.

fxDeviationTooLarge (src/lib/bookkeeping/fx-settlement.ts) is bookkeeping.api.14's: its two cases run against the stub
api.bookkeeping.fx_settlement.fx_deviation_too_large (needs_stub) with the recorded TS answers; FX_SAME_DOCUMENT_LIMIT
is pinned now.
"""

from decimal import Decimal

import pytest
from api.bookkeeping.fx_settlement import FX_SAME_DOCUMENT_LIMIT, fx_deviation_too_large
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.money import ORE_ROUNDING_SETTLEMENT_MAX
from api.tests.parity.conftest import load_parity

VALUES = load_parity("platform/tests09_values.expected.json.gz").cases[0].result


def test_the_band_constants_are_the_pins() -> None:
  assert ORE_ROUNDING_SETTLEMENT_MAX == Decimal(str(VALUES["ORE_ROUNDING_SETTLEMENT_MAX"]))
  assert Decimal(str(FX_SAME_DOCUMENT_LIMIT)) == Decimal(str(VALUES["FX_SAME_DOCUMENT_LIMIT"]))


class TestOreSettlementResidual:
  @pytest.mark.parametrize("case", VALUES["ore"], ids=lambda c: f"owed {c['owed']}, bank {c['bank']}")
  def test_owed_bank(self, case: dict[str, object]) -> None:
    assert ore_settlement_residual(Decimal(str(case["owed"])), Decimal(str(case["bank"]))) == Decimal(str(case["residual"]))

  def test_is_strictly_under_the_band_constant_on_both_sides(self) -> None:
    edge = Decimal(100) + ORE_ROUNDING_SETTLEMENT_MAX
    assert str(edge.normalize()) == VALUES["oreEdge"]["edge"]
    over = ore_settlement_residual(Decimal(100), edge)
    under = ore_settlement_residual(edge, Decimal(100))
    assert [over, under] == [0, 0] == [VALUES["oreEdge"]["over"], VALUES["oreEdge"]["under"]]


@pytest.mark.needs_stub("api.bookkeeping.fx_settlement.fx_deviation_too_large")
class TestFxDeviationTooLarge:
  @pytest.mark.parametrize("case", VALUES["fx"], ids=lambda c: f"{c['sek']} against {c['booked']} booked")
  def test_against_booked(self, case: dict[str, object]) -> None:
    assert fx_deviation_too_large(Decimal(str(case["sek"])), Decimal(str(case["booked"]))) is case["tooLarge"]

  def test_is_the_limit_the_module_names(self) -> None:
    assert VALUES["fxLimitEdge"] is False
    assert fx_deviation_too_large(1000 * (1 + FX_SAME_DOCUMENT_LIMIT), 1000) is False
