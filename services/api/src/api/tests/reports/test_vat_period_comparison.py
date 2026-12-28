"""Port of src/lib/reports/__tests__/vat-period-comparison.test.ts: a momsperiod's sales against the previous period of the same length."""

import json
import re
from decimal import Decimal
from typing import Any

import pytest
from api.money import round_ore
from api.reports.vat_period_comparison import RATE_SHARE_SHIFT_MIN_POINTS, VAT_SANITY_FLOOR_KRONOR, compare_vat_periods

type Rutor = dict[str, Decimal]


def sales(at25: int = 0, at12: int = 0, at6: int = 0) -> Rutor:
  """A period's rutor from its taxable base per rate: ruta 05 the bases, rutor 10-12 the output VAT."""
  return {
    "ruta05": Decimal(at25 + at12 + at6),
    "ruta10": round_ore(at25 * Decimal("0.25")),
    "ruta11": round_ore(at12 * Decimal("0.12")),
    "ruta12": round_ore(at6 * Decimal("0.06")),
  }


def anomalies(current: Rutor, previous: Rutor) -> list[dict[str, Any]]:
  return compare_vat_periods(current, previous)["anomalies"]


def old_ratio_drift_pct(current: Rutor, previous: Rutor) -> Decimal:
  """The ratio the old check compared, ruta 10 / ruta 05, and the relative drift that fired above 20 %."""
  now, before = (compare_vat_periods(rutor, None)["ratios"]["output_vat_ratio_25"] for rutor in (current, previous))
  return round_ore((now - before) / before * 100)


def shares(at25: str, at12: str, at6: str) -> dict[str, Decimal]:
  return {"25": Decimal(at25), "12": Decimal(at12), "6": Decimal(at6)}


class TestASalesMixChangeAcross25And12Percent:
  """The worked example in #129."""

  SMALL, LARGE = sales(at25=100_000, at12=400_000), sales(at25=100_000, at12=900_000)

  def test_stays_quiet_in_either_direction_where_the_ruta_10_over_ruta_05_ratio_fired(self) -> None:
    # The old check: a 50 % or 100 % relative drift, far above its 20 %.
    assert old_ratio_drift_pct(self.LARGE, self.SMALL) == -50
    assert old_ratio_drift_pct(self.SMALL, self.LARGE) == 100
    assert anomalies(self.SMALL, self.LARGE) == []
    assert anomalies(self.LARGE, self.SMALL) == []

  def test_reports_each_rate_share_of_the_taxable_base_derived_from_output_vat(self) -> None:
    ratios = compare_vat_periods(self.SMALL, self.LARGE)["ratios"]
    assert ratios["rate_shares"] == {"current": shares("20", "80", "0"), "previous": shares("10", "90", "0")}
    assert ratios["previous_period_compared"] is True

  def test_keeps_the_deprecated_fields_as_they_were(self) -> None:
    ratios = compare_vat_periods(self.SMALL, self.LARGE)["ratios"]
    assert [ratios[f"output_vat_ratio_{rate}"] for rate in (25, 12, 6)] == [5, 0, 0]


class TestRateShareShift:
  def test_fires_when_lodging_is_booked_at_25_percent_instead_of_12(self) -> None:
    """One anomaly per rate that moved; ruta 05 is unchanged, so no revenue anomaly rides along."""
    up, down = anomalies(sales(at25=500_000), sales(at25=100_000, at12=400_000))
    moved = {"kind": "rate_share_shift"}
    assert up == {
      **moved,
      "rate": "25",
      "current": 100,
      "previous": 20,
      "delta_pct": 80,
      "current_base": 500_000,
      "previous_base": 100_000,
      "message": up["message"],
    }
    assert down == {
      **moved,
      "rate": "12",
      "current": 0,
      "previous": 80,
      "delta_pct": -80,
      "current_base": 0,
      "previous_base": 400_000,
      "message": down["message"],
    }
    assert up["message"].startswith("Andelen av försäljningen med 25 % moms steg från 20 % till 100 %")
    assert "ökade med 400" in up["message"]
    assert "12 % moms föll från 80 % till 0 %" in down["message"]

  def test_names_only_the_rate_that_moved_when_another_rate_grows_on_its_own(self) -> None:
    # The 12 % share halves, but its base did not move: only 25 % grew.
    found = anomalies(sales(at25=500_000, at12=500_000), sales(at12=500_000))
    assert [(a["kind"], a["rate"]) for a in found] == [("rate_share_shift", "25")]

  def test_fires_at_exactly_the_share_threshold_when_the_base_moves_enough(self) -> None:
    found = anomalies(sales(at25=325_000, at12=175_000), sales(at25=250_000, at12=250_000))
    assert [(a["rate"], a["delta_pct"]) for a in found] == [("25", RATE_SHARE_SHIFT_MIN_POINTS), ("12", -RATE_SHARE_SHIFT_MIN_POINTS)]

  def test_stays_quiet_one_step_under_the_share_threshold(self) -> None:
    assert anomalies(sales(at25=324_000, at12=176_000), sales(at25=250_000, at12=250_000)) == []

  def test_a_small_6_percent_amount_is_quiet_when_its_share_barely_moves(self) -> None:
    assert anomalies(sales(at25=400_000, at6=10_000), sales(at25=400_000)) == []

  def test_a_small_6_percent_amount_is_quiet_when_its_base_moves_less_than_the_krona_floor(self) -> None:
    # 6 % goes from 0 to 28.6 % of sales, on 12 000 kr.
    result = compare_vat_periods(sales(at25=30_000, at6=12_000), sales(at25=30_000))
    assert result["ratios"]["rate_shares"]["current"]["6"] == Decimal("28.57")
    assert result["anomalies"] == []

  def test_does_not_compare_shares_below_the_floor_but_still_reports_the_revenue_spike(self) -> None:
    found = anomalies(sales(at25=100_000), sales(at12=VAT_SANITY_FLOOR_KRONOR - 1_000))
    assert [a["kind"] for a in found] == ["revenue_spike"]


