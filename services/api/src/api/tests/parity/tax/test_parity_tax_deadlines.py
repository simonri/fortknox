"""The tax deadline schedule, the repair's detection and the calendar feed against Accounted, recorded by
docs/port/tools/parity/record_tax_api01.py (parity:tax_api01_oracle.ts).

- deadline_configs: every config's type, title template, description, priority, linked report and banking-day flag.
- deadline_schedule: every generated instance and its linked report period for 444 settings (all four forms, recorded
  räkenskapsår of 1 to 18 months with gaps and mid-month starts, notices, employer evidence, EU trade) over 2 or 3 years.
- deadline_detection: the expected keys, the settled helårsmoms periods, whether the company misses a row or holds a stale
  one, and the räkenskapsår and AGI payment helpers for 400 settings on days from January 2026 to May 2027.
- calendar_feed: the ICS text byte for byte (DTSTAMP aside).
- runes: the ics package's character splitting.
"""

import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.common.runes import runes
from api.tax import deadline_config, deadline_generator
from api.tax.ics_generator import generate_calendar_feed


def _settings(row: dict[str, Any]) -> deadline_config.CompanySettingsForDeadlines:
  settings = deadline_generator.to_deadline_settings(row)
  if "helarsmoms_settled" in row:
    settings["helarsmoms_settled"] = row["helarsmoms_settled"]
  return settings


def test_every_config_is_accounteds(parity_fixture: Any) -> None:
  [case] = parity_fixture("tax/deadline_configs.expected.json.gz").cases
  ours = [
    [c.type, c.title_template, c.description, c.priority, c.linked_report_type, c.skip_banking_day_adjustment] for c in deadline_config.TAX_DEADLINE_CONFIGS
  ]
  theirs = [[None if repr(v) == "UNDEFINED" else v for v in row] for row in case.result]
  assert ours == theirs


def _schedule(row: dict[str, Any], years: list[int]) -> list[str]:
  settings = _settings(row)
  return [
    "|".join(
      map(
        str,
        (
          config.type,
          i.year,
          i.month,
          i.day,
          i.period,
          i.period_label,
          i.tax_assessment_notice_id or "",
          json.dumps(deadline_generator.create_linked_report_period(i.period), separators=(",", ":")),
        ),
      )
    )
    for config in deadline_config.get_applicable_deadline_configs(settings)
    for year in years
    for i in config.generate_dates(year, settings)
  ]


def test_the_schedule(parity_fixture: Any) -> None:
  cases = parity_fixture("tax/deadline_schedule.expected.json.gz").cases
  assert len(cases) == 444
  for case in cases:
    assert _schedule(*case.args) == case.result, case.args


def _detection(row: dict[str, Any], open_rows: list[dict[str, Any]], today: str) -> dict[str, Any]:
  settings = _settings(row)
  now = datetime.fromisoformat(f"{today}T10:00:00+00:00")
  settled = deadline_generator.helarsmoms_settled_by_open_rows(settings, open_rows, today)
  year = int(today[:4])
  upcoming = [{**r, "company_id": "c"} for r in open_rows]
  rows = [{**settings, "company_id": "c"}]
  expected_settings: Any = {**settings, "helarsmoms_settled": settled}
  return {
    "expected": sorted(deadline_generator.get_expected_upcoming_deadline_keys(expected_settings, from_date=now)),
    "settled": settled,
    "missing": len(deadline_generator.find_settings_missing_upcoming_deadlines(rows, upcoming, from_date=now)),
    "stale": len(deadline_generator.find_settings_with_stale_upcoming_deadlines(rows, upcoming, from_date=now)),
    "end_month_in": [deadline_config.fiscal_year_end_month_in(y, settings) for y in (year - 1, year, year + 1)],
    "end_month_on": deadline_config.fiscal_year_end_month_on(today, settings),
    "start": deadline_config.bookkeeping_start_for(settings),
    "agi_payment": [deadline_config.get_agi_payment_due_date(year, m, settings) for m in (1, 7, 11, 12)],
  }


def test_the_repairs_detection(parity_fixture: Any) -> None:
  cases = parity_fixture("tax/deadline_detection.expected.json.gz").cases
  assert len(cases) == 400
  for case in cases:
    assert _detection(*case.args) == case.result, case.args
  # The corpus reaches both answers of every detection.
  assert {case.result["stale"] for case in cases} == {0, 1}
  assert any(case.result["settled"] for case in cases)


def test_the_calendar_feed(parity_fixture: Any) -> None:
  for case in parity_fixture("tax/calendar_feed.expected.json.gz").cases:
    deadlines, invoices, tax, with_invoices = case.args
    invoices = [{**i, "total": float(i["total"]) if isinstance(i["total"], Decimal) else i["total"]} for i in invoices]
    if type(case.result).__name__ == "Throws":
      with pytest.raises(ValueError):
        generate_calendar_feed(deadlines, invoices, include_tax_deadlines=tax, include_invoices=with_invoices)
      continue
    ics = generate_calendar_feed(deadlines, invoices, include_tax_deadlines=tax, include_invoices=with_invoices)
    assert re.sub(r"(?m)^DTSTAMP:[0-9]{8}T[0-9]{6}Z\r$", "DTSTAMP:X\r", ics) == case.result, case.args


def test_runes(parity_fixture: Any) -> None:
  for case in parity_fixture("tax/runes.expected.json.gz").cases:
    assert runes(*case.args) == case.result
