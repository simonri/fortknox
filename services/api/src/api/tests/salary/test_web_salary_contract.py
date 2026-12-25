"""The server-side halves of two web salary libs' tests (salary.api.05): the cases that checked a client catalogue or
window against server-owned definitions, which in Fortknox live in Python.

- manual-payslip-lines.test.ts: every type the "Lägg till rad" dialog offers is one the line schema accepts, the
  tax-free reimbursements are the engine's TAX_FREE_REIMBURSEMENT_TYPES, and no offered type is one the calculation
  owns (#3185). The catalogue is read from apps/web/src/lib/salary/manual-payslip-lines.ts.
- payslip-calendar.test.ts "never disagrees with the window the engine reads": the windows the web calendar test
  expects for its runs are the ones api.salary.deviation_period.run_deviation_window computes.
"""

import re
from pathlib import Path
from typing import get_args

import pytest
from api.common.shared_types import SalaryLineItemType
from api.salary.account_mapping import TAX_FREE_REIMBURSEMENT_TYPES
from api.salary.calculated_line_items import is_calculated_line_type
from api.salary.deviation_period import run_deviation_window

WEB_LIB = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "lib" / "salary"


def stored_line_types() -> dict[str, str]:
  """Each catalogue entry's stored item type: `storedAs` for a variant, else its own key (storedLineItemType)."""
  source = (WEB_LIB / "manual-payslip-lines.ts").read_text(encoding="utf-8")
  specs = source.split("export const MANUAL_PAYSLIP_LINE_SPECS", 1)[1].split("\n};", 1)[0]
  entries = re.split(r"^  (\w+): \{", specs, flags=re.MULTILINE)[1:]
  stored = {}
  for key, spec in zip(entries[::2], entries[1::2], strict=True):
    variant = re.search(r'storedAs: "(\w+)"', spec)
    stored[key] = variant[1] if variant else key
  return stored


class TestManualPayslipLineCatalogue:
  def test_reads_the_whole_catalogue(self) -> None:
    assert len(stored_line_types()) == 20

  def test_offers_only_types_the_line_schema_accepts(self) -> None:
    accepted = set(get_args(SalaryLineItemType.__value__))
    for item_type in stored_line_types().values():
      assert item_type in accepted, item_type

  def test_tax_free_reimbursements_are_the_ones_the_engine_pays_into_net(self) -> None:
    stored = stored_line_types()
    for key in ("mileage_taxfree", "traktamente_taxfree", "traktamente_night_taxfree", "traktamente_foreign_taxfree"):
      assert stored[key] in TAX_FREE_REIMBURSEMENT_TYPES

  def test_never_offers_a_type_the_calculation_owns(self) -> None:
    for item_type in stored_line_types():
      assert is_calculated_line_type(item_type) is False, item_type


# The runs and windows of apps/web/src/lib/salary/payslip-calendar.test.ts.
CALENDAR_RUNS = [
  ({"period_year": 2026, "period_month": 9, "deviation_period_start": "2026-08-01", "deviation_period_end": "2026-08-31"}, ("2026-08-01", "2026-08-31")),
  ({"period_year": 2026, "period_month": 1, "deviation_period_start": "2025-12-01", "deviation_period_end": "2025-12-31"}, ("2025-12-01", "2025-12-31")),
  ({"period_year": 2026, "period_month": 9, "deviation_period_start": "2026-07-20", "deviation_period_end": "2026-08-19"}, ("2026-07-20", "2026-08-19")),
  ({"period_year": 2026, "period_month": 9, "deviation_period_start": None, "deviation_period_end": None}, ("2026-09-01", "2026-09-30")),
  # Half a window is no window: the engine falls back to the pay month.
  ({"period_year": 2026, "period_month": 9, "deviation_period_start": "2026-08-01", "deviation_period_end": None}, ("2026-09-01", "2026-09-30")),
  ({"period_year": 2026, "period_month": 2}, ("2026-02-01", "2026-02-28")),
]


class TestPayslipCalendarWindow:
  @pytest.mark.parametrize(("run", "window"), CALENDAR_RUNS)
  def test_the_calendar_window_is_the_window_the_engine_reads(self, run: dict[str, object], window: tuple[str, str]) -> None:
    effective = run_deviation_window(run)
    assert (effective.start, effective.end) == window

  def test_the_web_test_pins_the_same_runs(self) -> None:
    source = (WEB_LIB / "payslip-calendar.test.ts").read_text(encoding="utf-8")
    for run, _ in CALENDAR_RUNS[:5]:
      start = run["deviation_period_start"]
      if start is not None:
        assert f'deviation_period_start: "{start}"' in source
