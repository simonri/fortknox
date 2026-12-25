"""Whether a stored AGI declaration's totals may be paid in to the skattekonto from Fortknox (crm#1768). Port of
src/lib/deadlines/agi-payable-declaration.ts.

The tax payment file, the skattekonto bank payment named from an AGI (or from its due date) and the run page's tax payment
panel pay or show the declaration's total_tax + total_avgifter. One declaration covers every payment of its month, and the
generator builds it from one run, so a declaration of a month in which another live run is also paid out holds one run's
skatt and avgifter: paid as it is, the other run's are left unpaid. The generator refuses such a month, but a row generated
before it did, or before the second run went live, keeps its one-run totals. This is the generator's check
(read_other_runs_paid_in_period) on the paying side, so a declaration that could no longer be generated is not paid either.

A filed declaration (submitted, accepted) is what Skatteverket has on record and what it draws from the skattekonto: never
refused here.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.tax import agi_period_runs
from api.tax.agi_filed import AGI_RECEIPT_STATUSES


def _describe_other_runs_en(runs: Sequence[Mapping[str, Any]]) -> str:
  """ "The salary run for 2026-10 paid out 2026-11-05"; several are joined with "and"."""
  parts = [f"{other['run_period']} paid out {other['payment_date']}" for other in runs]
  listed = f"{', '.join(parts[:-1])} and {parts[-1]}" if len(parts) > 1 else parts[0]
  return f"The salary {'runs' if len(runs) > 1 else 'run'} for {listed}"


def _explain(named: str, period: str) -> str:
  return (
    f"{named} hör också till redovisningsperiod {period}. "
    + f"Arbetsgivardeklarationen som Fortknox har för {period} räknar bara med en av körningarna, "
    + "så dess belopp betalas inte från Fortknox. "
    + f"Lämna in deklarationen för {period} med summan av körningarna i Skatteverkets e-tjänst och betala det belopp den ger."
  )


async def read_agi_payment_period_conflict(session: AsyncSession, company_id: UUID | str, declaration: Mapping[str, Any]) -> dict[str, Any] | None:
  """The refusal to pay `declaration` ({salary_run_id, status, period_year, period_month}): {code:
  "AGI_PAYMENT_PERIOD_CONFLICT", details, messageSv, messageEn}, or None when it may be paid: it is filed, or no other live
  run is paid out in its month. Raises where the TS answered ok false (a failed read): the caller refuses rather than pays."""
  if declaration["status"] in AGI_RECEIPT_STATUSES:
    return None

  # The run the declaration was built from: its correction and the run it corrects are the same pay, not another payment. A
  # row whose run is gone covers no live run, so any live run of the month refuses it.
  run: dict[str, Any] = {"id": str(declaration["salary_run_id"] or ""), "corrects_run_id": None}
  if declaration["salary_run_id"]:
    own = await session.execute(
      text("SELECT id, corrects_run_id FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"), {"id": run["id"], "c": company_id}
    )
    if (row := own.mappings().one_or_none()) is not None:
      run = pg_row(row)

  period_year, period_month = declaration["period_year"], declaration["period_month"]
  others = await agi_period_runs.read_other_runs_paid_in_period(session, company_id, period_year=period_year, period_month=period_month, run=run)
  if others.error is not None:
    raise others.error
  if not others.runs:
    return None

  details = agi_period_runs.agi_period_conflict_details(period_year=period_year, period_month=period_month, runs=others.runs, explain=_explain)
  period, other_runs = details["period"], details["other_runs"]
  message_en = (
    f"{_describe_other_runs_en(other_runs)} also {'belong' if len(other_runs) > 1 else 'belongs'} to reporting period {period}. "
    + f"The employer declaration Fortknox holds for {period} covers only one of the runs, so its amount is not paid from Fortknox. "
    + f"File the declaration for {period} with the sum of the runs in Skatteverket's e-service and pay the amount it gives."
  )
  return {"code": "AGI_PAYMENT_PERIOD_CONFLICT", "details": details, "messageSv": details["message"], "messageEn": message_en}
