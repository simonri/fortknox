"""Port of src/lib/bookkeeping/__tests__/fiscal-year-gaps.test.ts (4 cases) for api.bookkeeping.fiscal_year_gaps (the
web copy runs the same cases in apps/web/src/lib/bookkeeping/fiscal-year-gaps.test.ts)."""

import re

from api.bookkeeping.fiscal_year_gaps import describe_fiscal_year_gap, find_fiscal_year_gaps


def p(id_: str, start: str, end: str) -> dict[str, str]:
  return {"id": id_, "name": f"Räkenskapsår {start[:4]}", "period_start": start, "period_end": end}


def test_finds_a_missing_calendar_year_between_two_periods_regardless_of_input_order() -> None:
  gaps = find_fiscal_year_gaps([p("c", "2026-01-01", "2026-12-31"), p("a", "2024-01-01", "2024-12-31")])
  assert len(gaps) == 1
  assert (gaps[0]["missing_from"], gaps[0]["missing_to"]) == ("2025-01-01", "2025-12-31")
  assert gaps[0]["after"]["id"] == "a"
  assert gaps[0]["before"]["id"] == "c"


def test_reports_nothing_for_adjacent_periods_broken_years_included_and_for_a_single_period() -> None:
  assert find_fiscal_year_gaps([p("a", "2024-07-01", "2025-06-30"), p("b", "2025-07-01", "2026-06-30")]) == []
  assert find_fiscal_year_gaps([p("a", "2024-01-01", "2024-12-31")]) == []
  assert find_fiscal_year_gaps([]) == []


def test_ignores_overlaps_and_finds_every_hole_in_a_longer_chain() -> None:
  gaps = find_fiscal_year_gaps(
    [
      p("a", "2021-01-01", "2021-12-31"),
      p("b", "2021-06-01", "2022-05-31"),
      p("c", "2024-01-01", "2024-12-31"),
      p("d", "2027-01-01", "2027-12-31"),
    ]
  )
  assert [(g["missing_from"], g["missing_to"]) for g in gaps] == [("2022-06-01", "2023-12-31"), ("2025-01-01", "2026-12-31")]


def test_describes_a_gap_in_swedish_with_both_neighbours_named() -> None:
  (gap,) = find_fiscal_year_gaps([p("a", "2024-01-01", "2024-12-31"), p("c", "2026-01-01", "2026-12-31")])
  assert re.search(r"2025-01-01 till 2025-12-31 \(mellan Räkenskapsår 2024 och Räkenskapsår 2026\)", describe_fiscal_year_gap(gap))
