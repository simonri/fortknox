"""Port of src/lib/forecast/__tests__/project.test.ts."""

from decimal import Decimal as D
from typing import Any, Literal

from api.reports.forecast_calendar import forecast_end, iso_week_label, start_of_iso_week
from api.reports.forecast_project import Projection, project_cash_forecast
from api.reports.forecast_types import CashFlow, ForecastWindow

TODAY = "2026-10-28"


def flow(date: str, direction: Literal["in", "out"], amount: str, reference: str | None = None) -> CashFlow:
  return {
    "date": date,
    "direction": direction,
    "amount": D(amount),
    "kind": "known",
    "source": "customer_invoice",
    "estimate": False,
    "counterparty": None,
    "reference": reference,
    "ref": None,
    "confidence": None,
  }


def project(opening: str, *flows: CashFlow, weeks: int = 13) -> Projection:
  window: ForecastWindow = {"today": TODAY, "end": forecast_end(TODAY, weeks)}
  return project_cash_forecast(window=window, weeks=weeks, opening=D(opening), flows=flows)


def shows(row: Any, **expected: Any) -> None:
  assert {key: row[key] for key in expected} == expected


class TestIsoWeeks:
  def test_labels_weeks_by_the_year_their_thursday_falls_in(self) -> None:
    days = ("2026-10-28", "2026-12-31", "2027-01-03", "2027-01-04", "2025-12-29")
    assert [iso_week_label(day) for day in days] == ["2026-W44", "2026-W53", "2026-W53", "2027-W01", "2026-W01"]

  def test_starts_on_monday_and_ends_13_weeks_later_on_a_sunday_the_current_week_first(self) -> None:
    assert start_of_iso_week(TODAY) == start_of_iso_week("2026-11-01") == "2026-10-26"
    assert forecast_end(TODAY, 13) == "2027-01-24"
    assert forecast_end(TODAY, 1) == "2026-11-01"


class TestProjectCashForecast:
  def test_adds_up_opening_in_out_closing_per_day_and_per_iso_week_ore_exact(self) -> None:
    p = project("1000.1", flow(TODAY, "in", "0.2"), flow(TODAY, "out", "0.1"), flow("2026-10-30", "out", "500"), flow("2026-11-03", "in", "250.05"))
    assert len(p.days) == 30
    assert p.days[0] == {"date": TODAY, "opening": D("1000.1"), "inflow": D("0.2"), "outflow": D("0.1"), "closing": D("1000.2"), "lowest": False}
    shows(p.days[2], date="2026-10-30", opening=D("1000.2"), outflow=500, closing=D("500.2"))
    assert len(p.weeks) == 13
    shows(p.weeks[0], iso_week="2026-W44", start="2026-10-26", end="2026-11-01", opening=D("1000.1"), inflow=D("0.2"), outflow=D("500.1"))
    shows(p.weeks[0], closing=D("500.2"), min_closing=D("500.2"))
    shows(p.weeks[1], iso_week="2026-W45", opening=D("500.2"), inflow=D("250.05"), closing=D("750.25"))
    shows(p.weeks[12], iso_week="2027-W03", end="2027-01-24", closing=D("750.25"))
    assert p.closing == D("750.25")
    # Every week chains: the next week opens where the last one closed.
    assert [w["opening"] for w in p.weeks[1:]] == [w["closing"] for w in p.weeks[:-1]]

  def test_flags_the_lowest_point_the_earliest_day_on_a_tie_in_the_day_and_the_week(self) -> None:
    p = project("100", flow("2026-11-02", "out", "300"), flow("2026-11-05", "in", "300"), flow("2026-11-20", "out", "300"))
    assert p.lowest == {"date": "2026-11-02", "closing": -200, "iso_week": "2026-W45"}
    assert [d["date"] for d in p.days if d["lowest"]] == ["2026-11-02"]
    assert [w["iso_week"] for w in p.weeks if w["lowest"]] == ["2026-W45"]
    # The week's own low is the dip inside it, not its closing.
    shows(p.weeks[1], closing=100, min_closing=-200)

  def test_projects_nothing_before_today_or_after_the_last_week_and_no_zero_flows(self) -> None:
    p = project("0", flow("2026-10-27", "in", "99"), flow("2027-01-25", "in", "99"), flow("2026-11-01", "in", "0"))
    assert (p.flows, p.closing) == ([], 0)

  def test_keeps_the_flows_inside_the_window_by_date(self) -> None:
    p = project("0", flow("2026-11-10", "in", "1", "b"), flow("2026-11-01", "in", "1", "a"), flow("2026-11-10", "out", "1", "c"))
    assert [f["reference"] for f in p.flows] == ["a", "b", "c"]

  def test_shows_fewer_than_30_days_when_the_horizon_is_one_week(self) -> None:
    p = project("5", weeks=1)
    assert [d["date"] for d in p.days] == ["2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01"]
    assert len(p.weeks) == 1
