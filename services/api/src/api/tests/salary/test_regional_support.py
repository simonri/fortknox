"""Port of src/lib/salary/__tests__/regional-support.test.ts (8 cases). Regionalt stöd (PH 208): lag (2001:1170) 2 §,
Skatteverket kontroller S_106/S_108/S_109 and B_002. 10 % of the underlag, at most 7 100 kr per redovisningsperiod; only
rows above the ålderspensionsavgift form underlag."""

from typing import Any

from api.salary.declared_avgifter import declared_avgifter_for_run
from api.salary.regional_support import (
  REGIONAL_SUPPORT_MAX_PER_PERIOD,
  RegionalSupport,
  compute_regional_support,
  regional_support_enabled,
  regional_support_for_run,
)

ON = {"avgifterTotal": 0.3142, "salary_regional_support": True}


def row(**over: Any) -> dict[str, Any]:
  return {"basis": 30000, "rate": 0.3142, "category": "standard", "overrideAmount": None, **over}


def run_row(**over: Any) -> dict[str, Any]:
  return {"avgifter_basis": 30000, "avgifter_rate": 0.3142, "avgifter_category": "standard", **over}


class TestComputeRegionalSupport:
  def test_deducts_10_percent_of_the_underlag_oretal_dropped(self) -> None:
    assert compute_regional_support([row(basis=30000), row(basis=12345.67)]) == RegionalSupport(underlag=42345, deduction=4234)

  def test_caps_the_avdrag_at_7_100_kr_per_period_but_declares_the_whole_underlag(self) -> None:
    support = compute_regional_support([row(basis=50000), row(basis=40000)])
    assert support == RegionalSupport(underlag=90000, deduction=REGIONAL_SUPPORT_MAX_PER_PERIOD)
    assert REGIONAL_SUPPORT_MAX_PER_PERIOD == 7100

  def test_counts_youth_rate_rows(self) -> None:
    """B_002 allows full-rate plus youth underlag."""
    assert compute_regional_support([row(basis=20000, rate=0.2081, category="youth")]) == RegionalSupport(underlag=20000, deduction=2000)

  def test_leaves_out_rows_where_only_alderspensionsavgift_is_paid(self) -> None:
    """67+ at the start of the year."""
    support = compute_regional_support(
      [
        row(basis=30000),
        row(basis=25000, rate=0.1021, category="reduced_65plus"),
        # Legacy row without a category: resolved by rate, like the AGI does.
        row(basis=25000, rate=0.1021, category=None),
      ]
    )
    assert support == RegionalSupport(underlag=30000, deduction=3000)

  def test_leaves_out_rows_with_no_avgift_and_rows_with_a_manual_avgift(self) -> None:
    rows = [row(basis=30000, rate=0, category="exempt"), row(basis=0), row(basis=30000, overrideAmount=6426), row(basis=-5000)]
    assert compute_regional_support(rows) is None

  def test_is_none_when_nothing_qualifies_so_hu_carries_neither_field(self) -> None:
    """S_106/S_108."""
    assert compute_regional_support([]) is None
    # 9 kr underlag gives a 0 kr avdrag: nothing to declare.
    assert compute_regional_support([row(basis=9)]) is None


class TestRegionalSupportForRun:
  def test_is_off_unless_the_run_snapshot_says_so(self) -> None:
    assert regional_support_enabled(None) is False
    assert regional_support_enabled({"avgifterTotal": 0.3142}) is False
    assert regional_support_enabled({"salary_regional_support": "true"}) is False
    assert regional_support_for_run([run_row()], {"avgifterTotal": 0.3142}) is None
    assert regional_support_for_run([run_row()], ON) == RegionalSupport(underlag=30000, deduction=3000)

  def test_reads_the_rows_fk487_reads_no_borttag_tombstones_no_f_skatt_payees(self) -> None:
    rows = [run_row(), run_row(removed_from_agi=True), run_row(employee={"f_skatt_status": "f_skatt"})]
    assert regional_support_for_run(rows, ON) == RegionalSupport(underlag=30000, deduction=3000)
    # The declared underlag of the same rows is the same 30 000.
    assert declared_avgifter_for_run(rows, ON).total_underlag == 30000
