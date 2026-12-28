"""The projection: an opening balance and the flows, added up per day and per ISO week as opening + in - out = closing, with the lowest
point flagged (port of src/lib/forecast/project.ts). Pure: the adapters (forecast_adapters) read the sources, this only sums."""

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import NamedTuple

from api.common.dates import add_days_iso, days_between_iso
from api.money import Number, round_ore
from api.reports.forecast_calendar import iso_week_label, start_of_iso_week
from api.reports.forecast_types import CashFlow, ForecastDay, ForecastLowest, ForecastWeek, ForecastWindow

FORECAST_DAYS = 30
"""How many days the daily view shows."""


class Projection(NamedTuple):
  days: list[ForecastDay]
  weeks: list[ForecastWeek]
  lowest: ForecastLowest
  closing: Decimal
  flows: list[CashFlow]
  """The flows inside the window, by date (ties keep their input order)."""


def project_cash_forecast(*, window: ForecastWindow, weeks: int, opening: Number, flows: Iterable[CashFlow]) -> Projection:
  today, end = window["today"], window["end"]
  inside = sorted((f for f in flows if today <= f["date"] <= end and f["amount"] > 0), key=lambda f: f["date"])
  moved: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
  for flow in inside:
    moved[flow["direction"], flow["date"]] += round_ore(flow["amount"])

  # Every day from today through the last day of the last week.
  days: list[ForecastDay] = []
  balance = round_ore(opening)
  for offset in range(int(days_between_iso(today, end)) + 1):
    date = add_days_iso(today, offset)
    day: ForecastDay = {"date": date, "opening": balance, "inflow": moved["in", date], "outflow": moved["out", date], "closing": balance, "lowest": False}
    balance = day["closing"] = day["opening"] + day["inflow"] - day["outflow"]
    days.append(day)

  lowest = min(days, key=lambda d: d["closing"])
  lowest["lowest"] = True
  lowest_week = iso_week_label(lowest["date"])

  week_rows: list[ForecastWeek] = []
  for week in range(weeks):
    start = add_days_iso(start_of_iso_week(today), 7 * week)
    sunday = add_days_iso(start, 6)
    in_week = [d for d in days if start <= d["date"] <= sunday]
    iso_week = iso_week_label(start)
    week_rows.append(
      {
        "iso_week": iso_week,
        "start": start,
        "end": sunday,
        "opening": in_week[0]["opening"],
        "inflow": sum((d["inflow"] for d in in_week), Decimal(0)),
        "outflow": sum((d["outflow"] for d in in_week), Decimal(0)),
        "closing": in_week[-1]["closing"],
        "min_closing": min(d["closing"] for d in in_week),
        "lowest": iso_week == lowest_week,
      }
    )

  return Projection(
    days=days[:FORECAST_DAYS],
    weeks=week_rows,
    lowest={"date": lowest["date"], "closing": lowest["closing"], "iso_week": lowest_week},
    closing=balance,
    flows=inside,
  )
