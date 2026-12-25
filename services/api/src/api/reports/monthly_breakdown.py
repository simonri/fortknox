"""Income against expenses per month (port of src/lib/reports/monthly-breakdown.ts)."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.money import round_ore
from api.reports import kpi_aggregates
from api.reports.repository import ReportRepository
from api.reports.trial_balance import exclude_year_end_chain, fetch_year_end_entry_ids

_ZERO = Decimal(0)
MONTH_LABELS = ("Jan", "Feb", "Mar", "Apr", "Maj", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dec")


def assemble_monthly_breakdown(period_start: str, period_end: str, buckets: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
  """assembleMonthlyBreakdown: {months: [{label, income, expenses, net}]} from pre-summed {year, month0, income, expenses}
  buckets (month0 0-based). Every month of the period is there; the label carries the year when the months span calendar years,
  or a broken räkenskapsår would print "Jul" for two different ones."""
  first, last = ((int(day[:4]), int(day[5:7]) - 1) for day in (period_start, period_end))
  months: dict[tuple[int, int], tuple[Decimal, Decimal]] = {}
  for index in range(first[0] * 12 + first[1], last[0] * 12 + last[1] + 1):
    months[divmod(index, 12)] = (_ZERO, _ZERO)
  for bucket in buckets:
    key = (bucket["year"], bucket["month0"])
    income, expenses = months.get(key, (_ZERO, _ZERO))
    months[key] = (income + bucket["income"], expenses + bucket["expenses"])

  ordered = sorted(months)
  spans_years = bool(ordered) and ordered[0][0] != ordered[-1][0]
  result = []
  for year, month in ordered:
    income, expenses = (round_ore(amount) for amount in months[year, month])
    label = f"{MONTH_LABELS[month]} {year}" if spans_years else MONTH_LABELS[month]
    result.append({"label": label, "income": income, "expenses": expenses, "net": round_ore(income - expenses)})
  return {"months": result}


async def generate_monthly_breakdown(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, *, dimensions: dict[str, str] | None = None
) -> dict[str, Any]:
  """generateMonthlyBreakdown: the period's months, no months for an unknown period.

  Posted and reversed entries both count (#2201), as in the income statement, so a same-year storno nets to 0 and the months
  sum to Nettoresultat. The year-end chain is left out, or the resultatavslut would show the year's revenue as negative income
  in its last month. Without a filter the months are the KPI aggregates' own; a dimension filter sums the lines instead."""
  period = await ReportRepository(session).fiscal_period(company_id, fiscal_period_id)
  if period is None:
    return {"months": []}
  if dimensions:
    buckets = await _buckets_from_lines(session, company_id, fiscal_period_id, dimensions)
  else:
    buckets = month_buckets(await kpi_aggregates.fetch_kpi_aggregates(session, company_id, fiscal_period_id, None))
  return assemble_monthly_breakdown(period["period_start"], period["period_end"], buckets)


def month_buckets(aggregates: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The KPI aggregates' months (1-based) as the buckets assemble_monthly_breakdown takes."""
  return [{"year": m["year"], "month0": m["month"] - 1, "income": m["income"], "expenses": m["expenses"]} for m in aggregates["monthly"]]


async def _buckets_from_lines(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, dimensions: dict[str, str]) -> list[dict[str, Any]]:
  year_end_entry_ids = await fetch_year_end_entry_ids(session, company_id, fiscal_period_id)

  def entries(q: EntryLinesQuery) -> EntryLinesQuery:
    q = q.eq("fiscal_period_id", fiscal_period_id).eq("company_id", str(company_id)).in_("status", ["posted", "reversed"])
    return exclude_year_end_chain(q, year_end_entry_ids)

  lines = await fetch_entry_lines(
    session,
    entry_columns="entry_date",
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=entries,
    filter_lines=lambda q: q.contains("dimensions", dimensions),
    attach_entries_as="journal_entry",
  )
  buckets: dict[tuple[int, int], dict[str, Any]] = {}
  for line in lines:
    day = str(line["journal_entry"]["entry_date"])
    year, month0 = int(day[:4]), int(day[5:7]) - 1
    bucket = buckets.setdefault((year, month0), {"year": year, "month0": month0, "income": _ZERO, "expenses": _ZERO})
    amount = Decimal(str(line["credit_amount"] or 0)) - Decimal(str(line["debit_amount"] or 0))
    match line["account_number"][:1]:
      case "3":
        bucket["income"] += amount
      case "4" | "5" | "6" | "7":
        bucket["expenses"] -= amount
      # Årets resultat (8990-8999) mirrors the computed profit: counting it would cancel the month of closing.
      case "8" if not is_arets_resultat_account(line["account_number"]):
        if amount >= 0:
          bucket["income"] += amount
        else:
          bucket["expenses"] -= amount
  return list(buckets.values())
