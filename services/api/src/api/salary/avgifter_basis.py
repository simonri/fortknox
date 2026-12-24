"""Arbetsgivaravgiftsunderlag: the avgifter the arbetsgivardeklarationer declare for a year, month by month and per sats
(port of src/lib/salary/avgifter-basis.ts):

- Standard (31.42%)
- Reduced 67+ (10.21%)
- Youth (20.81%, Apr 2026-Sep 2027)

Växa-stöd is no category: since Lag (2025:1334) it is a refund applied for after filing, and the avgifter are declared at
the employee's full sats.

A reconciliation against the AGI is only worth what it shares with it, so the figures are the AGI's own computation, run
by run (declared_avgifter_for_run): the stored category, the youth cap split, the overrides, F-skatt and borttag, whole
kronor per sats. Pay belongs to the month the AGI files it, the payment date. An exempt employee (born 1937 or earlier)
has no row: the AGI declares no avgift for them.

Per BFL: part of räkenskapsinformation, 7-year retention.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.common.js_json import js_to_number
from api.salary.agi.reporting_period import agi_reporting_period
from api.salary.declared_avgifter import declared_avgifter_for_run
from api.salary.regional_support import regional_support_for_run
from api.salary.rows import attempt, json_rows


@dataclass(slots=True)
class AvgifterBasisRow:
  """`basis` and `amount`: the underlag and the avgift declared in this category, whole kronor."""

  period_year: int
  period_month: int
  category: str
  category_label: str
  rate: float
  basis: float = 0
  amount: float = 0
  employee_count: int = 0


@dataclass(frozen=True, slots=True)
class AvgifterBasisTotals:
  """`total_amount`: the year's FK487, after regional support. `regional_support_deduction`: regionalt stöd taken off the
  rows' avgifter in the declarations (FK476)."""

  total_basis: float
  total_amount: float
  regional_support_deduction: float


@dataclass(frozen=True, slots=True)
class AvgifterBasisReport:
  rows: list[AvgifterBasisRow]
  totals: AvgifterBasisTotals
  year: int


# DeclaredAvgifterCategory: the report's key, its label and the calculation parameter that holds its sats.
_CATEGORY = {
  "standard": ("standard", "Standard (31,42%)", "avgifterTotal"),
  "reduced65plus": ("reduced_65plus", "Reducerad 67+ (10,21%)", "avgifterReduced65plus"),
  "youth": ("youth", "Ungdomsrabatt (20,81%)", "avgifterYouthRate"),
}

_ROSTER_SQL = """
  SELECT sre.id, sre.avgifter_basis, sre.avgifter_basis_override, sre.avgifter_amount_override, sre.avgifter_rate,
         sre.avgifter_category, sre.removed_from_agi, jsonb_build_object('f_skatt_status', e.f_skatt_status) AS employee,
         sr.id AS run_id, sr.period_year, sr.period_month, sr.payment_date, sr.status, sr.calculation_params
    FROM salary_run_employees sre
    JOIN salary_runs sr ON sr.id = sre.salary_run_id
    LEFT JOIN employees e ON e.id = sre.employee_id
   WHERE sre.company_id = :c
   ORDER BY sre.id
"""


async def generate_avgifter_basis(session: AsyncSession, company_id: Any, year: int) -> AvgifterBasisReport:
  """The report for a year: the booked runs whose AGI period falls in it."""
  read = await attempt(session, _ROSTER_SQL, {"c": company_id})
  if read.error is not None:
    raise db_error(read.error)
  return build_avgifter_basis(json_rows(read), year)


def build_avgifter_basis(roster: Iterable[dict[str, Any]], year: int) -> AvgifterBasisReport:
  """The report from roster rows carrying their run's columns (run_id, period_year, period_month, payment_date, status,
  calculation_params). Pure."""
  by_run: dict[str, list[dict[str, Any]]] = {}
  for sre in roster:
    if sre["status"] == "booked" and agi_reporting_period(sre).period_year == year:
      by_run.setdefault(sre["run_id"], []).append(sre)

  grouped: dict[tuple[int, str], AvgifterBasisRow] = {}
  regional_support_deduction = 0.0
  for rows in by_run.values():
    period_month = agi_reporting_period(rows[0]).period_month
    params = rows[0]["calculation_params"]
    support = regional_support_for_run(rows, params)
    regional_support_deduction += support.deduction if support is not None else 0
    for category, declared in declared_avgifter_for_run(rows, params).by_category.items():
      key, label, rate_param = _CATEGORY[category]
      raw_rate = (params or {}).get(rate_param)
      rate = js_to_number(str(raw_rate)) if raw_rate is not None else 0
      current = grouped.setdefault(
        (period_month, key),
        AvgifterBasisRow(period_year=year, period_month=period_month, category=key, category_label=label, rate=0 if math.isnan(rate) else rate),
      )
      current.basis += declared["basis"]
      current.amount += declared["amount"]
      # Asked of the same computation: a youth payslip over the cap counts in both rows.
      current.employee_count += sum(1 for row in rows if category in declared_avgifter_for_run([row], params).by_category)

  report_rows = sorted(grouped.values(), key=lambda r: (r.period_month, r.category))
  return AvgifterBasisReport(
    rows=report_rows,
    totals=AvgifterBasisTotals(
      total_basis=sum(r.basis for r in report_rows),
      total_amount=sum(r.amount for r in report_rows) - regional_support_deduction,
      regional_support_deduction=regional_support_deduction,
    ),
    year=year,
  )
