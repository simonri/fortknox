"""The byrå cockpit Nyckeltal numbers (ports of src/lib/byra/kpi-aggregate.ts and kpi-overview.ts, tenancy.api.02).

Pure helpers (period presets, fiscal-period selection, calendar-month bucket filtering, the merged monthly series)
and the fetch layer: per client company the P&L buckets of the fiscal periods in range plus cash and VAT from the
current period's closing balances, through the reports module's KPI aggregates (one read per company and period).

Clients can have different fiscal years, so the cross-client axis is CALENDAR months. Balance-side numbers (cash,
VAT) are as of the current fiscal period, never range-filtered. Amounts are summed in doubles and rounded to the öre as
roundOre did (round_ore_double); the margin is a percent with two decimals (Math.round idiom).
"""

import functools
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.migration_providers import service as migration
from api.money import from_double, js_math_round, round_ore_double, to_double
from api.reports import service as reports
from api.teams import byra

log = create_logger("byra:kpi-overview")

# Swedish month labels (lib/reports/monthly-breakdown.ts MONTH_LABELS).
MONTH_LABELS = ["Jan", "Feb", "Mar", "Apr", "Maj", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dec"]

type KpiPeriodPreset = Literal["month", "quarter", "ytd", "12m"]

KPI_PERIOD_PRESETS: list[KpiPeriodPreset] = ["month", "quarter", "ytd", "12m"]


@dataclass(frozen=True, slots=True)
class KpiRange:
  """Inclusive ISO date range (yyyy-MM-dd)."""

  from_date: str
  to_date: str


@dataclass(frozen=True, slots=True)
class MonthBucket:
  """One month of P&L activity for one company (0-based month, the TS's JS convention)."""

  year: int
  month0: int
  income: Decimal | float | int = 0
  expenses: Decimal | float | int = 0


@dataclass(frozen=True, slots=True)
class FiscalPeriodLite:
  id: str
  company_id: str
  period_start: str
  period_end: str
  opening_balance_entry_id: str | None = None


def _iso_date(year: int, month0: int, day: int) -> str:
  return f"{year}-{month0 + 1:02d}-{day:02d}"


def _iso_year_month0(iso: str) -> tuple[int, int]:
  return int(iso[0:4]), int(iso[5:7]) - 1


def _month_index(year: int, month0: int) -> int:
  return year * 12 + month0


def resolve_period_preset(raw: str | None, today: date | datetime) -> tuple[KpiPeriodPreset, KpiRange]:
  """The period preset from the URL as a calendar date range ending today; unknown or missing values are 'ytd'.

  An instant is read as its Europe/Stockholm calendar day; a plain date is that day.
  """
  preset: KpiPeriodPreset = raw if raw in KPI_PERIOD_PRESETS else "ytd"  # type: ignore[assignment]
  to_date = today_iso_stockholm(today) if isinstance(today, datetime) else today.isoformat()
  y, m = int(to_date[0:4]), int(to_date[5:7]) - 1
  if preset == "month":
    from_date = _iso_date(y, m, 1)
  elif preset == "quarter":
    from_date = _iso_date(y, (m // 3) * 3, 1)
  elif preset == "12m":
    start = _month_index(y, m) - 11
    from_date = _iso_date(start // 12, start % 12, 1)
  else:
    from_date = _iso_date(y, 0, 1)
  return preset, KpiRange(from_date, to_date)


def pick_current_period(periods: list[FiscalPeriodLite], today_iso: str) -> FiscalPeriodLite | None:
  """The period containing today (latest start wins on overlap), else the most recent past one, else the earliest
  future one; None without periods."""
  if not periods:
    return None
  containing = sorted((p for p in periods if p.period_start <= today_iso <= p.period_end), key=lambda p: p.period_start, reverse=True)
  if containing:
    return containing[0]
  past = sorted((p for p in periods if p.period_end < today_iso), key=lambda p: p.period_end, reverse=True)
  if past:
    return past[0]
  return sorted(periods, key=lambda p: p.period_start)[0]


def periods_in_range(periods: list[FiscalPeriodLite], range_: KpiRange) -> list[FiscalPeriodLite]:
  """Fiscal periods overlapping the range (inclusive on both ends)."""
  return [p for p in periods if p.period_start <= range_.to_date and p.period_end >= range_.from_date]


def filter_buckets_to_range(buckets: list[MonthBucket], range_: KpiRange) -> list[MonthBucket]:
  """Buckets whose calendar month falls inside the range (month granularity: partial edge months are kept)."""
  from_idx = _month_index(*_iso_year_month0(range_.from_date))
  to_idx = _month_index(*_iso_year_month0(range_.to_date))
  return [b for b in buckets if from_idx <= _month_index(b.year, b.month0) <= to_idx]


@dataclass(frozen=True, slots=True)
class RangeSums:
  revenue: Decimal
  expenses: Decimal
  result: Decimal


def sum_buckets(buckets: list[MonthBucket]) -> RangeSums:
  """A company's in-range buckets summed into revenue, expenses and result, each rounded to the öre.

  The TS adds the bucket doubles left to right and rounds the double sum (a sum such as 2.67 + 0.005 lands below the
  half öre in doubles), so the sums are taken in doubles here too; the result is roundOre of the difference of the two
  rounded doubles (parity/tenancy/kpi_sum_buckets)."""
  income = 0.0
  expenses = 0.0
  for b in buckets:
    income += to_double(b.income)
    expenses += to_double(b.expenses)
  revenue = round_ore_double(income)
  rounded = round_ore_double(expenses)
  return RangeSums(revenue=from_double(revenue), expenses=from_double(rounded), result=from_double(round_ore_double(revenue - rounded)))


def result_margin(revenue: Decimal | float | int, result: Decimal | float | int) -> float | None:
  """Net result margin in percent (two decimals); None when there is no revenue."""
  if to_double(revenue) == 0:
    return None
  return js_math_round((to_double(result) / to_double(revenue)) * 10000) / 100


def merge_monthly_series(buckets: list[MonthBucket], range_: KpiRange) -> list[dict[str, Any]]:
  """All months of the range zero-filled with the buckets' sums ({label, income, expenses}), Swedish month labels
  with a two-digit year suffix when the range spans years; [] for an inverted range."""
  from_year, from_month0 = _iso_year_month0(range_.from_date)
  to_year, to_month0 = _iso_year_month0(range_.to_date)
  from_idx, to_idx = _month_index(from_year, from_month0), _month_index(to_year, to_month0)
  if to_idx < from_idx:
    return []
  # Doubles added in bucket order, as the TS's `+=` (parity/tenancy/kpi_merge_monthly_series).
  sums = {idx: [0.0, 0.0] for idx in range(from_idx, to_idx + 1)}
  for b in buckets:
    target = sums.get(_month_index(b.year, b.month0))
    if target is None:
      continue
    target[0] += to_double(b.income)
    target[1] += to_double(b.expenses)
  spans_years = from_year != to_year
  months: list[dict[str, Any]] = []
  for idx in range(from_idx, to_idx + 1):
    year, month0 = idx // 12, idx % 12
    label = f"{MONTH_LABELS[month0]} {str(year)[-2:]}" if spans_years else MONTH_LABELS[month0]
    income, expenses = sums[idx]
    months.append({"label": label, "income": from_double(round_ore_double(income)), "expenses": from_double(round_ore_double(expenses))})
  return months


# ── kpi-overview.ts ──────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _CompanyNumbers:
  revenue: Decimal = Decimal(0)
  expenses: Decimal = Decimal(0)
  result: Decimal = Decimal(0)
  margin: float | None = None
  cash: Any = 0
  vat_liability: Any = 0
  failed: bool = True
  buckets: list[MonthBucket] = field(default_factory=list)


def _attr(value: Any, name: str) -> Any:
  return value[name] if isinstance(value, dict) else getattr(value, name)


async def _fetch_company_numbers(session: AsyncSession, company_id: str, periods: list[FiscalPeriodLite], range_: KpiRange, today_iso: str) -> _CompanyNumbers:
  """One company's monthly P&L buckets clipped to the range, plus cash and VAT from the current period's closing
  balances (account names are irrelevant here, so the trial balance rows get an empty name map)."""
  current = pick_current_period(periods, today_iso)
  in_range = periods_in_range(periods, range_)
  needed: dict[str, FiscalPeriodLite] = {p.id: p for p in in_range}
  if current is not None:
    needed[current.id] = current
  if not needed:
    return _CompanyNumbers(failed=False)

  agg_entries = [(period, await reports.fetch_kpi_aggregates(session, company_id, period.id, period.opening_balance_entry_id)) for period in needed.values()]
  # Opening balances without an OB entry fall back to the prior-period aggregate, as the in-company KPI route does.
  prior_rows = (
    await migration.compute_prior_opening_balances(session, company_id, current.period_start)
    if current is not None and not current.opening_balance_entry_id
    else None
  )

  in_range_ids = {p.id for p in in_range}
  buckets: list[MonthBucket] = []
  for period, agg in agg_entries:
    if period.id not in in_range_ids:
      continue
    for m in _attr(agg, "monthly"):
      buckets.append(MonthBucket(year=_attr(m, "year"), month0=_attr(m, "month") - 1, income=_attr(m, "income"), expenses=_attr(m, "expenses")))
  range_buckets = filter_buckets_to_range(buckets, range_)
  sums = sum_buckets(range_buckets)

  cash: Any = 0
  vat_liability: Any = 0
  if current is not None:
    current_agg = next(agg for period, agg in agg_entries if period.id == current.id)
    opening = reports.build_opening_balances(current_agg, None if current.opening_balance_entry_id else (prior_rows or []))
    tb_rows = reports.build_trial_balance_rows(opening, _attr(current_agg, "tb"), {})
    cash = reports.calculate_cash_position(tb_rows)
    vat_liability = reports.calculate_vat_liability(tb_rows)

  return _CompanyNumbers(
    revenue=sums.revenue,
    expenses=sums.expenses,
    result=sums.result,
    margin=result_margin(sums.revenue, sums.result),
    cash=cash,
    vat_liability=vat_liability,
    failed=False,
    buckets=range_buckets,
  )


async def fetch_byra_kpi_overview(
  session: AsyncSession, user_id: UUID, *, preset: str | None = None, company_ids: list[str] | None = None, today: date | datetime | None = None
) -> dict[str, Any] | None:
  """The Nyckeltal overview for the caller's byrå team; None for a non-byrå user. A client whose numbers cannot be
  read is marked `failed` (zeros, rendered as dashes) instead of failing the page.

  Shape (ByraKpiOverview): team, role, preset, range {fromDate, toDate}, allClients [{companyId, name}],
  selectedIds, rows (ByraKpiClientRow, revenue descending, then name) and months (the merged series)."""
  overview = await byra.fetch_client_overview(session, user_id)
  if overview is None:
    return None

  resolved_preset, range_ = resolve_period_preset(preset, today or datetime.now(UTC))
  today_iso = range_.to_date

  roster = overview.clients
  requested = set(company_ids or [])
  valid_requested = [c for c in roster if c["companyId"] in requested]
  selected = valid_requested or roster

  base: dict[str, Any] = {
    "team": overview.team,
    "role": overview.role,
    "preset": resolved_preset,
    "range": {"fromDate": range_.from_date, "toDate": range_.to_date},
    "allClients": [{"companyId": c["companyId"], "name": c["name"]} for c in roster],
    "selectedIds": [c["companyId"] for c in selected],
    "rows": [],
    "months": [],
  }
  if not selected:
    return base

  period_rows = (
    await session.execute(
      text("""
        SELECT id::text AS id, company_id::text AS company_id, period_start::text AS period_start, period_end::text AS period_end,
          opening_balance_entry_id::text AS opening_balance_entry_id
        FROM fiscal_periods WHERE company_id = ANY(CAST(:ids AS uuid[])) ORDER BY id
      """),
      {"ids": base["selectedIds"]},
    )
  ).all()
  periods_by_company: dict[str, list[FiscalPeriodLite]] = {}
  for r in period_rows:
    periods_by_company.setdefault(r.company_id, []).append(FiscalPeriodLite(r.id, r.company_id, r.period_start, r.period_end, r.opening_balance_entry_id))

  numbers: list[_CompanyNumbers] = []
  for client in selected:
    try:
      async with session.begin_nested():
        numbers.append(await _fetch_company_numbers(session, client["companyId"], periods_by_company.get(client["companyId"], []), range_, today_iso))
    except PortStub:
      raise
    except Exception as err:
      log.error("byra-kpi client fetch failed", err, {"companyId": client["companyId"], "operation": "byra.kpi_overview"})  # noqa: TRY400
      numbers.append(_CompanyNumbers())

  rows = [
    {
      "companyId": client["companyId"],
      "name": client["name"],
      "orgNumber": client["orgNumber"],
      "revenue": n.revenue,
      "expenses": n.expenses,
      "result": n.result,
      "margin": n.margin,
      "cash": n.cash,
      "vatLiability": n.vat_liability,
      "unbookedCount": client["unbookedCount"],
      "inboxCount": client["inboxCount"],
      "nextDeadline": client["nextDeadline"],
      "failed": n.failed,
    }
    for client, n in zip(selected, numbers, strict=True)
  ]
  compare_names = await byra.sv_comparator(session, (row["name"] for row in rows))

  def by_revenue(a: dict[str, Any], b: dict[str, Any]) -> int:
    if a["revenue"] != b["revenue"]:
      return -1 if b["revenue"] < a["revenue"] else 1
    return compare_names(a["name"], b["name"])

  rows.sort(key=functools.cmp_to_key(by_revenue))
  return {**base, "rows": rows, "months": merge_monthly_series([b for n in numbers for b in n.buckets], range_)}