class TestRevenueDropAndSpike:
  @pytest.mark.parametrize(
    ("now", "before"),
    [pytest.param(7_000, 2_000, id="2 000 kr to 7 000 kr is not a spike"), pytest.param(0, 20_000, id="20 000 kr to 0 kr is under the floor")],
  )
  def test_is_quiet_under_the_floor(self, now: int, before: int) -> None:
    assert anomalies(sales(at25=now), sales(at25=before)) == []

  @pytest.mark.parametrize(
    ("now", "before", "kind", "delta", "opening"),
    [
      (40_000, 10_000, "revenue_spike", "300", "Försäljningen i ruta 05 steg 300 %"),
      (20_000, 60_000, "revenue_drop", "-66.67", "Försäljningen i ruta 05 föll 66,7 %"),
    ],
  )
  def test_fires_over_it(self, now: int, before: int, kind: str, delta: str, opening: str) -> None:
    [found] = anomalies(sales(at25=now), sales(at25=before))
    assert found == {"kind": kind, "current": now, "previous": before, "delta_pct": Decimal(delta), "message": found["message"]}
    assert found["message"].startswith(opening)


class TestNegativeRutorAndEmptyPeriods:
  """Credit notes exceeding sales."""

  def test_leaves_the_shares_out_when_a_rate_is_negative(self) -> None:
    result = compare_vat_periods(sales(at25=300_000, at12=-50_000), sales(at25=100_000, at12=400_000))
    assert result["ratios"]["rate_shares"]["current"] is None
    assert [a for a in result["anomalies"] if a["kind"] == "rate_share_shift"] == []
    assert not re.search("NaN|Infinity", json.dumps(result, default=str))

  def test_skips_the_revenue_comparison_when_the_previous_ruta_05_is_negative(self) -> None:
    previous = {"ruta05": Decimal(-40_000), "ruta10": Decimal(-10_000), "ruta11": Decimal(0), "ruta12": Decimal(0)}
    result = compare_vat_periods(sales(at25=100_000), previous)
    assert result["anomalies"] == []
    assert result["ratios"]["rate_shares"]["previous"] is None

  def test_an_empty_previous_period_is_compared_with_nothing_to_share(self) -> None:
    result = compare_vat_periods(sales(at25=100_000, at12=50_000), sales())
    assert result["anomalies"] == []
    assert result["ratios"]["previous_period_compared"] is True
    assert result["ratios"]["rate_shares"] == {"current": shares("66.67", "33.33", "0"), "previous": None}

  def test_an_empty_current_period_does_not_divide_by_zero(self) -> None:
    result = compare_vat_periods(sales(), sales(at25=100_000))
    assert result["ratios"]["rate_shares"]["current"] is None
    assert result["ratios"]["output_vat_ratio_25"] == 0
    assert [a["kind"] for a in result["anomalies"]] == ["revenue_drop"]

  def test_says_so_when_the_previous_period_could_not_be_read(self) -> None:
    result = compare_vat_periods(sales(at25=100_000), None)
    assert result["anomalies"] == []
    assert result["ratios"]["previous_period_compared"] is False
    assert result["ratios"]["rate_shares"]["previous"] is None
