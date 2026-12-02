"""Ports of the byrå cockpit aggregation tests:

- src/lib/clients/__tests__/aggregate.test.ts (19, at the f55bc8614 pin by tenancy.delta.01)
- src/lib/byra/__tests__/kpi-aggregate.test.ts (20)

daysUntilDeadline is a tax stub; while it is one, a copy of its day arithmetic (whole days from today to the due
date) stands in, as in test_byra_routes. localeCompare(..., 'sv') is the comparator the fetch layer passes (ICU
Swedish collation in Postgres); the pure cases use a plain comparator where the names sort the same either way.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.deadlines import service as deadlines
from api.teams.aggregate import (
  client_bank_switch_from,
  count_by_company,
  deadline_urgency,
  filter_client_rows,
  group_deadlines_by_company,
  pick_next_deadlines,
  sort_client_rows,
)
from api.teams.kpi import (
  FiscalPeriodLite,
  KpiRange,
  MonthBucket,
  filter_buckets_to_range,
  merge_monthly_series,
  periods_in_range,
  pick_current_period,
  resolve_period_preset,
  result_margin,
  sum_buckets,
)
from api.tests.tenancy.conftest import fake_while_stubbed


def plain_compare(a: str, b: str) -> int:
  return (a > b) - (a < b)


@pytest.fixture(autouse=True)
def days_until(monkeypatch: pytest.MonkeyPatch) -> None:
  def days(due_date: str) -> int:
    return (date.fromisoformat(due_date) - date.fromisoformat(today_iso_stockholm())).days

  fake_while_stubbed(monkeypatch, deadlines, "days_until_deadline", days, "2026-01-01")


# Same calendar the code under test counts on: the Swedish day, plus whole calendar days, so neither the runner's time
# zone nor a DST change in the window can shift the expected day.
def iso_days_from_now(days: int) -> str:
  return (date.fromisoformat(today_iso_stockholm()) + timedelta(days=days)).isoformat()


def make_row(**overrides: Any) -> dict[str, Any]:
  return {
    "companyId": "c-1",
    "name": "Alpha AB",
    "orgNumber": None,
    "clientNumber": None,
    "unbookedCount": 0,
    "inboxCount": 0,
    "nextDeadline": None,
    "lastBookedDate": None,
    **overrides,
  }


class TestCountByCompany:
  def test_counts_rows_per_company_id(self) -> None:
    counts = count_by_company([{"company_id": "a"}, {"company_id": "b"}, {"company_id": "a"}, {"company_id": "a"}])
    assert counts.get("a") == 3
    assert counts.get("b") == 1
    assert counts.get("c") is None

  def test_returns_an_empty_map_for_no_rows(self) -> None:
    assert len(count_by_company([])) == 0


class TestDeadlineUrgency:
  def test_flags_overdue_on_status_overdue(self) -> None:
    assert deadline_urgency({"due_date": iso_days_from_now(30), "status": "overdue"}) == "overdue"

  def test_flags_overdue_on_a_passed_due_date_even_before_the_cron_sweeps(self) -> None:
    assert deadline_urgency({"due_date": iso_days_from_now(-1), "status": "upcoming"}) == "overdue"

  def test_flags_action_needed_inside_the_14_day_window(self) -> None:
    assert deadline_urgency({"due_date": iso_days_from_now(14), "status": "upcoming"}) == "action_needed"
    assert deadline_urgency({"due_date": iso_days_from_now(1), "status": "in_progress"}) == "action_needed"

  def test_keeps_far_future_deadlines_as_upcoming(self) -> None:
    assert deadline_urgency({"due_date": iso_days_from_now(15), "status": "upcoming"}) == "upcoming"


class TestPickNextDeadlines:
  def test_picks_the_earliest_due_date_per_company_from_unsorted_input(self) -> None:
    nxt = pick_next_deadlines(
      [
        {"company_id": "a", "title": "Later", "due_date": iso_days_from_now(40), "tax_deadline_type": None, "status": "upcoming"},
        {"company_id": "a", "title": "Sooner", "due_date": iso_days_from_now(2), "tax_deadline_type": "vat_declaration", "status": "action_needed"},
        {"company_id": "b", "title": "Only", "due_date": iso_days_from_now(60), "tax_deadline_type": None, "status": "upcoming"},
      ]
    )
    assert nxt["a"] == {"title": "Sooner", "dueDate": iso_days_from_now(2), "taxDeadlineType": "vat_declaration", "urgency": "action_needed"}
    assert nxt["b"]["urgency"] == "upcoming"


class TestSortClientRows:
  def test_puts_overdue_deadline_companies_first_then_sorts_by_unbooked_count(self) -> None:
    rows = [
      make_row(companyId="calm", name="Calm AB", unbookedCount=50),
      make_row(
        companyId="late",
        name="Late AB",
        unbookedCount=0,
        nextDeadline={"title": "Moms", "dueDate": iso_days_from_now(-5), "taxDeadlineType": "vat_declaration", "urgency": "overdue"},
      ),
      make_row(companyId="busy", name="Busy AB", unbookedCount=120),
    ]
    assert [r["companyId"] for r in sort_client_rows(rows, plain_compare)] == ["late", "busy", "calm"]

  def test_orders_overdue_companies_by_earliest_due_date(self) -> None:
    rows = [
      make_row(
        companyId="less-late", name="A", nextDeadline={"title": "Moms", "dueDate": iso_days_from_now(-2), "taxDeadlineType": None, "urgency": "overdue"}
      ),
      make_row(
        companyId="most-late", name="B", nextDeadline={"title": "AGI", "dueDate": iso_days_from_now(-30), "taxDeadlineType": None, "urgency": "overdue"}
      ),
    ]
    assert [r["companyId"] for r in sort_client_rows(rows, plain_compare)] == ["most-late", "less-late"]

  def test_tie_breaks_by_name_so_the_list_is_stable(self) -> None:
    rows = [make_row(companyId="b", name="Beta AB", unbookedCount=3), make_row(companyId="a", name="Alfa AB", unbookedCount=3)]
    assert [r["companyId"] for r in sort_client_rows(rows, plain_compare)] == ["a", "b"]

  def test_does_not_mutate_the_input_array(self) -> None:
    rows = [make_row(companyId="x", unbookedCount=1), make_row(companyId="y", unbookedCount=9)]
    before = [r["companyId"] for r in rows]
    sort_client_rows(rows, plain_compare)
    assert [r["companyId"] for r in rows] == before


class TestFilterClientRows:
  rows = [
    make_row(companyId="a", name="Alfa Bygg AB", orgNumber="556012-5790", clientNumber="K-1042"),
    make_row(companyId="b", name="Beta Konsult AB", orgNumber="5591234567"),
  ]

  def test_returns_everything_for_an_empty_query(self) -> None:
    assert len(filter_client_rows(self.rows, "  ")) == 2

  def test_matches_case_insensitively_on_name(self) -> None:
    assert [r["companyId"] for r in filter_client_rows(self.rows, "alfa")] == ["a"]

  def test_matches_org_numbers_ignoring_separators(self) -> None:
    assert [r["companyId"] for r in filter_client_rows(self.rows, "5560125790")] == ["a"]
    assert [r["companyId"] for r in filter_client_rows(self.rows, "559123")] == ["b"]

  def test_matches_the_byras_own_customer_number_case_insensitively(self) -> None:
    assert [r["companyId"] for r in filter_client_rows(self.rows, "k-1042")] == ["a"]
    assert [r["companyId"] for r in filter_client_rows(self.rows, "1042")] == ["a"]

  def test_returns_nothing_on_a_miss(self) -> None:
    assert filter_client_rows(self.rows, "gamma") == []

  def test_trims_the_query_as_string_prototype_trim_does(self) -> None:
    """Not a TS case: JS trim strips a BOM but keeps U+001C..U+001F and U+0085, which str.strip would drop."""
    assert [r["companyId"] for r in filter_client_rows(self.rows, "\ufeffalfa\u3000")] == ["a"]
    assert filter_client_rows(self.rows, "\x1calfa") == []
    assert filter_client_rows(self.rows, "alfa\x85") == []


class TestClientBankSwitchFrom:
  base: dict[str, Any] = {"deadline": "2026-11-09", "days_left": 12, "passed": False, "urgent": True, "open_payments": 0, "uncovered": [], "pending": []}

  def test_is_none_without_a_state_and_for_a_company_that_never_had_a_bank_feed(self) -> None:
    assert client_bank_switch_from(None) is None
    assert client_bank_switch_from({**self.base, "state": "done"}) is None

  def test_reads_pending_as_byt_senast_and_stopped_once_the_deadline_has_passed(self) -> None:
    pending = [{"connection_id": "c1", "bank_name": "Swedbank"}]
    assert client_bank_switch_from({**self.base, "state": "pending", "pending": pending}) == {
      "state": "pending",
      "deadline": "2026-11-09",
      "daysLeft": 12,
      "banks": ["Swedbank"],
    }
    stopped = client_bank_switch_from({**self.base, "state": "pending", "pending": pending, "passed": True, "days_left": -1})
    assert stopped is not None
    assert (stopped["state"], stopped["banks"]) == ("stopped", ["Swedbank"])

  def test_reads_uncovered_banks_as_file_import_and_a_company_on_open_payments_as_done(self) -> None:
    uncovered = client_bank_switch_from({**self.base, "state": "uncovered", "uncovered": [{"connection_id": "c9", "bank_name": "Wise"}]})
    assert uncovered is not None
    assert (uncovered["state"], uncovered["banks"]) == ("uncovered", ["Wise"])
    done = client_bank_switch_from({**self.base, "state": "done", "open_payments": 1})
    assert done is not None
    assert (done["state"], done["banks"]) == ("done", [])


class TestGroupDeadlinesByCompany:
  """Not a TS case (groupDeadlinesByCompany had none in aggregate.test.ts): pins the order, the tie-break and the cap."""

  def test_groups_earliest_first_title_tie_break_and_cap(self) -> None:
    due = iso_days_from_now(30)
    rows = [{"company_id": "a", "title": t, "due_date": due, "tax_deadline_type": None, "status": "upcoming"} for t in ("B", "A")]
    rows.append({"company_id": "a", "title": "Z", "due_date": iso_days_from_now(20), "tax_deadline_type": None, "status": "upcoming"})
    grouped = group_deadlines_by_company(rows, plain_compare, cap=2)
    assert [d["title"] for d in grouped["a"]] == ["Z", "A"]


# ── kpi-aggregate.test.ts ────────────────────────────────────────────────────────────────────────────────────


def bucket(year: int, month0: int, income: Any = 0, expenses: Any = 0) -> MonthBucket:
  return MonthBucket(year, month0, income, expenses)


def period(id_: str, start: str, end: str, ob: str | None = None) -> FiscalPeriodLite:
  return FiscalPeriodLite(id_, "c1", start, end, ob)


def rng(from_date: str, to_date: str) -> KpiRange:
  return KpiRange(from_date, to_date)


class TestResolvePeriodPreset:
  today = date(2026, 8, 4)

  def test_resolves_month_to_the_first_of_the_current_month(self) -> None:
    assert resolve_period_preset("month", self.today)[1] == rng("2026-08-01", "2026-08-04")

  def test_resolves_quarter_to_the_quarter_start(self) -> None:
    assert resolve_period_preset("quarter", self.today)[1] == rng("2026-07-01", "2026-08-04")

  def test_resolves_ytd_to_january_1(self) -> None:
    assert resolve_period_preset("ytd", self.today)[1] == rng("2026-01-01", "2026-08-04")

  def test_resolves_12m_across_the_year_boundary(self) -> None:
    assert resolve_period_preset("12m", self.today)[1] == rng("2025-09-01", "2026-08-04")

  def test_falls_back_to_ytd_on_unknown_or_missing_input(self) -> None:
    assert resolve_period_preset("bogus", self.today)[0] == "ytd"
    assert resolve_period_preset(None, self.today)[0] == "ytd"

  def test_handles_a_january_today_for_quarter_and_12m(self) -> None:
    january = date(2026, 1, 15)
    assert resolve_period_preset("quarter", january)[1].from_date == "2026-01-01"
    assert resolve_period_preset("12m", january)[1].from_date == "2025-02-01"


class TestPickCurrentPeriod:
  fy25 = period("p25", "2025-01-01", "2025-12-31")
  fy26 = period("p26", "2026-01-01", "2026-12-31")
  fy27 = period("p27", "2027-01-01", "2027-12-31")

  def test_picks_the_period_containing_today(self) -> None:
    assert pick_current_period([self.fy25, self.fy26, self.fy27], "2026-08-04").id == "p26"  # type: ignore[union-attr]

  def test_falls_back_to_the_most_recent_past_period(self) -> None:
    assert pick_current_period([self.fy25, self.fy26], "2027-06-01").id == "p26"  # type: ignore[union-attr]

  def test_falls_back_to_the_earliest_future_period_when_all_are_ahead(self) -> None:
    assert pick_current_period([self.fy26, self.fy27], "2024-06-01").id == "p26"  # type: ignore[union-attr]

  def test_returns_none_for_no_periods(self) -> None:
    assert pick_current_period([], "2026-08-04") is None

  def test_prefers_the_latest_start_when_periods_overlap_today(self) -> None:
    short = period("pShort", "2026-07-01", "2026-12-31")
    assert pick_current_period([self.fy26, short], "2026-08-04").id == "pShort"  # type: ignore[union-attr]


class TestPeriodsInRange:
  def test_keeps_periods_overlapping_the_range_and_drops_the_rest(self) -> None:
    fy25 = period("p25", "2025-01-01", "2025-12-31")
    fy26 = period("p26", "2026-01-01", "2026-12-31")
    assert [p.id for p in periods_in_range([fy25, fy26], rng("2025-09-01", "2026-08-04"))] == ["p25", "p26"]
    assert periods_in_range([fy25], rng("2026-01-01", "2026-08-04")) == []


class TestFilterBucketsToRange:
  def test_keeps_whole_months_inside_the_range(self) -> None:
    buckets = [bucket(2025, 7), bucket(2025, 8), bucket(2026, 7), bucket(2026, 8)]
    assert filter_buckets_to_range(buckets, rng("2025-09-01", "2026-08-04")) == [bucket(2025, 8), bucket(2026, 7)]


class TestSumBucketsAndResultMargin:
  def test_sums_revenue_expenses_and_result_with_ore_rounding(self) -> None:
    sums = sum_buckets([bucket(2026, 0, 100.005, 50.004), bucket(2026, 1, 200, 25)])
    assert sums.revenue == Decimal("300.01")
    assert sums.expenses == Decimal("75.00")
    assert sums.result == Decimal("225.01")

  def test_returns_zeros_for_no_buckets(self) -> None:
    sums = sum_buckets([])
    assert (sums.revenue, sums.expenses, sums.result) == (0, 0, 0)

  def test_computes_margin_in_percent_and_nulls_out_on_zero_revenue(self) -> None:
    assert result_margin(200, 50) == 25
    assert result_margin(300, 100) == 33.33
    assert result_margin(0, -500) is None


class TestMergeMonthlySeries:
  def test_zero_fills_every_month_of_the_range_and_sums_across_companies(self) -> None:
    months = merge_monthly_series([bucket(2026, 0, 100, 40), bucket(2026, 0, 50, 10), bucket(2026, 2, 30, 5)], rng("2026-01-01", "2026-03-31"))
    assert months == [
      {"label": "Jan", "income": 150, "expenses": 50},
      {"label": "Feb", "income": 0, "expenses": 0},
      {"label": "Mar", "income": 30, "expenses": 5},
    ]

  def test_adds_a_year_suffix_when_the_range_spans_calendar_years(self) -> None:
    months = merge_monthly_series([bucket(2025, 11, 10, 0)], rng("2025-12-01", "2026-01-31"))
    assert [m["label"] for m in months] == ["Dec 25", "Jan 26"]

  def test_ignores_buckets_outside_the_range(self) -> None:
    assert merge_monthly_series([bucket(2025, 11, 999, 999)], rng("2026-01-01", "2026-01-31")) == [{"label": "Jan", "income": 0, "expenses": 0}]

  def test_returns_empty_for_an_inverted_range(self) -> None:
    assert merge_monthly_series([], rng("2026-03-01", "2026-01-31")) == []
