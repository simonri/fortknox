"""The salary runs of an AGI redovisningsperiod (crm#1768): which run statuses count, the other live runs paid out in a run's
payout month, and the refusal details naming them. Port of src/lib/deadlines/agi-period-runs.ts.

The generator (payroll) refuses to declare such a month, and the paying side (api.tax.agi_payable_declaration, read by
payments) refuses to pay a stored declaration of one."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.common.dates import add_months_iso, previous_month_end_iso
from api.tax.agi_reporting_period import AgiReportingPeriod, agi_reporting_period, format_agi_period_dashed

# The salary_runs statuses an AGI may be generated from.
AGI_ELIGIBLE_RUN_STATUSES: tuple[str, ...] = ("review", "approved", "paid", "booked", "corrected")

# The runs whose pay belongs in the declaration of their payout month: every eligible run except one a correction replaced
# (its correction carries the pay).
_LIVE_STATUSES = [status for status in AGI_ELIGIBLE_RUN_STATUSES if status != "corrected"]


@dataclass(frozen=True, slots=True)
class OtherRunsRead:
  """`{ ok: true, runs } | { ok: false, error }`: `error` is None when the read succeeded. Each run carries id, status,
  period_year, period_month, payment_date (ISO) and corrects_run_id."""

  runs: list[dict[str, Any]] = field(default_factory=list)
  error: Any = None


def payout_month_params(period: AgiReportingPeriod) -> dict[str, date]:
  """The month's first and last day. payment_date is NOT NULL, so the payout month is exactly this date range;
  agi_reporting_period stays the one definition of the period."""
  month_start = f"{format_agi_period_dashed(period)}-01"
  return {"month_start": date.fromisoformat(month_start), "month_end": date.fromisoformat(previous_month_end_iso(add_months_iso(month_start, 1)))}


async def read_other_runs_paid_in_period(
  session: AsyncSession, company_id: Any, *, period_year: int, period_month: int, run: Mapping[str, Any]
) -> OtherRunsRead:
  """The other live runs paid out in the run's AGI period, earliest payment first. One declaration covers every payment of
  its month, and the generator builds it from one run, so a second live run paid that month would be left out of it.
  decide_agi_write only sees that once the other run holds the period's row. The run this one corrects and a correction of
  this run are the same pay, not another payment."""
  period = AgiReportingPeriod(period_year, period_month)
  result = await attempt(
    session,
    """SELECT id, status, period_year, period_month, payment_date, corrects_run_id FROM salary_runs
        WHERE company_id = :c AND status = ANY(:live) AND payment_date BETWEEN :month_start AND :month_end""",
    {"c": company_id, "live": _LIVE_STATUSES, **payout_month_params(period)},
  )
  if result.error is not None:
    return OtherRunsRead(error=result.error)
  others = [
    other
    for other in map(pg_row, result.rows)
    if other["id"] not in (run["id"], run.get("corrects_run_id")) and other["corrects_run_id"] != run["id"] and agi_reporting_period(other) == period
  ]
  return OtherRunsRead(runs=sorted(others, key=lambda other: other["payment_date"]))


def _run_period(run: Mapping[str, Any]) -> str:
  return format_agi_period_dashed(AgiReportingPeriod(run["period_year"], run["period_month"]))


def _describe_other_runs(runs: Sequence[Mapping[str, Any]]) -> str:
  """ "Lönekörningen för 2026-09 med utbetalning 2026-11-11"; several are joined with "och"."""
  parts = [f"{_run_period(other)} med utbetalning {other['payment_date']}" for other in runs]
  listed = f"{', '.join(parts[:-1])} och {parts[-1]}" if len(parts) > 1 else parts[0]
  return f"{'Lönekörningarna' if len(runs) > 1 else 'Lönekörningen'} för {listed}"


def agi_period_conflict_details(
  *, period_year: int, period_month: int, runs: Sequence[Mapping[str, Any]], explain: Callable[[str, str], str]
) -> dict[str, Any]:
  """The details of a refusal over the other live runs of an AGI period (at least one), the same on every door that refuses
  the month: the period, the first other run under the keys decide_agi_write's conflict answers too, every other run, and a
  Swedish `message` naming them, from `explain(the runs named, the period)`."""
  period = format_agi_period_dashed(AgiReportingPeriod(period_year, period_month))
  return {
    "period": period,
    "other_salary_run_id": runs[0]["id"],
    "other_run_period": _run_period(runs[0]),
    "other_runs": [
      {"salary_run_id": other["id"], "run_period": _run_period(other), "payment_date": other["payment_date"], "status": other["status"]} for other in runs
    ],
    "message": explain(_describe_other_runs(runs), period),
  }
