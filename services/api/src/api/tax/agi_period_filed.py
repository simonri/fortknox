"""Whether an AGI redovisningsperiod's first declaration is filed. Port of src/lib/deadlines/agi-period-filed.ts.

Filed means Skatteverket's kvittens for the month is on record. The period's declaration carries it (AGI_RECEIPT_STATUSES)
until a correction takes the row over; after that agi_kvittenser keeps every kvittens, and the run whose declaration was
signed keeps its agi_submitted_at stamp. A declaration awaiting signature is not filed: it is sent in when it is signed.

Only a kvittens counts, never an AGI deadline ticked off by hand. The AGI generator reads this to leave every
frånvarouppgift out of a rättelse (Kontroller ba_824, api.salary.agi.xml_generator), and a first declaration left without
its frånvarouppgifter can never get them (Teknisk beskrivning 1.1.18.2, 9.3), while a file ba_824 refuses says so at upload.
The late-day gate (api.salary.late_days) is broader on purpose: a declaration awaiting signature or a deadline marked done
keeps a late day out of a correction. The deadline generator reads the same kvittens and receipt status for whole years at
once (api.tax.deadline_generator).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.tax.agi_filed import AGI_RECEIPT_STATUSES
from api.tax.agi_period_runs import payout_month_params
from api.tax.agi_reporting_period import AgiReportingPeriod, agi_reporting_period


@dataclass(frozen=True, slots=True)
class AgiPeriodFiledRead:
  """`{ ok: true, filed } | { ok: false, error }`: `error` is None when the read succeeded."""

  filed: bool = False
  error: Any = None


async def agi_period_filed(
  session: AsyncSession, company_id: Any, *, period_year: int, period_month: int, declaration: Mapping[str, Any] | None
) -> AgiPeriodFiledRead:
  """`declaration`: the period's agi_declarations row as the caller read it, or None. A receipt status on it answers without
  a query; an unreadable answer is an error, never "not filed"."""
  if declaration and declaration["status"] in AGI_RECEIPT_STATUSES:
    return AgiPeriodFiledRead(filed=True)
  period = AgiReportingPeriod(period_year, period_month)
  kvittenser = await attempt(
    session,
    "SELECT id FROM agi_kvittenser WHERE company_id = :c AND period_year = :year AND period_month = :month LIMIT 1",
    {"c": company_id, "year": period_year, "month": period_month},
  )
  if kvittenser.error is not None:
    return AgiPeriodFiledRead(error=kvittenser.error)
  filed_runs = await attempt(
    session,
    """SELECT period_year, period_month, payment_date FROM salary_runs
        WHERE company_id = :c AND payment_date BETWEEN :month_start AND :month_end AND agi_submitted_at IS NOT NULL""",
    {"c": company_id, **payout_month_params(period)},
  )
  if filed_runs.error is not None:
    return AgiPeriodFiledRead(error=filed_runs.error)
  run_filed = any(agi_reporting_period(pg_row(run)) == period for run in filed_runs.rows)
  return AgiPeriodFiledRead(filed=bool(kvittenser.rows) or run_filed)
