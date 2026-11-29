"""Port of src/lib/salary/__tests__/declared-avgifter.test.ts (13 cases): Skatteverket's per-sats arbetsgivaravgifter on
whole-krona underlag. The whole input space is pinned by the parity fixtures (tests/parity/salary/declared_avgifter_*)."""

import math
from typing import Any

from api.salary.declared_avgifter import (
  DeclaredAvgifterParams,
  compute_declared_avgifter,
  compute_declared_avgifter_with_overrides,
  declared_avgifter_by_category,
  reporting_category,
  resolve_declared_avgifter_params,
)

PARAMS = DeclaredAvgifterParams(standard_rate=0.3142, youth_cap=25000, vaxa_cap=35000)


def _row(basis: float, rate: float, category: str | None, **extra: Any) -> dict[str, Any]:
  return {"basis": basis, "rate": rate, "category": category, **extra}


class TestComputeDeclaredAvgifter:
  def test_reproduces_skatteverket_per_sats_on_whole_krona_underlag_sums_not_per_employee_ore_sums(self) -> None:
    # 4 hourly employees at 30 000,99 kr: per-employee öre math gives 4 x 9 426,31 = 37 705,24 -> 37 705, but
    # Skatteverket declares 30 000 per IU and computes trunc(120 000 x 31,42 %) = 37 704.
    rows = [_row(30000.99, 0.3142, "standard") for _ in range(4)]
    declared = compute_declared_avgifter(rows, PARAMS)
    assert declared.total_underlag == 120000
    assert declared.total_amount == 37704

  def test_splits_a_youth_above_the_monthly_cap_between_the_reduced_and_full_sats(self) -> None:
    # trunc(25 000 x 20,81 %) = 5 202 + trunc(5 000 x 31,42 %) = 1 571.
    declared = compute_declared_avgifter([_row(30000, 0.2081, "youth")], PARAMS)
    assert declared.total_amount == 5202 + 1571
    by_category = declared_avgifter_by_category(declared)
    assert by_category["youth"] == {"basis": 25000, "amount": 5202}
    assert by_category["standard"] == {"basis": 5000, "amount": 1571}

  def test_splits_vaxa_stod_above_the_cap_and_reports_both_parts_under_standard(self) -> None:
    # trunc(35 000 x 10,21 %) = 3 573 + trunc(5 000 x 31,42 %) = 1 571; växa-stöd has no own AGI category.
    declared = compute_declared_avgifter([_row(40000, 0.1021, "vaxa_stod")], PARAMS)
    assert declared.total_amount == 3573 + 1571
    assert declared_avgifter_by_category(declared) == {"standard": {"basis": 40000, "amount": 5144}}

  def test_caps_a_legacy_null_category_row_that_the_rate_heuristic_classifies_as_youth(self) -> None:
    declared = compute_declared_avgifter([_row(30000, 0.2081, None)], PARAMS)
    assert declared.total_amount == 5202 + 1571

  def test_applies_no_cap_split_when_the_cap_is_null_or_the_category_is_uncapped(self) -> None:
    no_caps = compute_declared_avgifter([_row(30000, 0.2081, "youth")], DeclaredAvgifterParams(standard_rate=0.3142, youth_cap=None, vaxa_cap=None))
    assert no_caps.total_amount == math.trunc((30000 * 2081) / 10000)

    reduced = compute_declared_avgifter([_row(20000.5, 0.1021, "reduced_65plus")], PARAMS)
    assert reduced.total_underlag == 20000
    assert reduced.total_amount == 2042
    assert declared_avgifter_by_category(reduced) == {"reduced65plus": {"basis": 20000, "amount": 2042}}

  def test_skips_f_skatt_exempt_rows_zero_basis_or_zero_rate(self) -> None:
    declared = compute_declared_avgifter([_row(0, 0.3142, "standard"), _row(15000, 0, "exempt"), _row(10000, 0.3142, "standard")], PARAMS)
    assert declared.total_underlag == 10000
    assert declared.total_amount == 3142

  def test_always_cross_foots_the_category_breakdown_sums_exactly_to_the_total(self) -> None:
    declared = compute_declared_avgifter(
      [
        _row(30000.99, 0.3142, "standard"),
        _row(28000.45, 0.2081, "youth"),
        _row(12345.67, 0.1021, "reduced_65plus"),
        _row(41000.01, 0.1021, "vaxa_stod"),
      ],
      PARAMS,
    )
    by_category = declared_avgifter_by_category(declared)
    assert sum(c["amount"] for c in by_category.values()) == declared.total_amount
    assert sum(c["basis"] for c in by_category.values()) == declared.total_underlag
    assert float(declared.total_amount).is_integer()
    assert float(declared.total_underlag).is_integer()


class TestComputeDeclaredAvgifterWithOverrides:
  def test_keeps_colleagues_skv_exact_when_one_employee_carries_an_amount_override(self) -> None:
    # The colleagues still declare trunc(60 000 x 31,42 %) = 18 852; total = 18 852 + 7 855.
    declared = compute_declared_avgifter_with_overrides(
      [_row(51158, 0.3142, "standard", overrideAmount=7855), _row(30000.99, 0.3142, "standard"), _row(30000.99, 0.3142, "standard")],
      PARAMS,
    )
    assert declared.total_amount == 18852 + 7855
    assert sum(c["amount"] for c in declared.by_category.values()) == declared.total_amount

  def test_degenerates_to_the_pure_underlag_computation_when_nothing_is_overridden(self) -> None:
    rows = [_row(30000.99, 0.3142, "standard"), _row(28000, 0.2081, "youth")]
    hybrid = compute_declared_avgifter_with_overrides(rows, PARAMS)
    pure = compute_declared_avgifter(rows, PARAMS)
    assert hybrid.total_amount == pure.total_amount
    assert hybrid.total_underlag == pure.total_underlag

  def test_truncates_override_amounts_per_category_and_cross_foots(self) -> None:
    declared = compute_declared_avgifter_with_overrides([_row(51158, 0.3142, "standard", overrideAmount=16075.9)], PARAMS)
    assert declared.total_amount == 16075
    assert declared.by_category["standard"]["amount"] == 16075
    assert declared.by_category["standard"]["basis"] == 51158


class TestReportingCategory:
  def test_maps_db_categories_and_falls_back_to_the_rate_heuristic_for_legacy_nulls(self) -> None:
    assert reporting_category(0.3142, "standard") == "standard"
    assert reporting_category(0.1021, "reduced_65plus") == "reduced65plus"
    assert reporting_category(0.1021, "vaxa_stod") == "standard"
    assert reporting_category(0.2081, "youth") == "youth"
    assert reporting_category(0.3142, None) == "standard"
    assert reporting_category(0.1021, None) == "reduced65plus"
    assert reporting_category(0.2081, None) == "youth"


class TestResolveDeclaredAvgifterParams:
  def test_reads_the_frozen_payroll_config_snapshot(self) -> None:
    assert resolve_declared_avgifter_params({"avgifterTotal": 0.3142, "avgifterYouthSalaryCap": 25000, "avgifterVaxaStodCap": 35000}) == PARAMS

  def test_falls_back_to_the_statutory_31_42_percent_and_no_caps_for_legacy_runs(self) -> None:
    legacy = DeclaredAvgifterParams(standard_rate=0.3142, youth_cap=None, vaxa_cap=None)
    assert resolve_declared_avgifter_params(None) == legacy
    assert resolve_declared_avgifter_params({"avgifterYouthSalaryCap": "bogus"}) == legacy
